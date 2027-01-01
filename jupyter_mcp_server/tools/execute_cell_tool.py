# Copyright (c) 2024- Datalayer, Inc.
#
# BSD 3-Clause License

"""Unified execute cell tool with configurable streaming."""

import asyncio
import inspect
import logging
import time
from pathlib import Path

import nbformat
from mcp.types import ImageContent

from jupyter_mcp_server.hooks import HookEvent, HookRegistry
from jupyter_mcp_server.reactive import analyze, digest_of, ledger
from jupyter_mcp_server.tools._base import BaseTool, ServerMode
from jupyter_mcp_server.utils import (
    KERNEL_TIMEOUT_GRACE_SECONDS,
    cell_execution_client,
    clean_notebook_outputs,
    document_id_from_ws_url,
    emit_execution_progress,
    ensure_execution_completed,
    execute_cell_with_forced_sync,
    execute_via_execution_stack,
    execute_via_execution_stack_http,
    get_current_notebook_context,
    get_jupyter_ydoc,
    interrupt_when_cancelled,
    keep_outputs_so_far,
    loro_room,
    loro_room_notebook,
    read_notebook_file,
    resolve_notebook_connection,
    resolve_notebook_path,
    safe_extract_outputs,
    settle_timed_out_execution,
    run_on_code_sandbox,
    track_pending_execution,
    wait_for_code_sandbox_idle,
    wait_for_execution,
    write_notebook_file,
)
from jupyter_mcp_server.utils import absolutize_under_root
from jupyter_mcp_server.tools.reactive_tool import (
    failed,
    notebook_and_kernel,
    source_text,
)

logger = logging.getLogger(__name__)


def _resolve_target_notebook_context(notebook_manager, notebook_name: str | None = None):
    """Resolve (notebook_path, kernel_id) for an explicit target or the current notebook."""
    if notebook_name is None:
        return get_current_notebook_context(notebook_manager)
    return resolve_notebook_path(notebook_manager, notebook_name)


def _index_of_executed_cell(cells: list, cell_index: int, executed_cell) -> int | None:
    """Where the cell that ran at *cell_index* is now, None when it is gone.

    By its id. A notebook older than nbformat 4.5 has no ids, and one that lacks
    them gets new ones on each read: there, the cell is the one still at
    *cell_index* with the source that ran.
    """
    cell_id = executed_cell.get("id")
    if cell_id:
        for index, cell in enumerate(cells):
            if cell.get("id") == cell_id:
                return index
    if cell_index < len(cells) and cells[cell_index].source == executed_cell.source:
        return cell_index
    return None


