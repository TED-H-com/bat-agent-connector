# Native Fleet route selection and recovery

This ports the local route policy from reviewed Kit `bat-servers.ps1`
(`Test-TailscaleDirect`, `Test-TcpPort`, `Get-ServerAlias`) and `bat-connect.ps1`
(`Select-Alias`, `Register-TunnelExit`, `Ensure-Tunnel`). It does not spawn SSH,
change central tasks, declare BAT ready, or query installed/live Tailscale in tests.

Routes come only from the validated inventory. By default, Direct is eligible only when the
configured Tailscale IP occurs in exactly one status peer with literal `Online: true`
and a nonempty string `CurAddr`, followed by a successful bounded TCP connection to
the configured probe endpoint. DERP relay information or a fast TCP connection alone
is insufficient without the opt-in below. LAN needs a successful TCP probe. Cloudflare remains a configured
fallback; selection does not prove that its future tunnel or BAT protocol is ready.
The Connector's single configured SSH alias is an explicitly `configured` route;
no alias means no tunnel route, rather than inventing one.

Hosts accept `prefer_lan`: a strictly boolean, host-only option, default `false`.
Default route order and preference remain direct → LAN → cf. With `prefer_lan: true`,
route order and preference are LAN → direct → cf. Reordered routes are rejected.

Inventory hosts and individual `routes` entries accept optional policy fields:

- `allow_tailscale_relay`: boolean, default `false`. A route override takes precedence
  over its host, including explicit `false`. With `true`, Direct also accepts a unique
  peer with literal `Online: true`, `Active: true`, a nonempty string `Relay`, and absent
  or empty-string `CurAddr`. A successful TCP probe is still required. Unknown,
  ambiguous, offline or malformed evidence never grants relay eligibility.
- `direct_probe_ms`: integer **1–5000**, overriding the host and then the required
  global value. It bounds each status/TCP call (including LAN TCP); the total native
  selection deadline remains two seconds and may shorten a call's budget. A home LAN can use **1500** ms while its Tailscale route uses **600** ms.

There is no separate location-profile table. A host's ordered route entries provide
route-specific overrides. Unknown/duplicate keys, nulls, wrong types, fractional or
out-of-range budgets refuse through the existing strict inventory parser. These keys
belong in `client/fleet-inventory.json`, not the native `fleet.json` installation pointer
or `central.json` API identity configuration.

Home hosts can intentionally use a dual-WAN load-balancing router. Public addresses
and ports changing between connections are an expected home condition.
With the host opt-in `prefer_lan: true`, selection prefers LAN, then Tailscale direct, then an opted-in Tailscale relay,
then configured Cloudflare. LAN has its own looser budget so a loaded host can
finish its probe before a relay is selected. Route budgets override host budgets,
which override the global budget.

For example, retain the other required host fields and configure:

```json
{
  "prefer_lan": true,
  "direct_probe_ms": 600,
  "routes": [
    {"kind": "lan", "alias": "bat-home-lan", "probe": "192.0.2.10:22",
     "direct_probe_ms": 1500},
    {"kind": "direct", "alias": "bat-home-direct", "probe": "100.64.0.2:22",
     "allow_tailscale_relay": true, "direct_probe_ms": 600},
    {"kind": "cf", "alias": "bat-home-cf", "access_host": "home.example.invalid"}
  ]
}
```

Also include `home.example.invalid` in `cloudflare_access_hosts`.
繁體中文：家中刻意使用雙 WAN 負載平衡時，每次連線的公開位址及連接埠改變是正常情況。
主機明確設定 `prefer_lan: true` 才優先使用 LAN（例如 1500 毫秒），其次為 Tailscale 直連、明確允許的中繼，最後為已設定的
Cloudflare。路線預算優先於主機及全域預算；LAN 探測完成前不會選用中繼。

If status identifies exactly one peer at the configured tailnet IP but direct proof
is missing, selection reserves a wake and returns without waiting for it. The native
supervisor starts an owned background `tailscale ping --c 3 --timeout 2s <IP>` sequence
with a separate five-second absolute deadline, independent of `direct_probe_ms` and
the two-second selection window. MagicDNS names are never used. Unknown, ambiguous
or malformed status never authorizes wake traffic. Ping success alone never authorizes a route. Without relay opt-in, DERP success
alone never authorizes a direct route: completion notifies the supervisor to re-run selection
immediately, using fresh status and TCP evidence instead of waiting fifteen seconds.

