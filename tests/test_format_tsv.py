# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

from jupyter_mcp_server.utils import format_TSV


def test_values_with_tabs_or_line_breaks_keep_the_table_shape():
    table = format_TSV(
        ["Index", "Type", "Count", "First Line"],
        [
            [0, "code", 1, "\tx = 1...(2 lines hidden)"],
            [1, "code", 2, "print('a')\r"],
            [2, "markdown", "N/A", "a\nb"],
        ],
    )
    lines = table.split("\n")
    assert len(lines) == 4
    assert all(line.count("\t") == 3 for line in lines)
    assert lines[1].split("\t")[3] == " x = 1...(2 lines hidden)"
    assert "\r" not in table


def test_plain_values_are_unchanged():
    assert format_TSV(["a", "b"], [["1", 2]]) == "a\tb\n1\t2"
