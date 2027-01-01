# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""What a cell defines and what it reads, from its source alone.

A reactive notebook needs two sets for each code cell: the names the cell
*defines* (binds in the kernel's namespace) and the names it *reads* from
that namespace without binding them itself. A cell that reads a name depends
on the cell that defines it.

Both are read off the syntax tree, with the scoping rules of Python:

* a name bound inside a function, a lambda, a comprehension or a class body
  is local to it, and is neither a definition nor a read of the cell;
* a name read inside one of those and bound nowhere in it is read from the
  namespace, at call time: it is a read of the cell;
* ``global x`` in a function makes its ``x`` the namespace's, so assigning
  it there is a definition of the cell;
* ``:=`` inside a comprehension binds in the scope around the comprehension;
* ``import a.b`` defines ``a``, ``import a.b as c`` and ``from a import c``
  define ``c``;
* ``x += 1`` defines ``x``, like ``x = x + 1``;
* ``del x`` of a name the cell bound itself takes it out of what the cell
  defines; ``del x`` of any other name is a *delete*: the cell reads ``x``
  and writes over another cell's definition;
* a name that starts with an underscore is private to its cell: never a
  definition, never a read. That is the way to keep a scratch name out of
  the graph.

Nothing is executed and the kernel is never asked: the analysis is a pure
function of the source, kept by the hash of the source, so a notebook whose
cells did not change costs one hash a cell.

@module jupyter_mcp_server.reactive.analysis
"""

from __future__ import annotations

import ast
import builtins
import hashlib
import re
import tokenize
from collections import OrderedDict
from dataclasses import dataclass

#: The names every kernel has without any cell defining them.
BUILTINS = frozenset(dir(builtins))

#: The most characters of one cell that are analysed. A larger cell is
#: reported with an error rather than parsed.
MAX_SOURCE_CHARS = 200_000

#: How many analyses are kept, by source hash.
CACHE_SIZE = 4096

_PARSE_FLAGS = ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT

#: Token kinds that open or close an interpolated string literal (f-strings in
#: Python 3.12+, t-strings in Python 3.14+). On Python 3.11 these are empty and
#: multiline f-strings tokenize as a single STRING token instead.
_INTERP_STARTS: frozenset[int] = frozenset(
    token
    for name in ("FSTRING_START", "TSTRING_START")
    if (token := getattr(tokenize, name, None)) is not None
)
_INTERP_ENDS: frozenset[int] = frozenset(
    token
    for name in ("FSTRING_END", "TSTRING_END")
    if (token := getattr(tokenize, name, None)) is not None
)

#: ``name = !command`` and ``name = %magic``: IPython assigns the result.
_ASSIGNED_MAGIC = re.compile(r"^(\s*[A-Za-z_][\w.,\s\[\]'\"]*=\s*)[!%].*$")
#: ``thing?`` and ``thing??``: IPython's help.
_HELP = re.compile(r"^(\s*)\??[\w.]+\?{1,2}\s*$")


@dataclass(frozen=True)
class CellAnalysis:
    """The names of one cell."""

    #: The hash of the source this was read from.
    digest: str
    #: Names the cell binds in the kernel's namespace.
    defs: frozenset[str] = frozenset()
    #: Names the cell reads from the namespace and does not bind.
    refs: frozenset[str] = frozenset()
    #: Names the cell deletes without having bound them.
    deletes: frozenset[str] = frozenset()
    #: Why the cell could not be analysed, in a sentence; ``None`` when it was.
    error: str | None = None
    #: A cell magic (``%%bash``, ``%%sql``…): its body is not Python, and
    #: nothing is known of its names.
    opaque: bool = False


def digest_of(source: str) -> str:
    """The hash a cell's analysis, and its last run, are kept by."""
    return hashlib.blake2b(source.encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


class _Scope:
    __slots__ = ("bound", "early", "globals", "kind", "loads", "nonlocals", "parent")

    def __init__(self, kind: str, parent: _Scope | None) -> None:
        self.kind = kind  # module, function, class or comprehension
        self.parent = parent
        self.bound: set[str] = set()
        self.loads: set[str] = set()
        #: In a class body, the names loaded before the body bound them: such
        #: a load is looked up outside the class.
        self.early: set[str] = set()
        self.globals: set[str] = set()
        self.nonlocals: set[str] = set()


class _Names(ast.NodeVisitor):
    """One pass over a cell: every scope, what it binds and what it loads."""

    def __init__(self) -> None:
        self.module = _Scope("module", None)
        self.scope = self.module
        self.scopes = [self.module]
        #: Names bound by the cell and deleted since, at the top level.
        self.dead: set[str] = set()
        #: Names deleted at the top level that the cell had not bound.
        self.deletes: set[str] = set()

    # -- scopes ---------------------------------------------------------------

    def _enter(self, kind: str) -> _Scope:
        scope = _Scope(kind, self.scope)
        self.scopes.append(scope)
        self.scope = scope
        return scope

    def _leave(self) -> None:
        if self.scope.parent is not None:
            self.scope = self.scope.parent

    def _bind(self, name: str, scope: _Scope | None = None) -> None:
        scope = scope or self.scope
        if name in scope.globals:
            scope = self.module
        elif name in scope.nonlocals:
            return
        scope.bound.add(name)
        if scope is self.module:
            self.dead.discard(name)

    def _delete(self, name: str) -> None:
        scope = self.scope
        if name in scope.globals:
            scope = self.module
        if scope is not self.module:
            if name not in scope.nonlocals:
                scope.bound.add(name)
            return
        if name in self.module.bound and name not in self.dead:
            self.dead.add(name)
        elif name not in self.module.bound:
            self.deletes.add(name)

    # -- names ----------------------------------------------------------------

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Store):
            self._bind(node.id)
        elif isinstance(node.ctx, ast.Del):
            self._delete(node.id)
        else:
            scope = self.scope
            scope.loads.add(node.id)
            if scope.kind == "class" and node.id not in scope.bound:
                scope.early.add(node.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        # The value first, as Python evaluates it: `x = x` in a class body
        # reads the `x` outside before it binds its own.
        self.visit(node.value)
        for target in node.targets:
            self.visit(target)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self.visit(node.value)
        scope = self.scope
        if (
            scope.kind == "class"
            and isinstance(node.target, ast.Name)
            and node.target.id not in scope.bound
        ):
            scope.loads.add(node.target.id)
            scope.early.add(node.target.id)
        self.visit(node.target)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        # `:=` in a comprehension binds in the scope around it.
        scope = self.scope
        while scope.kind == "comprehension" and scope.parent is not None:
            scope = scope.parent
        self._bind(node.target.id, scope)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if self.scope.kind == "function":
            # Python does not evaluate the annotation of a function's local,
            # so the names in it are not read: only the value is, and the
            # target is bound as any assignment binds it.
            if node.value is not None:
                self.visit(node.value)
                self.visit(node.target)
            elif isinstance(node.target, ast.Name):
                self._bind(node.target.id)
            else:
                self.visit(node.target)
            return
        if node.value is None and isinstance(node.target, ast.Name):
            # `x: int` declares and binds nothing in the namespace; in a
            # function it still makes `x` a local.
            if self.scope is not self.module:
                self._bind(node.target.id)
            self.visit(node.annotation)
            return
        self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
        self.visit(node.target)

    def visit_Global(self, node: ast.Global) -> None:
        self.scope.globals.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.scope.nonlocals.update(node.names)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._bind(alias.asname or alias.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for alias in node.names:
            if alias.name != "*":
                self._bind(alias.asname or alias.name)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self._bind(node.name)
        for statement in node.body:
            self.visit(statement)
        if node.name and self.scope is self.module:
            # Python unbinds the name when the handler ends.
            self.dead.add(node.name)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self._bind(node.name)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self._bind(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self._bind(node.rest)
        self.generic_visit(node)

    # -- functions, lambdas, classes -------------------------------------------

    def _type_parameters(self, node: ast.AST) -> bool:
        """Open the scope of ``def f[T]``'s parameters, if it has any."""
        parameters = getattr(node, "type_params", None)
        if not parameters:
            return False
        self._enter("function")
        for parameter in parameters:
            self._bind(parameter.name)
            for part in ("bound", "default_value"):
                value = getattr(parameter, part, None)
                if value is not None:
                    self.visit(value)
        return True

    def _arguments(self, arguments: ast.arguments) -> list[ast.arg]:
        return [
            *arguments.posonlyargs,
            *arguments.args,
            *([arguments.vararg] if arguments.vararg else []),
            *arguments.kwonlyargs,
            *([arguments.kwarg] if arguments.kwarg else []),
        ]

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._bind(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        typed = self._type_parameters(node)
        parameters = self._arguments(node.args)
        for parameter in parameters:
            if parameter.annotation is not None:
                self.visit(parameter.annotation)
        if node.returns is not None:
            self.visit(node.returns)
        self._enter("function")
        for parameter in parameters:
            self._bind(parameter.arg)
        for statement in node.body:
            self.visit(statement)
        self._leave()
        if typed:
            self._leave()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        self._enter("function")
        for parameter in self._arguments(node.args):
            self._bind(parameter.arg)
        self.visit(node.body)
        self._leave()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        typed = self._type_parameters(node)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        self._enter("class")
        for statement in node.body:
            self.visit(statement)
        self._leave()
        if typed:
            self._leave()

    def visit_TypeAlias(self, node: ast.AST) -> None:  # Python 3.12
        self.visit(node.name)  # type: ignore[attr-defined]
        typed = self._type_parameters(node)
        self.visit(node.value)  # type: ignore[attr-defined]
        if typed:
            self._leave()

    # -- comprehensions -------------------------------------------------------

    def _comprehension(self, node: ast.AST, *results: ast.expr) -> None:
        generators: list[ast.comprehension] = node.generators  # type: ignore[attr-defined]
        # The first iterable is evaluated in the scope around.
        self.visit(generators[0].iter)
        self._enter("comprehension")
        for position, generator in enumerate(generators):
            if position:
                self.visit(generator.iter)
            self.visit(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        for result in results:
            self.visit(result)
        self._leave()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._comprehension(node, node.elt)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._comprehension(node, node.elt)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._comprehension(node, node.elt)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._comprehension(node, node.key, node.value)

    # -- the answer -----------------------------------------------------------

    def _reads_namespace(self, scope: _Scope, name: str) -> bool:
        """Whether `name`, loaded in `scope`, is looked up in the namespace."""
        if scope is self.module or name in scope.globals:
            return True
        if name in scope.bound:
            # A class body that loads a name before binding it finds it in
            # the namespace, whatever the functions around it bind.
            return name in scope.early
        outer = scope.parent
        while outer is not None and outer is not self.module:
            if name in outer.globals:
                return True
            # A class body is not a scope for what is nested in it.
            if outer.kind != "class" and name in outer.bound:
                return False
            outer = outer.parent
        return True

    def names(self) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
        bound = self.module.bound
        refs = {
            name
            for scope in self.scopes
            for name in scope.loads
            if name not in bound and self._reads_namespace(scope, name)
        }
        refs |= self.deletes
        defs = bound - self.dead
        return (
            frozenset(name for name in defs if not name.startswith("_")),
            frozenset(name for name in refs if not name.startswith("_")),
            frozenset(name for name in self.deletes if not name.startswith("_")),
        )


def _strip_ipython_line(line: str) -> tuple[str, bool] | None:
    """Rewrite a statement-start IPython line to inert Python, or return None.

    Returns ``(replacement, continues_with_backslash)`` when ``line`` is a
    ``%magic``/``!command``, an assigned magic, or a ``thing?`` help line.
    """
    stripped = line.lstrip()
    indent = line[: len(line) - len(stripped)]
    continued = line.rstrip("\r").endswith("\\")
    if stripped.startswith(("%", "!")):
        return f"{indent}pass", continued
    assigned = _ASSIGNED_MAGIC.match(line)
    if assigned:
        return f"{assigned.group(1)}None", continued
    helped = _HELP.match(line)
    if helped:
        return f"{helped.group(1)}pass", False
    return None


class _IPythonLineStripper:
    """Single-pass tokenizer driver that replaces statement-start IPython lines."""

    def __init__(self, raw_lines: list[str]) -> None:
        self._raw_lines = raw_lines
        self.out: list[str] = []
        self._index = 0
        self._paren_depth = 0
        self._interp_depth = 0
        self._line_ended = True
        self._continued_magic = False

    def readline(self) -> str:
        if self._index >= len(self._raw_lines):
            return ""
        line = self._raw_lines[self._index]
        self._index += 1
        if self._continued_magic:
            self._continued_magic = line.rstrip("\r").endswith("\\")
            line = ""
        elif self._line_ended and self._paren_depth == 0 and self._interp_depth == 0:
            rewritten = _strip_ipython_line(line)
            if rewritten is not None:
                line, self._continued_magic = rewritten
        self.out.append(line)
        self._line_ended = False
        return line + ("\n" if self._index < len(self._raw_lines) else "")

    def _observe(self, token: tokenize.TokenInfo) -> None:
        kind = token.type
        if kind == tokenize.OP:
            if token.string in "([{":
                self._paren_depth += 1
            elif token.string in ")]}" and self._paren_depth > 0:
                self._paren_depth -= 1
        elif kind in _INTERP_STARTS:
            self._interp_depth += 1
        elif kind in _INTERP_ENDS and self._interp_depth > 0:
            self._interp_depth -= 1
        elif kind in (tokenize.NEWLINE, tokenize.NL):
            self._line_ended = True

    def run(self) -> str:
        try:
            for token in tokenize.generate_tokens(self.readline):
                self._observe(token)
        except (tokenize.TokenError, IndentationError):
            self.out.extend(self._raw_lines[self._index :])
        return "\n".join(self.out)


def _without_ipython_syntax(source: str) -> str:
    """The source with the lines only IPython understands made inert.

    ``%magic`` and ``!command`` lines become ``pass``, ``x = !command``
    becomes ``x = None`` and ``thing?`` becomes ``pass``, each on its own
    line so that the line numbers of an error stay true. The lines a trailing
    backslash adds to a magic or a command are part of it: they become empty.

    Driven by ``tokenize.generate_tokens`` in a single pass so lines inside
    multiline strings (including f-strings) or continuing a Python expression
    (inside brackets or after a line-continuation backslash) are left intact.
    """
    return _IPythonLineStripper(source.split("\n")).run()


def _parse(source: str) -> ast.Module:
    try:
        return compile(source, "<cell>", "exec", flags=_PARSE_FLAGS, dont_inherit=True)
    except SyntaxError:
        cleaned = _without_ipython_syntax(source)
        if cleaned == source:
            raise
        return compile(cleaned, "<cell>", "exec", flags=_PARSE_FLAGS, dont_inherit=True)


def _analyze(source: str, digest: str) -> CellAnalysis:
    if len(source) > MAX_SOURCE_CHARS:
        return CellAnalysis(
            digest=digest,
            error=(
                f"The cell has {len(source):,} characters; a reactive cell is analysed up to "
                f"{MAX_SOURCE_CHARS:,}."
            ),
        )
    first = next((line for line in source.split("\n") if line.strip()), "")
    if first.lstrip().startswith("%%"):
        return CellAnalysis(digest=digest, opaque=True)
    try:
        tree = _parse(source)
    except SyntaxError as error:
        where = f"line {error.lineno}: " if error.lineno else ""
        return CellAnalysis(digest=digest, error=f"{where}{error.msg}")
    except (ValueError, RecursionError, MemoryError) as error:
        return CellAnalysis(digest=digest, error=f"The cell could not be parsed: {error}")
    names = _Names()
    try:
        names.visit(tree)
    except RecursionError:
        return CellAnalysis(digest=digest, error="The cell is nested too deeply to be analysed.")
    defs, refs, deletes = names.names()
    return CellAnalysis(digest=digest, defs=defs, refs=refs, deletes=deletes)


_cache: OrderedDict[str, CellAnalysis] = OrderedDict()

#: How many sources were parsed, for the tests of the cache.
parsed = 0


def analyze(source: str, digest: str | None = None) -> CellAnalysis:
    """The names of a cell, read once for each distinct source."""
    global parsed
    digest = digest or digest_of(source)
    known = _cache.get(digest)
    if known is not None:
        _cache.move_to_end(digest)
        return known
    parsed += 1
    analysis = _analyze(source, digest)
    _cache[digest] = analysis
    if len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return analysis


def clear_cache() -> None:
    """Forget every analysis. For tests."""
    _cache.clear()
