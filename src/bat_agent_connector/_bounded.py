"""Bounded exchanges with short-lived helper processes."""

import asyncio
import contextlib
import os
import signal

from . import hidden_process

CLEANUP_GRACE_S = 2
CAPTURE_LIMIT = 1024 * 1024
PIPE = asyncio.subprocess.PIPE
DEVNULL = asyncio.subprocess.DEVNULL


@contextlib.asynccontextmanager
async def process_scope(argv, *, stdin=None, stdout=PIPE, stderr=PIPE, cwd=None):
    """Own the local process group and bound cleanup even if a proxy retains a pipe."""
    proc = await hidden_process.create_subprocess_exec(
        *argv, stdin=stdin, stdout=stdout, stderr=stderr, cwd=cwd, start_new_session=os.name == "posix"
    )

    async def drain(stream):
        if stream is not None:
            while await stream.read(65536):
                pass

    try:
        yield proc
    finally:
        # The group can outlive its original process, even on a normal exit.
        stopped_group = False
        if os.name == "posix":
            with contextlib.suppress(Exception):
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
                await asyncio.wait_for(asyncio.gather(
                    proc.wait(), drain(proc.stdout), drain(proc.stderr), return_exceptions=True,
                ), CLEANUP_GRACE_S)
        finally:
            # Process exposes no public close method. Release inherited pipe
            # handles now, before the event loop can close.
            with contextlib.suppress(Exception):
                proc._transport.close()


async def exchange(command, *, timeout_s, request=None, content=b"", stdout_limit=CAPTURE_LIMIT,
                   stderr_limit=CAPTURE_LIMIT, discard_stderr_excess=False, stdin=None, cwd=None,
                   header_limit=None) -> tuple[int, bytes, bytes]:
    """Exchange bytes with argv or finish a process already owned by process_scope.

    None for a stream limit redirects that stream to the null device. An optional
    first line has its own budget, separate from the binary payload that follows.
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
        if request is None:
            return
        stream.write(request)
        await stream.drain()
        # A helper can reject an upload after reading just the request.
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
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
                stderr=PIPE if stderr_limit is not None else DEVNULL, cwd=cwd,
            ))
        tasks = [
            asyncio.create_task(read(proc.stdout, stdout_limit, header=header_limit)),
            asyncio.create_task(read(proc.stderr, stderr_limit, discard=discard_stderr_excess)),
            asyncio.create_task(write(proc.stdin)),
        ]
        try:
            out, err, _ = await asyncio.gather(*tasks)
            await proc.wait()
            return proc.returncode, out, err
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    # The deadline covers spawn and I/O. Cleanup gets its own grace so it
    # cannot turn an earlier limit violation into a timeout.
    async with contextlib.AsyncExitStack() as stack:
        return await asyncio.wait_for(run(stack), timeout_s)


async def capture(proc, limit: int = 1024 * 1024) -> tuple[bytes, bytes]:
    async def read(stream):
        if stream is None:
            return b""
        output = bytearray()
        while chunk := await stream.read(min(65536, limit + 1 - len(output))):
            output.extend(chunk)
            if len(output) > limit:
                raise ValueError("subprocess output exceeds capture limit")
        return bytes(output)

    readers = [asyncio.create_task(read(stream)) for stream in (proc.stdout, proc.stderr)]
    try:
        out, err = await asyncio.gather(*readers)
        await proc.wait()
        return out, err
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        async def drain(stream):
            if stream is not None:
                while await stream.read(65536):
                    pass

        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*(drain(stream) for stream in (proc.stdout, proc.stderr))), 1.0
            )
        await proc.wait()
        raise
