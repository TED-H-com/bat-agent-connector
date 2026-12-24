# Session registration locations

The central reader, HTTP, daemon RPC, MCP, shared Dashboard and native route
are implemented on the branch. The change is unmerged, unreleased and
uninstalled. Tests use mock hosts and browser fixtures. Native execution and
live acceptance remain unverified.

[Tracking issue #545](https://github.com/TED-H-com/bat-agent-connector/issues/545)
covers this part of P1 session-location reads, P2 presentation, E05 BAT reads
and E10 API parity. P0–P4, E00–E11, R0–R5, A01–A40 and the remaining PM v1.2
work retain their separate status.

The session detail view lets a reader check where BAT recorded
that session in the connection's configured profile. It distinguishes a
registration in memory, a saved registration, multiple registrations, and no
registration found. The result does not establish that a window is open, an
agent is running, or the Connector may control that session.

繁體中文：會話詳情可手動「查詢註冊位置」，區分記憶中的註冊、已儲存的註冊、
多個位置與查無註冊。查詢限目前連線設定的 BAT profile；結果不代表視窗仍開著、
代理正在執行，也不會取得人工工作階段的控制權。分支已實作，尚未合併、發布、安裝或實機驗收。

## Existing behavior and source of truth

The wire contract is the fork's
[`bac-host-contracts/CONTRACT.md`](https://github.com/TED-H-com/better-agent-terminal/blob/dc023ff2f7305657589d8aeee8fa70c036730afa/src-tauri/crates/bac-host-contracts/CONTRACT.md),
at fork main after #25 (upstream baseline v3.2.18). Connector's
[host contract](host-contracts.md#workspace-session-location-and-agent-reads) and
`BatClient.bac_session_locate` already validate the reply against the negotiated
host identity, exact session ID, disposition, revisions and advertised limits.
`session_placement.Placement` calls that method through the read-only Inventory Fleet.

`service._host_sessions` discovers sessions through `workspace:load` and the
Connector's creation registry. `Inventory` retains that observation and derives
`has_tab`, `state.tab`, workspace grouping and freshness from it. Those fields
have existing consumers beyond presentation, including resource policy and
recovery. The lookup leaves them and the Work binding unchanged.

The host scans its registry and local saved profiles sequentially. It may
return several windows and profiles for one terminal ID. A regular live row
suppresses its matching saved row; a detached window suppresses no saved row.
The host owns sorting and deduplication. `source: live` names the in-memory
source, not runtime liveness. `profileRevision` describes the document that a
workspace read would select, which can differ from the window in the row.
Neither revision is a focus command, ownership proof or mutation precondition
for a different operation.

## Scope and authority

The central read requires an **exact, already observed**
`(host, session_id)`. The configured host must still exist and the exact row
must exist in `sessions_observed`; prefixes, path guesses and registry-only
synthetic targets do not select a session. Retained/gone observations may be
queried: their existence is an identity anchor, not proof of current presence.

The caller needs `observe` and current source-lineage visibility through
`pm_source_lineage.require_session`. Manual and unknown sessions stay read-only
and may be inspected on the same basis as other visible sessions. Admin status
does not bypass source visibility. No `manage`, `operate`, write grant,
confirmation, operation ID or idempotency key is required for this read.

Before connecting, the reader binds the configured profile ID, client/configuration
generation, principal and exact session row. It rejects unauthorized or unknown
targets before a host frame. While waiting, it rechecks credentials at the existing
observation reauthorization interval. Before returning, it revalidates the
credential, `observe`, source visibility, configured
host/profile/client identity and the exact row. It uses the cancellable
`session_observation.authorizer` and repeats lineage checks in a fresh read-cache
scope so memoization cannot mask revocation. A target change discards the
result without querying the replacement connection.

The read-only Fleet uses existing client negotiation and the dedicated
BAC method. A complete read has a 30-second deadline,
including connection, hello and the client's bounded reconnect/busy attempts;
the central caller transport allows a five-second margin. Cancellation joins
only this lookup; it does not close the shared inventory Fleet or cancel other
observations. Observation and placement reads share concurrency limits of
32 total, four per actor and eight per host. The UI allows one request at a time and does not
poll or auto-retry.

Typed errors and negotiated connection state determine the failure reason.
The reader never parses exception messages or host diagnostic text.

Only rows whose `profileId` exactly equals the bound configured profile are
returned. The reader computes the disposition from those rows alone. It omits
other profiles, their count, the host-wide disposition,
`hostId`, `locationRevision`, `profileRevision`, raw host messages or diagnostic
`details.profileIds`. The host still performs its bounded scan: a failure in
another profile is unavailable, not partial success or proof of no location.
Changing the configured profile requires the existing connection workflow.

## Central read and adapters

All three adapters use `SessionObservation.request` and share the same authorization and limits.

| Entry | Request |
| --- | --- |
| HTTP | `GET /api/v1/sessions/{host}/{session_id}/placement`, no query or body |
| Daemon RPC | `session_placement_get`, exactly `{host, session_id}` |
| MCP, including principal-only and read-only profiles | `session_placement_get(host, session_id)`, forwarding the caller's credential |

The MCP adapter uses the central path; it cannot fall back to direct BAT or a
local admin token. No new BAT protocol channel is needed. Central capabilities
advertise `features.session_placement = {version: 1, scope:
"configured_profile", focus: false}`. Host support still depends on negotiation.
The browser and native transport use the same HTTP contract. Native validation
allows only the exact GET route, two encoded target segments, and no query/body;
encoded separators, traversal and extra segments remain refused.

The [OpenAPI schema](session-placement.openapi.yaml) describes the version 1 response.

| Member | Meaning |
| --- | --- |
| `version`, `host`, `session_id`, `profile_id` | Version 1 and exact bound target |
| `scope` | Always `configured_profile` |
| `status` | `available`, `unsupported`, `unaddressable` or `unavailable` |
| `reason` | Fixed central reason below, or null on success |
| `observed_at` | UTC response-completion timestamp on success; null otherwise |
| `consistency`, `atomic` | `sequential` and false on success; null otherwise |
| `disposition` | `unregistered` for zero visible rows, `located` for one, `ambiguous` for more; null without a successful read |
| `locations` | Array of `{profile_id, workspace_id, terminal_id, window_id, source}` on success; null otherwise |

Rows retain the host's order and identities without normalization or additional
deduplication. A nullable window ID stays null. Display values are text, never
HTML, filesystem paths to open, routes to follow or locally executable commands.
The panel displays IDs directly without joining workspace names across profiles.

| Observation | Response |
| --- | --- |
| Valid locate result, after profile filtering | `available`; null reason; an empty array is a positive scoped observation |
| Known exact session/profile cannot be addressed by the BAC grammar | `unaddressable`, `identifier_not_supported`; no connection attempt |
| Auth lacks BAC or advertises an unsupported BAC version | `unsupported`, `host_contract_unsupported`; no locate frame |
| Negotiated hello disables `sessionLocate` | `unsupported`, `session_locate_unsupported`; no locate frame |
| Hello refused, malformed, or host identity mismatch | `unavailable`, `negotiation_unavailable` |
| Host error envelope, including scan/size errors | `unavailable`, `host_read_failed` |
| Malformed locate reply, including wrong identity or terminal ID | `unavailable`, `invalid_reply` |
| Overall deadline or read timeout | `unavailable`, `timeout` |
| Transport failure after existing bounded client handling | `unavailable`, `connection_failed` |

Central target fields must be nonempty strings of at most 512 characters with
no control characters; do not trim or resolve a prefix. Syntax-invalid central
requests return 422; unknown hosts or unobserved exact sessions return 404;
unauthenticated requests return 401; missing `observe` or a credential revoked
while the read waits returns 403, following the existing observation adapter.
Hidden lineage retains the existing 404 behavior. Authorization
failure after the host reply takes precedence over every data response. A
changed configuration or removed exact row returns a fixed 409
`PLACEMENT_TARGET_CHANGED`, without host data. Existing observation busy-limit
refusals apply before another lookup is admitted. Unexpected programming errors
remain errors, not successful empty results.

No outcome falls back to `workspace:load`, chooses the first global match,
starts an agent, focuses/opens a window, writes a workspace or alters a durable
operation. Existing session listing, policy, recovery and write paths retain
their behavior on both fork and upstream hosts.

## Dashboard behavior

The shared session details view includes a collapsed section in **Results**,
next to the session evidence. Only its check button starts the read. Expanding
the section, polling inventory, navigating, rendering a list or refreshing
a session never triggers a lookup.

The section uses the following labels and messages.

| English | 繁體中文 |
| --- | --- |
| Check registration locations | 查詢註冊位置 |
| Registration locations in this profile | 此連線設定中的註冊位置 |
| In-memory registration | 記憶中的註冊 |
| Saved registration | 已儲存的註冊 |
| Multiple registrations. No location selected. | 找到多個註冊位置。尚未選定位置。 |
| No registration found in this profile | 此連線設定中查無註冊 |
| This host does not support location lookup | 此主機不支援位置查詢 |
| This identifier cannot be used for location lookup | 此識別碼無法用於位置查詢 |
| Locations could not be checked | 無法查詢註冊位置 |

The panel shows the configured profile, the observation time on success and
a short explanation of the limits of a sequential registration read.
All matches are presented with equal weight, including an ambiguous result;
there is no default selection or focus button. The existing “Open in BAT”
profile-launch workflow and its saved intent remain independent.

The result stays in component memory. Starting another lookup clears the
old result; a failure displays the reason, not old rows as current data. Closing
the section, leaving the session, withdrawing parent access, switching
account/connection or disposing the view clears rows and invalidates pending
responses. Use the existing view guard plus a request generation; an old reply
cannot repaint a reopened panel. Reopening requires another explicit check.
No localStorage, draft, journal/event, schema or data migration is added.

## Verification

The mock host and central tests in `tests/test_session_placement.py` exercise
scope, identity, authorization, negotiation, failures and isolation. The
Dashboard tests in `desktop/tests/session-placement.test.ts`,
`session-placement.spec.ts` and `session-bat.spec.ts` cover presentation,
access changes and the independent BAT launch flow. The native route test
`placement_allows_only_an_exact_encoded_get` in `bridge.rs` needs a Rust
test environment. Injected IPC tests exercise the frontend only.

| Boundary | Required evidence |
| --- | --- |
| Scope | Same-profile persisted/live/detached rows; zero/one/many rows; a foreign-profile row disappears without leaking counts, revisions or error details |
| Identity | Exact observed manual/managed/unknown/gone sessions; unobserved IDs and prefixes refused before frames; invalid BAC grammar gives unaddressable |
| Authorization | HTTP bearer, managed-browser credential and MCP caller; no observe; hidden lineage; revocation, row deletion and profile/client replacement while the reply is delayed |
| Negotiation | Upstream and unsupported hosts emit no locate frame; disabled feature; failed hello; reconnect identity mismatch; malformed reply and negotiated row limits |
| Failure | Host-wide scan failure even if the configured profile could be read; timeout; disconnect; cancellation; shared concurrency limits; no fallback or write frame |
| Isolation | Inventory body, grouping, policy, journal, original operation keys and existing BAT launch intent unchanged by every read outcome |
| UI | English/zh-TW; HTTP/injected IPC; 390px; keyboard access; no automatic query; multiple locations; late replies after close/reopen, withdrawal and connection switches |
| Native | Only the exact GET path; query/body, malformed encoding, traversal and other methods rejected |

`tests/test_bac_reads.py` and `tests/test_bac_workspace_values.py` cover the
underlying transport and parser separately.
