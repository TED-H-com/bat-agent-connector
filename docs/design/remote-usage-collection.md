# Remote host-local usage collection

[Agent resource observations](agent-resource-observation.md) can include files on
configured Fleet hosts as well as files on the central machine.

The central Python daemon **pulls** metrics over the existing restricted SSH
host-helper transport. Each source optionally names a configured Fleet host;
a managed installation reads its alias from `[managed_setup.ssh_hosts]`.
The daemon also accepts aliases from `[verification.ssh_hosts]` in the task
settings file. SSH uses `BatchMode=yes`,
`StrictHostKeyChecking=yes` and `ConnectTimeout=10`, reusing administrator provisioned keys and trusted
known-host entries. There is no new secret, listener, BAT channel, account login
flow or provider request.

```toml
# The Fleet host example-node must already be configured in this document.
[managed_setup.ssh_hosts]
example-node = "example-node-ssh"

[usage]
interval_s = 60

[[usage.sources]]
source_id = "example-coding"
workspace_id = "ws_11111111111111111111111111111111"
host = "example-node"
adapter = "codex-rollout-v1"
path = "/srv/example-observations/coding.jsonl"
session_id = "example-session"
role = "implementer"
```

Omitting `host` preserves central-local collection and its existing binding hash.
Unknown host names are configuration errors. Host name, endpoint, pinned BAT
identity and profile enter the remote source binding hash; changing that identity
produces `binding_changed`, withholding history until a new reviewed source ID
is configured. Remote paths are absolute POSIX paths, even on a Windows central.
Only local sources expand `~`. Path and session uniqueness are scoped by host.
The configured SSH alias also enters the persisted binding. Changing it requires
a new reviewed source ID and fences an in-flight read.
Without an SSH alias, a new source shows `host_unreachable` without a read or
stored row and starts normally once an alias is configured. Removing an alias
from a stored source withholds its history as `binding_changed` until the same
alias is restored, then collection resumes at the saved cursor. No URL or credential appears in the projection.

## Helper, durability and privacy

The fixed version-1 helper runs with `python3 -I -S -B -c`. Central ships the exact
`read_page`, usage adapters and ISO timestamp parser source in an isolated
in-memory package; there is no second parser, remote installation or file write.
The source grant (adapter, absolute path and original session identity) is
embedded in this fixed helper code. Stdin accepts only version, cursor and
allowlisted parser state; it cannot choose another path or executable. The helper
requires Python 3.10+ and POSIX no-follow directory/file opens. An older Python exits
before loading the modules. Central reports `host_unreachable`, shown as
“Unavailable” or “無法取得” in the Dashboard. Every parent and
leaf is opened without following symlinks; only regular files are read. There is
no glob, home scan or session discovery. Sources remain read-only grants, never
proof of management ownership.

Only normalized sample identity, timestamps, bounded token counters, allowlisted
model/version context, parser state, cursor digests/file identity and allowlisted
quota windows return. Conversation content, prompts, tool arguments, cwd, raw
paths, session identity, account data and credentials do not return. Central
validates the exact response shape before any journal write. Diagnostics use
fixed codes and never log SSH stderr, request bodies or helper source.

The host's append-only JSONL is the offline buffer. Central retains the cursor
on `host_unreachable`, malformed/oversized replies and parse failures. Reconnection
continues from the committed offset. Rotation, truncation and detected rewrites
remain `source_changed`; they do not trigger an implicit reset. Samples keep the
existing SHA-256 adapter-key identities scoped by source ID and existing conflict
semantics, so replay does not double count. Cursor, parser, quota and samples
commit together under the collector lock, with owner lease and binding checks
before commit. Schema is unchanged: no `user_version` allocation or data step.

Each cycle reads at most one page per configured source (at most 64 sources fleet-wide,
hence at most 64 pages per host). Existing page limits remain 2,000 lines,
approximately 2 MiB plus one bounded 1 MiB line. Requests are at most 16 KiB.
Only stdout carries the reply. More than 2 MiB on stdout is `invalid_reply`,
including any trailing whitespace. Central buffers at most the first 8 KiB
of stderr for diagnostics and drains and discards the rest without logging it.
Both streams share the same 30-second exchange deadline. A long login banner
on stderr does not invalidate a reply. On timeout, cancellation or
reply overflow, central kills the local SSH process. Both pipes share one
additional two-second cleanup grace. If a proxy still holds either pipe open,
central stops waiting for EOF and preserves the original outcome. The local
SSH process is reaped independently of the proxy.
After the first `host_unreachable` in a cycle, the remaining eligible sources on
that host inherit the same status and check time without another SSH attempt.
Their cursors and parser state are unchanged. The next cycle tries the host
again. Other hosts and central-local files continue normally. All other errors,
including `invalid_reply`, affect only the individual source. A helper error
retains prior facts but withdraws their current projection.

## Read model and UI

`features.pm_resources.version` stays 1; `remote_collection=true` and
`remote_hosts={transport:"ssh_pull",helper_version:1}` advertise support.
Rows expose `host` (configured Fleet name, null for central-local), `host_id`
(Fleet name or durable central server ID), and `host_kind` (`fleet_host` or
`central_local`). Daily series include `host`. Sources across hosts share the
existing workspace resource response; clients may group by `host` without an
additional aggregate that could hide incomplete metrics. Dashboard source labels
include the configured host in both languages; unreachable is localized as
unavailable. Shared browser assets are regenerated from `desktop/src`.

Unavailable/unknown usage is null, never zero. `host_unreachable` contributes no
totals or daily series and supplies no fresh quota. Existing complete-day rules
are unchanged. `coverage_at` uses the **central clock immediately before the
remote request starts**, not the remote clock or response/commit time. This is
conservative for network delay and avoids trusting host clock skew for coverage.
The source log's original observation timestamps still determine sample dates.

Remaining work: graphical source binding/discovery, additional named adapters,
account/pool federation, accepted-delivery attribution, capacity, forecasts and
policy execution remain open. Real SSH installation, real BAT/model acceptance
and physical-mobile acceptance are not established by the offline fixtures.
