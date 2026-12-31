# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""
Pytest configuration and shared fixtures for Jupyter MCP Server tests.

This module provides:
- jupyter_server fixture: Session-scoped Jupyter Lab server
- jupyter_server_with_extension fixture: Jupyter Lab with MCP extension
- jupyter_mcp_server fixture: Standalone MCP server instance
- mcp_client fixture: MCP protocol client for testing
- _start_server helper: Generic server startup with health checks
- JUPYTER_TOKEN: Authentication token for Jupyter API
"""

import asyncio
import contextlib
import logging
import os

# Before any server is made, in this process and in the ones it starts: the
# tests of the task machinery call tools that end at once and follow the task
# they answer, so every call of a tool that may be a task answers one. The
# bound a server has when nothing is set is tested by name
# (tests/test_tasks_answer_inline.py).
os.environ["JUPYTER_MCP_TASK_INLINE_SECONDS"] = "0"
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from http import HTTPStatus
from pathlib import Path

import nbformat
import pytest
import requests
from requests.exceptions import ConnectionError

JUPYTER_TOKEN = "MY_TOKEN"

#: Options of every Jupyter server a fixture starts.
#:
#: ``port_retries=0``: a Jupyter server whose port is taken moves to the next
#: one by itself, and the fixture would then wait for a server that listens
#: elsewhere. With no retry it exits, and ``_start_server`` starts it again on
#: a new port.
JUPYTER_TEST_OPTIONS = ("--ServerApp.port_retries=0",)

#: Seconds the extension waits for the JupyterLab frontend to list its tools.
#: No frontend is loaded in these tests, so every ``tools/list`` waits the
#: whole time, and an MCP client lists the tools once per session: with the
#: default of 5 each test of the extension spent five seconds waiting.
JUPYTER_MCP_TOOLS_TIMEOUT = 1

#: The notebooks that ship with the repo, copied into each server's own root.
CONTENT_SOURCE = Path("dev/content")

#: The session's Jupyter servers, each serving its own copy of CONTENT_SOURCE.
#: Two servers on one directory write each other's files: a notebook room of
#: one polls the file, merges what the other wrote and saves it again, and
#: Jupyter saves by truncating the file in place, so the other server could
#: read it empty.
CONTENT_SERVERS = (
    "jupyter_server",
    "jupyter_server_with_extension",
    "jupyter_server_with_extension_otel",
)


def remove_notebook_file(path: Path, timeout: float = 10.0) -> None:
    """Remove a notebook a running Jupyter server may still hold open.

    On Windows a file open in another process cannot be removed: the server
    saving the notebook a last time makes ``unlink`` raise ``PermissionError``
    (WinError 32). Retry until the server lets go; the pytest temp directory
    takes care of a file still held after ``timeout``.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                logging.warning("Could not remove %s: still in use", path)
                return
            time.sleep(0.2)


