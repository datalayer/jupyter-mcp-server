# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""List all files and directories tool."""

import asyncio
import fnmatch
import re
from typing import Any

from jupyter_core.utils import ensure_async
from jupyter_server_client import JupyterServerClient

from jupyter_mcp_server.tools._base import BaseTool, ServerMode
from jupyter_mcp_server.utils import format_TSV


def format_size(size_bytes: int) -> str:
    """Format file size in human-readable format."""
    if size_bytes < 1024:
        return f"{size_bytes}B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f}KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f}MB"


_GLOB_TOKEN = re.compile(r"\*\*/|\*\*|[*?]|\[!?\]?[^\]]*\]")

# The pattern comes from the MCP client. Matching is at worst linear in the path
# length times the pattern length, so the length cap bounds the work per path.
MAX_GLOB_PATTERN_LENGTH = 256

# Token kinds.
_LITERAL = 0  # one given character
_ONE = 1  # '?': any one character but '/'
_CLASS = 2  # '[...]': one character, not '/', accepted by the class
_STAR = 3  # '*': any run of characters without '/'
_GLOBSTAR = 4  # '**': any run of characters but a newline
_DIRSTAR = 5  # '**/': zero or more 'name/' segments
_WILDCARDS = (_STAR, _GLOBSTAR, _DIRSTAR)


class GlobMatcher:
    """Match paths against a glob pattern in time linear in the path length.

    A regex translation would backtrack exponentially on patterns such as
    ``'**' * 16 + 'Z'`` and stall the server's event loop. Here the set of
    positions reachable in the pattern is advanced one character at a time, so
    each path costs at most ``len(path) * len(pattern)`` steps.
    The paths in one listing share most of their characters, so the steps are
    cached (a lazily built DFA); the cache is bounded and simply starts over.
    """

    _CACHE_LIMIT = 1024

    def __init__(self, tokens: list[tuple[int, Any]]):
        self._tokens = tokens
        self._start = frozenset(self._close({0}))
        self._steps: dict[tuple[frozenset[int], str], frozenset[int]] = {}

    def _close(self, states: set[int]) -> set[int]:
        # The wildcards may also match nothing: from one, the next token is reachable.
        stack = list(states)
        end = len(self._tokens)
        while stack:
            state = stack.pop()
            if state < end and self._tokens[state][0] in _WILDCARDS:
                if state + 1 not in states:
                    states.add(state + 1)
                    stack.append(state + 1)
        return states

    def _advance(self, state: int, char: str) -> int | None:
        """Return the state after reading ``char`` in ``state``, or None if there is none."""
        end = len(self._tokens)
        if state > end:
            # Inside a 'name/' of the '**/' at state - end - 1: a '/' ends the name.
            return state - end - 1 if char == "/" else state
        if state == end:
            return None
        kind, value = self._tokens[state]
        if kind == _LITERAL:
            return state + 1 if char == value else None
        if kind == _GLOBSTAR:
            return state if char != "\n" else None
        if char == "/":
            return None
        if kind == _STAR:
            return state
        if kind == _DIRSTAR:
            return end + 1 + state
        # '?', or a class that accepts the character.
        return state + 1 if kind == _ONE or value(char) else None

    def _step(self, states: frozenset[int], char: str) -> frozenset[int]:
        following = set()
        for state in states:
            advanced = self._advance(state, char)
            if advanced is not None:
                following.add(advanced)
        return frozenset(self._close(following))

    def match(self, path: str) -> bool:
        """Return whether the whole of ``path`` matches the pattern."""
        # State i: before token i. State end + 1 + i: inside a 'name/' of the '**/' at i.
        steps = self._steps
        states = self._start
        for char in path:
            following = steps.get((states, char))
            if following is None:
                if len(steps) >= self._CACHE_LIMIT:
                    steps.clear()
                following = steps[(states, char)] = self._step(states, char)
            if not following:
                return False
            states = following
        return len(self._tokens) in states


