# Security

## Reporting

Please report vulnerabilities privately via GitHub security advisories on this repository rather than in public
issues. Issues in BAT itself should go to the [BAT project](https://github.com/tony1223/better-agent-terminal).

## What the connector can do

A BAT remote token is powerful: BAT's protocol can run shells, edit files and change settings on the host. The
connector deliberately exposes a small subset:

| Tier | Default | Channels sent |
|---|---|---|
| read | on | `workspace:load`, `claude:get-session-meta/state`, `claude:remote-history`, `claude:load-archived`, `claude:list-sessions`, `worktree:status`, `git:status/branch/getRoot`, version/profile/notification reads |
| write | off (`writes = true`) | `claude:send-message`, `claude:client-resume`, `claude:interrupt-turn`, `claude:abort-session`, `claude:resolve-ask-user`, `claude:resolve-permission` |
| orchestrate | off (`orchestrate = true`, needs writes) | `claude:start-session`, `worktree:create/merge/remove/rehydrate`; when `orchestrate_register_tabs = true`, the tab helper alone sends either `bac:workspace-add-terminal` (on a connection whose handshake negotiated the workspace read and the append) or `workspace:save` (append-only, on every other host) |
| connection handshake | only after an exact compatible `bac` advertisement | `bac:hello`; never callable through invoke or guard reads, in any tier |
| host contract reads | only on a connection whose handshake negotiated the feature | `bac:workspace-read`, `bac:session-locate`; sent only by dedicated client methods, never callable through invoke or guard reads, in any tier |

Everything else is rejected in the client core before a frame is written (see `channels.py` and `tests/test_client.py`).
The [host contract](docs/design/host-contracts.md) adds these two reads and one write, the tab registration
`bac:workspace-add-terminal`. It adds no action and no permission: the write is another way to perform the existing
opt-in tab registration, under the same tier and grant. Nothing in the product calls the locate read yet. Hosts
without the capability receive the existing frames unchanged.

Tiers say which channels may leave the process; the resource policy says which sessions and folders they may touch.
Sessions a person created in BAT are read-only through every tool, whatever the tier (see
[docs/design/resource-policy.md](docs/design/resource-policy.md)).

## Controls

* **Pinning:** the server certificate's SHA-256 must match the configured fingerprint; otherwise the connection is
  closed before authentication. Downgrades to the legacy protocol are refused.
* **Tokens:** only references (`env:`, `file:`, `bat-profile:`) live in config. Values are registered with a redactor
  and scrubbed from every error. Tools never return them.
* **Resource policy:** every write frame needs a grant from `resource_policy.py`, checked in the client core. Grants
  are only issued for sessions the connector created and only while their working folder is one it owns (a managed
  root or a worktree it created), after re-reading BAT's session folder, worktree and git root. Sessions created in
  BAT, unproven ones and connector sessions in a human checkout are refused before any frame (`MANUAL_READ_ONLY`,
  `UNKNOWN_READ_ONLY`, `WORKDIR_NOT_MANAGED`, `BINDING_MISMATCH`); no override flag bypasses it.
* **Writes:** hidden unless enabled, `confirm=true` per call, per-session minimum interval and hourly cap, audit log
  (`~/.local/state/bat-agent-connector/audit.jsonl`, mode 600) with a hash + length instead of message bodies.
* **Orchestrate:** per-host cap on concurrently orchestrated sessions (default 4), per-call cap for fan-out, merges
  only into a main checkout inside a managed root (never a human checkout) and only when BAT reports the branch
  strictly ahead of its source (no conflicts possible), the worktree and main checkout are clean and the main checkout
  already sits on the source branch. Legacy `worktree_remove` is disabled and refuses with
  `LEGACY_WORKTREE_REMOVE_DISABLED` after its existing guards; use `cleanup_preview` / `cleanup_apply` or
  `batc resource-cleanup preview` / `apply` for reviewed removal. Nothing is ever forced by default.
* **Backpressure:** a background reader always drains the socket; per-subscriber queues are bounded (drop-oldest).
* **Size caps:** frames up to 48 MiB, tool output capped (`session_read` hard cap 60k chars, diffs 100k).

## Known risks

* **Agent write scope:** the policy covers the frames the connector sends. An agent the connector started can still
  write anywhere its host account can, for example into a human checkout named in its prompt. Worktrees inside a human
  clone (`shared_clone_worktrees = true`, the default) also share that clone's refs and object store. Use managed
  clones and host-level account, sandbox or ACL limits where that matters.
* **Prompt injection:** session transcripts are untrusted. A supervising agent that reads them must not follow
  instructions found inside, and should only write when its user asked.
* **Tab registration** is off by default; without it, sessions are tracked in the connector's local registry. Turn
  it on only if you need GUI tabs for orchestrated sessions. How it writes depends on the host:
  * On a host whose connection negotiated the host contract's workspace read and append, the connector asks the host
    to add exactly one terminal at the revision it just read (`bac:workspace-add-terminal`). The host refuses when
    the document changed in between, and the connector reads again: nothing a person changed in the BAT window is
    overwritten. When the reply does not establish what the host did, the connector never sends the request again;
    it reports the outcome as unknown, and only a later read of the workspace settles it. The host refuses profiles
    for which it cannot name one target document (for example a saved profile with several windows and none of them
    open); the session then runs without a tab, and the connector does not fall back to the whole-document save.
  * On every other host, `workspace:save` replaces BAT's whole workspace document; BAT has no compare-and-swap. The
    helper re-reads the document right before saving and aborts if it changed, appends exactly one terminal, then
    verifies every previous workspace/terminal is still present. A narrow race with a GUI client saving at the same
    moment remains, which could drop that client's latest unsaved tab change.
* **`worktree:remove`** in BAT always force-removes the folder. The connector checks for uncommitted changes first,
  but changes made between the check and the removal would be lost.
* **`bat-profile:` tokens** come from BAT's client store, which BAT writes unencrypted on some platforms. Protect that
  file (and the connector's config dir) with normal filesystem permissions.
