"""Core async client for BAT's remote protocol (bat-remote/v2).

* TLS with a pinned SHA-256 certificate fingerprint (CA/hostname checks are
  replaced by the pin; a mismatch aborts before any token is sent).
* v2 auth frame with a stable deviceId.
* Request/response correlation, per-channel timeouts, a background reader that
  always drains the socket (the server revokes clients with 256 queued frames),
  bounded per-subscriber event queues (drop-oldest), reconnect with backoff.
* Channel allowlist enforced here, before a frame is written.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import random
import ssl
import time
import zlib
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from . import PROTOCOL, __version__, bac
from .channels import check_allowed, is_write, timeout_for
from .config import HostConfig
from .connection_sources import profile_source
from .errlog import log_error
from .errors import (
    AuthError,
    BacInvalidReply,
    BacOutcomeUnknown,
    BacReplyError,
    BacUnavailable,
    BatError,
    ChannelNotAllowed,
    ConnectionLost,
    FingerprintMismatch,
    InvokeError,
    InvokeTimeout,
    ProfileOutOfStep,
)
from .local_host import shared_host_url
from .redact import redact
from .resource_policy import WriteGrant, check_grant
from .safety import FrameReport, settle_frame

log = logging.getLogger("bat_agent_connector.client")


def _record_invoke_error(channel: str, msg: object, reason: str = "failed") -> None:
    session = channel.startswith(("claude:", "codex:"))
    component = "bat-session" if session else "bat-connector"
    prefix = "session" if session else "connector"
    operation = "resume" if session and "resume" in channel else "invoke"
    log_error(component, f"{prefix}.{operation}.{reason}", msg)

GZIP_MAGIC = b"BATGZIP1\0"
DEFAULT_MAX_FRAME = 48 * 1024 * 1024
BUSY_TEXT = "Remote server is busy"


async def _wait_with_timeout(awaitable, timeout):
    """Keep caller cancellation even when a reply arrives in the same loop turn.

    Python 3.10's wait_for can return an already completed child after the caller
    was cancelled (CPython #86296). That can leave a disconnected observation
    running for its full wait period. asyncio.wait preserves that cancellation.
    """
    future = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({future}, timeout=timeout)
        if not done:
            raise asyncio.TimeoutError
        return future.result()
    finally:
        if not future.done():
            future.cancel()
        await asyncio.gather(future, return_exceptions=True)


def cert_fingerprint(der: bytes) -> str:
    return hashlib.sha256(der).hexdigest().upper()


@dataclass(eq=False)
class EventSubscription:
    """Bounded queue of events. The reader never blocks on it: when full the oldest event is dropped."""

    predicate: Callable[[dict], bool] | None = None
    maxsize: int = 512
    queue: deque = field(default_factory=deque)
    dropped: int = 0
    _signal: asyncio.Event = field(default_factory=asyncio.Event)

    _closed: ConnectionLost | None = None

    def close(self, error: ConnectionLost) -> None:
        self._closed = error
        self._signal.set()

    def reopen(self) -> None:
        """Resume events after the consumer has observed a connection closure."""
        self._closed = None

    def offer(self, ev: dict) -> None:
        if self.predicate and not self.predicate(ev):
            return
        if len(self.queue) >= self.maxsize:
            self.queue.popleft()
            self.dropped += 1
        self.queue.append(ev)
        self._signal.set()

    async def get(self, timeout: float | None = None) -> dict | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.queue:
            if self._closed is not None:
                raise self._closed
            self._signal.clear()
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return None
            try:
                await _wait_with_timeout(self._signal.wait(), remaining)
            except asyncio.TimeoutError:
                return None
        return self.queue.popleft()


def event_session_id(ev: dict) -> str | None:
    p = ev.get("params")
    if isinstance(p, dict) and isinstance(p.get("sessionId"), str):
        return p["sessionId"]
    args = ev.get("args")
    if isinstance(args, list) and args:
        a0 = args[0]
        if isinstance(a0, str):
            return a0
        if isinstance(a0, dict) and isinstance(a0.get("sessionId"), str):
            return a0["sessionId"]
    return None


# Ids the wire may carry. PROTOCOL §5 documents none of these on agent:error;
# they are kept only when that event's params actually include them.
_AGENT_ERROR_ID_KEYS = ("clientMessageId", "messageId", "turnId")


def _agent_error_record(host: str, obj: dict) -> dict:
    """Record an agent:error without inventing a turn id.

    The stored event is channel, sessionId, receive time, and the registry
    generation observed at that moment. clientMessageId, messageId, and turnId
    are copied only when the params contain a non-empty string. A missing
    session or generation is left missing so a later reader cannot treat the
    event as attributed.
    """
    record: dict[str, Any] = {
        "channel": "agent:error",
        "sessionId": event_session_id(obj),
        "at": time.time(),
    }
    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
    for key in _AGENT_ERROR_ID_KEYS:
        value = params.get(key)
        if isinstance(value, str) and value:
            record[key] = value
    session_id = record["sessionId"]
    if isinstance(session_id, str) and session_id:
        from . import registry as registry_mod

        entry = registry_mod.get(host, session_id)
        if isinstance(entry, dict):
            inc = entry.get("controller_incarnation")
            created_at = entry.get("created_at")
            if inc is not None and created_at is not None and str(inc) and str(created_at):
                record["source_generation"] = f"{inc}:{created_at}"
    return record


async def _retry_pause(delay_s: float) -> None:
    """Pause between this client's own retries. Tests replace only this function."""
    await asyncio.sleep(delay_s)


class ReconnectBackoff:
    """Full jitter; short successful connections do not erase failure history."""

    def __init__(self, *, rng=random.uniform, clock=time.monotonic, stable_s=60.0):
        self.rng, self.clock, self.stable_s = rng, clock, stable_s
        self.failures = 0
        self.connected_at = None

    def connected(self):
        self.connected_at = self.clock()

    def disconnected(self):
        if self.connected_at is not None and self.clock() - self.connected_at >= self.stable_s:
            self.failures = 0
        self.connected_at = None

    def next_delay(self):
        self.disconnected()
        ceiling = min(60.0, 2.0 ** min(self.failures, 6))
        self.failures += 1
        return self.rng(0.0, ceiling)


class BatClient:
    def __init__(
        self,
        host: HostConfig,
        *,
        device_id: str,
        client_label: str = "BAT Agent Connector",
        allow_writes: bool | None = None,
        allow_orchestrate: bool | None = None,
        max_frame: int = DEFAULT_MAX_FRAME,
        connect_timeout: float | None = None,
        max_concurrency: int = 16,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self.allow_writes = host.writes if allow_writes is None else (allow_writes and host.writes)
        orch = host.orchestrate if allow_orchestrate is None else (allow_orchestrate and host.orchestrate)
        self.allow_orchestrate = bool(orch and self.allow_writes)
        self._device_id = device_id
        self._label = client_label
        self._max_frame = max_frame
        self._connect_timeout = host.connect_timeout_s if connect_timeout is None else connect_timeout
        self._clock = clock
        self._backoff = ReconnectBackoff(clock=clock)
        self._disconnected_at: float | None = None  # when this client lost a connection it has not replaced yet
        self._ws: ClientConnection | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._subs: set[EventSubscription] = set()
        self._ids = itertools.count(1)
        self._conn_lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(max_concurrency)
        self.auth_info: dict[str, Any] = {}
        self.bac: bac.BacState | None = None
        self._bac_host_id: str | None = None
        self.connect_ms: float | None = None
        self.auth_ms: float | None = None
        self.last_used = time.monotonic()
        self.events_seen = 0
        self.recent_events: deque = deque(maxlen=256)
        self.closed_reason: str | None = None

    # ------------------------------------------------------------------ connect
    @property
    def connected(self) -> bool:
        return self._ws is not None and self._reader is not None and not self._reader.done()

    def _ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        # The BAT host uses a self-signed certificate; trust comes from the pin below.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    async def connect(self) -> None:
        async with self._conn_lock:
            if self.connected:
                return
            try:
                await self._connect_locked()
            except (BatError, OSError, asyncio.TimeoutError) as exc:
                code = "connector.auth.failed" if isinstance(exc, AuthError) else "connector.connect.failed"
                log_error("bat-connector", code, exc)
                raise
            self._disconnected_at = None
            self._backoff.connected()

    async def reconnect(self, within_s: float | None = None) -> None:
        """Restore a lost connection for a caller that waits on this host.

        connect() makes one attempt, so that a request to a host that is down fails
        quickly. A waiting caller instead retries a failed transport with jittered
        backoff until the host's reconnect grace has passed since the loss, or until
        its own remaining time (within_s) has passed if that is sooner. The lock is
        not held between attempts, so other callers keep their quick answer. A refusal
        by the profile check is final for this call and is raised at once; the next
        call checks again.
        """
        now = self._clock()
        until = (now if self._disconnected_at is None else self._disconnected_at) + self.host.reconnect_grace_s
        if within_s is not None:
            until = min(until, now + within_s)
        while True:
            try:
                await self.connect()
                return
            except ProfileOutOfStep:
                raise
            except ConnectionLost:
                remaining = until - self._clock()
                if remaining <= 0:
                    raise
                await _retry_pause(min(self._backoff.next_delay(), remaining))

    async def _connect_locked(self) -> None:
        if self.host.follow_profile:
            # Dial only the route from the same read that checked the accepted pin.
            source = profile_source(self.host)
            if source is None or source.state or not source.url:
                raise ProfileOutOfStep(self.host.name, source.state if source and source.state else "PROFILE_MISSING")
            url = source.url
        else:
            url = shared_host_url(self.host) or self.host.url
        token = self.host.resolve_token()
        t0 = time.monotonic()
        try:
            ws = await connect(
                url,
                ssl=self._ssl_context(),
                open_timeout=self._connect_timeout,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=3,
                max_size=self._max_frame,
                max_queue=64,
                compression=None,
                proxy=None,
                user_agent_header=f"bat-agent-connector/{__version__}",
            )
        except (OSError, InvalidHandshake, asyncio.TimeoutError) as e:
            raise ConnectionLost(
                f"{self.host.name}: connect failed: {redact(type(e).__name__)}: {redact(e)}"
            ) from None
        self._ws = ws
        try:
            self.connect_ms = (time.monotonic() - t0) * 1000
            sslobj = ws.transport.get_extra_info("ssl_object")
            der = sslobj.getpeercert(binary_form=True) if sslobj else None
            if not der or cert_fingerprint(der) != self.host.fingerprint:
                raise FingerprintMismatch(
                    f"{self.host.name}: TLS certificate fingerprint does not match the pinned value; refusing to authenticate"
                )
            t1 = time.monotonic()
            auth = {
                "type": "auth",
                "id": "auth-1",
                "token": token,
                "protocols": [PROTOCOL],
                "compression": ["none"],
                "clientInfo": {
                    "appName": "bat-agent-connector",
                    "appVersion": __version__,
                    "label": self._label,
                    "deviceId": self._device_id,
                    "platform": "linux",
                },
            }
            try:
                await ws.send(json.dumps(auth))
                deadline = time.monotonic() + self._connect_timeout
                reply = None
                while time.monotonic() < deadline:
                    raw = await _wait_with_timeout(ws.recv(), max(0.1, deadline - time.monotonic()))
                    obj = self._decode(raw)
                    if obj and obj.get("type") == "auth-result":
                        reply = obj
                        break
            except (ConnectionClosed, asyncio.TimeoutError) as e:
                # The host answers a refused credential explicitly. Silence is a transport failure.
                raise ConnectionLost(f"{self.host.name}: no auth-result ({type(e).__name__})") from None
            if not reply:
                raise ConnectionLost(f"{self.host.name}: no auth-result")
            if reply.get("result") is not True:
                err = reply.get("error") or "no auth-result"
                raise AuthError(f"{self.host.name}: auth failed: {redact(err)}")
            if reply.get("protocol") != PROTOCOL:
                raise AuthError(f"{self.host.name}: server negotiated {reply.get('protocol')!r}, need {PROTOCOL}")
            self.auth_ms = (time.monotonic() - t1) * 1000
            self.auth_info = {
                k: reply.get(k) for k in ("protocol", "serverVersion", "capabilities", "compression")
            }
            self.closed_reason = None
            self._reader = asyncio.create_task(self._read_loop(ws), name=f"bat-reader-{self.host.name}")
            advertised = bac.advertisement_status(self.auth_info["capabilities"])
            if advertised == "supported":
                try:
                    reply = await self._roundtrip(
                        bac.hello_request(self._bac_host_id), min(self._connect_timeout, 10.0)
                    )
                    state = bac.hello_state(reply, self._bac_host_id)
                except InvokeTimeout:
                    state = bac.BacState("unavailable", reason="hello_timeout")
                if not self.connected:
                    raise ConnectionLost(f"{self.host.name}: connection closed during BAC hello")
                self.bac = state
                if state.status == "negotiated" and self._bac_host_id is None:
                    self._bac_host_id = state.host_id
                elif state.status == "unavailable":
                    code = ("connector.bac.host_mismatch" if state.reason == "HOST_MISMATCH"
                            else "connector.bac.hello_unavailable")
                    context = {"reason": state.reason}
                    if state.storage_reason is not None:
                        context["storage_reason"] = state.storage_reason
                    log_error("bat-connector", code, "BAC hello unavailable", level="warn",
                              context=context)
            else:
                reason = "not_advertised" if advertised == "absent" else "unsupported_advertisement"
                self.bac = bac.BacState(advertised, reason=reason)
        except BaseException:
            await self.close()
            raise

    def _decode(self, raw: str | bytes) -> dict | None:
        try:
            if isinstance(raw, bytes):
                if raw.startswith(GZIP_MAGIC):
                    data = bytearray()
                    compressed = raw[len(GZIP_MAGIC) :]
                    while compressed:
                        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        data.extend(decoder.decompress(compressed, self._max_frame + 1 - len(data)))
                        if len(data) > self._max_frame or not decoder.eof:
                            return None
                        compressed = decoder.unused_data.lstrip(b"\0")
                    raw = data
                raw = raw.decode("utf-8", "replace")
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except (ValueError, OSError, EOFError, zlib.error):
            return None

    async def _read_loop(self, ws: ClientConnection) -> None:
        reason = "closed"
        try:
            async for raw in ws:
                obj = self._decode(raw)
                if obj is None:
                    continue
                t = obj.get("type")
                if t == "event":
                    self.events_seen += 1
                    ch = obj.get("channel")
                    if ch == "agent:error":
                        self.recent_events.append(_agent_error_record(self.host.name, obj))
                    elif ch in (
                        "agent:turn-end",
                        "agent:ask-user",
                        "agent:permission-request",
                        "agent:result",
                    ):
                        self.recent_events.append(
                            {"channel": ch, "sessionId": event_session_id(obj), "at": time.time()}
                        )
                    for sub in list(self._subs):
                        sub.offer(obj)
                    continue
                mid = obj.get("id")
                fut = self._pending.pop(mid, None) if isinstance(mid, str) else None
                if fut and not fut.done():
                    fut.set_result(obj)
        except ConnectionClosed as e:
            reason = f"connection closed ({e.rcvd.code if e.rcvd else 'no close frame'})"
            log_error("bat-connector", "connector.connection.lost", reason, level="warn")
        except Exception as e:  # pragma: no cover - defensive
            reason = f"reader error: {type(e).__name__}"
            log_error("bat-connector", "connector.reader.failed", e)
        finally:
            if self._ws is ws:
                self.bac = None
            self.closed_reason = reason
            err = ConnectionLost(f"{self.host.name}: {reason}")
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            self._backoff.disconnected()
            if self._disconnected_at is None:
                self._disconnected_at = self._clock()
            for sub in list(self._subs):
                sub.close(err)

    async def close(self) -> None:
        self.bac = None
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                ws.transport.abort()
            except BaseException:
                ws.transport.abort()
                raise
        if self._reader is not None:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await _wait_with_timeout(self._reader, 3)
            self._reader = None

    async def __aenter__(self) -> BatClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ requests
    async def _roundtrip(self, frame: dict, timeout: float,
                         on_transport: Callable[[], None] | None = None) -> dict:
        if not self.connected:
            raise ConnectionLost(f"{self.host.name}: not connected")
        mid = frame["id"]
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            assert self._ws is not None
            encoded = json.dumps(frame)
            if on_transport:
                on_transport()  # No await between this durable fence and handing the frame to websocket send.
            await self._ws.send(encoded)
            return await _wait_with_timeout(fut, timeout)
        except asyncio.TimeoutError:
            channel = str(frame.get("channel", ""))
            _record_invoke_error(channel, "invoke timed out", "timeout")
            raise InvokeTimeout(
                f"{self.host.name}: {frame.get('channel', frame['type'])} timed out after {timeout:.0f}s"
            ) from None
        except ConnectionClosed:
            raise ConnectionLost(f"{self.host.name}: connection closed") from None
        finally:
            self._pending.pop(mid, None)

    def _default_timeout(self, canonical: str) -> float:
        return max(timeout_for(canonical), self.host.invoke_timeout_s or 0.0)

    async def ping(self, timeout: float = 10.0) -> float:
        await self.connect()
        t = time.monotonic()
        await self._roundtrip({"type": "ping", "id": f"p{next(self._ids)}"}, timeout)
        self.last_used = time.monotonic()
        return (time.monotonic() - t) * 1000

    async def guard_read(self, channel: str, params: dict) -> Any:
        """Read BAT identity while an outer write holds the client semaphore.

        This intentionally skips connect, retries, and semaphore acquisition;
        the outer guarded invoke already owns the connection and semaphore.
        """
        if channel not in {"claude:get-session-meta", "claude:get-session-state", "claude:get-worktree-status", "claude:get-pm-runtime", "claude:sync-session", "worktree:status", "git:getRoot", "git:log", "git:branch", "workspace:load"}:
            raise ChannelNotAllowed("guard read channel is not an identity read")
        canonical = check_allowed(channel, allow_writes=False, allow_orchestrate=False)
        frame = {"type": "invoke", "id": f"batc-{next(self._ids)}",
                 "channel": canonical, "params": params}
        reply = await self._roundtrip(frame, self._default_timeout(canonical))
        if reply.get("type") == "invoke-error":
            _record_invoke_error(canonical, reply.get('error'))
            raise InvokeError(f"{self.host.name}: {canonical}: {redact(reply.get('error'))}")
        if canonical == "claude:get-session-meta" and (reply.get("type") != "invoke-result" or "result" not in reply):
            raise InvokeError("session metadata reply does not prove presence or absence")
        return reply.get("result")

    async def invoke(self, channel: str, params: dict | None = None, *, timeout: float | None = None,
                     retry_on_disconnect: bool = False,
                     before_send: Callable[[], None] | None = None,
                     before_frame: Callable[[], Awaitable[None]] | None = None,
                     frame_guard: Callable[[dict], None] | None = None,
                     on_transport: Callable[[], None] | None = None,
                     grant: WriteGrant | None = None) -> Any:
        """Invoke an allow-listed channel. Raises ChannelNotAllowed before sending anything otherwise.

        Write channels also need a resource policy grant for this host, channel and session."""
        canonical = check_allowed(
            channel, allow_writes=self.allow_writes, allow_orchestrate=self.allow_orchestrate
        )
        if is_write(canonical):
            check_grant(grant, self.host.name, canonical, params)
        def final_gate():
            if before_send:
                before_send()
            if is_write(canonical):
                # A shared-carrier failover may reserve its writer fence while
                # this frame waits for connect, a permit or async identity reads.
                check_grant(grant, self.host.name, canonical, params)
                from .pm_source_lineage import require_frame
                require_frame()
                from .host_git import require_execution
                require_execution(self.host.name)
        return await self._invoke_checked(canonical, params, timeout,
                                          retry_on_disconnect=retry_on_disconnect,
                                          before_send=final_gate, before_frame=before_frame,
                                          frame_guard=frame_guard, on_transport=on_transport)

    async def _invoke_checked(self, canonical: str, params: dict | None, timeout: float | None,
                              *, retry_on_disconnect: bool = False,
                              before_send: Callable[[], None] | None = None,
                              before_frame: Callable[[], Awaitable[None]] | None = None,
                              frame_guard: Callable[[dict], None] | None = None,
                              on_transport: Callable[[], None] | None = None) -> Any:
        write = is_write(canonical)
        timeout = timeout or self._default_timeout(canonical)
        attempts = 1 if write and (canonical != "claude:send-message" or not retry_on_disconnect) else 3
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                await self.connect()
                async with self._sem:
                    if before_frame:
                        await before_frame()
                    frame = {
                        "type": "invoke",
                        "id": f"batc-{next(self._ids)}",
                        "channel": canonical,
                        "params": params or {},
                    }
                    if before_send:
                        before_send()
                    if frame_guard:
                        frame_guard(frame)
                    report = FrameReport(canonical) if write else None
                    reply = await self._roundtrip(frame, timeout, on_transport=(
                        report.on_transport(on_transport) if report else on_transport))
                self.last_used = time.monotonic()
                if reply.get("type") == "invoke-error":
                    if report:
                        report.state = "error"  # a valid reply: the host refused this attempt
                    err = redact(reply.get("error"))
                    _record_invoke_error(canonical, err)
                    if BUSY_TEXT in err and attempt + 1 < attempts:
                        await _retry_pause(0.5 * (attempt + 1))
                        continue
                    raise InvokeError(f"{self.host.name}: {canonical}: {err}")
                if canonical == "claude:get-session-meta" and (reply.get("type") != "invoke-result" or "result" not in reply):
                    raise InvokeError("session metadata reply does not prove presence or absence")
                if report and reply.get("type") == "invoke-result" and "result" in reply:
                    report.state = "answered"
                return reply.get("result")
            # ProfileOutOfStep escaping a client call proves this call sent nothing.
            except ProfileOutOfStep as refusal:
                if last_exc is not None:
                    raise last_exc from refusal
                raise
            except ConnectionLost as e:
                session = canonical.startswith(("claude:", "codex:"))
                log_error("bat-session" if session else "bat-connector",
                          "session.reconnect.failed" if session else "connector.reconnect.failed", e)
                # The sidecar deduplicates send-message by clientMessageId.
                # Codex ignores that field and callers disable this retry.
                last_exc = e
                await self.close()
                if attempt + 1 < attempts:
                    await _retry_pause(random.uniform(0.0, min(4.0, 0.5 * 2**attempt)))
                    continue
                raise
        raise last_exc or ConnectionLost(f"{self.host.name}: failed")  # pragma: no cover

    # ------------------------------------------------------------------ BAC feature reads
    def bac_supports(self, *features: str) -> bool:
        """True when this connection negotiated every named BAC feature."""
        state = self.bac
        return (state is not None and state.status == "negotiated"
                and all(state.features.get(name) is True for name in features))

    async def _bac_call(self, channel: str, params: dict, *, write: bool,
                        check: Callable[[Any, bac.BacState], Any],
                        before_send: Callable[[], None] | None = None,
                        before_frame: Callable[[], Awaitable[None]] | None = None,
                        on_transport: Callable[[], None] | None = None) -> Any:
        """Send one BAC feature request on a connection that negotiated its feature.

        A read is attempted up to three times. A write frame is sent at most once; when its
        reply does not establish what the host did, BacOutcomeUnknown is raised."""
        feature = bac.CHANNEL_FEATURES[channel]
        unavailable = f"{self.host.name}: {channel} is not available on this connection"
        attempts = 1 if write else 3
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                await self.connect()
                async with self._sem:
                    if before_frame:
                        await before_frame()
                    # No await between reading the negotiated state and _roundtrip: the state
                    # must describe the connection that carries the frame.
                    if not self.connected:
                        raise ConnectionLost(f"{self.host.name}: not connected")
                    state = self.bac
                    if state is not None:
                        if state.status != "negotiated":
                            raise BacUnavailable(unavailable, reason="failed" if state.status == "unavailable" else "contract")
                        if state.features.get(feature) is not True:
                            raise BacUnavailable(unavailable, reason="feature")
                        frame = {"type": "invoke", "id": f"batc-{next(self._ids)}",
                                 "channel": channel, "params": params}
                        if before_send:
                            before_send()
                        report = FrameReport(channel) if write else None
                        reply = await self._roundtrip(frame, self._default_timeout(channel), on_transport=(
                            report.on_transport(on_transport) if report else on_transport))
                if state is None:
                    # Another caller's reconnect is still waiting for its hello; connect()
                    # returns after it. This connection is left open.
                    if attempt + 1 < attempts:
                        continue
                    raise BacUnavailable(unavailable, reason="pending")
                self.last_used = time.monotonic()
                if reply.get("type") == "invoke-error":
                    if report:
                        report.state = "error"  # a valid reply: the host refused this attempt
                    err = redact(reply.get("error"))
                    _record_invoke_error(channel, err)
                    if BUSY_TEXT in err and attempt + 1 < attempts:
                        await _retry_pause(0.5 * (attempt + 1))
                        continue
                    raise InvokeError(f"{self.host.name}: {channel}: {err}")
                try:
                    if reply.get("type") != "invoke-result":
                        raise ValueError("invalid_reply")
                    result = check(bac.parse_envelope(reply.get("result")), state)
                    if report:
                        report.state = "answered"
                    return result
                except ValueError:
                    _record_invoke_error(channel, "invalid BAC reply")
                    if write:
                        raise BacOutcomeUnknown(
                            f"{self.host.name}: {channel}: invalid BAC reply") from None
                    raise BacInvalidReply(f"{self.host.name}: {channel}: invalid BAC reply") from None
            except ProfileOutOfStep as refusal:
                if last_exc is not None:
                    raise last_exc from refusal
                raise
            except ConnectionLost as e:
                log_error("bat-connector", "connector.reconnect.failed", e)
                last_exc = e
                await self.close()
                if attempt + 1 < attempts:
                    await _retry_pause(random.uniform(0.0, min(4.0, 0.5 * 2**attempt)))
                    continue
                raise
        raise last_exc or ConnectionLost(f"{self.host.name}: failed")  # pragma: no cover

    async def bac_workspace_read(self, profile_id: str) -> dict:
        """Read one local profile's canonical workspace through the host contract."""
        if not bac.valid_profile_id(profile_id):
            raise BacUnavailable(
                f"{self.host.name}: {bac.WORKSPACE_READ_CHANNEL} cannot address this profile", reason="identifier")
        return await self._bac_call(
            bac.WORKSPACE_READ_CHANNEL, {"profileId": profile_id}, write=False,
            check=lambda value, state: bac.parse_workspace_read(
                value, host_id=state.host_id, profile_id=profile_id))

    async def bac_session_locate(self, session_id: str) -> dict:
        """Ask the host where a terminal with this ID is registered (sequential, not atomic)."""
        if not bac.valid_session_id(session_id):
            raise BacUnavailable(
                f"{self.host.name}: {bac.SESSION_LOCATE_CHANNEL} cannot address this session", reason="identifier")
        return await self._bac_call(
            bac.SESSION_LOCATE_CHANNEL, {"sessionId": session_id}, write=False,
            check=lambda value, state: bac.parse_session_locate(
                value, host_id=state.host_id, session_id=session_id,
                max_rows=state.limits.get("locationMatches", bac.LOCATION_MATCHES)))

    async def bac_claude_turn_ids(self) -> bool:
        """Whether the host on this connection names each Claude turn it starts (``claudeTurnIds``)."""
        await self.connect()
        return self.bac_supports("claudeTurnIds")

    async def bac_claude_turn(self, session_id: str, client_message_id: str) -> dict:
        """Ask the host what became of the Claude prompt it was sent with this client message ID."""
        if not bac.valid_session_id(session_id) or not bac.valid_session_id(client_message_id):
            raise BacUnavailable(
                f"{self.host.name}: {bac.CLAUDE_TURN_CHANNEL} cannot address this prompt", reason="identifier")
        return await self._bac_call(
            bac.CLAUDE_TURN_CHANNEL, {"sessionId": session_id, "clientMessageId": client_message_id},
            write=False, check=lambda value, state: bac.parse_claude_turn(value))

    async def bac_agents(self) -> dict:
        """Ask the host which agents that run in their own programs it offers.

        ``turn_ids`` and ``claude_turn_ids`` are the answering connection's ``agentTurnIds`` and
        ``claudeTurnIds``."""
        return await self._bac_call(
            bac.AGENTS_CHANNEL, {}, write=False,
            check=lambda value, state: {**bac.parse_agents(value, host_id=state.host_id),
                                        "turn_ids": state.features["agentTurnIds"],
                                        "claude_turn_ids": state.features["claudeTurnIds"]})

    async def append_workspace_terminal(self, profile_id: str, terminal: dict, *, grant: WriteGrant | None,
                                        retries: int = 3, before_send: Callable[[], None] | None = None,
                                        before_frame: Callable[[], Awaitable[None]] | None = None,
                                        on_transport: Callable[[], None] | None = None,
                                        on_write_channel: Callable[[str], None] | None = None) -> dict:
        """Register ONE terminal (tab) in the host's workspace, append-only.

        On a connection that negotiated ``workspaceRead`` and ``workspaceAddTerminal``, and when
        the profile ID and the registration fit the host's request grammar, the host appends the
        registration itself, atomically and only at the revision this client read
        (``bac:workspace-add-terminal``). Once that route is chosen, nothing in this call falls
        back to ``workspace:save``.

        Otherwise BAT only offers a whole-document ``workspace:save``. To stay append-only we:
        load -> build new doc = old doc + one terminal (nothing else changed) ->
        re-load and require it to be unchanged (else retry) -> save -> re-load and
        verify every previous terminal/workspace id is still present. A small race
        window with a concurrent GUI save remains (documented in SECURITY.md).

        ``on_write_channel`` is called with the channel of every write frame at the start of
        that frame's final gate, before ``before_send``.
        """
        from .errors import ChannelNotAllowed

        if not (self.allow_writes and self.allow_orchestrate and self.host.orchestrate_register_tabs):
            raise ChannelNotAllowed("tab registration needs writes + orchestrate + orchestrate_register_tabs")
        tid = terminal.get("id")
        if not isinstance(tid, str) or not tid:
            raise InvokeError("terminal needs an id")
        check_grant(grant, self.host.name, "workspace:save", {"sessionId": tid})

        # Choose the route once, on a connected client. A failed connect is left to the
        # attempts of the whole-document route below.
        try:
            await self.connect()
        except ProfileOutOfStep:
            raise
        except ConnectionLost:
            pass
        state = self.bac
        if (state is not None and self.bac_supports("workspaceRead", "workspaceAddTerminal")
                and bac.valid_profile_id(profile_id)
                and bac.registration_error(terminal, max_bytes=state.limits.get(
                    "registrationBytes", bac.REGISTRATION_BYTES)) is None):
            return await self._append_workspace_terminal_bac(
                profile_id, terminal, grant=grant, retries=retries, before_send=before_send,
                before_frame=before_frame, on_transport=on_transport,
                on_write_channel=on_write_channel)

        async def load() -> tuple[str | None, dict]:
            raw = await self._invoke_checked("workspace:load", {"profileId": profile_id}, None)
            if raw is None:
                return None, {}
            doc = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(doc, dict):
                raise InvokeError("workspace:load returned an unexpected document")
            return (raw if isinstance(raw, str) else json.dumps(raw, sort_keys=True)), doc

        for _attempt in range(retries):
            raw0, doc0 = await load()
            if (
                raw0 is None
                or not isinstance(doc0.get("terminals"), list)
                or not isinstance(doc0.get("workspaces"), list)
            ):
                raise InvokeError("refusing to save: host workspace document is empty or malformed")
            if any(isinstance(t, dict) and t.get("id") == tid for t in doc0["terminals"]):
                return {"appended": False, "reason": "already present"}
            if terminal.get("workspaceId") not in {
                w.get("id") for w in doc0["workspaces"] if isinstance(w, dict)
            }:
                raise InvokeError("refusing to save: target workspace does not exist on host")
            new_doc = json.loads(json.dumps(doc0))
            new_doc["terminals"].append(terminal)
            check = json.loads(json.dumps(new_doc))
            check["terminals"] = [
                t for t in check["terminals"] if not (isinstance(t, dict) and t.get("id") == tid)
            ]
            if check != doc0:
                raise InvokeError("internal: append-only invariant violated")
            raw1, _ = await load()
            if raw1 != raw0:
                await asyncio.sleep(0.5)
                continue  # someone saved in between; retry from scratch
            def save_gate():
                if on_write_channel:
                    on_write_channel("workspace:save")
                if before_send:
                    before_send()
                check_grant(grant, self.host.name, "workspace:save", {"sessionId": tid})
            saved = await self._invoke_checked(
                "workspace:save", {"profileId": profile_id, "data": json.dumps(new_doc)}, None,
                before_send=save_gate, before_frame=before_frame, on_transport=on_transport
            )
            if saved is not True:
                settle_frame("workspace:save", "error" if saved is False else "unknown")
            _, after = await load()
            ids_after = {t.get("id") for t in after.get("terminals") or [] if isinstance(t, dict)}
            lost = [
                t.get("id") for t in doc0["terminals"] if isinstance(t, dict) and t.get("id") not in ids_after
            ]
            ws_after = {w.get("id") for w in after.get("workspaces") or [] if isinstance(w, dict)}
            lost_ws = [
                w.get("id") for w in doc0["workspaces"] if isinstance(w, dict) and w.get("id") not in ws_after
            ]
            return {
                "appended": bool(saved) and tid in ids_after,
                "saved": saved,
                "verified_previous_terminals_kept": not lost and not lost_ws,
                "lost_terminals": lost,
                "lost_workspaces": lost_ws,
            }
        return {"appended": False, "reason": "workspace kept changing; gave up to avoid clobbering"}

    async def _append_workspace_terminal_bac(
            self, profile_id: str, terminal: dict, *, grant: WriteGrant | None, retries: int,
            before_send: Callable[[], None] | None,
            before_frame: Callable[[], Awaitable[None]] | None,
            on_transport: Callable[[], None] | None,
            on_write_channel: Callable[[str], None] | None) -> dict:
        """Register one terminal through the host's revision-checked append.

        Returns a result for everything the host certainly did or certainly refused. Raises
        when a write frame was sent and its outcome is not established; nothing is sent again
        after that, on either route."""
        channel = bac.WORKSPACE_ADD_TERMINAL_CHANNEL
        tid = terminal["id"]
        check_grant(grant, self.host.name, channel, {"sessionId": tid})

        def gate():
            if on_write_channel:
                on_write_channel(channel)
            if before_send:
                before_send()
            check_grant(grant, self.host.name, channel, {"sessionId": tid})

        def refused(code: str) -> dict:
            return {"appended": False, "saved": False, "reason": "host refused the registration",
                    "refusal": code, "route": "bac"}

        def present(revision: str | None) -> dict:
            if revision is not None:
                return {"appended": False, "reason": "already present", "identical": True,
                        "route": "bac", "revision": revision}
            return {"appended": False, "saved": False, "reason": "already present",
                    "identical": False, "route": "bac"}

        for attempt in range(retries):
            try:
                read = await self.bac_workspace_read(profile_id)
            except BacReplyError as error:
                return refused(error.code)
            except BacUnavailable:
                return refused("BAC_UNAVAILABLE")
            terminals = read["document"].get("terminals")
            workspaces = read["document"].get("workspaces")
            if isinstance(terminals, list) and isinstance(workspaces, list):
                found = [t for t in terminals if isinstance(t, dict) and t.get("id") == tid]
                if found:
                    equal = len(found) == 1 and bac.registration_effectively_equal(found[0], terminal)
                    return present(read["revision"] if equal else None)
                if not any(isinstance(w, dict) and w.get("id") == terminal["workspaceId"]
                           for w in workspaces):
                    return refused("WORKSPACE_NOT_FOUND")
            try:
                result = await self._bac_call(
                    channel,
                    {"profileId": profile_id, "expectedRevision": read["revision"],
                     "terminal": terminal},
                    write=True,
                    check=lambda value, state: bac.parse_append_result(
                        value, host_id=state.host_id, profile_id=profile_id, terminal_id=tid),
                    before_send=gate, before_frame=before_frame, on_transport=on_transport)
            except BacUnavailable:
                return refused("BAC_UNAVAILABLE")
            except BacReplyError as error:
                if error.code == "REVISION_MISMATCH":
                    if attempt + 1 < retries:
                        await _retry_pause(0.5)
                    continue
                if error.code == "TERMINAL_EXISTS":
                    return present(None)
                if error.code in bac.APPEND_NOT_APPLIED:
                    return refused(error.code)
                raise BacOutcomeUnknown(f"{self.host.name}: {channel}: {error.code}") from error
            if result["appended"]:
                return {"appended": True, "saved": True, "route": "bac",
                        "source": result["source"], "window_id": result["windowId"],
                        "revision": result["revision"]}
            # Identical registration confirms presence, not a change by this frame.
            settle_frame(channel, "unknown")
            return present(result["revision"])
        return {"appended": False, "saved": False,
                "reason": "workspace kept changing; gave up to avoid clobbering", "route": "bac"}

    def subscribe(
        self, predicate: Callable[[dict], bool] | None = None, maxsize: int = 512
    ) -> EventSubscription:
        sub = EventSubscription(predicate=predicate, maxsize=maxsize)
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: EventSubscription) -> None:
        self._subs.discard(sub)
