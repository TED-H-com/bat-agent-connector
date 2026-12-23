"""One profile-scoped projection of the host's sequential session registrations."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from . import bac
from .errors import (
    AuthError,
    BacInvalidReply,
    BacReplyError,
    BacUnavailable,
    ConnectionLost,
    FingerprintMismatch,
    InvokeError,
    InvokeTimeout,
    TokenUnavailable,
)
from .operations import OperationError

METHOD = "session_placement_get"
CAPABILITY = {"version": 1, "scope": "configured_profile", "focus": False}


class Placement:
    """Bind once. Configuration activation replaces both the config and client pool."""

    def __init__(self, daemon, host, session_id):
        self.daemon = daemon
        self.host = host
        self.sid = session_id
        self.row = self._row()
        if self.row is None:
            raise OperationError("NOT_FOUND", "No exact session observation", 404)
        self.fleet = daemon.inventory.fleet
        self.config = self.fleet.config
        self.configured = self.config.hosts.get(host)
        if self.configured is None:
            raise OperationError("UNKNOWN_HOST", "host is not configured", 404)
        self.profile = self.configured.profile_id
        self.binding = daemon.inventory._binding(host)
        addressable = bac.valid_profile_id(self.profile) and bac.valid_session_id(self.sid)
        self.client = self.fleet.client(host) if addressable else None
        self.check_target()

    def _row(self):
        # Ordinary inventory updates retain both values, including when a session goes missing.
        return self.daemon.journal.db.execute(
            "SELECT rowid,first_seen_at FROM sessions_observed WHERE host=? AND session_id=?",
            (self.host, self.sid)).fetchone()

    def check_target(self):
        inventory = self.daemon.inventory
        if (self.daemon.fleet.config is not self.config or inventory.config is not self.config
                or inventory.fleet is not self.fleet or self.fleet.config is not self.config
                or self.config.hosts.get(self.host) is not self.configured
                or self.configured.profile_id != self.profile or inventory._binding(self.host) != self.binding
                or (self.client is not None and (self.fleet._clients.get(self.host) is not self.client
                                                or self.client.host is not self.configured))
                or self._row() != self.row):
            raise OperationError("PLACEMENT_TARGET_CHANGED", "Session or connection changed", 409)

    def result(self, status, reason, rows=None):
        result = {"version": CAPABILITY["version"], "scope": CAPABILITY["scope"], "host": self.host,
                  "session_id": self.sid, "profile_id": self.profile, "status": status, "reason": reason,
                  "observed_at": None, "consistency": None, "atomic": None, "disposition": None, "locations": rows}
        if rows is not None:
            result.update(observed_at=datetime.now(timezone.utc).isoformat(), consistency="sequential", atomic=False,
                          disposition="unregistered" if not rows else "located" if len(rows) == 1 else "ambiguous")
        return result

    async def read(self):
        if self.client is None:
            return self.result("unaddressable", "identifier_not_supported")
        try:
            reply = await self.client.bac_session_locate(self.sid)
        except BacUnavailable as exc:
            if exc.reason == "identifier":
                return self.result("unaddressable", "identifier_not_supported")
            if exc.reason == "contract":
                return self.result("unsupported", "host_contract_unsupported")
            if exc.reason == "feature":
                return self.result("unsupported", "session_locate_unsupported")
            return self.result("unavailable", "negotiation_unavailable")
        except BacInvalidReply:
            return self.result("unavailable", "invalid_reply")
        except (BacReplyError, InvokeError):
            return self.result("unavailable", "host_read_failed")
        except (InvokeTimeout, asyncio.TimeoutError):
            return self.result("unavailable", "timeout")
        except (ConnectionLost, AuthError, TokenUnavailable, FingerprintMismatch, OSError):
            return self.result("unavailable", "connection_failed")
        rows = [{"profile_id": row["profileId"], "workspace_id": row["workspaceId"],
                 "terminal_id": row["terminalId"], "window_id": row["windowId"], "source": row["source"]}
                for row in reply["locations"] if row["profileId"] == self.profile]
        return self.result("available", None, rows)
