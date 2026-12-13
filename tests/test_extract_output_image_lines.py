# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""extract_output reads a PNG stored in either nbformat string form.

nbformat stores every MIME bundle value other than application/json as a
multiline string: one string, or a list of strings. A notebook saved with the
list form, or with base64 wrapped onto several lines, must still come back as
one clean base64 image rather than the error placeholder.
"""

from mcp.types import ImageContent

from jupyter_mcp_server.utils import extract_output

PNG_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA"
    "60e6kgAAAABJRU5ErkJggg=="
)


def _display(png):
    return {"output_type": "display_data", "data": {"image/png": png, "text/plain": "<Figure>"}}


def test_png_stored_as_a_list_of_lines_is_returned_as_one_image():
    lines = [PNG_BASE64[:40] + "\n", PNG_BASE64[40:80] + "\n", PNG_BASE64[80:] + "\n"]

    result = extract_output(_display(lines))

    assert isinstance(result, ImageContent)
    assert result.data == PNG_BASE64


def test_png_string_with_line_breaks_is_returned_without_them():
    wrapped = PNG_BASE64[:40] + "\n" + PNG_BASE64[40:] + "\n"

    result = extract_output(_display(wrapped))

    assert isinstance(result, ImageContent)
    assert result.data == PNG_BASE64