def _find_free_port():
    """Return an OS-assigned ephemeral port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        s.listen(1)
        return s.getsockname()[1]


def pytest_collection_modifyitems(config, items):
    """Keep the files of one shard when ``TEST_SHARD`` says ``<n>/<of>``.

    A CI job that cannot run every test in its time runs as several jobs,
    each with one shard; together the shards run every test once. Whole files
    go to a shard, the heaviest first, each to the lightest shard so far. A
    test that asks for a server weighs more than one that does not. The
    split depends only on what was collected, so every xdist worker of a job
    makes the same one.
    """
    shard = os.environ.get("TEST_SHARD", "")
    if not shard:
        return
    index, count = (int(part) for part in shard.split("/"))
    if not 1 <= index <= count:
        raise pytest.UsageError(f"TEST_SHARD={shard!r}: expected <n>/<of> with 1 <= n <= of")
    weights: dict[str, int] = {}
    for item in items:
        file = item.nodeid.split("::", 1)[0]
        with_server = any(
            "server" in name or "mcp_client" in name for name in getattr(item, "fixturenames", ())
        )
        weights[file] = weights.get(file, 0) + (20 if with_server else 1)
    loads = [0] * count
    shard_of: dict[str, int] = {}
    for file in sorted(weights, key=lambda file: (-weights[file], file)):
        lightest = loads.index(min(loads))
        shard_of[file] = lightest + 1
        loads[lightest] += weights[file]
    kept, left = [], []
    for item in items:
        (kept if shard_of[item.nodeid.split("::", 1)[0]] == index else left).append(item)
    if left:
        config.hook.pytest_deselected(items=left)
        items[:] = kept


# Test mode configuration - set to False to skip testing specific modes
TEST_MCP_SERVER = os.environ.get("TEST_MCP_SERVER", "true").lower() == "true"
TEST_JUPYTER_SERVER = os.environ.get("TEST_JUPYTER_SERVER", "true").lower() == "true"


#: How long a server may take to answer its readiness endpoint. A loaded CI
#: runner has taken more than ten seconds to import the server; the wait ends
#: as soon as the server answers, so a generous bound costs nothing.
SERVER_START_TIMEOUT = 90.0

#: How often the readiness endpoint is asked.
SERVER_POLL_INTERVAL = 0.05

#: How many ports are tried when a server exits before it is ready: a port
#: found free can be taken by another process before the server binds it.
SERVER_PORT_ATTEMPTS = 3


def _stderr_tail(path: str, lines: int = 40) -> str:
    """The last lines a server wrote to its stderr, for a failure message."""
    try:
        with open(path, errors="replace") as f:
            content = f.read().strip()
    except OSError:
        return "(stderr could not be read)"
    if not content:
        return "(the server wrote nothing to stderr)"
    return "\n".join(content.splitlines()[-lines:])


def _stop_server(p_serv, _log_prefix: str) -> None:
    """Terminate a server process, killing it when it does not stop."""
    try:
        p_serv.terminate()
        p_serv.wait(timeout=5)
        logging.info(f"{_log_prefix}: stopped")
    except subprocess.TimeoutExpired:
        logging.warning(f"{_log_prefix}: terminate timeout, forcing kill")
        p_serv.kill()
        try:
            p_serv.wait(timeout=2)
        except subprocess.TimeoutExpired:
            logging.error(f"{_log_prefix}: kill timeout, process may be stuck")
    except Exception as e:
        logging.error(f"{_log_prefix}: error during shutdown: {e}")


def _start_server(
    name: str,
    host: str,
    port: int,
    command: list,
    readiness_endpoint: str,
    extra_env: dict | None = None,
    stderr_file: str | None = None,
    timeout: float = SERVER_START_TIMEOUT,
):
    """Start a web server as a subprocess, yield its URL once it is ready, stop it after.

    Used for both the Jupyter servers and the Jupyter MCP servers.

    The readiness endpoint is asked every few hundredths of a second, so the
    wait is the server's own start-up time and nothing more.

    *port* was found free by the caller, and may be taken before the server
    binds it. A server that exits before it is ready is started again on a new
    port: every argument of *command* equal to the port is replaced. The URL
    yielded is the one of the server that started.

    Stdout is discarded so a verbose server cannot block on a full pipe.
    Stderr goes to a file (*stderr_file*, or a temporary one) and its last
    lines are part of the failure message when the server does not start.
    When *extra_env* is provided the subprocess inherits ``os.environ`` merged
    with those extra variables (without polluting the parent process).
    """
    logging.info(f"{name}: starting ...")
    env = {**os.environ, **extra_env} if extra_env else None

    own_stderr = stderr_file is None
    if own_stderr:
        handle, stderr_file = tempfile.mkstemp(prefix="server-stderr-", suffix=".log")
        os.close(handle)

    p_serv = None
    url = None
    failure = None
    try:
        for attempt in range(1, SERVER_PORT_ATTEMPTS + 1):
            url = f"http://{host}:{port}"
            url_readiness = f"{url}{readiness_endpoint}"
            logging.info(f"{name}: command: {' '.join(command)}")
            with open(stderr_file, "w") as stderr_fh:
                p_serv = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_fh,
                    env=env,
                )
            _log_prefix = f"{name} [{p_serv.pid}]"
            started = time.monotonic()
            deadline = started + timeout
            ready = False
            exit_code = None
            while time.monotonic() < deadline:
                exit_code = p_serv.poll()
                if exit_code is not None:
                    break
                try:
                    response = requests.get(url_readiness, timeout=2)
                    if response.status_code == HTTPStatus.OK:
                        ready = True
                        break
                except (ConnectionError, requests.exceptions.Timeout):
                    pass
                time.sleep(SERVER_POLL_INTERVAL)
            if ready:
                logging.info(
                    f"{_log_prefix}: started ({url}) in {time.monotonic() - started:.1f}s"
                )
                break
            tail = _stderr_tail(stderr_file)
            if exit_code is None:
                _stop_server(p_serv, _log_prefix)
                failure = (
                    f"{name} did not answer {url_readiness} within {timeout:.0f}s.\n"
                    f"Its stderr:\n{tail}"
                )
                break
            failure = (
                f"{name} exited with code {exit_code} before it was ready "
                f"(port {port}, attempt {attempt} of {SERVER_PORT_ATTEMPTS}).\n"
                f"Its stderr:\n{tail}"
            )
            logging.error(f"{_log_prefix}: {failure}")
            new_port = _find_free_port()
            command = [str(new_port) if part == str(port) else part for part in command]
            port = new_port
        else:
            ready = False

        if not ready:
            pytest.fail(failure)

        try:
            yield url
        finally:
            logging.debug(f"{_log_prefix}: stopping ...")
            _stop_server(p_serv, _log_prefix)
            for line in _stderr_tail(stderr_file, lines=50).splitlines():
                logging.debug(f"{_log_prefix} stderr: {line}")
    finally:
        if own_stderr:
            with contextlib.suppress(OSError):
                os.unlink(stderr_file)


@pytest.fixture(scope="session")
def content_roots(tmp_path_factory):
    """One copy of the shipped notebooks per Jupyter server of the session."""
    roots = {}
    for server in CONTENT_SERVERS:
        root = tmp_path_factory.mktemp(f"content_{server}")
        shutil.copytree(
            CONTENT_SOURCE,
            root,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".ipynb_checkpoints"),
        )
        roots[server] = root
    return roots


@pytest.fixture
def content_dir(request, content_roots):
    """The root of the Jupyter server this test's MCP client talks to.

    A notebook a test writes for the server to open goes here. The
    standalone MCP server (``mcp_server`` mode) reaches the plain
    ``jupyter_server``; ``jupyter_extension`` mode is the extension's own.
    """
    callspec = getattr(request.node, "callspec", None)
    params = callspec.params if callspec is not None else {}
    if params.get("mcp_server_url_otel") == "jupyter_extension":
        return content_roots["jupyter_server_with_extension_otel"]
    if params.get("mcp_server_url") == "jupyter_extension":
        return content_roots["jupyter_server_with_extension"]
    return content_roots["jupyter_server"]


@pytest.fixture(scope="session")
def jupyter_server(content_roots):
    """Start the Jupyter server and returns its URL

    This is a session-scoped fixture that starts a single Jupyter Lab instance
    for all tests. Both MCP_SERVER and JUPYTER_SERVER mode tests can share this.

    Only starts if at least one test mode is enabled.
    """
    if not TEST_MCP_SERVER and not TEST_JUPYTER_SERVER:
        pytest.skip("Both TEST_MCP_SERVER and TEST_JUPYTER_SERVER are disabled")

    host = "localhost"
    port = _find_free_port()
    yield from _start_server(
        name="JupyterLab",
        host=host,
        port=port,
        command=[
            "jupyter",
            "lab",
            "--port",
            str(port),
            "--IdentityProvider.token",
            JUPYTER_TOKEN,
            "--ip",
            host,
            "--ServerApp.root_dir",
            str(content_roots["jupyter_server"]),
            "--no-browser",
            *JUPYTER_TEST_OPTIONS,
        ],
        readiness_endpoint="/api",
    )


###############################################################################
# Helpers – build commands and shared parametrized logic
###############################################################################


def _jupyter_extension_command(host, port, root_dir, otel_file=""):
    """Build the ``jupyter lab`` command with the MCP extension enabled."""
    cmd = [
        "jupyter",
        "lab",
        "--port",
        str(port),
        "--IdentityProvider.token",
        JUPYTER_TOKEN,
        "--ip",
        host,
        "--ServerApp.root_dir",
        str(root_dir),
        "--no-browser",
        *JUPYTER_TEST_OPTIONS,
        "--ServerApp.jpserver_extensions",
        '{"jupyter_mcp_server": True}',
        "--JupyterMCPServerExtensionApp.jupyter_mcp_tools_timeout",
        str(JUPYTER_MCP_TOOLS_TIMEOUT),
    ]
    if otel_file:
        cmd += ["--JupyterMCPServerExtensionApp.otel_file", otel_file]
    return cmd


def _mcp_server_command(jupyter_url, port, otel_file=""):
    """Build the standalone MCP server command."""
    cmd = [
        "python",
        "-m",
        "jupyter_mcp_server",
        "--transport",
        "streamable-http",
        "--document-url",
        jupyter_url,
        "--document-id",
        "notebook.ipynb",
        "--document-token",
        JUPYTER_TOKEN,
        "--code-sandbox-url",
        jupyter_url,
        "--start-new-code-sandbox",
        "True",
        "--code-sandbox-token",
        JUPYTER_TOKEN,
        # Below we use the same token for simplicity in tests.
        # The separation tested in test_mcp_token_rejects_code_sandbox_token()
        "--mcp-token",
        JUPYTER_TOKEN,
        "--port",
        str(port),
    ]
    if otel_file:
        cmd += ["--otel-file", otel_file]
    return cmd


def _get_test_params():
    """Generate test parameters based on TEST_MCP_SERVER and TEST_JUPYTER_SERVER flags."""
    params = []
    if TEST_MCP_SERVER:
        params.append("mcp_server")
    if TEST_JUPYTER_SERVER:
        params.append("jupyter_extension")
    if not params:
        pytest.skip("Both TEST_MCP_SERVER and TEST_JUPYTER_SERVER are disabled")
    return params


def _call_extension_tool(url: str, tool_name: str, arguments: dict) -> str:
    """Call a tool of the Jupyter extension over its REST route; the text it answers."""
    response = requests.post(
        f"{url}/mcp/tools/call",
        json={"tool_name": tool_name, "arguments": arguments},
        headers={"Authorization": f"token {JUPYTER_TOKEN}"},
        timeout=30,
    )
    response.raise_for_status()
    content = response.json().get("result", {}).get("content", [])
    return "\n".join(block.get("text", "") for block in content)


def _forget_used_notebooks(url: str) -> None:
    """Leave the Jupyter extension with no notebook in use, as a server just started.

    One extension server serves every test of a worker, and it remembers the
    notebooks a test used: a test that used a notebook and removed its file
    left the next one working on a file that is gone. The standalone MCP
    server is started for each test; this gives a test of the extension the
    same start.
    """
    listing = _call_extension_tool(url, "list_notebooks", {})
    rows = [line.split("\t") for line in listing.splitlines() if "\t" in line]
    for row in rows[1:]:  # the first row names the columns
        _call_extension_tool(url, "unuse_notebook", {"notebook_name": row[0]})


def _forget_used_notebooks_of_the_standalone_server(url: str) -> None:
    """Leave the shared standalone MCP server with the notebooks it started with."""

    async def forget():
        from .test_common import MCPClient

        async with MCPClient(url, token=JUPYTER_TOKEN) as client:
            listing = str(await client.list_notebooks())
            rows = [line.split("\t") for line in listing.splitlines() if "\t" in line]
            for row in rows[1:]:  # the first row names the columns
                await client.unuse_notebook(row[0])

    asyncio.run(forget())


def _yield_mcp_url(request, extension_fixture, standalone_fixture):
    """Shared generator for the parametrized ``mcp_server_url*`` fixtures.

    * ``"mcp_server"``      – yields the URL from *standalone_fixture*.
    * ``"jupyter_extension"`` – yields the URL from *extension_fixture*.

    Both servers are started once for a worker and serve every test of it:
    starting a standalone server takes two seconds, and a test that only
    edits cells does not need its own. A test starts with no notebook in use.
    """
    if request.param == "mcp_server":
        url = request.getfixturevalue(standalone_fixture)
        _forget_used_notebooks_of_the_standalone_server(url)
        yield url
    else:  # jupyter_extension
        url = request.getfixturevalue(extension_fixture)
        _forget_used_notebooks(url)
        yield url


###############################################################################
# Jupyter server fixtures
###############################################################################


@pytest.fixture(scope="session")
def jupyter_server_with_extension(content_roots):
    """Start Jupyter server with MCP extension loaded (JUPYTER_SERVER mode)

    This fixture starts Jupyter Lab with the jupyter_mcp_server extension enabled,
    allowing tests to verify JUPYTER_SERVER mode functionality (YDoc, direct kernel access, etc).

    Only starts if TEST_JUPYTER_SERVER=True, otherwise skips.
    """
    if not TEST_JUPYTER_SERVER:
        pytest.skip("TEST_JUPYTER_SERVER is disabled")

    host = "localhost"
    port = _find_free_port()
    yield from _start_server(
        name="JupyterLab+MCP",
        host=host,
        port=port,
        command=_jupyter_extension_command(
            host, port, content_roots["jupyter_server_with_extension"]
        ),
        readiness_endpoint="/api",
    )


###############################################################################
# MCP Server Fixtures
###############################################################################


@pytest.fixture(scope="function")
def jupyter_mcp_server(request, jupyter_server):
    """Start the Jupyter MCP server and returns its URL

    This fixture starts a standalone MCP server that communicates with Jupyter
    via HTTP (MCP_SERVER mode). It can be parametrized to control code sandbox startup.

    Parameters:
        request.param (bool): Whether to start a new kernel code sandbox (default: True)
    """
    host = "localhost"
    port = _find_free_port()
    start_new_code_sandbox = True
    try:
        start_new_code_sandbox = request.param
    except AttributeError:
        pass

    yield from _start_server(
        name="Jupyter MCP",
        host=host,
        port=port,
        command=[
            "python",
            "-m",
            "jupyter_mcp_server",
            "--transport",
            "streamable-http",
            "--document-url",
            jupyter_server,
            "--document-id",
            "notebook.ipynb",
            "--document-token",
            JUPYTER_TOKEN,
            "--code-sandbox-url",
            jupyter_server,
            "--start-new-code-sandbox",
            str(start_new_code_sandbox),
            "--code-sandbox-token",
            JUPYTER_TOKEN,
            # Below we use the same token for simplicity in tests.
            # The separation tested in test_mcp_token_rejects_code_sandbox_token()
            "--mcp-token",
            JUPYTER_TOKEN,
            "--port",
            str(port),
        ],
        readiness_endpoint="/api/healthz",
    )


@pytest.fixture(scope="session")
def shared_jupyter_mcp_server(jupyter_server):
    """The standalone MCP server the tests of both modes share in a worker."""
    port = _find_free_port()
    yield from _start_server(
        name="Jupyter MCP (shared)",
        host="localhost",
        port=port,
        command=_mcp_server_command(jupyter_server, port),
        readiness_endpoint="/api/healthz",
    )


@pytest.fixture(scope="function", params=_get_test_params())
def mcp_server_url(request):
    """Parametrized fixture that provides both MCP_SERVER and JUPYTER_SERVER mode URLs

    This fixture enables testing the same functionality against both deployment modes:
    - mcp_server: Standalone MCP server (HTTP transport) - when TEST_MCP_SERVER=True
    - jupyter_extension: Jupyter extension mode (direct API access) - when TEST_JUPYTER_SERVER=True

    You can control which modes to test via environment variables:
        TEST_MCP_SERVER=true/false (default: true)
        TEST_JUPYTER_SERVER=true/false (default: true)

    Parameters:
        request.param (str): Either "mcp_server" or "jupyter_extension"

    Returns:
        str: URL of the MCP endpoint for the selected mode
    """
    yield from _yield_mcp_url(request, "jupyter_server_with_extension", "shared_jupyter_mcp_server")


###############################################################################
# Client fixtures
###############################################################################


@pytest.fixture(scope="function")
def mcp_client(shared_jupyter_mcp_server):
    """An MCP client of the standalone MCP server the worker shares.

    The server starts the test with no notebook in use.

    Returns:
        MCPClient: Configured client for MCP protocol communication
    """
    from .test_common import MCPClient

    _forget_used_notebooks_of_the_standalone_server(shared_jupyter_mcp_server)
    return MCPClient(shared_jupyter_mcp_server, token=JUPYTER_TOKEN)


@pytest.fixture(scope="function")
def mcp_client_parametrized(mcp_server_url):
    """MCP client that works with both server modes via parametrization

    This fixture creates an MCPClient that can connect to either:
    - Standalone MCP server (MCP_SERVER mode)
    - Jupyter extension MCP endpoints (JUPYTER_SERVER mode)

    Returns:
        MCPClient: Configured client for the parametrized server mode
    """
    from .test_common import MCPClient

    return MCPClient(mcp_server_url, token=JUPYTER_TOKEN)


###############################################################################
# OTel-isolated fixtures
#
# These mirror the non-OTel fixtures above but pass --otel-file / traitlet
# args to each subprocess, so OTel is never active globally.
###############################################################################


@pytest.fixture(scope="session")
def otel_spans_file(tmp_path_factory):
    """Temp JSONL file for OTel spans – shared by all OTel fixtures."""
    return str(tmp_path_factory.mktemp("otel") / "spans.jsonl")


@pytest.fixture(scope="session")
def jupyter_server_with_extension_otel(otel_spans_file, tmp_path_factory, content_roots):
    """JupyterLab with MCP extension + OTel (port 8890)."""
    if not TEST_JUPYTER_SERVER:
        pytest.skip("TEST_JUPYTER_SERVER is disabled")

    host = "localhost"
    port = _find_free_port()
    stderr_log = str(tmp_path_factory.mktemp("otel_diag") / "extension_stderr.log")
    yield from _start_server(
        name="JupyterLab+MCP+OTel",
        host=host,
        port=port,
        command=_jupyter_extension_command(
            host,
            port,
            content_roots["jupyter_server_with_extension_otel"],
            otel_file=otel_spans_file,
        ),
        readiness_endpoint="/api",
        stderr_file=stderr_log,
    )


@pytest.fixture(scope="session")
def shared_jupyter_mcp_server_otel(jupyter_server, otel_spans_file):
    """The standalone MCP server with OTel the tests of both modes share in a worker."""
    port = _find_free_port()
    yield from _start_server(
        name="Jupyter MCP (shared, OTel)",
        host="localhost",
        port=port,
        command=_mcp_server_command(jupyter_server, port, otel_file=otel_spans_file),
        readiness_endpoint="/api/healthz",
    )


@pytest.fixture(scope="function", params=_get_test_params())
def mcp_server_url_otel(request, otel_spans_file):
    """Parametrized MCP URL – both modes, with OTel enabled."""
    yield from _yield_mcp_url(
        request, "jupyter_server_with_extension_otel", "shared_jupyter_mcp_server_otel"
    )


@pytest.fixture(scope="function")
def mcp_client_otel(mcp_server_url_otel):
    """MCPClient talking to an OTel-enabled server (both modes)."""
    from .test_common import MCPClient

    return MCPClient(mcp_server_url_otel, token=JUPYTER_TOKEN)


###############################################################################
# Password-auth fixtures (e2e tests for password-based authentication)
###############################################################################

JUPYTER_PASSWORD = "test-password-e2e"


@pytest.fixture(scope="session")
def jupyter_password_root_dir(tmp_path_factory):
    """Isolated root directory for the password-auth Jupyter server.

    Tests write their own scratch notebooks here instead of into the repo's
    ``./dev/content`` (which holds notebooks that ship with the repo).
    """
    return tmp_path_factory.mktemp("jupyter_password_content")


@pytest.fixture(scope="session")
def jupyter_server_password(jupyter_password_root_dir):
    """Start a Jupyter server with both a password and a token configured.

    The password is set via ``jupyter server password`` hashing. A token is also
    configured on purpose: token and password are independent mechanisms, so this
    verifies the MCP server authenticates via password (the only credential it is
    given) even when the server still accepts a token — the real-world scenario,
    and it avoids leaving the server with no authentication at all.
    """
    if not TEST_MCP_SERVER:
        pytest.skip("TEST_MCP_SERVER is disabled — password e2e tests only run in MCP_SERVER mode")

    from jupyter_server.auth import passwd
    password_hash = passwd(JUPYTER_PASSWORD)

    host = "localhost"
    port = _find_free_port()
    yield from _start_server(
        name="JupyterLab (password)",
        host=host,
        port=port,
        command=[
            "jupyter", "lab",
            "--port", str(port),
            "--IdentityProvider.token", JUPYTER_TOKEN,
            "--ServerApp.password", password_hash,
            "--ip", host,
            "--ServerApp.root_dir", str(jupyter_password_root_dir),
            "--no-browser",
            *JUPYTER_TEST_OPTIONS,
        ],
        readiness_endpoint="/login",
    )


@pytest.fixture(scope="module")
def password_notebook(jupyter_password_root_dir):
    """Create a uniquely-named empty notebook in the password server's root dir.

    Yields the notebook filename (relative to the server root). One notebook
    for the tests of a module, as one MCP server serves them.
    """
    notebook_name = f"password_test_{uuid.uuid4().hex[:8]}.ipynb"
    notebook_path = jupyter_password_root_dir / notebook_name
    nbformat.write(nbformat.v4.new_notebook(), str(notebook_path))
    yield notebook_name
    remove_notebook_file(notebook_path)


@pytest.fixture(scope="module")
def jupyter_mcp_server_password(jupyter_server_password, password_notebook):
    """Start a standalone MCP server that authenticates to Jupyter via password.

    One for the tests of a module: each of them checks that a request made
    with the password's session is answered, which a server already started
    shows as well as a new one.
    """
    host = "localhost"
    port = _find_free_port()
    yield from _start_server(
        name="Jupyter MCP (password)",
        host=host,
        port=port,
        command=[
            "python", "-m", "jupyter_mcp_server",
            "--transport", "streamable-http",
            "--document-url", jupyter_server_password,
            "--document-id", password_notebook,
            "--code-sandbox-url", jupyter_server_password,
            "--start-new-code-sandbox", "True",
            "--jupyter-password", JUPYTER_PASSWORD,
            "--insecure-mcp-noauth",
            "--port", str(port),
        ],
        readiness_endpoint="/api/healthz",
    )


@pytest.fixture(scope="function")
def mcp_client_password(jupyter_mcp_server_password):
    """MCPClient connected to the password-auth MCP server (no Bearer token needed)."""
    from .test_common import MCPClient
    return MCPClient(jupyter_mcp_server_password, token=None)


###############################################################################
# Short-cookie fixtures (session-expiry / re-login tests)
###############################################################################

_COOKIE_TTL_SECONDS = 2


@pytest.fixture(scope="session")
def jupyter_short_cookie_root_dir(tmp_path_factory):
    """Isolated root directory for the short-cookie Jupyter server."""
    return tmp_path_factory.mktemp("jupyter_short_cookie_content")


@pytest.fixture(scope="session")
def jupyter_server_short_cookie(jupyter_short_cookie_root_dir, tmp_path_factory):
    """Jupyter server whose session cookie expires after a few seconds.

    Writes a ``jupyter_server_config.py`` that sets
    ``IdentityProvider.cookie_options = {"expires_days": N}`` where N is a
    tiny fraction of a day, then passes ``JUPYTER_CONFIG_DIR`` so Jupyter
    picks it up.  Used to exercise the re-login path without waiting 30 days.
    """
    if not TEST_MCP_SERVER:
        pytest.skip("TEST_MCP_SERVER is disabled")

    config_dir = tmp_path_factory.mktemp("jupyter_short_cookie_config")

    expires_days = _COOKIE_TTL_SECONDS / (24 * 60 * 60)
    config_py = config_dir / "jupyter_server_config.py"
    config_py.write_text(
        f"c.IdentityProvider.cookie_options = {{'expires_days': {expires_days}}}\n"
    )

    from jupyter_server.auth import passwd
    password_hash = passwd(JUPYTER_PASSWORD)

    host = "localhost"
    port = _find_free_port()
    yield from _start_server(
        name="JupyterLab (short-cookie)",
        host=host,
        port=port,
        command=[
            "jupyter", "lab",
            "--port", str(port),
            "--IdentityProvider.token", JUPYTER_TOKEN,
            "--ServerApp.password", password_hash,
            "--ip", host,
            "--ServerApp.root_dir", str(jupyter_short_cookie_root_dir),
            "--no-browser",
            *JUPYTER_TEST_OPTIONS,
        ],
        readiness_endpoint="/login",
        extra_env={"JUPYTER_CONFIG_DIR": str(config_dir)},
    )


@pytest.fixture(scope="session", autouse=True)
def _test_http_servers_do_not_look_their_name_up():
    """A stand-in HTTP server of a test binds without a reverse DNS lookup.

    ``http.server.HTTPServer`` asks for the fully qualified name of its host
    when it binds. On the macOS runners of CI the first such lookup of a
    process took 35 seconds, in whichever test made a server first. Nothing
    here reads the name.
    """
    import http.server
    import socketserver

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(http.server.HTTPServer, "server_bind", server_bind)
        yield


@pytest.fixture(autouse=True)
def _no_cookie_fetch_without_a_server(request):
    """A test with no server does not wait for one to refuse a connection.

    A server context in standalone mode asks its Jupyter server for the
    anonymous ``_xsrf`` cookie when it is first used. A test that starts no
    server has nothing at that address: the fetch fails, and the context goes
    on without the cookie. On Windows a refused connection to ``localhost``
    takes about four seconds, which each such test paid. Here the context
    gets at once what the failed fetch gives it: an auth that holds no cookie.

    Left alone: a test that asks for a server fixture, and the tests of
    authentication, which are about this fetch.
    """
    module = request.module.__name__.rsplit(".", 1)[-1]
    if module == "test_auth" or any("server" in name for name in request.fixturenames):
        yield
        return
    from jupyter_mcp_server.auth import JupyterAnonymousAuth
    from jupyter_mcp_server.server_context import ServerContext

    # Its own patch, not the `monkeypatch` fixture: asking for that fixture
    # here would set it up before a module's own autouse fixtures, and so
    # undo what a test patched after those fixtures are torn down.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            ServerContext, "_try_anonymous_auth", staticmethod(JupyterAnonymousAuth)
        )
        yield


@pytest.fixture(autouse=True)
def _subscriptions_are_this_test_s_own():
    """Give every test the subscription registry it started with.

    `notifications._LEGACY` is process-global and, since 2026-09-05, holds
    its sessions **strongly** — a weak key was collected between the request
    that made a subscription and the next call, which is the defect that
    registry exists to have fixed. The cost of the fix is that a test which
    subscribes now leaves the subscription behind for every test that runs
    after it, in this file and in any other, and a suite that passes in one
    order fails in another.

    Restoring rather than clearing: a test that arranges the registry
    deliberately gets its arrangement back, and a test that fills it — the
    ceiling one does, on purpose — hands back what it found.
    """
    from jupyter_mcp_server import notifications

    held = dict(notifications._LEGACY)
    try:
        yield
    finally:
        notifications._LEGACY.clear()
        notifications._LEGACY.update(held)
