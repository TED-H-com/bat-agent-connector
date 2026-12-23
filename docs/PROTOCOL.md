# BAT remote protocol notes (`bat-remote/v2`)

Read from the MIT-licensed upstream source of [Better Agent Terminal](https://github.com/tony1223/better-agent-terminal)
(tag **v3.2.12**: `src-tauri/src/remote_server.rs`, `remote_core.rs`, `node-sidecar/src/handlers/*`) and checked
read-only against headless `bat-server` 3.2.12 hosts. Unofficial; may change with BAT releases.

> BAT is a **Tauri/Rust** app. The remote server is Rust (tungstenite + rustls). Claude sessions run in a Node
> **sidecar**; Codex sessions run in a Rust-owned **codex app-server** runtime. Headless hosts run the standalone
> `bat-server` bundle.


## 1. Transport and handshake

| Step | Detail |
|---|---|
| TCP | Client dials the host's `bat-server` (default port `9876`), directly or through an ssh `-L` tunnel. |
| TLS | Self-signed cert. **Pin the SHA-256 DER fingerprint** (`remoteFingerprint` in `profiles/index.json`). Skip CA and hostname checks and compare the fingerprint yourself. The connector refuses to continue on a mismatch, before the token is sent. |
| WS upgrade | Plain RFC 6455 `GET /` with `Upgrade`, `Connection: Upgrade`, `Sec-WebSocket-Version: 13`, `Sec-WebSocket-Key`. The server **ignores** `Authorization:` and `Sec-WebSocket-Protocol:`, so auth happens only in the first frame. |
| Deadlines | TLS + upgrade must finish in 10 s. The `auth` frame must arrive within 10 s after that, or the socket closes. |

### Auth frame (client → server, first text frame)
```json
{ "type": "auth", "id": "auth-1", "token": "<TOKEN>",
  "protocols": ["bat-remote/v2", "bat-remote/legacy-v1"],
  "compression": ["none"],
  "clientInfo": { "appName": "bat-agent-connector", "appVersion": "0.1.0",
                  "label": "BAT Agent Connector", "deviceId": "<STABLE-UUID>",
                  "platform": "linux" } }
```
* `protocols`: if you omit it, the server silently negotiates **legacy-v1** (positional `args`). The connector
  only sends `bat-remote/v2` and refuses a downgrade.
* `compression: ["gzip"]` switches every later frame, in both directions, to **binary** frames
  `b"BATGZIP1\0" + gzip(json)`. Limit is 64 MiB after inflation. Use `none` for simplicity.
* `clientInfo.deviceId`: the host posts a **"remote client connected" notification** the first time it
  sees a deviceId. Without a deviceId it dedups in memory on (windowId, label). **Always send one stable
  deviceId** or every reconnect spams the host UI.
* Token check is an exact string compare against the host's current token. A wrong token gets an
  `auth-result` error and then a close.

### Auth result
```json
{ "type":"auth-result","id":"auth-1","result":true,"protocol":"bat-remote/v2",
  "compression":"none","serverVersion":"3.2.12",
  "capabilities":{"profileContext":1,"remoteAuth":{"claude":"paste-code-v1","codex":"device-code-v1"}} }
```
Errors: `{"type":"auth-result","id":…,"error":"Invalid token" | "Unsupported remote protocol"}`.
Use `serverVersion` for version detection. `app:get-version` returns the same value.

## 2. Frame types (after auth)

| Direction | Frame |
|---|---|
| C→S | `{"type":"ping","id":X}` → S→C `{"type":"pong","id":X}` (app-level RTT probe) |
| C→S | `{"type":"invoke","id":"<unique>","channel":"<ns:verb>","params":{…}}`. v2 uses a named `params` object. Legacy-v1 uses positional `"args":[…]`. If `params` is missing, the server maps `args` → params with a per-channel key list (`legacy_v1_param_keys`). A single-object `args:[{…}]` is also accepted as params. Optional `"contextId"` routes the call through a profile context (§7). |
| S→C | `{"type":"invoke-result","id":…,"result":<any>}` or `{"type":"invoke-error","id":…,"error":"<string>"}`. Also `"Remote server is busy; retry this request shortly"` when the host is over its invoke cap. |
| S→C | `{"type":"event","channel":"agent:stream","params":{…},"args":[…]}`: broadcast to **every** authenticated client. Server-side `claude:*` channels are renamed `agent:*` on the wire. |

Channel aliasing: the client may send `agent:<verb>` or `claude:<verb>`. The server folds `agent:` → `claude:`
except for `agent:list-presets`, `agent:get-supported-session-types`, `agent:usage`,
`agent:usage-snapshot` and `agent:latency-samples`. Channels without a Rust handler fall through to the
Node sidecar as `ns.camelCase` (e.g. `claude:interrupt-turn` → `claude.interruptTurn`).

### Limits (server constants)
64 concurrent connections · 128 concurrent invokes · per-client outbound queue of 256 frames. **A client
that stops reading events gets revoked and disconnected.** A long-lived connector must drain the socket
all the time (or connect per call). Default invoke timeout is 15 s. `start/resume/client-resume/send-message/fork`
and auth-login calls allow 300 s. `runtime:get-status` allows 30 s.

## 3. Data model

* **Profiles**: `profile:list` → `{profiles:[{id,name,type:"local"|"remote",…}], activeProfileIds:[…]}`.
  Every headless host has a single `default` profile.
* **Workspaces**: `workspace:load {profileId:"default"}` → a **JSON string**. Parse it to get:
  ```
  { activeWorkspaceId, activeTerminalId, activeGroup,
    workspaces: [{ id, name, folderPath, createdAt, focusedTerminalId }],
    terminals:  [{ id, workspaceId, title, type:"terminal", cwd, agentPreset?, sdkSessionId?,
                   model?, permissionMode?, agentParams?, historyKey?, sessionMeta? }] }
  ```
  * `agentPreset` ∈ `claude-code`, `claude-code-worktree`, `codex-agent`, `codex-agent-worktree`, `agy-agent`, `agy-agent-worktree`, `grok-agent`, `grok-agent-worktree` for managed starts.
    If there's no `agentPreset`, the terminal is a plain PTY shell.
  * **An agent session's `sessionId` is the terminal `id`.** `sdkSessionId` is the underlying
    runtime conversation id, needed for resume.
* **Session liveness**: `claude:get-session-meta {sessionId}` returns an object when the host runtime has the
  session loaded and `null` when it's only persisted in workspace state. After a host restart, sessions are
  `null` until some client resumes them.
* **Meta** (cheap): `model, effort, permissionMode, cwd, sdkSessionId, contextTokens, contextWindow,
  numTurns, durationMs, lastTurnDurationMs, totalCost, isStreaming, runtimeStatus
  ("starting"|null), runtimeStatusStartedAt, lastDataAt (epoch ms of last output observed since the host process
  started; 3.2.11+; often absent for Claude sessions), codexSandboxMode,
  codexApprovalPolicy, …`.
* **State** (heavy, up to MBs): `claude:get-session-state {sessionId}` →
  `{ messages[], isStreaming, streamingText, streamingThinking, pendingAskUser, pendingPermission,
     meta, model, effort, permissionMode, active, … }`. Messages look like `{id, sessionId, role, content,
  timestamp}` or tool items `{id, toolName, input, result, status, timestamp, completedAt, parentToolUseId}`.
  Older hosts return their entire in-memory list with no paging markers. Connector uses the
  metadata read to check for a loaded session and never sends `probeOnly`. For a sidecar record
  without a `cwd`, skip the state read because the sidecar **deletes** that record and returns `null`.
* **Paged live history** (BAT 3.2.22, from `remote_history.rs` and `remote_tool_preview.rs`).
  Host-owned sessions expose up to 120 recent messages in chronological order, within
  1 MiB minus 1,024 bytes. The first row of every nonempty window carries
  `remotePage: {key, before, total}`, including when `before == 0`. Rows occupy positions
  `[before, total)` in this history. Appending can preserve the key.
  * `claude:remote-history {sessionId, key, before, limit?}` returns
    `{start, end, messages, hasMore}` for `[start, end)` with `end == before`.
    The limit defaults to 120 and is clamped to 1–120. The same byte bound applies.
    Continue with `before = start` while `hasMore` is true. Connector checks ranges, counts
    and distinct message IDs before combining pages. It consults the archive after reaching zero.
  * Tool input and result strings can be shortened first (8 KiB each, 32 KiB shared).
    Rows still over 512 KiB keep selected scalar fields and up to 4,096 characters followed
    by `…`, or empty tool input. Shortened tools carry `payloadPreview`. Previews carry
    `remoteDetail: {key, index}`. Send `claude:remote-history {sessionId, key, before: index + 1, detail: 0}`
    for up to 64 KiB of the row's JSON. Append each `text` and continue with the UTF-8
    byte offset `next` until `done`. Verify the decoded row ID before using its contents.
  * On `History changed. Reload the session.` Connector reloads state once and discards
    pages from the previous key. A second change, invalid page or
    `Earlier history unavailable. Reopen the original transcript.` leaves coverage
    unconfirmed. Unresolved previews end with `…[+0 chars]` since BAT omits the missing
    character count. See [session reads](design/session-observation.md) for budgets.
* **Archive** (paged, cheap): `claude:load-archived {sessionId, offset, limit}` reads the host's
  `message-archives/<sessionId>.jsonl`. **`offset` counts back from the newest line**, so `offset:0,limit:N` = the
  last N archived items. Returns `{messages, total, hasMore}`. The archive holds messages that clients
  **evicted** from memory (`claude:archive-messages`), so it trails live state. For "last activity", use
  the newest timestamp in get-session-state, and fall back to archive/meta.
* **History list**: `claude:list-sessions {cwd, agentKind}` lists the SDK conversation history for a folder
  (`sdkSessionId`, `timestamp` = transcript file mtime, `messageCount`). Cheap for Claude; for `agentKind:"codex"`
  the host scans every Codex rollout file, which can take minutes. Only Claude sessions use this lookup for activity.

### Antigravity and Grok

On `bac/1` connections with `agents: true`, `bac:agents` takes `{}` and returns the host ID and
its offers. The [host contract](design/host-contracts.md#program-session-starts) defines validation.
Before preparing a session, the Connector requires the exact agent and preset. `AGENT_NOT_OFFERED`
covers absent BAC, a missing or disabled feature, and a missing agent or preset. `AGENT_NOT_INSTALLED`
means `available: false`. For a batch or maintenance repair, an installed program also requires
`agentTurnIds` on the connection that answered discovery. Without it the start fails with
`AGENT_TURN_IDS_NOT_OFFERED`. All three are final unsent failures. A failed read also prevents starting and
preserves the read error. The HTTP operation exposes `error_code` and the MCP start error carries
`operation_error_code`. Reuse the existing operation ID and key after a lost response.

A host can advertise `features.agentTurnIds: true` in `bac:hello`. This enables no channel.
An absent flag means false. For every prompt turn the program receives, such a host creates
a unique ID once (`batp-` followed by 32 lowercase hexadecimal characters). It never reuses
the ID and supplies it only as `payload.turnId` on the corresponding `claude:turn-end`,
including interruptions, aborts and failures. If a prompt fails or is cancelled before
the program receives it, the terminal has no ID. No other event, reply or metadata carries it.

Both programs use the same `claude:*` session channels. `claude:get-session-meta` includes
`agent: {id, name, version}`, `cwd`, `permissionMode`, `sdkSessionId`, `numTurns`, `isStreaming` and
`inputState`. A missing or different `agent.id` after start is `START_SESSION_MISMATCH`. Keep
the session and withhold the initial prompt. An unsupported explicit model fails the start.

### Claude turns in batches and maintenance repairs

A host can advertise `features.claudeTurnIds: true` in `bac:hello`. Such a host serves
`bac:claude-turn` on that connection. An absent flag means false. A batch or maintenance repair
child that starts Claude, the default agent, requires this flag. Without it `source.resolve` fails
with `CLAUDE_TURN_IDS_NOT_OFFERED` before preparing anything. This is a final unsent failure.
Codex children do not need the flag.

`bac:claude-turn` takes `{sessionId, clientMessageId}` and returns the host's record of the prompt
sent with that `clientMessageId`. The Connector sends `batc-<operation_id>` as a child's message ID.
The reply is exactly one of `{state: "unknown"}`, `{state: "open", turnId}` or
`{state: "ended", turnId, reason, sdkSessionId}`. `turnId` is `batp-` followed by 32 lowercase
hexadecimal characters. `reason` and `sdkSessionId` (a string or `null`) come from that turn's first
`claude:turn-end`. A record exists only for a prompt the host handed to the SDK. It stays in memory at
least as long as the replay ring. `unknown` covers a prompt that was never handed over, an expired
record and a restarted host. No event or other reply changes.

A Claude session has no `sdkSessionId` until the SDK's first frame, which follows the first prompt.
On such a host the Connector accepts a fresh snapshot with `meta.sdkSessionId: null` before the first
send, if every other freshness condition holds and `inputState` is 0/0. The first non-null
`sdkSessionId` after the send, in a status or the terminal, binds the session. A later status with
another ID or `null` leaves the turn unknown. When the one completed `claude:turn-end` carries the
bound ID and no `turnId`, the Connector reads `bac:claude-turn` and stores the reply with its replay
pages. `ended` with `completed` and the same `sdkSessionId` confirms the turn with the reply's
`turnId`. `open` waits for a later read. Another reason is incomplete. `unknown` or an invalid reply
leaves the turn unknown. The prompt is never sent again.

## 4. Sending, continuing, interrupting (write operations)

| Intent | Channel / params | Semantics |
|---|---|---|
| Send / continue | `claude:send-message {sessionId, prompt, clientMessageId, images?, displayPrompt?, suppressUserEcho?, autoCompactWindow?}` | Resolves as soon as the turn is **accepted**: `{ok:true, accepted:true, queued:bool}`. If a turn is running, the message queues behind it. Claude, Antigravity and Grok deduplicate `clientMessageId` and echo the user message with that ID in session state. Antigravity and Grok report `duplicate: true` for a repeat. Codex ignores the ID and uses a weaker timestamp cursor. Acceptance alone does not prove completion. |
| Ensure loaded (before send when meta is `null`) | `claude:client-resume {sessionId, sdkSessionId, options:{cwd, agentPreset, model, permissionMode, effort, workspaceId, workspaceName, codexSandboxMode, codexApprovalPolicy}}` | Rebuilds the runtime session from the persisted transcript. Codex presets route to the codex app-server. A send into an unloaded Claude session fails with a "session has no cwd" error. |
| Soft interrupt (1× Esc) | `claude:interrupt-turn {sessionId}` | Claude SDK: ends the current turn but keeps the subprocess and background subagents. Antigravity and Grok support this interrupt and `claude:abort-session`. Codex uses abort for both modes. |
| Hard stop (2× Esc / `/abort`) | `claude:abort-session {sessionId}` | Claude: kills the running query loop, session stays. Codex: turn interrupt, session stays. |
| Stop a background task | `claude:stop-task {sessionId, taskId}` | Subagent/background task only. |
| Answer blocked prompts | `claude:resolve-ask-user {sessionId, toolUseId, answers}`, `claude:resolve-permission {sessionId, toolUseId, result}` | Unblocks `pendingAskUser` / `pendingPermission`. `result.dontAskAgain = true`: Codex → accept for the session (that command); Claude `ExitPlanMode` → acceptEdits. |
| Permission mode | `claude:set-permission-mode {sessionId, mode}` (Claude, Antigravity and Grok, returns `false` for Codex), `claude:set-codex-sandbox-mode {sessionId, mode}`, `claude:set-codex-approval-policy {sessionId, policy}` | The GUI's "allow bypass" default starts Claude with `permissionMode: bypassPermissions` and Codex with `codexSandboxMode: danger-full-access`, `codexApprovalPolicy: never`; omitted options retain BAT/CLI defaults and inherited approval rules. Raising a Claude query that was not launched with bypass fails in the SDK and the sidecar closes the live query, **ending a running turn**; switch only while idle. Codex re-applies via `thread/resume` on its next turn. |
| Unload a session | `claude:stop-session {sessionId}` | Unloads the runtime session; the transcript and tab stay and it can be resumed. The connector exposes it only in the orchestrate tier, used by `session_cleanup` on idle, finished sessions. |
| ⚠ Tear down | `claude:reset-session`, `claude:rest-session`, `pty:kill`, `worktree:remove/merge`, `fs:delete-path`, `settings:save`, `workspace:save`, `runtime:install`, `app:install-update`/`app:relaunch` (desktop hosts only) | **Never expose these** in a connector, except behind an explicit "admin" flag. |

## 5. Events (S→C, `type:"event"`)
`agent:message`, `agent:stream` (`{sessionId,data:{text|thinking}}`), `agent:status` (`{sessionId,meta}`),
`agent:tool-use`, `agent:tool-result`, `agent:result`, `agent:turn-end`, `agent:error`,
`agent:permission-request`, `agent:ask-user`, `agent:history`, `agent:usage`, `pty:output`, `pty:exit`,
`notification:update`, `sidecar:metric`, `workspace:reload`, `profile:changed`, `fs:changed`, `runtime:changed`.
Stream events are coalesced per session on the host. Filter by `params.sessionId`.

## 6. Channel catalog (v3.2.12 and v3.2.22 history) by risk

* **Read-only, safe**: `app:get-version`, `profile:list`, `profile:get-active-ids`, `workspace:load`,
  `claude:get-session-meta`, `claude:get-session-state`, `claude:remote-history`, `claude:load-archived`, `claude:list-sessions`,
  `claude:is-resting`, `claude:get-context-usage`, `claude:get-supported-models|efforts|commands`,
  `agent:list-presets`, `agent:get-supported-session-types`, `agent:usage-snapshot`, `agent:latency-samples`,
  `notification:list`, `pty:read-buffer {id}`, `pty:get-cwd`, `git:status|log|diff|branch`, `fs:readdir`,
  `fs:search`, `runtime:get-status`, `claude:auth-status`, `claude:account-list`, `codex:account-list`.
* **Session write (explicit opt-in)**: `claude:send-message`, `claude:client-resume`/`resume-session`/`start-session`,
  `claude:interrupt-turn`, `claude:abort-session`, `claude:stop-task`, `claude:resolve-ask-user`,
  `claude:resolve-permission`, `claude:set-model|effort|permission-mode`, `pty:write`.
* **Usage / quota**: BAT has no "quota exhausted" status. Claude's limit text arrives as an assistant message
  (e.g. "You've hit your … limit · … resets <time>"); the SDK `rate_limit_event` is forwarded as `claude:rate-limit`
  (`rateLimitType`, `resetsAt`, `utilization`) and host-wide usage as `agent:usage` / `agent:usage-snapshot`.
* **No push / tag / PR-create channel** exists in v3.2.12 (`github:pr-list|pr-view|pr-comment` only).
* **Destructive / admin (do not expose)**: see the ⚠ row in §4, plus `fs:upload-*`, `github:*-comment`,
  `claude:account-switch|remove`, auth-login flows, `snippet:*` writes, `notification:clear`.

## 7. Profile contexts (chained hosts, v3.2.12)
`profile:open {profileId}` → `{contextId,…}`. After that, send `invoke` frames with top-level `"contextId"` and
the host proxies them to a downstream remote profile. `profile:status {contextId}`, `profile:close {contextId}`.
v2 only. The connector does not use profile contexts; it dials each host directly.

## 8. Worktrees and orchestration

See [ORCHESTRATE.md](ORCHESTRATE.md).

### Managed execution limits (A10)

Pinned BAT source `b7419892fbc9946799b64cca24c2ec8c7fa15c42` (v3.2.12 notes above):
`node-sidecar/src/handlers/claude-permission.mjs` allows Write/Edit/NotebookEdit/Read/Glob/Grep under
`acceptEdits` without checking paths. ExitPlanMode allow with dontAskAgain also sets acceptEdits (ordinary allow
sets default). `claude-send.mjs` hardcodes `settingSources=['user','project','local']`; `claude-session.mjs` stores
permissionMode but cold/client-resume without remembered mode can fall back to bypassPermissions. A loaded send
preserves its live mode.

`src-tauri/src/remote_server.rs` routes Codex to `src-tauri/src/codex_app_server.rs`. Start/resume and setters accept
only `codexSandboxMode` and `codexApprovalPolicy`; the native turn policy has a sandbox type, with no connector
pass-through for writable roots or network access. Claude SDK sandbox/settings overrides are also unreachable.
See the [source table and limitations](design/confinement.md).

For Antigravity and Grok the public modes `default` and `allow_all` select `default` and
`bypassPermissions` respectively. A change requires idle evidence and takes effect immediately.
Both Codex setters return `false` for these programs. Each program decides when to ask for approval.
The mode determines how BAT answers, so a confined start requires a verified host account and uses
`permissionMode: default`. Without that account it fails with `CONFINEMENT_UNSUPPORTED`.

General managed starts preserve `default`/`allow_all`; optional `confined` uses Claude default (acceptEdits only with
a read-only verified host account), or Codex workspace-write/on-request. Permission modes do not prove OS enforcement;
Codex is at most options_confirmed until W12. Confined sessions reject raises, persistent approvals and mode-widening
ExitPlanMode answers. Cwd is not evidence of protection. A10 is not proven until the W12 live run.

## 9. Network and Fleet Internals

* **Websocket frame format:** The protocol uses JSON for message payloads. Frames can be sent as plain text frames or compressed binary frames. If compressed, the binary frame starts with `b"BATGZIP1\0"` followed by the `gzip(json)` payload.
* **Reconnect backoff strategies:**
  * **Websocket client:** Uses bounded per-subscriber event queues and a reconnect with backoff strategy.
  * **Task Push:** Failed milestone pushes retry with a capped exponential backoff. The max backoff is `300` seconds (`max_backoff_s = 300`).
  * **Inventory:** Failed requests use an exponential backoff. The max backoff is `600` seconds (`max_backoff_s = 600.0`).
* **Fleet heartbeat intervals:** The `TaskDaemon` worker writes a heartbeat timestamp to the `daemon_owner` table every 2 seconds (`asyncio.sleep(2)`) for visibility. However, actual mutual exclusion for the singleton worker relies on OS-level file locks (`fcntl.flock`), not on this heartbeat.
