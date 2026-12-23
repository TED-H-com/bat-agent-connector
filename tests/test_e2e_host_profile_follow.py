"""End to end: a real local central with SQLite follows an application profile.

Only BAT is a double (the mock); the application data directory is temporary.
"""
from __future__ import annotations

import asyncio

from tests import test_managed_setup as producer
from tests.test_api_v1 import http, token
from tests.test_host_profile_follow import write_profiles
from tests.test_managed_setup_follow import app_profile, bind_profiles

installed = producer.installed


async def test_followed_host_is_refused_while_edited_and_keeps_its_history(installed, mock):
    daemon, principal, root = installed
    directory = bind_profiles(installed, mock)
    bearer = token(daemon, principal.actor, *principal.scopes)
    db = daemon.journal.db
    server = await asyncio.start_server(daemon._handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def call(method, route, body=None, headers=None):
        status, response = await http(port, method, "/api/v1" + route, tok=bearer, body=body, headers=headers)
        assert status in (200, 202), (status, response)
        return response

    async def host_row():
        await daemon.inventory._refresh_scheduled("fixture")
        rows = (await call("GET", "/hosts"))["hosts"]
        assert [row["host"] for row in rows] == ["fixture"]
        return rows[0]

    try:
        state = await call("GET", "/managed/setup")
        assert state["profile_follow_contract_version"] == 1
        assert [(p["id"], p["ssh_route"], p["hosts"]) for p in state["profiles"]] == [("build-box", False, [])]
        request = {"action": "setup.host", "target": {"host": "fixture"},
                   "params": {"import_profile_id": "build-box", "follow_profile": True}}
        preview = (await call("POST", "/managed/setup/preview",
                              {**request, "preconditions": {"config_revision": state["revision"]}}))["preview"]
        assert {"field": "follow_profile", "before": None, "after": True} in preview["changes"]
        accepted = await call("POST", "/operations?wait=0", {**request, "preconditions": {
            "config_revision": state["revision"], "review_digest": preview["review_digest"]}},
            headers={"Idempotency-Key": "follow-build-box"})
        operation = await producer.settle(installed, accepted["operation"])
        assert operation["status"] == "succeeded", operation

        row = await host_row()
        assert row["reachable"] is True and row["failure_reason"] is None
        assert row["source"] == {"kind": "bat_profile", "profile_id": "build-box", "profile_name": "Build box",
                                 "follow": True, "state": ""}
        sessions = [tuple(r) for r in db.execute("SELECT host,session_id,first_seen_at FROM sessions_observed ORDER BY session_id")]
        assert sessions
        listed = {s["session_id"] for s in (await call("GET", "/sessions?host=fixture&order=id"))["sessions"]}
        assert listed == {r[1] for r in sessions}
        dialled = mock.connections

        write_profiles(directory, [app_profile(mock, remotePort=1)])
        row = await host_row()
        assert (row["reachable"], row["failure_reason"]) == (False, "PROFILE_DRIFT")
        assert row["source"]["state"] == "PROFILE_DRIFT" and row["source"]["follow"] is True
        assert mock.connections == dialled  # refused before any socket
        assert [tuple(r) for r in db.execute(
            "SELECT host,session_id,first_seen_at FROM sessions_observed ORDER BY session_id")] == sessions
        assert {s["session_id"] for s in (await call("GET", "/sessions?host=fixture&order=id"))["sessions"]} == listed
        setup_row = (await call("GET", "/managed/setup"))["hosts"][0]
        assert setup_row["connection_observation"]["facets"]["transport"]["reason"] == "PROFILE_DRIFT"

        write_profiles(directory, [app_profile(mock)])
        row = await host_row()
        assert row["reachable"] is True and row["source"]["state"] == ""
        assert mock.connections > dialled
        assert [tuple(r) for r in db.execute(
            "SELECT host,session_id,first_seen_at FROM sessions_observed ORDER BY session_id")] == sessions
    finally:
        server.close()
        await server.wait_closed()
