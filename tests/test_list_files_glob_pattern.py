#!/usr/bin/env python3
# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression tests for the glob pattern filter of list_files.

The filter used ``fnmatch``, which has no notion of a path separator: its
``*`` runs straight across ``/``, and ``**`` is just two of those followed by
a literal ``/`` that a file sitting in the listed directory cannot supply. So
``'**/*.ipynb'``, the tool's own documented example, returned the notebooks in
subdirectories and silently dropped the ones the caller was looking at.

These tests drive ``ListFilesTool.execute`` against the real
``LargeFileManager`` over a temporary root, so the paths being matched are the
ones the contents API really reports.
"""

import re
import time

import pytest
from jupyter_server.services.contents.largefilemanager import LargeFileManager

from jupyter_mcp_server.tools import list_files_tool
from jupyter_mcp_server.tools._base import ServerMode
from jupyter_mcp_server.tools.list_files_tool import (
    MAX_GLOB_PATTERN_LENGTH,
    ListFilesTool,
    compile_glob,
)

_NOTEBOOK = b'{"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}'


@pytest.fixture
def content_root(tmp_path):
    (tmp_path / "Untitled.ipynb").write_bytes(_NOTEBOOK)
    (tmp_path / "top.py").write_text("x = 1\n")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "analysis.ipynb").write_bytes(_NOTEBOOK)
    (tmp_path / "work" / "helper.py").write_text("y = 2\n")
    return tmp_path


async def _matching(content_root, pattern, path=""):
    listing = await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=LargeFileManager(root_dir=str(content_root)),
        path=path,
        max_depth=1,
        limit=0,
        pattern=pattern,
    )
    return sorted(
        line.split("\t")[0]
        for line in listing.splitlines()[2:]
        if line.strip() and not line.startswith("Path")
    )


@pytest.mark.asyncio
async def test_double_star_prefix_includes_the_listed_directory(content_root):
    """'**/' covers no directories as well as some."""
    assert await _matching(content_root, "**/*.ipynb") == [
        "Untitled.ipynb",
        "work/analysis.ipynb",
    ]


@pytest.mark.asyncio
async def test_single_star_stays_in_one_directory(content_root):
    """'*' stops at a '/', so a nested match needs '**/'."""
    assert await _matching(content_root, "*.py") == ["top.py"]
    assert await _matching(content_root, "**/*.py") == ["top.py", "work/helper.py"]


@pytest.mark.asyncio
async def test_pattern_can_name_a_directory(content_root):
    """A literal directory prefix still selects what is under it."""
    assert await _matching(content_root, "work/*") == [
        "work/analysis.ipynb",
        "work/helper.py",
    ]


@pytest.mark.asyncio
async def test_an_unmatchable_pattern_reports_no_files(content_root):
    """An empty result is still the no-match message, not an empty table."""
    listing = await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=LargeFileManager(root_dir=str(content_root)),
        path="",
        max_depth=1,
        pattern="*.rs",
    )
    assert "No files matching pattern '*.rs'" in listing


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("[^a].py", ["^.py", "a.py"]),
        ("[!].py", ["[!].py"]),
        ("[]].py", ["].py"]),
        ("[!a].py", ["].py", "^.py", "b.py"]),
        ("[a-b].py", ["a.py", "b.py"]),
    ],
)
async def test_bracket_patterns_follow_glob_semantics(tmp_path, pattern, expected):
    for name in ["^.py", "a.py", "b.py", "].py", "[!].py"]:
        (tmp_path / name).write_text("x = 1\n", encoding="utf-8")

    assert await _matching(tmp_path, pattern) == expected


@pytest.mark.asyncio
async def test_reversed_range_matches_nothing_instead_of_skipping_filter(content_root):
    listing = await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=LargeFileManager(root_dir=str(content_root)),
        max_depth=1,
        limit=0,
        pattern="[z-a].py",
    )

    assert listing == "No files matching pattern '[z-a].py' found in path 'root'"


@pytest.mark.asyncio
async def test_negated_class_does_not_cross_directory_boundary(content_root):
    listing = await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=LargeFileManager(root_dir=str(content_root)),
        max_depth=1,
        limit=0,
        pattern="work[!x]helper.py",
    )

    assert "No files matching pattern" in listing


@pytest.mark.asyncio
async def test_pattern_is_relative_to_the_listed_directory(content_root):
    """``path="work"`` with ``'*.py'`` finds the .py files directly in ``work``.

    The contents API reports ``work/helper.py``; since '*' stops at a '/', a pattern
    matched against that whole path could never select anything under ``path``.
    """
    assert await _matching(content_root, "*.py", path="work") == ["work/helper.py"]
    assert await _matching(content_root, "**/*.ipynb", path="work") == ["work/analysis.ipynb"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["work", "/work", "work/"])
async def test_pattern_may_still_spell_out_the_listed_directory(content_root, path):
    """A pattern that already includes the directory keeps matching, as it did."""
    assert await _matching(content_root, "work/*.py", path=path) == ["work/helper.py"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pattern",
    ["**" * 16 + "Z", "*a" * 16 + "Z", "**/" * 16 + "Z", "*?" * 30 + "Z"],
)
async def test_repeated_wildcards_do_not_backtrack(tmp_path, pattern):
    """Runs of wildcards against a path that does not match return at once.

    Translated straight to a regex, '**' * 16 + 'Z' took far longer than this
    test's budget on a 24-character name, and the filter runs on the server's
    event loop.
    """
    (tmp_path / ("a" * 20 + ".txt")).write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / ("a" * 20 + ".py")).write_text("y = 2\n", encoding="utf-8")

    start = time.perf_counter()
    listing = await ListFilesTool().execute(
        mode=ServerMode.JUPYTER_SERVER,
        contents_manager=LargeFileManager(root_dir=str(tmp_path)),
        max_depth=1,
        limit=0,
        pattern=pattern,
    )

    assert time.perf_counter() - start < 1
    assert "No files matching pattern" in listing


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("**Z", "a/b/Z", True),
        ("a**", "a/b/c", True),
        ("**/c", "c", True),
        ("**/c", "a/b/c", True),
        ("**/c", "/c", False),
        ("a/**/c", "a/c", True),
        ("a/**/c", "a//c", False),
        ("*/c", "a/b/c", False),
        ("?", "/", False),
        ("[/]x", "/x", False),
        ("**/**/c", "a/b/c", True),
        ("**a**", "x/a/y", True),
        ("*a*a*a*a*a*a*a*a", "a" * 8, True),
        ("*a*a*a*a*a*a*a*a", "a" * 7, False),
    ],
)
def test_matcher_keeps_the_glob_semantics(pattern, path, expected):
    """The matcher keeps the semantics tested above."""
    assert bool(compile_glob(pattern).match(path)) is expected


@pytest.mark.asyncio
async def test_overlong_pattern_is_an_error(content_root):
    """A pattern past the length cap fails the call; it never lists unfiltered."""
    assert await _matching(content_root, "*" * MAX_GLOB_PATTERN_LENGTH) != []

    with pytest.raises(ValueError, match="Invalid glob pattern: longer than") as error:
        await _matching(content_root, "*" * (MAX_GLOB_PATTERN_LENGTH + 1))
    assert "top.py" not in str(error.value)


@pytest.mark.asyncio
async def test_pattern_that_does_not_compile_is_an_error(content_root, monkeypatch):
    """Whatever makes a pattern fail to compile, the call fails with it."""

    def fail(text):
        raise re.error("bad character class")

    monkeypatch.setattr(list_files_tool.fnmatch, "translate", fail)
    with pytest.raises(ValueError, match="Invalid glob pattern: bad character class") as error:
        await _matching(content_root, "[ab].py")
    assert "top.py" not in str(error.value)