def compile_glob(pattern: str) -> GlobMatcher:
    """Compile a glob pattern into a matcher that knows where the directories are.

    ``*`` and ``?`` stop at a ``/``, ``**/`` stands for any number of leading
    directories including none, and ``**`` spans the rest of the path.

    Raises ValueError for a pattern longer than ``MAX_GLOB_PATTERN_LENGTH``.
    """
    if len(pattern) > MAX_GLOB_PATTERN_LENGTH:
        raise ValueError(f"longer than {MAX_GLOB_PATTERN_LENGTH} characters")
    tokens: list[tuple[int, Any]] = []
    index = 0
    for token in _GLOB_TOKEN.finditer(pattern):
        tokens.extend((_LITERAL, char) for char in pattern[index : token.start()])
        text = token.group()
        if text == "**/":
            tokens.append((_DIRSTAR, None))
        elif text == "**":
            tokens.append((_GLOBSTAR, None))
        elif text == "*":
            tokens.append((_STAR, None))
        elif text == "?":
            tokens.append((_ONE, None))
        elif text in ("[]", "[!]"):
            # fnmatch finds no closing bracket in these and reads them literally.
            tokens.extend((_LITERAL, char) for char in text)
        else:
            # fnmatch handles literal ']', '^', malformed classes and reversed ranges;
            # its regex for a class matches exactly one character (or none at all).
            tokens.append((_CLASS, re.compile(fnmatch.translate(text)).match))
        index = token.end()
    tokens.extend((_LITERAL, char) for char in pattern[index:])
    return GlobMatcher(tokens)


def _list_files_mcp(
    sandbox_server_client,
    current_path: str = "",
    current_depth: int = 0,
    files: list[dict] | None = None,
    max_depth: int = 1,
) -> list[dict]:
    """Recursively list all files and directories in the Jupyter server.

    Args:
        sandbox_server_client: JupyterServerClient instance
        current_path: Current directory path
        current_depth: Current recursion depth
        files: Accumulated files list
        max_depth: Maximum recursion depth (0 means list current directory only)

    Returns:
        List of file/directory dictionaries with keys: path, type, size, last_modified
    """
    if files is None:
        files = []

    try:
        contents = sandbox_server_client.contents.list_directory(current_path)
        # Contents API paths are relative and have no leading or trailing slash:
        # joining "work/" as given would list "work//helper.py".
        parent = current_path.strip("/")
        for item in contents:
            full_path = f"{parent}/{item.name}" if parent else item.name

            # Format size
            size_str = ""
            if hasattr(item, "size") and item.size is not None:
                size_str = format_size(item.size)

            # Format last modified
            last_modified = ""
            if hasattr(item, "last_modified") and item.last_modified:
                last_modified = item.last_modified.strftime("%Y-%m-%d %H:%M:%S")

            # Add file/directory to list
            files.append(
                {
                    "path": full_path,
                    "type": item.type,
                    "size": size_str,
                    "last_modified": last_modified,
                }
            )

            # Recursively explore directories only if we haven't reached max_depth
            # max_depth=0 means no recursion (list current directory only)
            # max_depth=1 means recurse 1 level deep, etc.
            if item.type == "directory" and current_depth < max_depth:
                _list_files_mcp(
                    sandbox_server_client, full_path, current_depth + 1, files, max_depth
                )

    except Exception as e:
        # If we can't access a directory, add an error entry
        files.append(
            {
                "path": current_path or "root",
                "type": "error",
                "size": "",
                "last_modified": f"Error: {e!s}",
            }
        )

    return files


async def _list_files_local(
    contents_manager: Any, path: str = "", max_depth: int = 1, current_depth: int = 0
) -> list[dict[str, Any]]:
    """List files using local contents_manager API (JUPYTER_SERVER mode).

    Args:
        contents_manager: Jupyter contents manager instance
        path: Starting directory path
        max_depth: Maximum recursion depth (0 means list current directory only)
        current_depth: Current recursion depth

    Returns:
        List of file/directory dictionaries
    """
    all_files = []

    try:
        # Get directory contents
        model = await ensure_async(contents_manager.get(path, content=True, type="directory"))

        if "content" not in model:
            return all_files

        for item in model["content"]:
            item_path = item["path"]
            item_type = item["type"]
            # The contents API types a notebook as "notebook", not "file", and reports a
            # size for both. Keying on the type discarded every notebook size; take any
            # size the model carries, which leaves directories (size None) blank as before.
            item_size = item.get("size") or 0

            # Format size
            size_str = format_size(item_size) if item_size else ""

            # Format last modified
            last_modified = item.get("last_modified", "")
            if last_modified and hasattr(last_modified, "strftime"):
                last_modified = last_modified.strftime("%Y-%m-%d %H:%M:%S")
            elif isinstance(last_modified, str) and "T" in last_modified:
                # Parse ISO format timestamp
                try:
                    from datetime import datetime

                    dt = datetime.fromisoformat(last_modified.replace("Z", "+00:00"))
                    last_modified = dt.strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass

            file_info = {
                "path": item_path,
                "type": item_type,
                "size": size_str,
                "last_modified": str(last_modified),
            }
            all_files.append(file_info)

            # Recursively list subdirectories only if we haven't reached max_depth
            # max_depth=0 means no recursion (list current directory only)
            if item_type == "directory" and current_depth < max_depth:
                subfiles = await _list_files_local(
                    contents_manager, item_path, max_depth, current_depth + 1
                )
                all_files.extend(subfiles)

    except Exception as e:
        # Add an error entry, as _list_files_mcp does: a wrong path or an
        # unreadable directory must not read as an empty one.
        all_files.append(
            {
                "path": path or "root",
                "type": "error",
                "size": "",
                "last_modified": f"Error: {e!s}",
            }
        )

    return all_files


