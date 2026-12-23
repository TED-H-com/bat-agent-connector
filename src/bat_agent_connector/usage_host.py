"""Read-only usage over the existing configured, pinned SSH host-helper transport."""
from __future__ import annotations

import asyncio
import json
import shlex
from contextlib import suppress
from pathlib import Path

from . import hidden_process
from .usage_adapters import UsageInvalid
from .usage_host_helper import ERRORS, REPLY_BYTES, REQUEST_BYTES, VERSION, validate

CLEANUP_GRACE_S = 2


def helper_source(source):
    # Load the exact shared parser/reader code into an isolated in-memory package.
    # No remote installation, import search, duplicated parser, or file writes.
    modules = ("iso_time", "usage_adapters", "usage_collector", "usage_host_helper")
    code = ("import sys, types\n"
            "if sys.version_info < (3, 10): sys.exit(1)\n"
            "p=types.ModuleType('usage_bundle');p.__path__=[];sys.modules[p.__name__]=p\n")
    for name in modules:
        content = Path(__file__).with_name(name + ".py").read_text(encoding="utf-8")
        code += (f"m=types.ModuleType('usage_bundle.{name}');m.__package__='usage_bundle';"
                 f"sys.modules[m.__name__]=m;exec(compile({content!r},'<usage-helper>','exec'),m.__dict__)\n")
    binding = {"path": str(source.path), "adapter": source.adapter, "session_id": source.session_id}
    return code + f"m.main({binding!r})\n"


class UsageHost:
    def __init__(self, aliases, timeout_s=30):
        self.aliases, self.timeout_s = dict(aliases), timeout_s

    def binding(self, host):
        return self.aliases.get(host)

    def argv(self, source):
        alias = self.binding(source.host)
        if not isinstance(alias, str) or not alias or alias.startswith("-") or any(c.isspace() for c in alias):
            raise UsageInvalid("host_unreachable")
        return ("ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", alias,
                "python3 -I -S -B -c " + shlex.quote(helper_source(source)))

    async def read(self, source, cursor, parser):
        cursor = {k: v for k, v in cursor.items() if k != "coverage_at"}
        request = json.dumps({"version": VERSION, "cursor": cursor, "parser": parser}).encode()
        if len(request) > REQUEST_BYTES:
            raise UsageInvalid("invalid_reply")
        process = None
        try:
            async def bounded(stream, limit, *, discard_excess=False):
                out = bytearray()
                while chunk := await stream.read(65536):
                    remaining = limit - len(out)
                    if len(chunk) > remaining and not discard_excess:
                        raise UsageInvalid("invalid_reply")
                    out.extend(chunk[:remaining])
                return bytes(out)

            async def exchange():
                nonlocal process
                process = await hidden_process.create_subprocess_exec(*self.argv(source), stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                process.stdin.write(request)
                await process.stdin.drain()
                process.stdin.close()
                readers = [asyncio.create_task(bounded(process.stdout, REPLY_BYTES)),
                           asyncio.create_task(bounded(process.stderr, 8192, discard_excess=True))]
                try:
                    out, _ = await asyncio.gather(*readers)
                finally:
                    for reader in readers:
                        reader.cancel()
                    await asyncio.gather(*readers, return_exceptions=True)
                await process.wait()
                if process.returncode:
                    raise UsageInvalid("host_unreachable")
                return out

            try:
                out = await asyncio.wait_for(exchange(), self.timeout_s)
            except BaseException:
                if process is None:
                    raise
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                # asyncio reaps the child independently, but wait() can also wait
                # for EOF on pipes held by a surviving SSH proxy.
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.gather(
                        process.wait(),
                        bounded(process.stdout, 0, discard_excess=True),
                        bounded(process.stderr, 0, discard_excess=True),
                        return_exceptions=True,
                    ), CLEANUP_GRACE_S)
                raise
            try:
                result = json.loads(out)
                if isinstance(result, dict) and set(result) == {"version", "error"}:
                    if type(result["version"]) is int and result["version"] == VERSION and result["error"] in ERRORS:
                        raise UsageInvalid(result["error"])
                    raise ValueError
                return validate(result)
            except UsageInvalid:
                raise
            except (ValueError, TypeError, KeyError, RecursionError):
                raise UsageInvalid("invalid_reply") from None
        except (OSError, asyncio.TimeoutError):
            raise UsageInvalid("host_unreachable") from None