class ExecuteCellTool(BaseTool):
    """Execute a cell with configurable timeout and optional streaming progress updates"""

    async def _read_notebook_file(self, notebook_path: str):
        """Read the notebook file, once. This server's own writes are
        synchronous (`write_notebook_file`), so none is half-done while it reads."""
        return read_notebook_file(notebook_path)

    @staticmethod
    async def _kernel_exists(kernel_manager, kernel_id: str | None) -> bool:
        """Return whether kernel_id is currently known by the local kernel manager."""
        if not kernel_id:
            return False
        try:
            kernels = kernel_manager.list_kernels()
            if asyncio.iscoroutine(kernels):
                kernels = await kernels
            return any((kernel.get("id") == kernel_id) for kernel in kernels)
        except Exception as error:
            # Fail open: if we cannot introspect kernel list, keep existing behavior.
            logger.debug(f"Unable to check kernel liveness for '{kernel_id}': {error}")
            return True

    async def _start_and_bind_kernel(
        self,
        kernel_manager,
        notebook_manager,
        notebook_name: str | None = None,
    ) -> str:
        """Start a kernel and rebind it to the target or current notebook in local mode."""
        notebook_path, _ = _resolve_target_notebook_context(notebook_manager, notebook_name)
        kernel_id = await kernel_manager.start_kernel(path=notebook_path)
        await asyncio.sleep(1.0)
        logger.info(f"Kernel {kernel_id} started and initialized")

        if notebook_manager is not None:
            kernel_info = {"id": kernel_id}
            # The context lookup resolves the kernel by notebook name, so a
            # path-keyed entry would leave the replaced binding in place.
            name = notebook_name or notebook_manager.get_current_notebook() or notebook_path
            notebook_manager.add_notebook(
                name=name,
                # The parameter is `code_sandbox` since the rename; what is
                # registered here is still a real Jupyter kernel, which is what
                # JUPYTER_SERVER mode executes on.
                code_sandbox=kernel_info,
                server_url="local",
                path=notebook_path,
            )
        return kernel_id

    async def _write_outputs_to_cell(
        self,
        notebook_path: str,
        cell_index: int,
        outputs: list[str | ImageContent],
        raw_outputs: list[dict] | None = None,
        kernel_execution_count: int | None = None,
        executed_cell=None,
    ):
        """Write execution outputs back to a notebook cell.

        When raw_outputs is given, the kernel's own nbformat-shaped outputs are
        persisted, which keeps each output's real output_type. Without them only
        the formatted strings are available (the timeout path, for example), and
        the output type can only be guessed from the string form.

        When kernel_execution_count is given, it is used as the cell's
        execution_count directly. Without it, the count is re-derived by
        scanning the notebook's other cells, which diverges from the kernel's
        own counter whenever the two disagree (most commonly after a kernel
        restart mid-session).

        When executed_cell is given (the cell as it was read before it ran), the
        outputs go to that cell even if it has another index by now, and nowhere
        if it is gone.
        """

        notebook = read_notebook_file(notebook_path)

        if executed_cell is not None:
            current_index = _index_of_executed_cell(notebook.cells, cell_index, executed_cell)
            if current_index is None:
                logger.warning(
                    f"The cell executed at index {cell_index} is no longer in {notebook_path}, "
                    "its outputs are not written"
                )
                return
            cell_index = current_index

        # Handle negative indices (e.g., -1 for last cell)
        num_cells = len(notebook.cells)
        if cell_index < 0:
            cell_index = num_cells + cell_index

        if cell_index < 0 or cell_index >= num_cells:
            logger.warning(
                f"Cell index {cell_index} out of range (notebook has {num_cells} cells), cannot write outputs"
            )
            return

        cell = notebook.cells[cell_index]
        if cell.cell_type != "code":
            logger.warning(f"Cell {cell_index} is not a code cell, cannot write outputs")
            return

        if raw_outputs:
            # The kernel already reported each output's type: keep it.
            cell.outputs = [nbformat.from_dict(output) for output in raw_outputs]
        else:
            # Only the formatted strings are available, so the type has to be
            # guessed from the string form.
            cell.outputs = []
            for output in outputs:
                if isinstance(output, ImageContent):
                    cell.outputs.append(
                        nbformat.v4.new_output(
                            output_type="display_data",
                            data={output.mime_type: output.data},
                            metadata={},
                        )
                    )
                elif isinstance(output, str):
                    if (
                        output.startswith("[ERROR:")
                        or output.startswith("[TIMEOUT ERROR:")
                        or output.startswith("[PROGRESS:")
                    ):
                        cell.outputs.append(
                            nbformat.v4.new_output(output_type="stream", name="stdout", text=output)
                        )
                    else:
                        cell.outputs.append(
                            nbformat.v4.new_output(
                                output_type="execute_result",
                                data={"text/plain": output},
                                metadata={},
                                execution_count=None,
                            )
                        )

        # Strip kernel-protocol fields that are not part of the nbformat schema
        # (the raw outputs above come straight from the kernel).
        clean_notebook_outputs(notebook)

        # Update execution count. Prefer the kernel's own reported count; it is
        # the authoritative source and can diverge from a file-scan heuristic
        # (e.g. after a kernel restart resets the kernel's counter below the
        # notebook's existing max).
        if kernel_execution_count is not None:
            cell.execution_count = kernel_execution_count
        else:
            max_count = 0
            for c in notebook.cells:
                if c.cell_type == "code" and c.execution_count:
                    max_count = max(max_count, c.execution_count)
            cell.execution_count = max_count + 1

        # An execute_result carries the execution count of the cell that produced it.
        for output in cell.outputs:
            if output.get("output_type") == "execute_result":
                output["execution_count"] = cell.execution_count

        write_notebook_file(notebook_path, notebook)

        logger.info(f"Wrote {len(outputs)} outputs to cell {cell_index} in {notebook_path}")

    async def execute(self, mode: ServerMode, **arguments) -> list[str | ImageContent]:
        """Run the cell (see :meth:`_run`), and write that it ran.

        Every run of a cell passes here, whichever tool asked for it, so this
        is where the reactive ledger learns which cell ran, with which source
        and whether it ended well: that, and the order of the runs, is what
        says later that an output is stale. Two dictionary writes; the
        notebook is not read again and the kernel is not asked.
        """
        self._ran: tuple[str, str] | None = None
        #: Whether the run raised, timed out or was refused; what the ledger
        #: is told, and what a reactive run stops on.
        self.broke = True
        errors = ledger.watch_errors()
        manager = arguments.get("notebook_manager")
        # The notebook is named before the cell runs: another client may
        # activate another one while it does. The kernel is read after, since
        # a run that found it gone bound a new one.
        notebook, _ = notebook_and_kernel(manager, arguments.get("notebook_name"))
        try:
            outputs = await self._run(mode, **arguments)
            self.broke = bool(errors) or failed(outputs)
            return outputs
        finally:
            if self._ran is not None:
                _, kernel = notebook_and_kernel(manager, notebook)
                cell_id, source = self._ran
                digest = digest_of(source)
                ledger.record(
                    notebook,
                    kernel,
                    cell_id,
                    digest,
                    failed=self.broke,
                    defs=analyze(source, digest).defs,
                )

    def _note_cell(self, cell_id, source, cell_index: int) -> None:
        """Remember the cell about to run, for the ledger."""
        self._ran = (str(cell_id or f"index:{cell_index}"), source_text(source))

    async def _run(
        self,
        mode: ServerMode,
        sandbox_server_client=None,
        contents_manager=None,
        kernel_manager=None,
        kernel_spec_manager=None,
        notebook_manager=None,
        serverapp=None,
        # Tool-specific parameters
        cell_index: int = None,
        timeout_seconds: int = 60,
        stream: bool = False,
        progress_interval: int = 5,
        ensure_code_sandbox_alive_fn=None,
        progress_callback=None,
        notebook_name: str | None = None,
        **kwargs,
    ) -> list[str | ImageContent]:
        """Execute a cell with configurable timeout and optional streaming progress updates.

        Args:
            mode: Server mode (MCP_SERVER or JUPYTER_SERVER)
            serverapp: ServerApp instance for JUPYTER_SERVER mode
            kernel_manager: Kernel manager for JUPYTER_SERVER mode
            notebook_manager: Notebook manager for MCP_SERVER mode
            cell_index: Index of the cell to execute (0-based)
            timeout_seconds: Maximum seconds to wait for execution
            stream: Enable streaming progress updates for long-running cells
            progress_interval: Seconds between progress updates (MCP keepalive + stream log)
            ensure_code_sandbox_alive_fn: Function to ensure kernel is alive (MCP_SERVER)
            progress_callback: Optional async callback for MCP progress/keepalive
            notebook_name: Optional explicit notebook identifier to target instead of current

        Returns:
            List of outputs from the executed cell
        """
        if mode == ServerMode.JUPYTER_SERVER:
            # JUPYTER_SERVER mode: Use ExecutionStack with YDoc awareness
            from jupyter_mcp_server.jupyter_extension.context import get_server_context

            context = get_server_context()
            serverapp = context.serverapp

            if serverapp is None:
                raise ValueError("serverapp is required for JUPYTER_SERVER mode")
            if kernel_manager is None:
                raise ValueError("kernel_manager is required for JUPYTER_SERVER mode")

            # Resolve the notebook path (and any bound kernel_id), then convert
            # a relative path to absolute for file and YDoc operations below.
            notebook_path, kernel_id = _resolve_target_notebook_context(
                notebook_manager, notebook_name
            )

            # Resolve to absolute path and enforce containment under root_dir
            if notebook_path and serverapp:
                notebook_path = absolutize_under_root(serverapp, notebook_path)

            # Start or rebind when notebook context has no kernel, or points to
            # a stale/cullled kernel id.
            if kernel_id is None:
                logger.info("No kernel_id available, starting new kernel for execute_cell")
                kernel_id = await self._start_and_bind_kernel(
                    kernel_manager, notebook_manager, notebook_name=notebook_name
                )
            elif not await self._kernel_exists(kernel_manager, kernel_id):
                logger.info(
                    "Kernel %s is not available anymore, starting a replacement for execute_cell",
                    kernel_id,
                )
                kernel_id = await self._start_and_bind_kernel(
                    kernel_manager, notebook_manager, notebook_name=notebook_name
                )

            logger.info(
                f"Executing cell {cell_index} in JUPYTER_SERVER mode (timeout: {timeout_seconds}s)"
            )

            # The shared notebook, when it is open: the Loro room this server
            # hosts, or the Yjs document of jupyter-collaboration. What is
            # read of it is the cell to run, never the notebook.
            shared: tuple | None = None
            if serverapp.web_app.settings.get("nbmodel_loro_service") is not None:
                file_id = notebook_path
                room = loro_room(serverapp, notebook_path)
                if room is not None:
                    room_notebook = loro_room_notebook(serverapp, notebook_path)
                    num_cells = len(room_notebook)
                    if 0 <= cell_index < num_cells:
                        cell = room_notebook[cell_index]
                        shared = (num_cells, cell.get("id"), cell.get("source"), room.id)
                    else:
                        shared = (num_cells, None, None, room.id)
            else:
                # Get file_id from file_id_manager
                file_id_manager = serverapp.web_app.settings.get("file_id_manager")
                if file_id_manager is None:
                    raise RuntimeError("file_id_manager not available in serverapp")

                file_id = file_id_manager.get_id(notebook_path)
                if file_id is None:
                    file_id = file_id_manager.index(notebook_path)

                # Try to get YDoc if notebook is open
                ydoc = await get_jupyter_ydoc(serverapp, file_id)
                if ydoc:
                    num_cells = len(ydoc.ycells)
                    if cell_index < num_cells:
                        shared = (
                            num_cells,
                            ydoc.ycells[cell_index].get("id"),
                            ydoc.ycells[cell_index].get("source"),
                            f"json:notebook:{file_id}",
                        )
                    else:
                        shared = (num_cells, None, None, f"json:notebook:{file_id}")

            if shared is not None:
                # Notebook is open - use the shared document and RTC
                logger.info(f"Notebook {file_id} is open, using RTC mode")

                num_cells, cell_id, cell_source, document_id = shared
                if cell_index >= num_cells or cell_id is None:
                    raise ValueError(
                        f"Cell index {cell_index} out of range (notebook has {num_cells} cells)"
                    )

                if isinstance(cell_source, str):
                    code_to_execute = cell_source
                else:
                    code_to_execute = cell_source.to_py()

                self._note_cell(cell_id, code_to_execute, cell_index)
                if not code_to_execute or not code_to_execute.strip():
                    return []


                # Execute with RTC metadata - outputs will sync automatically
                try:
                    outputs = await execute_via_execution_stack(
                        serverapp=serverapp,
                        kernel_id=kernel_id,
                        code=code_to_execute,
                        document_id=document_id,
                        cell_id=cell_id,
                        timeout=timeout_seconds,
                        progress_callback=progress_callback,
                        progress_interval=progress_interval,
                    )
                except Exception as error:
                    error_text = str(error).lower()
                    if "kernel" in error_text and "not found" in error_text:
                        logger.warning(
                            "Kernel %s disappeared during execute_cell; starting replacement and retrying once",
                            kernel_id,
                        )
                        kernel_id = await self._start_and_bind_kernel(
                            kernel_manager,
                            notebook_manager,
                            notebook_name=notebook_name,
                        )
                        outputs = await execute_via_execution_stack(
                            serverapp=serverapp,
                            kernel_id=kernel_id,
                            code=code_to_execute,
                            document_id=document_id,
                            cell_id=cell_id,
                            timeout=timeout_seconds,
                            progress_callback=progress_callback,
                            progress_interval=progress_interval,
                        )
                    else:
                        raise

                return outputs
            else:
                # Notebook not open - use file-based approach
                logger.info(f"Notebook {file_id} not open, using file mode")

                notebook = await self._read_notebook_file(notebook_path)

                num_cells = len(notebook.cells)
                if cell_index >= num_cells:
                    raise ValueError(
                        f"Cell index {cell_index} out of range (notebook has {num_cells} cells)"
                    )

                cell = notebook.cells[cell_index]
                if cell.cell_type != "code":
                    raise ValueError(f"Cell {cell_index} is not a code cell")

                code_to_execute = cell.source
                self._note_cell(cell.get("id"), code_to_execute, cell_index)
                if not code_to_execute.strip():
                    return []

                # Execute without RTC metadata
                raw_outputs: list[dict] = []
                execution_count_out: list[int] = []
                try:
                    outputs = await execute_via_execution_stack(
                        serverapp=serverapp,
                        kernel_id=kernel_id,
                        code=code_to_execute,
                        timeout=timeout_seconds,
                        raw_outputs=raw_outputs,
                        execution_count_out=execution_count_out,
                        progress_callback=progress_callback,
                        progress_interval=progress_interval,
                    )
                except Exception as error:
                    error_text = str(error).lower()
                    if "kernel" in error_text and "not found" in error_text:
                        logger.warning(
                            "Kernel %s disappeared during execute_cell; starting replacement and retrying once",
                            kernel_id,
                        )
                        kernel_id = await self._start_and_bind_kernel(
                            kernel_manager,
                            notebook_manager,
                            notebook_name=notebook_name,
                        )
                        raw_outputs = []
                        execution_count_out = []
                        outputs = await execute_via_execution_stack(
                            serverapp=serverapp,
                            kernel_id=kernel_id,
                            code=code_to_execute,
                            timeout=timeout_seconds,
                            raw_outputs=raw_outputs,
                            execution_count_out=execution_count_out,
                            progress_callback=progress_callback,
                            progress_interval=progress_interval,
                        )
                    else:
                        raise

                # Write outputs back to file
                await self._write_outputs_to_cell(
                    notebook_path,
                    cell_index,
                    outputs,
                    raw_outputs=raw_outputs,
                    kernel_execution_count=execution_count_out[0] if execution_count_out else None,
                    executed_cell=cell,
                )

                return outputs

        elif mode == ServerMode.MCP_SERVER:
            if notebook_name is not None and (
                notebook_manager is None or notebook_name not in notebook_manager
            ):
                raise ValueError(f"Notebook '{notebook_name}' is not connected.")

            if (
                notebook_name is not None
                and callable(ensure_code_sandbox_alive_fn)
                and len(inspect.signature(ensure_code_sandbox_alive_fn).parameters) > 0
            ):
                kernel = ensure_code_sandbox_alive_fn(notebook_name)
            elif (
                notebook_name is not None
                and notebook_manager is not None
                and hasattr(notebook_manager, "get_code_sandbox")
                and notebook_manager.get_code_sandbox(notebook_name) is not None
            ):
                kernel = notebook_manager.get_code_sandbox(notebook_name)
            else:
                kernel = ensure_code_sandbox_alive_fn()
            await wait_for_code_sandbox_idle(kernel, max_wait_seconds=30)
            target_nb = (
                notebook_name
                or (notebook_manager.get_current_notebook() if notebook_manager else None)
                or "default"
            )
            kid = (
                notebook_manager.get_code_sandbox_id(target_nb)
                if notebook_manager and hasattr(notebook_manager, "get_code_sandbox_id")
                else ""
            ) or ""

            async with resolve_notebook_connection(notebook_manager, notebook_name) as notebook:
                num_cells = len(notebook)
                if cell_index >= num_cells:
                    raise ValueError(
                        f"Cell index {cell_index} out of range (notebook has {num_cells} cells)"
                    )

                cell_source = str(notebook[cell_index].get("source", ""))
                self._note_cell(notebook[cell_index].get("id"), cell_source, cell_index)

                # Execution through the runtime's own /execute route: the
                # runtime runs the cell and writes its outputs into the
                # collaborative document server-side, so a run's outputs survive
                # the loss of this worker. Turned on with execute_via_http, for
                # the variants that have the route (the default jupyter-server
                # runtime). **No fallback**: once it is on for such a variant,
                # this is *the* execution path — the run does not quietly revert
                # to the worker-driven WebSocket path. A run that cannot be
                # routed (the document or cell id does not resolve) is a loud
                # error to fix, not a silent downgrade that hides it. The HTTP
                # driver fires its own BEFORE/AFTER_EXECUTE, so this branches
                # before the hook below to avoid firing it twice.
                from jupyter_mcp_server.config import get_config  # noqa: PLC0415

                _config = get_config()
                if _config.execute_via_http and not _config.uses_sandbox_variant():
                    http_cell_id = notebook[cell_index].get("id")
                    # Only a real websocket URL carries the RTC room id; the
                    # notebook *path* is never parsed for it (that would make a
                    # bogus `json:notebook:<path>` room and write outputs
                    # nowhere).
                    # A Loro room says its id itself, and that id is the
                    # document id the runtime resolves.
                    http_document_id = getattr(notebook, "room_id", None)
                    if not http_document_id:
                        ws_url = getattr(notebook, "ws_url", None) or getattr(
                            notebook, "_ws_url", None
                        )
                        http_document_id = document_id_from_ws_url(ws_url)
                    if not http_document_id or not http_cell_id:
                        raise ValueError(
                            "execute_via_http is on, but the runtime /execute route cannot be "
                            f"used for cell {cell_index}: "
                            f"{'the notebook document id did not resolve from its room (missing or malformed)' if not http_document_id else 'the cell has no id'}. "
                            "The runtime writes outputs into the document server-side and needs "
                            "both ids to do so; there is no WebSocket fallback by design, so this "
                            "is raised rather than run without the server-side output durability "
                            "this path exists for."
                        )
                    from jupyter_mcp_server.server_context import (  # noqa: PLC0415
                        ServerContext,
                    )

                    auth_headers = ServerContext.get_instance().code_sandbox_auth_headers
                    logger.info(
                        f"Executing cell {cell_index} through the runtime's /execute route "
                        f"(document {http_document_id}, cell {http_cell_id}, timeout: {timeout_seconds}s)"
                    )
                    return await execute_via_execution_stack_http(
                        server_url=_config.code_sandbox_url,
                        token=None if auth_headers else _config.resolved_code_sandbox_token(),
                        auth_headers=auth_headers or None,
                        kernel_id=kid,
                        code=cell_source,
                        document_id=http_document_id,
                        cell_id=http_cell_id,
                        timeout=timeout_seconds,
                        logger=logger,
                        progress_callback=progress_callback,
                        progress_interval=progress_interval,
                    )

                hooks = HookRegistry.get_instance()
                hook_ctx = await hooks.fire(
                    HookEvent.BEFORE_EXECUTE,
                    code=cell_source,
                    kernel_id=kid,
                    metadata={},
                )

                if stream:
                    # Streaming mode: Real-time monitoring with progress updates
                    logger.info(
                        f"Executing cell {cell_index} in streaming mode (timeout: {timeout_seconds}s, interval: {progress_interval}s)"
                    )

                    # Progress travels via the callback. Only failures should
                    # accompany the final snapshot of the cell's outputs.
                    diagnostics: list[str] = []

                    # Start execution in background, on the client that streams
                    # outputs into the notebook as they come (see
                    # cell_execution_client). Its output-hook messages and reply
                    # envelopes are Jupyter-shaped, so the notebook model
                    # consumes them as-is. Interrupts go to the same client;
                    # tracking stays on the sandbox.
                    runner = cell_execution_client(kernel)
                    execution_task = asyncio.create_task(
                        asyncio.to_thread(
                            run_on_code_sandbox,
                            kernel,
                            notebook.execute_cell,
                            cell_index,
                            runner,
                            timeout=timeout_seconds + KERNEL_TIMEOUT_GRACE_SECONDS,
                        )
                    )
                    track_pending_execution(kernel, execution_task)

                    # perf_counter: high-res and monotonic. time.time() on Windows
                    # (esp. older CPython) can return the same value twice, so
                    # elapsed stays 0 and ``elapsed > 0`` misses an immediate
                    # timeout; the 1s poll then lets a short cell finish as
                    # COMPLETED instead of TIMEOUT (CI: windows-latest, 3.10).
                    start_time = time.perf_counter()
                    last_output_count = 0
                    last_progress_emit = 0.0
                    timed_out = False

                    # This is the streaming loop, the mode for long-running
                    # cells and so the one most likely to be cancelled: it
                    # says how to stop the cell.
                    interrupt_when_cancelled(runner)

                    # Monitor progress
                    while not execution_task.done():
                        elapsed = time.perf_counter() - start_time

                        # >= so timeout_seconds=0 means immediate timeout even
                        # when elapsed is still 0.0 on a coarse clock tick.
                        if elapsed >= timeout_seconds:
                            timed_out = True
                            diagnostics.append(
                                f"[TIMEOUT at {elapsed:.1f}s: Interrupting execution]"
                            )
                            try:
                                runner.interrupt()
                            except Exception as e:
                                logger.debug("Could not interrupt the kernel: %s", e)
                            # Do not cancel execution_task: see settle_timed_out_execution.
                            break

                        # Keep partial outputs available to readers of the task.
                        try:
                            current_outputs = notebook[cell_index].get("outputs", [])
                            if len(current_outputs) > last_output_count:
                                last_output_count = len(current_outputs)
                                await keep_outputs_so_far(current_outputs)

                        except Exception as e:
                            logger.debug("Could not check interim cell outputs: %s", e)

                        # Progress update (tool log + MCP keepalive). Use wall-clock
                        # gating so we emit once per interval, not on every poll
                        # where int(elapsed) % interval happens to be 0.
                        if (
                            progress_interval > 0
                            and elapsed > 0
                            and (elapsed - last_progress_emit) >= progress_interval
                        ):
                            last_progress_emit = elapsed
                            await emit_execution_progress(
                                progress_callback,
                                elapsed=elapsed,
                                timeout_seconds=timeout_seconds,
                                output_count=last_output_count,
                            )

                        # Do not sleep past the remaining timeout budget (short
                        # timeouts used to wait a full second before re-check).
                        remaining = timeout_seconds - elapsed
                        await wait_for_execution(execution_task, min(1.0, remaining))

                    # Wait for the execution to settle before snapshotting. On
                    # timeout the task is not cancelled (see
                    # settle_timed_out_execution), so awaiting it directly would
                    # block for the full cell.
                    if timed_out:
                        await settle_timed_out_execution(execution_task)
                    else:
                        try:
                            ensure_execution_completed(await execution_task)
                        except Exception as e:
                            diagnostics.append(f"[ERROR: {e}]")

                    # Same extraction as the non-streaming path, so streaming
                    # does not change the outputs a client receives.
                    try:
                        outputs = safe_extract_outputs(notebook[cell_index].get("outputs", []))
                    except Exception as e:
                        outputs = []
                        diagnostics.append(f"[ERROR reading outputs: {e}]")

                    result = outputs + diagnostics
                    await hooks.fire(
                        HookEvent.AFTER_EXECUTE,
                        code=cell_source,
                        kernel_id=kid,
                        metadata={},
                        outputs=result,
                        error=None,
                        context=hook_ctx,
                    )
                    return result

                else:
                    # Non-streaming mode: Use forced synchronization
                    logger.info(
                        f"Starting execution of cell {cell_index} with {timeout_seconds}s timeout"
                    )

                    try:
                        # Use the forced sync function
                        await execute_cell_with_forced_sync(
                            notebook,
                            cell_index,
                            kernel,
                            timeout_seconds,
                            progress_callback=progress_callback,
                            progress_interval=progress_interval,
                        )

                        # Get final outputs
                        outputs = notebook[cell_index].get("outputs", [])
                        result = safe_extract_outputs(outputs)

                        logger.info(
                            f"Cell {cell_index} completed successfully with {len(result)} outputs"
                        )
                        await hooks.fire(
                            HookEvent.AFTER_EXECUTE,
                            code=cell_source,
                            kernel_id=kid,
                            metadata={},
                            outputs=result,
                            error=None,
                            context=hook_ctx,
                        )
                        return result

                    except asyncio.TimeoutError as e:
                        logger.error(f"Cell {cell_index} execution timed out: {e}")
                        # execute_cell_with_forced_sync already interrupted the
                        # kernel and awaited the settle window before raising.
                        # Repeating either here interrupts the kernel twice and
                        # doubles the time the tool call takes to return.

                        # Return partial outputs if available
                        try:
                            outputs = notebook[cell_index].get("outputs", [])
                            partial_outputs = safe_extract_outputs(outputs)
                            partial_outputs.append(
                                f"[TIMEOUT ERROR: Execution exceeded {timeout_seconds} seconds]"
                            )
                            await hooks.fire(
                                HookEvent.AFTER_EXECUTE,
                                code=cell_source,
                                kernel_id=kid,
                                metadata={},
                                outputs=partial_outputs,
                                error=e,
                                context=hook_ctx,
                            )
                            return partial_outputs
                        except Exception:
                            pass

                        timeout_result = [
                            f"[TIMEOUT ERROR: Cell execution exceeded {timeout_seconds} seconds and was interrupted]"
                        ]
                        await hooks.fire(
                            HookEvent.AFTER_EXECUTE,
                            code=cell_source,
                            kernel_id=kid,
                            metadata={},
                            outputs=timeout_result,
                            error=e,
                            context=hook_ctx,
                        )
                        return timeout_result

                    except Exception as e:
                        logger.error(f"Error executing cell {cell_index}: {e}")
                        await hooks.fire(
                            HookEvent.AFTER_EXECUTE,
                            code=cell_source,
                            kernel_id=kid,
                            metadata={},
                            outputs=[],
                            error=e,
                            context=hook_ctx,
                        )
                        raise
        else:
            raise ValueError(f"Invalid mode: {mode}")
