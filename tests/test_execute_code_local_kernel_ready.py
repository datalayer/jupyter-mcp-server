# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Regression test for execute_code losing the output of a freshly started kernel.

``start_kernel()`` returns once the process exists, so the first request can
reach a kernel before this client's IOPub subscription does. The kernel
publishes the ``stream`` message to nobody, and only the ``execute_reply``
comes back: the code ran, but the tool answers ``[No output generated]``.

The stand-in below keeps that ordering fixed instead of leaving it to the
timing of a real kernel start: a real zmq PUB socket drops what it publishes
while no SUB socket is connected, and the client's SUB socket connects late.
The client follows the interface that ``jupyter_kernel_client.async_wait_for_iopub``
uses: ``kernel_info()`` returns a msg_id, the kernel answers it with a ``status``
on IOPub and a ``kernel_info_reply`` on shell, and ``get_iopub_msg`` /
``get_shell_msg`` raise ``queue.Empty`` on timeout.
"""

import asyncio
import queue
import uuid

import pytest
import zmq
import zmq.asyncio

from jupyter_mcp_server.hooks import HookRegistry
from jupyter_mcp_server.utils import execute_code_local, wait_for_kernel_iopub

# After start_channels(), well past the first kernel_info_request and the
# execute_request of a client that does not wait, before the first resend (0.5 s).
IOPUB_CONNECT_DELAY = 0.3


class _RecordingHandler:
    propagate_errors = False

    def __init__(self):
        self.events = []

    async def on_event(self, event, **kwargs):
        self.events.append(event)


@pytest.fixture(autouse=True)
def reset_registry():
    HookRegistry.reset()
    yield
    HookRegistry.reset()


class _Channel:
    def __init__(self, socket, send=None):
        self.socket = socket
        self.send = send

    async def get_msg(self, timeout=0):
        return await self.socket.recv_json(zmq.NOBLOCK)


class _Session:
    def msg(self, msg_type, content):
        return {"header": {"msg_id": uuid.uuid4().hex}, "content": content}


class _LateSubscriberClient:
    """An async kernel client whose IOPub subscription lags behind its first request.

    The fake kernel publishes a ``stream`` message on its PUB socket for every
    ``execute_request`` and a ``status`` for every ``kernel_info_request`` (unless
    ``answers_kernel_info`` is false), then replies on the shell socket, as
    ipykernel does.
    """

    def __init__(self, context, answers_kernel_info=True):
        endpoint = f"inproc://{uuid.uuid4().hex}"
        self._timer = None
        self._answers_kernel_info = answers_kernel_info

        self._pub = context.socket(zmq.PUB)
        self._pub.bind(endpoint + "-iopub")
        self._sub = context.socket(zmq.SUB)
        self._sub.setsockopt(zmq.SUBSCRIBE, b"")
        self._sub_connected = False
        self._sub_endpoint = endpoint + "-iopub"

        self._kernel_shell = context.socket(zmq.PAIR)
        self._kernel_shell.bind(endpoint + "-shell")
        self._client_shell = context.socket(zmq.PAIR)
        self._client_shell.connect(endpoint + "-shell")

        self.channels_running = False
        self.shell_channel = _Channel(self._client_shell, send=self._send_to_kernel)
        self.iopub_channel = _Channel(self._sub)
        self.executes_sent = 0
        self.kernel_info_sent = 0
        self._answers = []

    def _connect_iopub(self):
        if not self._sub_connected:
            self._sub.connect(self._sub_endpoint)
            self._sub_connected = True

    def start_channels(self):
        self.channels_running = True
        self._timer = asyncio.get_event_loop().call_later(IOPUB_CONNECT_DELAY, self._connect_iopub)

    def stop_channels(self):
        self.channels_running = False
        if self._timer is not None:
            self._timer.cancel()

    def kernel_info(self):
        self.kernel_info_sent += 1
        msg_id = uuid.uuid4().hex
        if self._answers_kernel_info:
            self._answers.append(asyncio.ensure_future(self._kernel_answers_info(msg_id)))
        return msg_id

    async def get_iopub_msg(self, timeout=None):
        return await self._recv(self._sub, timeout)

    async def get_shell_msg(self, timeout=None):
        return await self._recv(self._client_shell, timeout)

    @staticmethod
    async def _recv(socket, timeout):
        if not await socket.poll(None if timeout is None else int(timeout * 1000)):
            raise queue.Empty
        return await socket.recv_json()

    def _send_to_kernel(self, msg):
        self.executes_sent += 1
        self._answers.append(asyncio.ensure_future(self._kernel_answers_execute(msg)))

    async def _kernel_answers_info(self, msg_id):
        parent = {"msg_id": msg_id}
        await self._pub.send_json(
            {
                "msg_type": "status",
                "parent_header": parent,
                "content": {"execution_state": "busy"},
            }
        )
        await self._kernel_shell.send_json(
            {
                "msg_type": "kernel_info_reply",
                "parent_header": parent,
                "content": {"status": "ok"},
            }
        )

    async def _kernel_answers_execute(self, msg):
        parent = {"msg_id": msg["header"]["msg_id"]}
        await self._pub.send_json(
            {
                "msg_type": "stream",
                "parent_header": parent,
                "content": {"name": "stdout", "text": "hello\n"},
            }
        )
        await self._kernel_shell.send_json(
            {
                "msg_type": "execute_reply",
                "parent_header": parent,
                "content": {"status": "ok"},
            }
        )

    def close(self):
        for answer in self._answers:
            answer.cancel()
        for sock in (self._pub, self._sub, self._kernel_shell, self._client_shell):
            sock.close(linger=0)


class _Kernel:
    def __init__(self, client):
        self.session = _Session()
        self._client = client

    def client(self):
        return self._client


class _PinnedSuperclass:
    def __init__(self, kernel):
        self._kernel = kernel

    def get_kernel(self, kernel_manager, kernel_id):
        return self._kernel


class _KernelManager:
    def __init__(self, kernel):
        self.pinned_superclass = _PinnedSuperclass(kernel)


class _ServerApp:
    def __init__(self, kernel_manager):
        self.kernel_manager = kernel_manager


@pytest.mark.asyncio
async def test_output_of_the_first_request_to_a_new_kernel_is_not_lost():
    context = zmq.asyncio.Context()
    client = _LateSubscriberClient(context)
    try:
        outputs = await execute_code_local(
            serverapp=_ServerApp(_KernelManager(_Kernel(client))),
            notebook_path="",
            code="print('hello')",
            kernel_id="kernel-1",
            timeout=10,
        )

        assert outputs == ["hello\n"]
        # The first kernel_info_request was published before the subscription
        # existed; the handshake sent it again.
        assert client.kernel_info_sent >= 2
        assert client.executes_sent == 1
    finally:
        client.close()
        context.term()


@pytest.mark.asyncio
async def test_a_kernel_that_never_gets_ready_times_out_without_receiving_the_code():
    context = zmq.asyncio.Context()
    client = _LateSubscriberClient(context, answers_kernel_info=False)
    hooks = _RecordingHandler()
    HookRegistry.get_instance().register(hooks)
    try:
        started = asyncio.get_event_loop().time()
        outputs = await execute_code_local(
            serverapp=_ServerApp(_KernelManager(_Kernel(client))),
            notebook_path="",
            code="print('hello')",
            kernel_id="kernel-1",
            timeout=1,
        )

        assert outputs == ["[TIMEOUT ERROR: Code execution exceeded 1 seconds]"]
        assert client.kernel_info_sent >= 1
        assert client.executes_sent == 0
        assert asyncio.get_event_loop().time() - started < 3
        assert client.channels_running is False
        # The code never started, so neither hook fired: AFTER_EXECUTE must not
        # appear without its BEFORE_EXECUTE.
        assert hooks.events == []
    finally:
        client.close()
        context.term()


class _SyncClient:
    """A synchronous client (BlockingKernelClient interface) that is ready at once."""

    def __init__(self):
        self.ready_thread = None
        self._iopub = queue.Queue()
        self._shell = queue.Queue()

    def kernel_info(self):
        import threading

        self.ready_thread = threading.current_thread()
        msg_id = uuid.uuid4().hex
        self._iopub.put({"msg_type": "status", "parent_header": {"msg_id": msg_id}})
        self._shell.put({"msg_type": "kernel_info_reply", "parent_header": {"msg_id": msg_id}})
        return msg_id

    def get_iopub_msg(self, timeout=None):
        return self._iopub.get(timeout=timeout)

    def get_shell_msg(self, timeout=None):
        return self._shell.get(timeout=timeout)


@pytest.mark.asyncio
async def test_a_synchronous_client_is_waited_for_off_the_event_loop():
    import threading

    client = _SyncClient()

    await wait_for_kernel_iopub(client, 5)

    assert client.ready_thread is not None
    assert client.ready_thread is not threading.main_thread()