The per-host policy retains one wake reservation/task across supervisor cycles, and
an exponential cooldown after each sequence: 5, 10, 20, 40 and at most 60 seconds.
A direct observation resets the failure exponent. Selection/configuration generation
changes and supervisor shutdown abort the wake; shutdown joins it. Policy drop also
aborts it. Cancellation preserves the charged cooldown and stale selection workers
cannot queue a wake after invalidation. No policy lock is held across a probe await,
and independent hosts do not share a serial wake queue. The shared native adapter
coalesces simultaneous aliases for the same IP into one ping process; each alias
waits for completion and then checks its own fresh status/TCP evidence. Pending/reserved and running
wakes publish `TAILSCALE_WAKING`; wake transitions interrupt the regular one-second
native idle wait. Final unavailability remains `ROUTE_UNAVAILABLE`.

Two intentional corrections to historical Kit behavior are part of this port:

- Direct-only hosts and no-Cloudflare fallback require direct proof or explicit
  relay opt-in with fresh relay and TCP evidence.
  No eligible route returns `ROUTE_UNAVAILABLE`.
- Fast-failure demotion only ranks routes whose eligibility was checked. A demoted
  preferred route cannot cause an unproven direct/LAN tier to be selected.

Within eligible routes, default preference remains direct, LAN, then Cloudflare.
Only hosts with `prefer_lan: true` prefer LAN before direct (including opted-in relay). Skip aliases
blocked by fast failures when another eligible route is available. If every eligible
route is blocked, retain the best eligible route, as in the Kit's last-resort policy.
Three observed failures lasting less than 15 seconds demote that alias for ten minutes
and reset its fast-failure counter. A run lasting at least 15 seconds clears its counter.
Deliberate stops do not count as failures. Exact active run identity makes repeated or
stale exit reports no-ops. The caller must prove the process exited; unknown ownership
or uncertain stop results are not exit evidence.

Recovery reuses the core's existing bounded schedule: wait five seconds after failure,
then at most three recovery attempts with 15/45/45-second next-attempt spacing. The Windows supervisor opts into continuous exponential recovery (5/10/20/40/60-second
backoff, capped at 60 seconds) instead of exhausting after three attempts. A
positively observed owned tunnel alive for at least 60 seconds resets recovery. This
does not clear a ten-minute alias demotion early. Initial launch, explicit selection
changes and configuration-generation changes remain supervisor decisions; this module
does not silently reconnect an intentionally disconnected host.

A selection captures configuration/selection/epoch/generation plus the per-host policy
revision and a random policy-instance identity. `SelectionRequest::new` freezes an owned,
immutable input for an independent background worker; it does not borrow or clone mutable
policy. Its native alias accessor refuses changed state, future timestamps and evidence
older than 60 seconds. Configuration must still be revalidated by the supervisor before
passing the alias to `tunnel::Plan`; that planner independently accepts only a configured
alias. An active run prevents selecting or consuming another recovery attempt.
`update_selection_generation(expected, next)` is a compare-and-set for preference/probe
changes within the same monitor epoch and configuration binding; the generation must
increase. It invalidates pending choices but retains the exact active `Run`, recovery
budget, fast-failure count and demotion deadlines. Source/credential/configuration changes
require a new policy after the old owned process is stopped. A no-op identical generation
preserves choices; stale writers and backwards generation changes refuse.

At launch, the supervisor checks current configuration/selection and choice, consumes a due
recovery attempt, then records `started` only for a process bound to a retained handle.
A positively proven launch failure with no remaining child uses `launch_failed`; uncertain
launch/stop evidence must not be counted as an exit or trigger another launch.
No alias, endpoint, Tailscale payload or process output is serialized as status.

