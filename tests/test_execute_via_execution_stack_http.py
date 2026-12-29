# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""`execute_via_execution_stack_http` drives the runtime's HTTP /execute route.

The in-process driver reads `ExecutionStack.get` straight off the extension;
this one cannot (the worker is a separate process), so it POSTs to
`/api/kernels/{id}/execute` and polls the request URL, turning on the HTTP
*status code* — 202 pending/running, 200 complete, 300 input, 500 error. The
route serializes the same result dict either way, so the terminal handling is
shared and only the transport is faked here. No live runtime needed.
"""

import json

import pytest

from jupyter_mcp_server.utils import (
    MissingKernelError,
    document_id_from_ws_url,
    execute_via_execution_stack_http,
)


class _FakeTransport:
    """A scripted async transport: one POST answer, a sequence of GET answers.

    Each method answers `(status_code, body, headers)`, the shape the poll loop
    needs — the real runtime's 202/300/500 would be hidden by a client that
    raised on non-2xx.
    """

    def __init__(self, *, post=(202, None, None), polls=()):
        status, body, headers = post
        self._post = (
            status,
            body
            if body is not None
            else {
                "request_id": "r1",
                "request_url": "/api/kernels/k1/requests/r1",
            },
            headers or {},
        )
        self._polls = iter(polls)
        self.posted: list = []
        self.got: list = []

    async def post(self, path, json=None):
        self.posted.append((path, json))
        return self._post

    async def get(self, path):
        self.got.append(path)
        status, body = next(self._polls)
        return status, body, {}


class _FakeTransportWithCancel(_FakeTransport):
    """A transport that also answers DELETE, recording the paths cancelled.

    The real runtime's cancel route answers 204; an older runtime without it
    answers 404, which the driver must treat as best effort rather than an
    error.
    """

    def __init__(self, *, delete_answer=(204, None, None), **kwargs):
        super().__init__(**kwargs)
        self._delete_answer = delete_answer
        self.deleted: list = []

    async def delete(self, path):
        self.deleted.append(path)
        status, body, headers = self._delete_answer
        return status, body, headers or {}


def _always_running():
    while True:
        yield (202, {"request_status": "running"})


@pytest.mark.asyncio
async def test_a_complete_run_returns_its_outputs_and_counts():
    raw_outputs: list = []
    execution_counts: list = []
    transport = _FakeTransport(
        polls=[
            (202, {"request_status": "running", "outputs": "[]"}),
            (
                200,
                {
                    "request_status": "complete",
                    "status": "ok",
                    "execution_count": 7,
                    "outputs": json.dumps(
                        [{"output_type": "stream", "name": "stdout", "text": "done\n"}]
                    ),
                },
            ),
        ],
    )

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="print('done')",
        document_id="json:notebook:file-1",
        cell_id="cell-1",
        poll_interval=0,
        transport=transport,
        raw_outputs=raw_outputs,
        execution_count_out=execution_counts,
    )

    assert any("done" in str(output) for output in outputs)
    assert raw_outputs == [{"output_type": "stream", "name": "stdout", "text": "done\n"}]
    assert execution_counts == [7]
    # It POSTed the code and polled the request_url the runtime handed back,
    # not a guessed path.
    assert transport.posted[0][0] == "/api/kernels/k1/execute"
    assert transport.posted[0][1]["code"] == "print('done')"
    assert transport.got == ["/api/kernels/k1/requests/r1", "/api/kernels/k1/requests/r1"]


@pytest.mark.asyncio
async def test_both_document_and_cell_are_carried_so_the_runtime_can_persist():
    # The durability of outputs past this worker's death depends on the runtime
    # knowing which cell to write into: both ids must reach it, or neither.
    transport = _FakeTransport(polls=[(200, {"outputs": "[]"})])
    await execute_via_execution_stack_http(
        kernel_id="k1",
        code="1+1",
        document_id="json:notebook:file-1",
        cell_id="cell-9",
        poll_interval=0,
        transport=transport,
    )
    assert transport.posted[0][1]["metadata"] == {
        "document_id": "json:notebook:file-1",
        "cell_id": "cell-9",
    }

    # Only one id is not enough to place an output, so no half-metadata is sent.
    transport = _FakeTransport(polls=[(200, {"outputs": "[]"})])
    await execute_via_execution_stack_http(
        kernel_id="k1",
        code="1+1",
        document_id="json:notebook:file-1",
        poll_interval=0,
        transport=transport,
    )
    assert transport.posted[0][1]["metadata"] == {}


@pytest.mark.asyncio
async def test_a_string_shaped_error_keeps_its_message():
    raw_outputs: list = []
    transport = _FakeTransport(
        polls=[(500, {"error": "Request superseded by a newer execution for this cell"})]
    )

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="print('hi')",
        poll_interval=0,
        transport=transport,
        raw_outputs=raw_outputs,
    )

    assert outputs == [
        "[ERROR: ExecutionError: Request superseded by a newer execution for this cell]"
    ]
    assert raw_outputs == [
        {
            "output_type": "error",
            "ename": "ExecutionError",
            "evalue": "Request superseded by a newer execution for this cell",
            "traceback": [],
        }
    ]


@pytest.mark.asyncio
async def test_a_mapping_shaped_error_reports_ename_and_evalue():
    transport = _FakeTransport(
        polls=[
            (
                500,
                {
                    "error": {
                        "ename": "ZeroDivisionError",
                        "evalue": "division by zero",
                        "traceback": ["Traceback line"],
                    }
                },
            )
        ]
    )

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="1/0",
        poll_interval=0,
        transport=transport,
    )

    assert outputs == ["[ERROR: ZeroDivisionError: division by zero]"]


@pytest.mark.asyncio
async def test_a_gone_kernel_raises_missing_kernel_error():
    # A 404 on the POST is the HTTP equivalent of "kernel not found" — left as
    # an exception so execute_cell's replace-and-retry-once path can run.
    transport = _FakeTransport(post=(404, {"message": "kernel not found"}, None))

    with pytest.raises(MissingKernelError):
        await execute_via_execution_stack_http(
            kernel_id="gone",
            code="1+1",
            poll_interval=0,
            transport=transport,
        )


@pytest.mark.asyncio
async def test_an_unexpected_input_request_is_reported():
    # allow_stdin is False, so a 300 input-required is not expected; it is
    # reported rather than hung on.
    transport = _FakeTransport(polls=[(300, {"input_request": {"prompt": "?", "password": False}})])

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="input()",
        poll_interval=0,
        transport=transport,
    )

    assert outputs == ["[ERROR: Unexpected input request]"]


@pytest.mark.asyncio
async def test_a_run_that_never_finishes_times_out():
    # Every poll stays 202; the loop must give up at the timeout rather than
    # spin forever.
    def _always_running():
        while True:
            yield (202, {"request_status": "running"})

    transport = _FakeTransport()
    transport._polls = _always_running()

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="while True: pass",
        timeout=0,
        poll_interval=0,
        transport=transport,
    )
    # Timeout is caught by the outer handler and surfaced as an error string.
    assert outputs == ["[ERROR: Execution timed out after 0 seconds]"]


@pytest.mark.asyncio
async def test_an_unexpected_poll_status_is_an_error_not_silence():
    # A 401/403/404/429 while polling is not a result; it must surface as an
    # actionable error rather than a quiet empty output list.
    transport = _FakeTransport(polls=[(403, {"message": "forbidden"})])
    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="1+1",
        poll_interval=0,
        transport=transport,
    )
    assert len(outputs) == 1
    assert outputs[0].startswith("[ERROR:")
    assert "403" in outputs[0]


@pytest.mark.asyncio
async def test_a_cancelled_wait_stops_the_run_on_the_runtime():
    # A wait that times out (or is cancelled) DELETEs the request, so the
    # runtime interrupts the cell instead of leaving it running with its
    # outputs still landing in the document after the caller gave up.
    transport = _FakeTransportWithCancel()
    transport._polls = _always_running()

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="while True: pass",
        timeout=0,
        poll_interval=0,
        transport=transport,
    )

    assert outputs == ["[ERROR: Execution timed out after 0 seconds]"]
    # The run was cancelled on the runtime: a DELETE on the very request it
    # polled, not a guessed path.
    assert transport.deleted == ["/api/kernels/k1/requests/r1"]


@pytest.mark.asyncio
async def test_a_caller_cancelling_the_call_stops_the_run_on_the_runtime():
    """The cancellation that matters: the caller drops the `tools/call`.

    A timeout raises inside our own loop; a cancellation is delivered *at* the
    await we are sitting on and unwinds through `CancelledError`, which is not
    an `Exception` and so takes its own path through the handler. Exercised
    with a real `task.cancel()`, because the timeout tests above never enter
    that path and a regression dropping the DELETE there would stay green.
    """
    import asyncio

    polling = asyncio.Event()

    class _HangingTransport(_FakeTransportWithCancel):
        async def get(self, path):
            polling.set()
            await asyncio.Event().wait()  # never returns; the caller cancels us

        async def delete(self, path):
            # Suspends, the way a real HTTP round-trip does, so the cleanup is
            # exercised across a real await rather than completing inline.
            await asyncio.sleep(0.01)
            return await super().delete(path)

    transport = _HangingTransport()

    task = asyncio.create_task(
        execute_via_execution_stack_http(
            kernel_id="k1",
            code="while True: pass",
            timeout=600,
            poll_interval=0,
            transport=transport,
        )
    )
    await asyncio.wait_for(polling.wait(), timeout=5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The DELETE was dispatched under a shield, so let it land.
    for _ in range(10):
        if transport.deleted:
            break
        await asyncio.sleep(0)

    assert transport.deleted == ["/api/kernels/k1/requests/r1"]


@pytest.mark.asyncio
async def test_cancel_is_best_effort_against_a_runtime_without_the_route():
    # An older runtime answers 404 to the DELETE; the driver logs it and still
    # surfaces the timeout rather than raising on the failed cancel.
    transport = _FakeTransportWithCancel(delete_answer=(404, {"message": "no route"}, None))
    transport._polls = _always_running()

    outputs = await execute_via_execution_stack_http(
        kernel_id="k1",
        code="while True: pass",
        timeout=0,
        poll_interval=0,
        transport=transport,
    )

    assert outputs == ["[ERROR: Execution timed out after 0 seconds]"]
    assert transport.deleted == ["/api/kernels/k1/requests/r1"]


def test_document_id_from_ws_url_reads_the_room():
    # A Jupyter collaboration room id is already json:notebook:<fileId>.
    assert (
        document_id_from_ws_url(
            "wss://r/api/collaboration/room/json:notebook:FILE1?sessionId=s"
        )
        == "json:notebook:FILE1"
    )
    # A Datalayer documents endpoint hands back a bare file id; it is wrapped
    # into the form the /execute route writes outputs under.
    assert (
        document_id_from_ws_url("wss://r/api/spacer/documents/ws/FILE2?token=y")
        == "json:notebook:FILE2"
    )
    # Percent-encoded colons are decoded.
    assert (
        document_id_from_ws_url("wss://r/api/collaboration/room/json%3Anotebook%3AFILE3")
        == "json:notebook:FILE3"
    )
    # Nothing to read -> None, so the caller stays on the WebSocket path rather
    # than writing into the wrong (or no) document.
    assert document_id_from_ws_url("") is None
    assert document_id_from_ws_url(None) is None


def test_httpx_execute_transport_uses_bounded_default_timeout():
    from jupyter_mcp_server.utils import _HttpxExecuteTransport

    transport = _HttpxExecuteTransport("http://127.0.0.1:8888", token="t")
    timeout = transport._client.timeout
    assert timeout.connect is not None and timeout.connect > 0
    assert timeout.read is not None and timeout.read > 0
    assert timeout.write is not None and timeout.write > 0
    assert timeout.pool is not None and timeout.pool > 0
