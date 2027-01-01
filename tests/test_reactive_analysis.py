# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""What a cell defines and reads, from its source.

The reactive graph is only as right as these two sets: a name missed is a
cell that does not run again when it should, a name too many is a cell that
runs for nothing or a notebook refused for a conflict it does not have. One
small case each, for every way Python binds or reads a name.

Launch the tests:
```
$ pytest tests/test_reactive_analysis.py -v
```
"""

import pytest

from jupyter_mcp_server.reactive import analysis
from jupyter_mcp_server.reactive.analysis import MAX_SOURCE_CHARS, analyze, digest_of


def names(source: str) -> tuple[set[str], set[str]]:
    found = analyze(source)
    assert found.error is None, found.error
    return set(found.defs), set(found.refs)


@pytest.mark.parametrize(
    ("source", "defs", "refs"),
    [
        # -- assignments -----------------------------------------------------
        ("x = 1", {"x"}, set()),
        ("x = y", {"x"}, {"y"}),
        ("x = y = z", {"x", "y"}, {"z"}),
        ("a, (b, *c) = t", {"a", "b", "c"}, {"t"}),
        ("x: int = y", {"x"}, {"int", "y"}),
        ("x: int", set(), {"int"}),
        ("x += 1", {"x"}, set()),
        ("x = 1\nx += y", {"x"}, {"y"}),
        ("x = x + 1", {"x"}, set()),
        ("print(y := z)", {"y"}, {"print", "z"}),
        ("obj.attr = v", set(), {"obj", "v"}),
        ("d[k] = v", set(), {"d", "k", "v"}),
        ("d[k] += v", set(), {"d", "k", "v"}),
        # -- imports ---------------------------------------------------------
        ("import os", {"os"}, set()),
        ("import os.path", {"os"}, set()),
        ("import numpy as np", {"np"}, set()),
        ("import a.b.c as d", {"d"}, set()),
        ("from os import path, sep as s", {"path", "s"}, set()),
        ("from m import *", set(), set()),
        # -- functions -------------------------------------------------------
        ("def f(a, b=c): return a + d", {"f"}, {"c", "d"}),
        ("def f(a):\n    b = a\n    return b", {"f"}, set()),
        ("def f(*args, k=1, **kw): return args, k, kw", {"f"}, set()),
        ("def f(a: T) -> R: pass", {"f"}, {"T", "R"}),
        ("@deco(arg)\ndef f(): pass", {"f"}, {"deco", "arg"}),
        ("async def f(): return await g()", {"f"}, {"g"}),
        ("def f():\n    return x\nx = 1", {"f", "x"}, set()),
        ("def f():\n    x = 1\n    def g(): return x + y\n    return g", {"f"}, {"y"}),
        ("def f(n): return f(n - 1)", {"f"}, set()),
        ("def f():\n    for i in items: yield i", {"f"}, {"items"}),
        ("def f():\n    import os\n    return os", {"f"}, set()),
        # -- global and nonlocal ---------------------------------------------
        ("def f():\n    global x\n    x = 1", {"f", "x"}, set()),
        ("def f():\n    global x\n    return x", {"f"}, {"x"}),
        ("def f():\n    global x\n    x += y", {"f", "x"}, {"y"}),
        (
            "def f():\n    c = 0\n    def g():\n        nonlocal c\n        c += 1\n    return g",
            {"f"},
            set(),
        ),
        ("def f():\n    x = 1\n    def g():\n        global x\n        return x\n", {"f"}, {"x"}),
        # -- lambdas ---------------------------------------------------------
        ("f = lambda a: a + b", {"f"}, {"b"}),
        ("f = lambda a, b=c: a", {"f"}, {"c"}),
        ("f = lambda: (lambda x: x + y)", {"f"}, {"y"}),
        # -- classes ---------------------------------------------------------
        ("class A(B, metaclass=M): pass", {"A"}, {"B", "M"}),
        ("class A:\n    x = 1\n    y = x + z", {"A"}, {"z"}),
        ("class A:\n    def m(self): return self.v + w", {"A"}, {"w"}),
        # A class body is not a scope for its methods: `x` there is the namespace's.
        ("class A:\n    x = 1\n    def m(self): return x", {"A"}, {"x"}),
        ("@d\nclass A: pass", {"A"}, {"d"}),
        # -- comprehensions --------------------------------------------------
        ("r = [i for i in xs]", {"r"}, {"xs"}),
        ("r = [i * k for i in xs if i > m]", {"r"}, {"xs", "k", "m"}),
        ("r = {k: v for k, v in d.items()}", {"r"}, {"d"}),
        ("r = {i for i in xs}", {"r"}, {"xs"}),
        ("r = sum(i for i in xs)", {"r"}, {"sum", "xs"}),
        ("r = [j for i in xs for j in i]", {"r"}, {"xs"}),
        ("r = [j for i in xs for j in ys]", {"r"}, {"xs", "ys"}),
        ("r = [(last := i) for i in xs]", {"r", "last"}, {"xs"}),
        ("r = [[i + j for j in ys] for i in xs]", {"r"}, {"xs", "ys"}),
        # The loop variable of a comprehension is not the namespace's `i`.
        ("r = [i for i in xs]\nprint(i)", {"r"}, {"xs", "print", "i"}),
        # -- statements that bind --------------------------------------------
        ("for i in xs:\n    t = i", {"i", "t"}, {"xs"}),
        ("for a, b in pairs: pass", {"a", "b"}, {"pairs"}),
        ("with open(p) as fh:\n    data = fh.read()", {"fh", "data"}, {"open", "p"}),
        ("with a as (b, c): pass", {"b", "c"}, {"a"}),
        ("while cond:\n    n = step(n0)", {"n"}, {"cond", "step", "n0"}),
        ("if a:\n    b = 1\nelse:\n    c = 2", {"b", "c"}, {"a"}),
        ("try:\n    r = f()\nexcept E as e:\n    r = e", {"r"}, {"f", "E"}),
        ("try:\n    pass\nfinally:\n    done = True", {"done"}, set()),
        ("match v:\n    case [a, *rest]: pass\n    case {'k': b, **kw}: pass\n    case P(c) as whole: pass",
         {"a", "rest", "b", "kw", "c", "whole"}, {"v", "P"}),
        # -- deletes ---------------------------------------------------------
        ("x = 1\ndel x", set(), set()),
        ("x = 1\ndel x\nx = 2", {"x"}, set()),
        ("tmp = load()\nout = tmp.sum()\ndel tmp", {"out"}, {"load"}),
        ("def f():\n    a = 1\n    del a", {"f"}, set()),
        ("del d[k]", set(), {"d", "k"}),
        # -- private names ---------------------------------------------------
        ("_tmp = 1\nx = _tmp", {"x"}, set()),
        ("for _ in range(3): pass", set(), {"range"}),
        ("x = _other", {"x"}, set()),
        ("x = __name__", {"x"}, set()),
        # -- expressions that only read ---------------------------------------
        ("print(x)", set(), {"print", "x"}),
        ("x.y.z()", set(), {"x"}),
        ("f'{a} {b!r:{w}}'", set(), {"a", "b", "w"}),
        ("a if b else c", set(), {"a", "b", "c"}),
        ("await fetch(url)", set(), {"fetch", "url"}),
        ("async with s as c:\n    r = await c.get()", {"c", "r"}, {"s"}),
        ("", set(), set()),
        ("# only a comment", set(), set()),
        ("'''a docstring'''", set(), set()),
    ],
)
def test_names(source, defs, refs):
    assert names(source) == (defs, refs)


class TestClassBodies:
    """A class body looks a name up outside until it has bound it."""

    def test_a_name_read_before_the_class_binds_it_is_read_outside(self):
        found = analyze("class Config:\n    threshold = threshold\n    k = 1\n    j = k")
        assert found.defs == {"Config"} and found.refs == {"threshold"}

    def test_it_is_read_in_the_namespace_whatever_a_function_around_binds(self):
        found = analyze("def g():\n    t = 1\n    class C:\n        t = t\n")
        assert found.refs == {"t"}

    def test_a_name_the_class_never_binds_is_found_in_the_function_around(self):
        found = analyze("def g():\n    t = 1\n    class C:\n        u = t\n")
        assert found.refs == set()

    def test_an_augmented_assignment_reads_first(self):
        assert analyze("class A:\n    n += 1").refs == {"n"}


class TestAnnotations:
    def test_the_annotation_of_a_local_is_not_evaluated(self):
        found = analyze("def f():\n    x: T\n    y: U = v\n    return x, y")
        assert found.defs == {"f"} and found.refs == {"v"}

    def test_so_it_makes_no_cycle(self):
        from jupyter_mcp_server.reactive import build

        graph = build([(0, "c0", "def f():\n    x: T\n    return 1"), (1, "c1", "T = f")])
        assert graph.cycles == [] and not graph.refused

    def test_a_module_or_class_annotation_is_evaluated(self):
        assert "T" in analyze("x: T = 1").refs
        assert "T" in analyze("class A:\n    z: T = 1").refs


class TestDeletes:
    def test_deleting_a_name_the_cell_did_not_bind_is_a_delete_and_a_read(self):
        found = analyze("del x")
        assert found.defs == frozenset()
        assert found.deletes == {"x"}
        assert found.refs == {"x"}

    def test_deleting_its_own_name_is_not(self):
        assert analyze("x = 1\ndel x").deletes == frozenset()

    def test_the_name_of_an_except_clause_is_not_left_defined(self):
        defs, refs = names("try:\n    pass\nexcept Exception as e:\n    print(e)")
        assert "e" not in defs and "e" not in refs


class TestIPythonSyntax:
    @pytest.mark.parametrize(
        ("source", "defs", "refs"),
        [
            ("%matplotlib inline\nx = 1", {"x"}, set()),
            ("!pip install pandas\nimport pandas as pd", {"pd"}, set()),
            ("files = !ls\nn = len(files)", {"files", "n"}, {"len"}),
            ("t = %timeit -o f()\nprint(t)", {"t"}, {"print"}),
            ("df?", set(), set()),
            ("df.head??", set(), set()),
            ("if a:\n    %time f()\n    b = 1", {"b"}, {"a"}),
            ("!pip install \\\n    pandas \\\n    numpy\nimport pandas as pd", {"pd"}, set()),
            ("!pip install \\\npandas\nx = 1", {"x"}, set()),
            ("%run train.py \\\n    --epochs 3\nx = 1", {"x"}, set()),
            ("files = !ls \\\n    -la\nn = len(files)", {"files", "n"}, {"len"}),
            ("if a:\n    !ls \\\n        -la\n    b = 1", {"b"}, {"a"}),
            ("!ls \\\n    -la\nr = (a\n     % b)", {"r"}, {"a", "b"}),
            ("!pip install \\\r\n    pandas\r\nimport pandas as pd\r\n", {"pd"}, set()),
            ("files = !ls \\\r\n    -la\r\nn = len(files)\r\n", {"files", "n"}, {"len"}),
            ("# comment ending with \\\n%matplotlib inline\nx = 1", {"x"}, set()),
        ],
    )
    def test_magics_and_shell_lines_are_stepped_over(self, source, defs, refs):
        assert names(source) == (defs, refs)

    @pytest.mark.parametrize(
        ("source", "defs", "refs"),
        [
            (
                '%matplotlib inline\nprompt = f"""\n!Alert: {threshold}\n% done: {pct}\n"""\n',
                {"prompt"},
                {"threshold", "pct"},
            ),
            (
                '%matplotlib inline\nprompt = f"""\nresult = !{val}\n"""\n',
                {"prompt"},
                {"val"},
            ),
            (
                '%matplotlib inline\nnote = """\nstatus = %s"""\n',
                {"note"},
                set(),
            ),
            (
                '%matplotlib inline\nmsg = """\n!line1 \\\n"""\nx = y\n',
                {"msg", "x"},
                {"y"},
            ),
            (
                '%matplotlib inline\ns = """hello\nworld""" \\\n% name\n',
                {"s"},
                {"name"},
            ),
        ],
    )
    def test_multiline_strings_are_not_rewritten_beside_a_magic(self, source, defs, refs):
        assert names(source) == (defs, refs)

    def test_an_error_below_a_continued_command_keeps_its_line(self):
        found = analyze("!ls \\\n    -la\nx = )")
        assert found.error and found.error.startswith("line 3")

    def test_a_cell_magic_is_opaque(self):
        found = analyze("%%bash\necho $HOME\nx=1")
        assert found.opaque and found.error is None
        assert not found.defs and not found.refs

    def test_a_modulo_on_a_continuation_line_is_python(self):
        assert names("r = (a\n     % b)") == ({"r"}, {"a", "b"})

    @pytest.mark.parametrize(
        "source",
        [
            "%matplotlib inline\nr = (a\n     % b)",
            "%matplotlib inline\nr = [a\n % b]",
            "%matplotlib inline\nr = a \\\n % b",
            "!pip list\ntry:\n    %time\nexcept E:\n    pass\nr = (a\n % b)",
        ],
    )
    def test_a_modulo_continuing_an_expression_stays_beside_a_magic(self, source):
        found = analyze(source)
        assert found.error is None, found.error
        assert found.defs == {"r"} and {"a", "b"} <= found.refs

    def test_top_level_await_parses(self):
        assert names("r = await f()") == ({"r"}, {"f"})


class TestWhatCannotBeAnalysed:
    def test_a_syntax_error_is_said_with_its_line(self):
        found = analyze("x = 1\ny = (")
        assert found.error and found.error.startswith("line 2")
        assert not found.defs and not found.refs

    def test_a_cell_too_large_is_said_in_a_sentence(self):
        found = analyze("x = 1\n" * (MAX_SOURCE_CHARS // 6 + 1))
        assert found.error and "characters" in found.error

    def test_a_null_byte_is_an_error_not_a_crash(self):
        assert analyze("x = 1\x00").error

    def test_deep_nesting_is_an_error_not_a_crash(self):
        found = analyze("x = " + "(" * 5000 + "1" + ")" * 5000)
        assert found.error


class TestTheCache:
    def test_a_source_is_parsed_once(self):
        analysis.clear_cache()
        before = analysis.parsed
        first = analyze("cached_once = 1")
        again = analyze("cached_once = 1")
        assert again is first
        assert analysis.parsed == before + 1

    def test_another_source_is_parsed(self):
        analysis.clear_cache()
        before = analysis.parsed
        analyze("a = 1")
        analyze("a = 2")
        assert analysis.parsed == before + 2

    def test_the_digest_is_of_the_source(self):
        assert digest_of("a = 1") == digest_of("a = 1")
        assert digest_of("a = 1") != digest_of("a = 1 ")
        assert analyze("a = 1").digest == digest_of("a = 1")

    def test_the_cache_is_bounded(self, monkeypatch):
        analysis.clear_cache()
        monkeypatch.setattr(analysis, "CACHE_SIZE", 3)
        for number in range(10):
            analyze(f"bounded = {number}")
        assert len(analysis._cache) == 3

    def test_an_analysis_is_fast(self):
        """A thousand distinct cells in well under a second, then nothing."""
        import time

        analysis.clear_cache()
        sources = [f"v{n} = v{n - 1} + 1\nprint(v{n})" for n in range(1, 1001)]
        started = time.perf_counter()
        for source in sources:
            analyze(source)
        cold = time.perf_counter() - started
        started = time.perf_counter()
        for source in sources:
            analyze(source)
        warm = time.perf_counter() - started
        assert cold < 2.0, cold
        assert warm < 0.2, warm
