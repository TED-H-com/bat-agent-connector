"""Restricted SSH byte adapter. It only runs our versioned helper, never caller scripts."""

from __future__ import annotations

import asyncio
import json
import shlex
from pathlib import Path

from ._bounded import PIPE, exchange, process_scope
from .operations import AmbiguousOutcome, OperationError

HELPER = Path(__file__).with_name("artifact_host_helper.py").read_text()
CAPTURE_HELPER = Path(__file__).with_name("artifact_capture_helper.py").read_text()


class ArtifactHost:
    def __init__(self, aliases: dict[str, str], timeout_s=300):
        self.aliases, self.timeout_s = dict(aliases), timeout_s
        self.readiness: dict[str, dict] = {}

    def available(self, host):
        alias = self.aliases.get(host)
        return bool(alias and not alias.startswith("-") and not any(c.isspace() for c in alias))

    def argv(self, host):
        if not self.available(host):
            raise AmbiguousOutcome("no configured artifact SSH alias")
        return ("ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", self.aliases[host],
                "python3 -I -S -B -c " + shlex.quote(HELPER))

    async def call(self, host, request, content=b""):
        async with process_scope(self.argv(host), stdin=PIPE) as process:
            try:
                request_bytes = json.dumps(request, separators=(",", ":")).encode() + b"\n"
                try:
                    code, out, _ = await exchange(
                        process, timeout_s=self.timeout_s, request=request_bytes, content=content,
                        stdout_limit=8192, stderr_limit=8192,
                    )
                except ValueError:
                    raise AmbiguousOutcome("artifact helper response exceeded its limit") from None
                if code:
                    raise AmbiguousOutcome("artifact SSH helper reply was lost")
                result = json.loads(out)
                if not isinstance(result, dict):
                    raise ValueError
                return result
            except (asyncio.TimeoutError, OSError, ValueError) as exc:
                raise AmbiguousOutcome(f"artifact helper outcome is unknown ({type(exc).__name__})") from None

    async def probe(self, host):
        if not self.available(host):
            return {"ok": False, "code": "ARTIFACT_ADAPTER_UNAVAILABLE"}
        try:
            result = await self.call(host, {"mode": "probe"})
        except AmbiguousOutcome:
            result = {"ok": False, "code": "ARTIFACT_ADAPTER_UNAVAILABLE"}
        self.readiness[host] = result
        return result

    def capture_argv(self, host):
        if not self.available(host):
            raise OperationError("ARTIFACT_ADAPTER_UNAVAILABLE", "capture requires a configured SSH alias", 409)
        return ("ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", self.aliases[host],
                "python3 -I -S -B -c " + shlex.quote(CAPTURE_HELPER))

    async def capture(self, host, request):
        """Only the fixed read helper; bounded JSON evidence followed by bounded binary content."""
        async with process_scope(self.capture_argv(host), stdin=PIPE) as process:
            try:
                limit = request["max_file_bytes"] if request["mode"] == "capture" else 0
                code, out, _ = await exchange(
                    process, timeout_s=self.timeout_s,
                    request=json.dumps(request, separators=(",", ":")).encode() + b"\n",
                    header_limit=8192, stdout_limit=limit, stderr_limit=8192,
                )
                line, _, data = out.partition(b"\n")
                result = json.loads(line)
                if code or not isinstance(result, dict):
                    raise ValueError
                return result, data
            except (asyncio.TimeoutError, OSError, ValueError):
                raise AmbiguousOutcome("capture source read did not complete") from None
