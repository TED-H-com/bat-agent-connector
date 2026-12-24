"""Bounded exchanges with short-lived helper processes."""

import asyncio
import contextlib
import os
import signal

from . import hidden_process

_cleanups = set()
CLEANUP_GRACE_S = 2
CAPTURE_LIMIT = 1024 * 1024
PIPE = asyncio.subprocess.PIPE
DEVNULL = asyncio.subprocess.DEVNULL


@contextlib.asynccontextmanager
async def process_scope(argv, *, stdin=None, stdout=PIPE, stderr=PIPE, cwd=None, env=None, limit=None):
    """Own the local process group and bound cleanup even if a proxy retains a pipe.

    env None inherits this process's environment; limit None keeps asyncio's
    default line limit for the process's output streams.
    """
    platform_args = {"start_new_session": os.name == "posix"}
    if os.name == "nt":
        from .windows_processes import CREATE_SUSPENDED, ProcessTree

        platform_args = {"creationflags": CREATE_SUSPENDED}
    # A child can have spawned before asyncio finishes attaching its pipes.
    # Keep ownership through that gap, even when the caller goes away.
    launch = asyncio.create_task(hidden_process.create_subprocess_exec(
        *argv, stdin=stdin, stdout=stdout, stderr=stderr, cwd=cwd, env=env,
        **platform_args, **({"limit": limit} if limit is not None else {}),
    ))

    async def drain(stream):
        if stream is not None:
            while await stream.read(65536):
                pass

    async def close(proc):
        # The group can outlive its original process, even on a normal exit.
        stopped_group = False
        if os.name == "posix":
            with contextlib.suppress(Exception):
                if proc.returncode is not None:
                    # A number still in use as a process group ID is not given to a new
                    # process: if a process has it now, our group is empty and not ours.
                    try:
                        os.getpgid(proc.pid)
                    except ProcessLookupError:
                        pass
                    else:
                        raise LookupError("group number reused")
                os.killpg(proc.pid, signal.SIGKILL)
                stopped_group = True
        if not stopped_group and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
        try:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            with contextlib.suppress(Exception):
                streams = (proc.stdout, proc.stderr)
                if proc.returncode is None or any(s is not None and not s.at_eof() for s in streams):
                    await asyncio.wait_for(asyncio.gather(
                        proc.wait(), *(drain(s) for s in streams), return_exceptions=True,
                    ), CLEANUP_GRACE_S)
        finally:
            # Process exposes no public close method. Release inherited pipe
            # handles now, before the event loop can close.
            with contextlib.suppress(Exception):
                proc._transport.close()

    try:
        proc = await asyncio.shield(launch)
    except asyncio.CancelledError:
        # Let the launch finish independently if even cleanup times out.
        async def finish():
            with contextlib.suppress(Exception):
                await close(await launch)

        cleanup = asyncio.create_task(finish())
        _cleanups.add(cleanup)
        cleanup.add_done_callback(_cleanups.discard)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(cleanup), CLEANUP_GRACE_S)
        raise
    tree = None
    try:
        if os.name == "nt":
            # No child code runs before assignment. An assignment failure
            # leaves a suspended process that close() can safely reap.
            tree = ProcessTree()
            tree.attach_and_resume(proc)
        yield proc
    finally:
        try:
            if tree is not None:
                tree.close()  # KILL_ON_JOB_CLOSE covers detached pipes too.
        finally:
            await close(proc)


async def exchange(command, *, timeout_s, request=None, content=b"", stdout_limit=CAPTURE_LIMIT,
                   stderr_limit=CAPTURE_LIMIT, discard_stderr_excess=False, stdin=None, cwd=None,
                   header_limit=None, env=None) -> tuple[int, bytes, bytes]:
    """Exchange bytes with argv or finish a process already owned by process_scope.

    None for a stream limit redirects that stream to the null device. An optional
    first line has its own budget, separate from the binary payload that follows.
    env None inherits this process's environment, as in process_scope.
    """
    async def read(stream, limit, *, discard=False, header=None):
        if stream is None:
            return b""
        prefix = b""
        if header is not None:
            prefix = await stream.readline()
            if len(prefix) > header:
                raise ValueError("subprocess header exceeds capture limit")
        output = bytearray()
        while chunk := await stream.read(65536):
            remaining = limit - len(output)
            if len(chunk) > remaining and not discard:
                raise ValueError("subprocess output exceeds capture limit")
            output.extend(chunk[:remaining])
        return prefix + bytes(output)

    async def write(stream):
        # A helper can reply and exit before reading the request or the upload;
        # its reply and exit code decide.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            stream.write(request)
            await stream.drain()
            for offset in range(0, len(content), 65536):
                stream.write(content[offset:offset + 65536])
                await stream.drain()
        stream.close()

    async def run(stack):
        proc = command
        if isinstance(command, (tuple, list)):
            proc = await stack.enter_async_context(process_scope(
                command, stdin=PIPE if request is not None else stdin,
                stdout=PIPE if stdout_limit is not None else DEVNULL,
                stderr=PIPE if stderr_limit is not None else DEVNULL, cwd=cwd, env=env,
            ))
        tasks = [
            asyncio.create_task(read(proc.stdout, stdout_limit, header=header_limit)),
            asyncio.create_task(read(proc.stderr, stderr_limit, discard=discard_stderr_excess)),
        ]
        if request is not None:
            tasks.append(asyncio.create_task(write(proc.stdin)))
        try:
            out, err, *_ = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        await proc.wait()
        return proc.returncode, out, err

    # The deadline covers spawn and I/O. Cleanup gets its own grace so it
    # cannot turn an earlier limit violation into a timeout.
    async with contextlib.AsyncExitStack() as stack:
        return await asyncio.wait_for(run(stack), timeout_s)