The injectable probe boundary has no global lock or serial host queue. Independent host
selection futures can run concurrently. Direct and LAN checks share a finite total
selection deadline; each TCP or local status call is also bounded by the inventory's
probe budget. Wakes have a separate five-second limit. Cancelling a selection drops
its TCP sockets and status child; cancelling the policy-owned wake drops its ping
child. Termination uses only the retained process object, never a PID lookup or
process-tree search.
The native status adapter uses a fixed absolute, canonical trusted Tailscale executable
with fixed `status --json` or IP-only ping arguments, cleared environment, null
stdin/stderr and bounded status stdout (ping stdout is discarded). Windows retains
only SystemRoot/WINDIR and uses CREATE_NO_WINDOW for both commands.
It never searches PATH or accepts a command from the WebView. Runtime installation-path
trust and configuration revalidation remain prerequisites; path validation is not a
binary-signature attestation or an atomic defense against an installer replacing files.

Tests use synthetic inventory/status documents, injectable reachability and temporary
loopback listeners. A tiny independently compiled executable double exercises argv,
environment, output, timeout and cancellation contracts; it does not call Tailscale or
SSH. Linux/Windows CI fixtures do not establish installed routing, Cloudflare, account
login, cross-login ownership, or packaged Fleet acceptance.

## Connector client recovery

The Python sidecar uses `bat-remote/v2` auth plus request correlation; this repository
contains no BAT `clientResume` RPC or BAT desktop attach implementation. Browser/Tauri
views use Connector HTTP/events and share the sidecar rather than owning BAT sockets.
An upstream BAT desktop `clientResume` implementation must be configured or fixed in
BAT itself; these changes do not modify that external application.

In `hosts.toml`, `[client]` accepts three optional keys. Each host can give the same
keys to override them for itself.

| Key | Default | Effect |
| --- | --- | --- |
| `connect_timeout_s` | 10 | Limit for opening the WebSocket, and again for the wait for the authentication answer. |
| `invoke_timeout_s` | none | A minimum for the default deadline of every channel. A channel whose default is longer keeps it. A deadline that a call sets itself is used as given. |
| `reconnect_grace_s` | 120 | How long a waiting call keeps retrying after the connection is lost. |

A value is a number from 1 to 600 seconds. A string, a boolean or a number outside
that range is refused when the configuration is loaded. See
[hosts.example.toml](../../examples/hosts.example.toml).

A request connects once. If the host cannot be reached, the request fails with its
existing retry rules, as before.

A call that waits on a session (`session_wait`) retries a lost connection instead. It
keeps trying until `reconnect_grace_s` has passed since the connection was lost, or
until its own timeout, whichever is sooner. Before each further attempt it pauses for
a random time between zero and a ceiling of 1, 2, 4, 8, 16, 32 and then 60 seconds. A
connection that lasted less than 60 seconds does not start that sequence again. When
the connection returns, the same subscription receives events again and the call reads
the session state again, because the host does not replay the events of the gap.

A refused token, a changed certificate pin and an unavailable credential are not
retried. The host answers a refused token explicitly, so a connection that ends before
that answer counts as a transport failure: a read and a waiting call try again, and a
write is still attempted once.

Losing the connection still fails the requests that were in flight. A write whose
result is unknown keeps its existing reconciliation and is not sent again, and the
final checks still run immediately before each frame is sent. This recovery does not
stop, list or recreate any session.

繁體中文：`[client]` 與各主機可設定 `connect_timeout_s`（預設 10 秒）、`invoke_timeout_s`
（預設不設定；只會把較短的預設期限拉長）與 `reconnect_grace_s`（預設 120 秒），範圍為 1–600 秒。
一般請求只連線一次。等待 session 的呼叫（`session_wait`）在斷線後會以隨機延遲的指數退避重試，
直到超過寬限或呼叫本身的期限。連回後，同一個訂閱繼續收到事件，並重新讀取 session 狀態，
因為主機不會補送斷線期間的事件。token 被拒、憑證指紋不符或憑證無法取得時不重試；
主機尚未回覆驗證結果就斷線則視為傳輸失敗（讀取與等待中的呼叫會再試，寫入仍只嘗試一次）。
結果不明的寫入不會重送，也不會停止、列出或重建遠端 session。