class ListFilesTool(BaseTool):
    """List files and directories in the Jupyter server's file system"""

    async def execute(
        self,
        mode: ServerMode,
        sandbox_server_client: JupyterServerClient | None = None,
        contents_manager: Any | None = None,
        kernel_manager: Any | None = None,
        kernel_spec_manager: Any | None = None,
        notebook_manager: Any | None = None,
        # Tool-specific parameters
        path: str = "",
        max_depth: int = 1,
        start_index: int = 0,
        limit: int = 25,
        pattern: str | None = None,
        **kwargs,
    ) -> str:
        """List all files and directories with pagination and filtering.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            sandbox_server_client: JupyterServerClient for MCP_SERVER mode
            contents_manager: Direct API access for JUPYTER_SERVER mode
            path: The starting path to list from (empty string means root directory)
            max_depth: Maximum depth to recurse into subdirectories (0 means list current directory only, default: 1)
            start_index: Starting index for pagination (0-based, default: 0)
            limit: Maximum number of items to return (0 means no limit, default: 25)
            pattern: Glob pattern to filter file paths (e.g., '*.py' for this directory,
                '**/*.ipynb' for any depth; '*' stops at a '/'. Matched relative to
                `path`; a pattern that includes `path` also matches. Default: "")
            **kwargs: Additional parameters

        Returns:
            Tab-separated table with columns: Path, Type, Size, Last_Modified
            Includes pagination info header.

        Raises:
            ValueError: If `pattern` is invalid or too long.
        """
        # Compile the pattern before listing anything: a bad one is an error, never
        # an unfiltered listing.
        matcher = None
        if pattern:
            try:
                matcher = compile_glob(pattern)
            except Exception as e:
                raise ValueError(f"Invalid glob pattern: {e}") from e

        # Get all files based on mode
        if mode == ServerMode.JUPYTER_SERVER and contents_manager is not None:
            # Local mode: use contents_manager directly
            all_files = await _list_files_local(contents_manager, path, max_depth)
        elif mode == ServerMode.MCP_SERVER and sandbox_server_client is not None:
            # Remote mode: reuse the shared, authenticated HTTP client
            # (a client built fresh here carries no session cookies).
            # The walk makes one blocking HTTP call per directory, so it runs off the event loop.
            all_files = await asyncio.to_thread(
                _list_files_mcp, sandbox_server_client, path, 0, None, max_depth
            )
        else:
            raise ValueError(f"Invalid mode or missing required clients: mode={mode}")

        if not all_files:
            return f"No files found in path '{path or 'root'}'"

        result = ""

        # Sort files by path for better readability
        all_files.sort(key=lambda x: x["path"])

        # Apply glob pattern filter if provided
        if matcher is not None:
            # Match against the path as listed from `path` ('*.py' for the files
            # directly in `path`) as well as the full path, so a pattern that spells
            # out the directory ('work/*.py') keeps matching. An error row always
            # stays: a listing that failed must not read as one with no match.
            prefix = path.strip("/")
            all_files = [
                f
                for f in all_files
                if f["type"] == "error"
                or matcher.match(f["path"])
                or (
                    bool(prefix)
                    and f["path"].startswith(prefix + "/")
                    and matcher.match(f["path"][len(prefix) + 1 :])
                )
            ]

        # Calculate pagination
        total_files = len(all_files)

        if total_files == 0:
            if pattern:
                return f"No files matching pattern '{pattern}' found in path '{path or 'root'}'"
            return f"No files found in path '{path or 'root'}'"
        if start_index >= total_files:
            result += f"[WARNING] Start index is greater than the number of files: start_index={start_index}, total_files={total_files}. Reset start_index to 0. \n"
            start_index = 0

        # Apply pagination
        end_index = min(start_index + limit, total_files) if limit > 0 else total_files
        paginated_files = all_files[start_index:end_index]

        # Prepare pagination info
        result += f"Showing {start_index}-{end_index} of {total_files} files\n\n"

        # Create TSV formatted output
        headers = ["Path", "Type", "Size", "Last_Modified"]
        result += format_TSV(
            headers,
            [
                [file["path"], file["type"], file["size"], file["last_modified"]]
                for file in paginated_files
            ],
        )

        return result
