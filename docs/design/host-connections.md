# Host connections: the application profile is the connection

This page is the reference for how the central reaches a BAT host when the same
person also uses the terminal application. It describes the first part, which is
implemented on the server side, and lists the later parts in order. It is a
design contract, not a statement that anything is installed or tested on a real
host.

## The model

The terminal application's remote profile (`profiles/index.json` plus the
application's token store) is the host connection. Its address, certificate pin,
token, SSH route and display name are kept there and nowhere else as an authority.
The central does not keep a second list that a person edits. A central host that
was created from an application profile records which profile it came from
(`token_ref = "bat-profile:<id>"` and `bat_profiles_dir`) and the address, pin and
remote profile it accepted (`url`, `fingerprint`, `profile_id`). With
`follow_profile = true` the next connection uses the current address of that
profile while its certificate pin matches. An open connection stays open.
The saved address, pin and remote profile still identify the same history and
evidence. Following never rewrites them or moves records to a new host.

The address is a route because the TLS context checks neither name nor chain.
Before sending the token, the client checks the peer certificate against the
pin accepted for this host. A new address therefore cannot receive the token
without presenting that certificate and proving possession of its private key.

The Git SSH alias is configured separately and does not follow the address.
SSH checks the host key for that connection.

### One authority per fact

| Fact | Authority | Where it is kept |
| --- | --- | --- |
| Identity of the connection | the application | profile `id` |
| Address | the application | profile `remoteHost`, `remotePort` |
| Certificate pin | the application | profile `remoteFingerprint` |
| Token | the application | the application's token store, looked up by profile id |
| Route | the application | profile `sshTarget` |
| Display name | the application | profile `name` |
| Autostart | the application | `activeProfileIds` |
| Accepted identity for history and evidence | the central | host `url`, `fingerprint`, `profile_id` under one host name |
| Work policy (writes, orchestrate, managed roots, confinement, Git transport, timeouts) | the central | host table in `hosts.toml` |
| Remote profile the central works in | the central | host `profile_id` |
| Host identity `hostId` | the host | observed only, see [host contracts](host-contracts.md#identity-and-authorization-boundaries) |

The remote profile the central works in is the central's own choice. Setup can
already select a remote profile other than the application's `remoteProfileId`
through source discovery, so it is never compared with the application.

## The follow rule

### Configuration

One optional boolean key in a host table:

```toml
[hosts.build-box]
url = "wss://build-box.example:9876/"
fingerprint = "AA:BB:...:FF"
token_ref = "bat-profile:build-box"
bat_profiles_dir = "/path/to/application/profiles"
profile_id = "default"
follow_profile = true
```

- The default is `false`. A host without the key parses exactly as before.
- A value that is not a boolean is a configuration error.
- `follow_profile = true` requires a `token_ref` of kind `bat-profile`; any other
  kind is a configuration error that names the host and the rule.
- The profile directory is the host's `bat_profiles_dir`, or `[bat].profiles_dir`
  when the host has none, or the platform default when neither is set. This is the
  same directory the token reference already reads.

### The check

Before every connection of a following host, and before its token is resolved, the
central reads the application's profile list from that directory with the
existing bounded, read-only listing reader. One function
(`connection_sources.profile_source`) answers with the profile id, its name when
readable, the validated URL for an in-step following host, and one state:

| State | Meaning |
| --- | --- |
| `""` | complete remote profile, no SSH route, valid address and matching pin (copied hosts also require a matching address) |
| `DATA_DIRECTORY_UNAVAILABLE`, `DATA_DIRECTORY_INVALID`, `DATA_DIRECTORY_UNREADABLE` | the directory cannot be selected or read (the existing reader codes, unchanged) |
| `PROFILE_INDEX_UNAVAILABLE`, `PROFILE_INDEX_INVALID` | the index cannot be read or parsed (the existing reader codes, unchanged) |
| `PROFILE_MISSING` | no complete remote profile with that id, or an invalid route address for following |
| `PROFILE_ROUTE_UNSUPPORTED` | the profile has a non-empty `sshTarget` |
| `PROFILE_DRIFT` | the certificate pin changed, or for a copied host the address changed |

- The profile id is matched exactly, as the token lookup matches it.
- A following host dials the URL from the very same check. The address must
  pass setup's `setup_endpoint` validation, including an explicit port.
- Copied WSS addresses match by case-insensitive host name and port. An omitted port
  means 443 for comparison. Setup still requires and writes an explicit port.
  Only an empty path or one slash is allowed. Credentials, queries, fragments
  and invalid addresses count as drift. Pins use the existing fingerprint
  normalization (64 uppercase hex digits, colons and a `SHA256:` prefix removed).
- An entry that is present but incomplete, ambiguous or local is reported as
  `PROFILE_MISSING`: the listing reader records skipped entries only by position,
  so it cannot say which id was incomplete.
- A route is checked before the address. With `sshTarget` set, `remoteHost` and
  `remotePort` describe the server as seen from the SSH server, not from here.
  The reader reports only whether a route is present, never its value. A route
  counts as present when `sshTarget` is a string with non-space characters or any
  other non-null value.
- The remote profile id (`remoteProfileId`) is not compared.

Parsing a 200-profile index with the listing's strict JSON rules takes several
milliseconds, so the parsed list is kept per index file and reused only while the
file's identity (device, inode, size, modification and change time in nanoseconds)
is unchanged. Each check still selects the directory and reads the file's metadata;
any edit by the application replaces or rewrites the file and is seen by the next
check. The cache holds at most a few directories and never holds tokens.

### What is never dialled

When the state is not empty, the client raises `ProfileOutOfStep`, a kind of the
existing `ConnectionLost` error, with the host name and the state code. No socket
is opened and the token is not read. Every BAT connection of the central goes
through the same client method, so this covers the API and MCP reads, the CLI,
Inventory refreshes, and setup's connection test on apply. A caller that waits
for a lost connection gets the refusal at once: unlike a failed transport, it is not
retried within the host's reconnect grace, because its answer would not change. The
next request checks again, so a corrected profile connects on that request.

A refusal ends the request immediately without a retry delay or a reconnect
failure record. A `ProfileOutOfStep` leaving a client call proves that the call
sent nothing. If an earlier attempt lost the connection, the client raises that
loss chained from the refusal. The earlier frame may have reached the host.

Inventory records the state code itself as the host's `failure_reason`, and the
setup connection envelope reports it as the reason of the `transport` facet with
the value `unavailable`. A refused host is therefore recognisable by its code and
not only as unreachable.

A host that does not follow behaves exactly as before in every path. For such a
host that still refers to a profile, the state is information only. The client
dials the saved address. `batc hosts` also reports a changed route or certificate,
including with `--no-probe`.

### Older Connectors

An older Connector ignores host keys it does not know. It reads `url`,
`fingerprint` and `token_ref` as before and connects without the check. Because
the accepted values stay in the file, every reader of `url` and `fingerprint`
keeps working and evidence bound to them stays valid.

## Setup and API

Discovery and reviewed `setup.host` support a saved remote profile (`bat_profile`),
a pasted credential (`staged_secret`) or **This computer** (`bat_local_host`).
The last uses [the application's private export](local-host.md#application-sharing-contract).
Send only `import_local_host: true` to select it. Combining that flag with
`import_profile_id`, `url`, `fingerprint`, `secret_ref` or `follow_profile: true`
is refused. The server profile defaults to `default` or follows the discovery choice.

Setup saves the reviewed address, pin and absolute `file:` reference. The next
connection picks up token rotation and follows a shared port change while the
certificate matches. Replacing a profile reference ends profile following.
Setup's `local_host.hosts` identifies the hosts using this file even after sharing
stops. Changing the saved address, pin or server profile through setup still
requires a new host name. Local Git still requires separate confirmation.

- `setup.host` accepts `follow_profile` (boolean).
  - With `import_profile_id`, `true` additionally requires that the profile has no
    SSH route (`PROFILE_ROUTE_UNSUPPORTED`, 409). The entry is written as before
    plus the key. Selecting the same profile again for a following host or
    enabling following for a copied host keeps the accepted URL even after a
    move. A new pin on reimport or a different remote profile still returns
    `HOST_IDENTITY_CHANGED`. To accept a new certificate, create a new host
    from the profile under a different name. The old host retains its history.
  - Without `import_profile_id`, on an existing host whose `token_ref` is
    `bat-profile:<id>`: `true` requires the state `""`, otherwise 409 with the state
    code; `false` removes the key.
  - Preview, admission and apply check every candidate that follows, including
    permission edits that keep following. A mismatch returns 409 with the
    profile state. Turning following off remains possible in every state.
  - `true` on any other host is `INVALID_PARAMS`.
  - Following belongs to the referenced profile. Replacing its credential with
    a secret ends following. Importing a different profile also ends following
    unless the request explicitly enables it for the new profile. Keeping the
    same reference preserves the choice by default. A no-op leaves the document
    byte-identical.
  - Preview lists changes to `follow_profile` even when the parameter was
    omitted. The review digest covers the parameters and both document revisions.
- Setup profile rows add `ssh_route` (boolean) and `hosts` (central host names
  whose `token_ref` names the profile).
- Setup host rows and `GET /api/v1/hosts` rows add `source`: `{"kind": "manual"}`
  or `{"kind": "bat_profile", "profile_id", "profile_name", "follow", "state"}`.
  A following profile with an empty state or a valid matching share (still
  `manual`) adds `source.url`, the address for the next connection.
  The setup row's top-level `url` remains the saved one.
  Each request reads each profile directory once.
- `GET /api/v1/capabilities` and the setup state announce the rule with
  `profile_follow_contract_version: 1`.
- `batc import-bat --follow` checks each parsed candidate with `profile_source`
  in the selected directory and writes `follow_profile = true` only for matches.
  Standard error names skipped profiles, explains SSH routes or gives the state
  code, and describes importing without following. Both modes bracket IPv6
  addresses exactly once.

Field details are in [API v1](api-v1.md).

## What is never copied

- tokens, the application's keyring entries and the host's own server token or
  certificate;
- window and workspace snapshots, process or index locks, launch receipts.

The central reads the application's index, token store and shared export read-only. It never
writes, locks or rewrites any file of the application.

## Known incompatibilities

1. **Data directory.** A host created from a profile binds the directory it was
   read from (`bat_profiles_dir`), so following never guesses the directory again.
   Profile lookup keeps its existing defaults. On macOS and Linux it uses
   `org.tonyq.better-agent-terminal` even when the earlier `BetterAgentTerminal`
   directory exists. On Linux it also ignores `XDG_DATA_HOME`. Windows prefers
   `BetterAgentTerminal` under `APPDATA`. Only **This computer** uses the
   application's order, including `BAT_TAURI_DATA_DIR` and Linux XDG roots.
2. **SSH routes.** Profiles with an SSH route cannot be followed yet. They are
   refused with `PROFILE_ROUTE_UNSUPPORTED`, and the central never dials their
   `remoteHost:remotePort`.
3. **Encrypted token store.** An encrypted token store is not decrypted here. The
   existing `TOKEN_STORE_ENCRYPTED` code and its guidance stay as they are.

## Later parts, in order

1. **The application's profile screen shows and starts Dashboard use.** A profile
   shows whether the central uses it and offers to use it through the same
   reviewed setup operation; this needs the Dashboard window inside the
   application.
2. **The application passes its data directory to the local central.** The
   application starts its local central with its resolved directory, and the
   central's default order is aligned with the application's.
3. **SSH routes through the application's own tunnel.** The central asks the
   application for a forwarded local endpoint for a profile with a route and dials
   it with the same pin; `PROFILE_ROUTE_UNSUPPORTED` goes away.
4. **One shared connection per host.** The central's traffic to a host and the
   application's windows share one connection or one route, depending on the
   owner's decision below.

## Decisions that belong to the owner

- The program identifier and its effect on the application's data directory.
- Signing of the desktop programs.
- Whether the central may keep reading the application's token file directly.
- The meaning of "one shared connection": a shared session or a shared route.
