# Theater — architecture

This document explains *why* Theater is shaped the way it is. The README covers
what the commands do; this covers the constraints that produced them, and the
alternatives that were rejected along the way.

This document tracks the current state of the code, and where the two
disagree, the code wins.

---

## 1. The one constraint that shapes everything

MCP has no server-initiated turn.

An MCP server cannot wake an agent up. It answers when the agent calls a tool
and is silent otherwise. There is no push, no interrupt, no way for the daemon
to hand a running Claude Code session a new instruction through the protocol it
is already speaking.

Every significant decision in Theater follows from working around that:

| Consequence | Why it follows |
|---|---|
| a verified terminal route is required for terminal delivery | a provider owns the physical terminal and can prove its current identity |
| origin and addressability are separate | provenance does not manufacture a live delivery route |
| replies come back through `await`, not a callback | the reply must be the return value of a tool call the agent already made |
| the daemon reads transcripts off disk | an agent mid-tool-call makes no MCP calls, and that is exactly when you want to know what it is doing |

If MCP ever grows a server-initiated turn, terminal providers become optional
for more harnesses. Until then a provider or native runtime is the load-bearing
physical route for inbound work.

---

## 2. Map

```
  regie package                 agent MCP servers
  ┌───────────────┐             ┌───────────────┐
  │ Textual UI    │             │ stdio clients │
  │ tmux bridge   │             │               │
  └───────┬───────┘             └───────┬───────┘
          │ public frontend NDJSON       │ private MCP/RPC
          ▼                              ▼
  ┌─────────────────────────────────────────────────────────────┐
  │                        Theater daemon                        │
  │ registry ── operations ── journal ── SQLite ── observation   │
  └───────────────────────────┬─────────────────────────────────┘
                              │ provider callback / native route
                              ▼
                 provider-owned terminals and processes
                 (the Régie bridge may own a tmux server)
```

Three kinds of process:

- **the daemon** — one per machine, holds all state, owns the socket
- **MCP servers** — one short-lived stdio process per agent, a thin client
- **Régie** — an independent Textual package and optional persistent tmux
  provider bridge; both use only the public frontend API

The daemon is the sole SQLite writer and coordinates durable operations. A
terminal provider owns terminal/process execution; MCP servers and Régie do not
write daemon state directly.

---

## 3. Identity, origin, and physical routes

Participant origin is durable provenance, not a route or a policy decision.
The current terminal or native route is an independently fenced identity.

| Origin | How it got here | Route | Addressable |
|---|---|---|---|
| `spawned` | Theater accepted a launch | provider or native binding may arrive later | only while the route is currently verified |
| `adopted` | a provider reported an existing terminal | exact terminal/incarnation/occupant identity | only while that binding is live and compatible |
| `external` | an outside participant registered | no terminal route is implied | only while an independent delivery route is verified |

`Participant.addressable` is not a permission flag. It is a physical statement:
it is true only when the committed projection has a usable, current delivery
route. A healthy-looking historical binding, origin, name, or operator
authority cannot manufacture it.

### How a participant acquires an id

Three routes, in descending order of confidence:

1. **argv** — `theater mcp --id <id>`. The spawner mints the id *before* the
   pane exists, precisely so it can be baked into the child's MCP config.
2. **`$THEATER_ID`** — fallback for the same case.
3. **`hello` with no id** — the daemon mints one and files the caller by
   whether it reported a pane.

Route 1 exists because of a specific bug in the middle of the stack: the MCP
SDK replaces the inherited environment with a six-variable allowlist
(`DEFAULT_INHERITED_ENV_VARS` in the SDK's `mcp/client/stdio.py`). Environment
variables set on the tmux
window do not reach the MCP server process. `$TMUX_PANE` is lost the same way.
The MCP process therefore cannot manufacture a trusted terminal binding;
addressability arrives through a verified provider or native-runtime route.

The participant id belongs to Theater; `session_id` belongs to the underlying
harness and is the opaque value accepted by `spawn_session(resume=...)`. The
observer fills it in only after finding the participant's transcript, so the
agent-facing `whoami`, `list_participants`, and `spawn_session` records may
initially omit it. A later `whoami` or `list_participants` call reads the
persisted value once discovery has completed. Like the rest of the machine-wide
participant list, session ids follow Theater's single-user trust model; they are routing metadata, not
authorization tokens.

Participant names are recyclable aliases of live participants: they make
current interaction readable without becoming historical identifiers. A name is
stored in `participant_names` and survives a daemon restart; death releases it
(the row is dropped, or ignored and purged at the next start) and the mask can
go to another participant. Uniqueness among live participants is enforced by the
registry, not by an index. Names persisted nowhere before this table existed, so
the first start after upgrading assigns fresh ones once.
Descriptions are different metadata. They are bounded, persisted with the
participant row, retained after death for résumé discovery, and inherited by a
resumed successor unless the caller explicitly replaces or clears them.

Transcript identity has its own provenance ladder:

- `heuristic` — cwd/time or newest matching transcript; useful for candidates,
  never enough to attribute text to a participant.
- `operator` — a same-UID operator ran `theater bind <id> <candidate>
  --confirm-id <id>` after inspecting `theater candidates <id>`.
- `proven` — the daemon matched process-local evidence, such as Codex process
  correlation, to the participant.
- `exact` — the daemon constructed or received exact evidence: spawn/resume
  session ids, Claude lifecycle receipts, or equivalent process receipts.

Spawned sessions are trusted by construction where the launch plan supplies
identity. Adopted Claude, Vibe, OpenCode, and unproven adopted Codex sessions are not:
the observer may keep screen-only status live, but `send` and `read_transcript`
refuse with `transcript_untrusted`/correlation errors until provenance reaches
operator/proven/exact. This is deliberate recovery workflow, not a missing
autobind. A same-UID process that can run `theater` can bind, just as it can
kill; the stable-id confirmation protects against operator mistakes, not a
malicious local user.

A newly spawned provider-controlled Codex child may have no rollout until its first
prompt. Its participant-scoped source waits without selecting a sibling by cwd/time.
`transcript_identity.pending=true` (with state `missing`) distinguishes bootstrap from an ownership
conflict: verified terminal routing and human-absence checks still permit the first
send, but no transcript text or completion is attributed until ownership is proven.
Multiple eligible process-owned root rollouts remain ambiguous and block sending.

Trusted provenance can later lose transcript identity without losing the pane.
Theater derives `transcript_identity_lost` when a trusted pin is positively gone
or no longer a file, or when a newer eligible same-harness/cwd/domain candidate appears
while the pin is inert and the screen is positively WORKING. Elapsed time alone
never triggers it. The old `transcript_location` stays pinned; heuristic
candidates are shown to the operator but never auto-adopted. While quarantined,
screen status continues, but transcript attribution, turn completion, `send`,
`read_transcript`, `recall_read`, and `resume` refuse with candidates/bind
recovery instructions. No participant state column stores this: the condition is
detected only by the observer, cached for the watcher lifecycle, and replayed
once from the audit stream after restart. Active loss audit rows are exempt from
bus age collection; a later bind, transfer-unbind, or trusted attach clears the
replay state and makes the older loss row retention-eligible again.
Generic source failures such as `EIO`, permissions, or an unavailable OpenCode
database retain the binding and use the ordinary observation-failure grace;
they are not identity evidence.

Resume is also provenance-gated. A session id may be resumed only when Theater
has a trusted owner row for that harness/session id and every trusted owner for
that id is dead. A live participant's session id is refused even when exact:
live work goes through `send`, while resume continues dead sessions without two
processes appending to the same harness session.

Terminal runtime identity is independent of the provider connection generation.
A provider declaring `terminal-runtime-identity.v1` reports the same opaque,
nonempty string (at most 4096 characters) in `facts.runtime_identity` and each
terminal's `occupant.runtime_identity`. It stays stable across bridge reconnects
and changes when the underlying terminal runtime is replaced. Exact occupant,
process, and terminal-incarnation checks still apply.

A complete verified inventory can retire only that provider's bindings with
usable, different persisted runtime identity. Reconnecting to the same runtime
preserves its participants and jobs; incomplete or stale reports cannot prove
replacement. A complete report must supply identity once its capability, legacy
contract, or retained evidence establishes that duty. Dropping a capability does
not erase it. First identity evidence alone is not a restart.
Unusable stored identity can retain the reporting duty, but cannot prove
replacement. A stray legacy key in a non-tmux binding creates no tmux duty.

One compatibility adapter accepts legacy `tmux_server_identity` reports and
stored bindings. Régie's existing report and occupant shapes stay valid; dual
identity fields must agree. Generic incidents use `terminal_runtime_restarted`
and provider-neutral recovery guidance. Legacy incidents retain their tmux
errors, events, and metadata for `theater-recover-tmux`; historical database and
API fields remain compatible.

---

## 4. Transport

Newline-delimited JSON over a unix socket. Deliberately **not** JSON-RPC.

```
-> {"id": 1, "method": "participants.list", "params": {}}
<- {"id": 1, "ok": true, "result": [...]}
<- {"id": 1, "ok": false, "error": {"code": "not_found", "message": "..."}}
```

`PROTOCOL_VERSION = 1` in `theater/protocol.py`. JSON-RPC was rejected because
nothing here needs batching, notifications, or a standard error registry, and
the framing above is auditable by eye with `nc`. Errors carry a `code` that
maps to a `TheaterError` subclass, so a client can branch on `busy` versus
`human_present` without parsing prose.

Requests may carry an optional top-level `_meta` object for W3C trace-context
propagation (see [§13](#13-observability)). This is an additive extension: old
daemons already ignore unknown top-level keys, new daemons accept requests
without `_meta`, and no protocol version bump is needed. Trace metadata lives
in `_meta`, never inside `params` — handlers must not see or reject it.
Receivers ignore unknown or malformed `_meta` keys.

The public frontend API is a distinct, versioned NDJSON contract with mandatory
handshake, role/capability negotiation, bounded frames, and exact request
correlation. Its SDK is connect-only: it never starts a daemon, provider, or
bridge. Régie uses dedicated public lanes for state following and operation
waits; private agent RPC remains a compatibility transport for MCP and CLI
management commands.

CLI/MCP termination also records a durable operation before provider dispatch.
Provider reports reconcile only receipts tied to known operations or controls;
unknown receipt ids are returned as `ignored_operation_ids` without changing
jobs or participants or rejecting otherwise valid inventory. Régie archives
those receipts for inspection instead of replaying them on every reconnect.

The daemon exposes 48 methods (`theater/daemon/rpc/`); the MCP tools
number 23 (`theater/mcp/server.py`), registered under bare
names — namespacing is by server name, not a tool prefix. Agents in fact see
two servers: `theater` carries everything except `await_sessions`, which lives
on a separate `theater_wait` stdio server so a cancelled long wait can never
delay a control call. The two sets are not the same and should not be:
`shutdown`, `adopt`, and `bus.tail` are operator verbs, not agent verbs.

Skills use the same boundary. `skills.list` and `skills.load` discover and
validate packages in the daemon; the MCP tools only forward. Listing returns
bounded metadata and diagnostics without instruction bodies. Loading accepts
one canonical name and returns that validated `SKILL.md` verbatim. This keeps
filesystem access out of per-agent MCP processes and prevents broad skill
discovery from consuming agent context.

Packages live at `theater/skills/builtin/<name>/SKILL.md` or
`$THEATER_HOME/skills/<name>/SKILL.md`. A package contains no executable code or
auxiliary files. Enabled MCP-server manifests may explicitly register packages
at `skills/<name>/SKILL.md` inside their own directory. Those files are loaded
once with the plugin and merged into the same global namespace. Bundled and
user names remain authoritative; conflicting plugin registrations are rejected
without disabling their sidecars. Invalid declared plugin skill packages make
that plugin invalid.

Built-ins can be refused individually through the `[skills] disabled` list in
`config.toml` — a built-in-only denylist. User and plugin skills are
unaffected; every built-in is validated *before* the denylist filters, so a
broken Theater installation stays fatal rather than being hidden by the
setting; names Theater does not bundle are tolerated. The daemon threads the
list into `skills.list` and `skills.load` alike, so a disabled built-in is
neither listed nor loadable.

A sender can also hand a skill to another agent: `skills=[...]` on `spawn` or
`send` names skills the daemon resolves at admission from the same snapshot as
`skills.load`, so an unknown or disabled skill is refused before anything is
created. Each skill is rendered without its frontmatter as a labelled
`[Theater skill …]` card (source, content digest, sender) and placed by one
composer, `daemon/skill_cards.py`: task first, then any handoff card, then the
skills, with response-format guidance keeping its own place. The task stays first
because completion matches a turn by the prompt's opening characters. Attached
skills are bounded to `SKILL_ATTACH_MAX_BYTES` (16 KiB) combined, need a prompt,
and are refused with `amend` on an active turn and with a resume that cannot
carry a prompt. They are pinned when admitted: a gated handoff stores the
rendered cards in its request. Nothing is inherited; a child gets only the
skills its spawner names. Handoff cards quote a source's task without its skill
cards and neutralise forged skill markers in quoted output.

A play is a skill directory holding `PLAY.toml` beside one member package per
position and task role; members are named `<play>/<member>` and a bare play
name is never a skill. `PLAY.toml` is data only (`theater/skills/plays.py`): a
description, the master position, which positions each position may give, and
which positions each task role fits, plus optional `plugins` dependencies,
per-position `[plugin_permissions.<plugin>]` grants, and a `disposable` list of
non-master positions. Disposable is a declaration, not a gate: `terminate_session`
consent stays prose, and the list only tells agents (through `whoami` and
`list_skills`) which positions they may retire without asking the user. The rules
JSON omits an empty list, so rules pinned before it keep their digest. A play is
disabled by its name. The MCP `list_skills` asks for `grouped` output and an
optional `play`; the CLI and frontend keep the flat list.

MCP plugins may declare data-only `plays` alongside standalone `skills`.
Discovery admits all members together or rejects the entire colliding play.
Dependencies and grants are pinned with the rules; empty fields preserve historical
digests. Admission requires enabled dependencies and participant attachments,
launch planning checks rendered sidecars, and queued play assignments recheck both.
The `PLAYS_READ` capability supplies authenticated `plays.context`, `plays.members`,
and `plays.instances_status`; plugin tools enforce their own position permissions.
Beads provides the default hierarchy play and owns one isolated board per instance,
including serialization and TTL retention. Theater's orchestration SQLite remains
daemon-owned. See [MCP-server plugins](mcp-server-plugins.md#plays).

Membership is daemon state (`daemon/plays/`, tables `play_instances`,
`play_members`, `play_assignments`). An agent's own `skills.load` of a master
skill names its caller and starts the play, pinning the rules JSON and digest
on `play_instances`, unless a live play holds the caller, an ancestor, or anyone
in its subtree; reads that name no caller (CLI, frontend) start nothing.
A spawn attaching a master skill seats its child as master in the accepting
transaction. A membership is active only while its master is not `dead`, so the
master's death ends the play for everyone without a write, and an agent holds at
most one active membership. Rows are keyed by a fresh instance id per start, so
GC stays bounded: it deletes a participant's own play rows and the one instance
it mastered, never its members' rows in bulk, and an id the registry re-creates
after GC can never revive an ended instance. `whoami` reads its own record with
`participants.get(self_view=true)`, whose `play` adds `spawn_options` from the
instance's pinned rules (each child position with the roles that fit it), or reports
an unpositioned descendant's governing play with none; other participant reads keep
the membership-only `play`. While a play is live, every spawn below its master —
MCP, CLI, frontend, deferred, resumed — is checked in
`_prepare_spawn_operation`, inside the transaction that accepts it: the spawner's
own position must allow exactly one attached position, at most one fitting role
rides along, and anything else is refused with `play_refused` and what is
allowed. Outside a live play only a master skill can be attached; positions and
roles are refused, since nothing could seat them (loading any skill stays free).
A deferred spawn is checked when admitted and again when it launches; a resumed
member keeps its position while its master lives, resumed only by an agent whose
position may parent it. A `send` carrying play skills is bound, in
`play_assignments`, to the position its target holds or, from a direct parent,
is given; the binding is held from reservation, so an accepted delivery settlement
applies an assignment at once. After an uncertain (`unknown`) delivery only exact
native evidence proves arrival: completed terminal evidence for the message's own
named native turn. Transcript turn matching and rescue never grant, because an
empty `heard` or a shared 120-character prefix cannot tell which message a turn
answered, and a position cannot be revoked. Known limitations: an uncertain
delivery to a terminal-hosted target never assigns, and until proof arrives the
target is unpositioned, so a spawn it tries in that turn is refused even if the
message arrived. Resend: if the target still shows no `play` position once that
message's job has ended, its direct parent sends the position again; an earlier
binding proven later is a no-op for the same position.
Queued dispatch rechecks the binding: if the play ended or the position no
longer fits, the message fails unsent with `play_refused` rather than delivering
obsolete instructions; ordinary sends are untouched. Adoption never moves a live play's
member inside another live play, and inside one a positioned target needs an
adopter whose position may parent it; an unpositioned target is assigned later.

---

## 5. State

One SQLite file, `$THEATER_HOME/var/state/theater.db`, owned exclusively by the daemon —
every other process reaches it over the unix socket.

The home root contains the user-managed `config.toml`, `plugins/`, and `skills/` entries.
Theater-managed state, runtime files, logs, and participant data live under `var/`. Each
participant owns one `var/participants/<id>/` subtree, while plugin-global state lives under
`var/state/plugins/<name>/`.

### Clean-break home migration

The home-layout change does not migrate runtime state:

1. Stop Theater, including MCP sidecars and the daemon.
2. Stage `config.toml` and the complete `skills/` tree outside `$THEATER_HOME`.
3. Archive or discard the old home, then create or reinstall the fresh layout.
4. Restore `config.toml` and `skills/`, removing obsolete plugin `state_path` settings.
5. Reinstall or relink user plugins under `$THEATER_HOME/plugins/`, then start Theater.

The database, participants, transcripts, logs, usage history, and plugin state start empty. An
archived database is for reference only and must not be restored into the new home.

| Table | Holds |
|---|---|
| `participants` | the registry: id, harness, immutable origin, cwd, branch, parent, status |
| `jobs` | one row per unit of delegated work, keyed by handle |
| `bus` | append-only activity feed |
| `touch` | which paths each job changed, and the shas it moved them between |
| `meta` | small key/value durable state — currently the send-sequence counter |
| `budgets` | per-tree accounting — created, not yet used |
| `global_scratchpad` | machine-wide bounded coordination facts with write-based TTL expiry |
| `participant_artifacts` | validated participant-owned files, recorded for GC |
| `participant_mcp_plugins` | one row per participant-scoped plugin sidecar: credential verifier, grants, path |
| `named_worktrees` | named shared worktrees Theater created, keyed by repo and name |
| `usage` | per-participant model usage samples, for `theater stats` and cost estimation |
| `participant_runtime_bindings` | native wiring per participant: wiring, backend generation, lifecycle phase, endpoint, verified pid + start identity, native session id, protocol facts |
| `control_operations` | durable control state: operation id, kind, transport, delivery phase, native turn identity, queue position |
| `native_terminal_evidence` | exact terminal evidence keyed by generation/session/turn — finishes a job exactly once |

The store is **synchronous on purpose** and remains on the daemon's event loop.
Queries must be bounded and use indexes: journal follow seeks from its sequence
cursor, including when no new events exist. Scanning retained history on every
idle follow can block all agents for hundreds of milliseconds.

Journal retention reads a bounded sequence prefix and removes only complete
expired groups. It checks the oldest row first instead of grouping the entire
journal for a no-op sweep. Background WAL checkpoints are PASSIVE, with zero
lock-wait timeout on a fresh worker-owned connection; Store never crosses threads.
Usage footer summaries reuse exact results only while both cutoffs stay between
the same neighboring usage timestamps. Successful inserts and timezone changes
invalidate reuse; no TTL or rounded cutoff can serve stale totals.

Scratchpad rows are global to the machine, bounded, and expire from successful
writes; reads never extend their TTL. Workspaces are independent durable
resources: natural completion, provider disconnection, and retention sweeps do
not delete them. An explicit kill submits cleanup of a recorded, verified unique
Theater-owned workspace after every execution surface has stopped and usage is
released. Cleanup refuses dirty or still-used worktrees and retains unmerged
branches, reporting partial results durably. Named shared workspaces require
explicit workspace cleanup; branch deletion requires `delete_branch=true`.

### Schema, and why Alembic (v1.3)

Tables are declared once in `daemon/schema.py` as SQLAlchemy **Core** metadata
— not the declarative ORM, because `models.py` holds plain dataclasses that
every layer passes around and mapping them would put `Mapped[...]` columns on
the domain layer to buy nothing. `Store` already hand-maps rows in `from_row`.

Up to v1.2 the schema was a `CREATE TABLE IF NOT EXISTS` script replayed at
every start, versioned by `PRAGMA user_version`. It had **no ALTER path**:
adding a column to `SCHEMA` was a silent no-op against any existing database,
and the version guard could not fire because the version had not changed. That
hazard is why the `jobs` table was created empty two phases before anything
wrote to it. Alembic exists here to close it, and `render_as_batch` is the
setting that does the work — SQLite cannot express most ALTERs, so Alembic
copies the table, moves the rows, and swaps the names.

The daemon runs `alembic upgrade head` while constructing a `Store`, on the
connection it already holds. A developer runs the CLI from the repo root:

```bash
uv run alembic revision --autogenerate -m "add a column"
uv run alembic check          # fails if schema.py and versions/ disagree
```

`tests/daemon/persistence/test_migrations.py` runs that same comparison in CI, plus a test that
the comparison is not vacuous. A v1.2 database is **stamped** at the baseline
revision rather than rebuilt: legacy files have exactly one possible shape,
stamping is therefore truthful, and it keeps the live pane-to-participant
mapping across the upgrade instead of making the daemon forget every running
pane.

### Retention (v2.1)

Four of those tables grow with use and none of them shrank. Measured on a real
machine over 4.26 days: `bus` was **94.2%** of a 32 MB file, growing 7.1 MB/day.
Jobs were 3.4%, participants 0.16%, touch 0.06%. The bus is the fire; everything
else is rounding. So retention is age-based and on by default (`[retention]`,
swept hourly by `_gc_loop`), because a database that is only bounded for users
who found the setting is not bounded.

The spans differ because the value of a row does. Bus events are a feed the
régie reads forward through a cursor, and nothing reads a week-old one — 7 days.
Finished jobs and their `touch` rows are what `recall` reaches back through —
15 days, past which the code has moved, the branches are merged and the harness
transcript is usually gone from disk anyway. `send.refused` is exempt from the
age sweep and capped by count instead: it is the only record that a send was
refused, and at ~3/day the cap is a century of headroom.

Three things make it safe:

- **Jobs are filtered on `finished_at`, never `created_at`.** A running job has
  `finished_at = NULL`, and `NULL < x` is never true in SQL, so no sweep can
  delete a job a caller is still awaiting.
- **Abandoned running jobs are reaped separately.** A job whose daemon died
  keeps `finished_at = NULL` forever; `stale_running_days` (7) marks such a
  row `crashed` with `error_code = "abandoned"`, so immortality has an
  explicit backstop instead of being the default.
- **The send-sequence counter lives in `meta`.** It used to be re-seeded from
  `MAX(jobs)` at every start; once old jobs can be deleted that regresses the
  counter and re-mints handles the pruned jobs already used, silently corrupting
  recall. Persisting it is the prerequisite that made job deletion shippable.
- **Deletes are batched** (`batch = 5000`). The store is synchronous on the
  event loop — see above, and this is where that stops being free. One
  unbatched `DELETE` of 32,217 rows blocks every status poll and every await
  for its duration; batched, the worst measured stall was 35 ms.

Dead participants are deleted only when nothing references them — no job as
target or caller, no surviving participant as parent. That gate means they
become collectable as a consequence of the job sweep rather than on a timer of
their own, and it is why `recall` never joins to a row that is gone.

Manual and scheduled sweeps share `gc.sweep_daemon`, which snapshots the job
manager's live wait handles before collection. Only a scheduled sweep wakes
handoffs after marking stale jobs terminal.

Generated launch files and observation trees follow the participant retention
gate. Their validated Theater-owned paths are recorded before launch files are
written, then removed off the event loop when the participant row becomes
collectable. Failed removals retain their ownership rows for the next sweep;
legacy artifacts are discovered only inside dedicated Theater roots and are
rechecked against current participant rows before deletion. Receipt and native
channel secrets are stricter: death removes them immediately, with GC retaining
the crash-recovery cleanup path.

`VACUUM` is not run in the background at any interval. It rewrites the whole
file under an exclusive lock, and an hourly lock over a growing file is a worse
problem than a large file; it is `theater gc --vacuum`, on purpose and by hand.
Ordinary deletion leaves the file the same size — SQLite reuses the freed pages
— so both the CLI and this paragraph say so, because the alternative is a user
concluding GC is broken.

The bus is an activity feed, not an archive. Event text is clipped at
`MAX_TEXT = 2000` chars, because a single tool result is routinely 25 KB and
keeping it whole would put megabytes of file contents into SQLite for something
the TUI renders as one line. What the harness itself wrote stays the full record
— which is exactly what `read_transcript` reaches for, through the same `Source`
the observer uses, when a caller needs the untruncated text.

## 6. Observation

The observer (`theater/daemon/observation/service.py`) tails
the transcript files the harnesses already write.
`theater/daemon/observer.py` is a compatibility facade that re-exports the
observation package.

**Why not have agents self-report?** Two reasons, and the second is decisive:

1. An agent mid-tool-call makes no MCP calls. That is precisely the window in
   which you want to know it is alive and working.
2. Adopted sessions that predate Theater would be invisible. The whole promise
   of adoption is that you can point Theater at a session already running.

The observer therefore never asks. It reads.

### Two jobs, one seam

Watching a session is two jobs that look like one:

```
job 1: get the text        job 2: decide what it means
────────────────────────   ──────────────────────────────
find the file              IDLE / WORKING transitions
open it, tail it           settling before IDLE is believed
follow a rotation          60s job rescue
skip to EOF on attach      dead detection, awaiting-input
```

Job 1 is harness-shaped. Vibe rotates its session directory mid-turn; Claude
appends to one file; opencode writes no transcript at all and keeps every
session in one shared SQLite database, where there is no byte offset to hold
onto. Job 2 is harness-agnostic policy, and it is where every observation bug in
this project has been.

So job 1 is a replaceable seam and job 2 is not. Job 1 belongs to a
`HarnessObserver` (`theater/harness/contracts/observation.py`, re-exported by
the `harness/observation.py` facade) which every harness carries
as `harness.observer`, and which the reducer holds *instead of* the harness — so
the launch path and the observe path share no object. The reducer passes a frozen
`ParticipantObservationContext` to `observer.open_source_context()`. Shipped adapters consume that
typed context directly; the dispatcher still adapts it to `open_source_for()` or `open_source()`
for existing third-party plugins. `observer.open_source()`
returns a `Source` (`theater/harness/contracts/source.py`, re-exported by
`harness/source.py`); the default, inherited from
`TranscriptObserver`, is `TranscriptSource`, the file tailing that used to live
inline in the observer. An observer that replaces it returns `Batch(events,
progressed, status, attached, waiting)` from `read()` and the reducer's policy
runs unchanged on top. OpenCode reads database sequence positions; Vibe's unified
source reads published snapshots and recovery journals.

Three fields in that contract are load-bearing:

- `progressed` is not "produced events". A bookkeeping record advances the file
  with zero events; if that read as silence the 60s rescue would fire
  mid-turn.
- `status` lets a source that knows the agent's real state say so, instead of
  having it inferred from the last event. That is the channel for a harness
  with an authoritative status column.
- `waiting=True` means "nothing to read from yet" — no session file, no row.
  The observer sleeps and runs no timers, because a quiet timer against a
  source that has never spoken measures nothing.

A source has one more job, and it is not the observer's: `history_page` reads a
bounded history window without advancing the live cursor, and is what
`read_transcript` calls. `read()` is a tail and cannot answer that question — by
the time an agent asks for older text, the batch carrying it is long gone. File
and database sources page from their own storage cursors; the generic pager
owns the MCP response budget and continuation chunks. The legacy
`history(last_n)` projection remains for internal consumers, but is not the
agent-facing transcript surface.

Shared file-history paging lives in `harness/transcript/history.py`; plugins retain
parser construction and admission policy. Attachment state and batch checkpoint state
keep separate lifetimes. Vibe's history reader shares its source's current identity
checks, while retained resume input survives revocation of the reported checkpoint.

**Why not let a plugin bring its own observer?** Because job 2 would then be
written once per harness, and the settling logic, the rescue and the
relocation timers are exactly the code that took a dozen bug fixes to get
right. The seam is deliberately placed below the policy, not around it.

### Attaching

Provider-backed durable watchers reopen when their fenced process identity changes,
including when a provider reconnect supplies previously unavailable process facts.
Report revisions alone do not restart a watcher; native live sources remain governed
by their runtime registration lifecycle.
Retirement drains retained terminal evidence without reopening a source. Watch
rebuilds measure teardown and replacement admission separately from initial readiness;
they never report participant age as rebuild latency.
Birth-to-watch readiness is recorded only for participants registered during the
current observer lifetime, not pre-existing participants restored at daemon startup.

The observer always attaches at **EOF** and records how many records it
skipped. A session that has been running for an hour before adoption does not
replay an hour of history onto the bus. `skipped_records` appears in the
`agent.transcript` bus event so the gap is explicit rather than silent.

Spawned Claude sessions get launch-local `SessionStart` and `PreCompact` hooks
that call `theater transcript-receipt` (the generic entry point) with a
private token file. The token is valid for the lifetime of the live
participant, not for a wall-clock TTL; death and GC delete the token and
token file. `SessionStart` covers cold starts and post-compaction
locations, while `PreCompact` records the old transcript before the
harness rotates. Live Claude sessions shipped in v3.2.0 have
`settings.json` files on disk that invoke `theater claude-receipt` by that
exact name; the old CLI command remains as a payload-transparent alias of
`transcript-receipt` so those sessions keep working. Both command names use
the harness-neutral `transcript.receipt` RPC, and only the plugin interprets
the native payload.

Spawned OpenCode sessions use the same authenticated receipt transport. Their launch-local plugin
publishes each root `session.created` ID, retries transient delivery failures, and retries again on
later session events. The database source waits for the matching row before committing
`opencode://<session-id>`. A later root receipt stages a session switch without falling back to
another same-cwd row. The plugin also records a bounded, atomically replaced catalog of MCP tool
identities proved by OpenCode's merged configuration and execution hooks. The database source uses
that catalog only to classify its own durable records; it is metadata, not a second fact stream or
the generic hook channel.

Vibe cold spawns get a Theater-owned isolated transcript save directory with a
signed marker naming the original participant. Resumes may re-enter that domain
only through a trusted dead predecessor row whose session lineage matches the
marker. This keeps repeat Vibe resumes out of the user's shared history without
allowing an unrelated trusted row to claim the marker.

Harness-specific resume validation lives behind the
`Harness.resume_launch_overlay` hook. Core selects the trusted dead
predecessor and pre-filters the trusted matching set; the hook decides
whether the predecessor's transcript domain is safe to reuse and returns
the env/domain overrides core merges into the launch plan. The base
implementation is conditionally fail-closed: a domainless predecessor
returns an empty overlay, while a predecessor with a domain is refused
unless the plugin implements the hook.

### Status and presence — independent signals and failure policies

This is the subtlest part of the system and the source of most v1 bugs.

| Signal | Drives | Failure policy | Source |
|---|---|---|---|
| transcript growth | `IDLE` / `WORKING` | source of truth, no heuristic | disk file |
| `capture-pane` screen | `AWAITING_INPUT` | accept false negatives | rendered screen |
| `pane_in_mode` | blocks legacy key injection | preserve copy mode; query failures refuse delivery | tmux fact |
| terminal focus + selected input pane | mutation guards, `await` holds, presence UI | UNKNOWN protects like PRESENT | presence provider |

Their failure policies differ because the cost of being wrong differs per consumer:

- A wrong `AWAITING_INPUT` may notify a human or return an await early, until
  the next observation corrects it. It never authorizes a control.
- A wrong "no human present" injects keystrokes into a pane a human is using.
  Presence is therefore fail-closed: an input-capable attached client's focused
  terminal and selected input pane protect the participant. Mouse position,
  visible cursors, and régie selection are not focus signals. Pane changes,
  terminal blur (including Alt-Tab), and detach release protection. Copy mode
  separately blocks unsafe legacy key injection without affecting native controls
  or presence-aware awaits. Missing or errored facts report UNKNOWN and protect.
  Consumers refresh at admission and wait on revisions, because presence is
  reported asynchronously and a stale absence is not a fresh one.

An earlier version scraped the pane's input buffer to detect a human typing. It
was removed: it cannot distinguish agent output from unsubmitted human input,
and the last line of an agent pane is almost always non-empty text. It blocked
legitimate sends constantly. Copy mode now answers only whether legacy key injection
is safe; it is not evidence of human focus.

Régie's tmux provider maintains server-wide `focus-events on`; reporting must work,
and already attached clients may need reattachment. Any input-capable human client
protects its selected pane; read-only and control clients do not. Only a genuinely
independent `active-pane` client whose input pane cannot be observed protects the
whole displayed window. Ordinary pane selection protects only the selected pane.
A shared bounded monitor refreshes facts after hook wakes and periodically,
invalidating stale facts. A received hook immediately invalidates cached facts
and fences out an in-flight observation that began before that wake; only a new
read can restore absence, without discarding verified focus-transition history.
Hooks preserve existing user entries, and shutdown leaves focus events enabled.
Blur releases protection only after a verified focus transition for the same
client and session lifetimes. Missing selection, reporting capability, or trusted
history remains UNKNOWN; observation failures discard that history.

Régie's `tmux/focus_*` modules own inventory, pure focus policy, hooks, and monitor
lifecycle. The bridge shares fresh reads and fences each terminal effect against
focus changes since admission, including Enter after paste. Partial input has an
unknown outcome and cannot be replayed. `daemon/presence` owns provider evidence,
monitor lifecycle, and shared protection contracts, without executing tmux.
Providers may report `facts.presence_invalidated: true` through `providers.report`.
This optional boolean only revokes cached evidence and wakes fresh inspection;
it never asserts presence or absence. Normal authenticated generation and report
revision fencing applies. Invalidation takes effect after the report commits and
rejects an inspection begun before it; false or omission does not invalidate.
Controls refresh presence before reading native execution state, then recheck
cached protection without yielding before reservation; neither fact may become
stale while awaiting the other. Await coordination stays in `daemon/awaiting`,
and RPC/MCP/régie only project daemon-owned decisions. The state journal carries
presence for display only: it records net changes, holds transient provider churn
for up to the admission wait bound, and republishes any view a projection showed
mid-churn; no safety decision reads it.

Mutation admission refreshes only its target, independently of the background
sweep. Per-target inspections are serialized; admission waits for a fresh cycle
if one predates the request. Provider termination admits once under its control
lock and retains the provider's final identity/presence check before execution.

Terminal inspection supplies the daemon's recorded identity as `expected_terminal`.
Régie reports a disappeared pane as exited only after a successful complete inventory
on that identity's original, still-live tmux server. A replaced server, reused pane,
or failed query never proves exit. Exact inspection can reconcile a binding from an
older provider connection before lifecycle retirement; heartbeat alone cannot.

Agents cannot run pane-touching mutations — controls, kill, adopt, status — on
protected participants through CLI or MCP; registry metadata (name, description)
has no pane channel and is never gated. Existing FIFO
dispatch. Entering a pane does not interrupt work already in progress. Focus reports
are asynchronous, so an already transmitted request cannot be retracted atomically.

`jobs.await` decides presence gating exactly once, at admission: the first snapshot
after the admission refresh. A target protected at admission (present or unknown —
fail-closed) is gated: it waits for both an observed unprotected snapshot and a
terminal job state or a current input request. The observed departure clears the gate
permanently for that await; later re-entry does not restore it. `await_reason` names
the condition observed last — `presence_released` when departure was last,
`job_terminal` when completion was last — and `job_terminal` wins when both first
become visible in the same evaluation. A target unprotected at admission is never
gated: human presence arriving later is irrelevant. A running job also qualifies with
`awaiting_input` while its participant's current status is `AWAITING_INPUT`, provided
the admission gate is clear. This condition is re-evaluated every pass, never latched;
terminal qualification takes precedence. Departure alone does not release running
work. Status bus publications wake the same coordinator alongside job completion and
presence revisions, with every subscription removed on return or cancellation.
An existing job handle
wins resolution; a registered id without a job waits only for presence, returning
`already_absent` immediately when unprotected at admission, without creating a job
or returning job-only fields. Wait-any keeps input order, marks other entries
`pending`, and uses one overall deadline (150 seconds default, 300 maximum).
`timeout` grants no permission to mutate. Régie displays presence beside activity:
`◉` means present and `◌` means unknown; both protect the participant.
An `awaiting_input` RPC entry includes `pending_interaction` when an exact cached
native runtime snapshot supplies it: kind, optional native turn id, and short details.
Reading those facts performs no native I/O and does not extend the overall deadline.

### Three independent quiet timers

`AWAITING_INPUT` is a display hint for a blocked question or approval, not an
ordinary idle prompt or a control permission. OpenCode's server adapter lists the
session's pending permission asks on each poll while a turn runs; question forms
and child sessions' asks are not read, and it never changes native
execution-state admission.

Screen fallback explicitly requests up to 64 KiB from the target's terminal
provider, under the existing identity fences. Régie retains the screen tail so
truncation keeps current prompt chrome. Ordinary presence refreshes request no
screen; a concurrent presence-only inspection cannot satisfy a screen request.
Vibe question dialogs require both the action-required loading row and current
question controls; a generic picker’s cancel footer is not an input request.

```
RELOCATE_TIMEOUT      = 5.0    # Vibe rotates its session dir per turn
AWAITING_INPUT_TIMEOUT = 1.5   # no transcript growth before checking the screen
RESCUE_TIMEOUT         = 60.0  # quiet long enough that a turn end was missed
SCREEN_INTERVAL        = 1.0   # no-transcript harnesses: the screen is the only turn-end evidence
POLL_INTERVAL          = 0.25
SEARCH_INTERVAL        = 2.0
SYNC_INTERVAL          = 1.0
```

Quiet participants cost less. The screen check's period doubles (cap 10 s) while an idle
prompt is unchanged; working and approval screens keep the base period. A watcher with no
progress for 10 s polls up to 4× slower (cap 1 s). New output or a changed reading restores
the base periods. The periodic presence refresh skips terminals whose evidence is under a
quarter interval old; admissions and unknown evidence always inspect afresh. None of this
changes the three quiet timers above.

The first two were one timer in v1. Sharing them made `AWAITING_INPUT`
unreachable: relocation fired first, every time. They measure different things
and must stay separate — this is a scar, not a preference.

The third is the same scar seen coming. A rescue reading the screen check's
clock would never fire at all, because that check throttles itself by pushing
its own clock forward every time it runs. Its job: after a minute of silence
over a screen that looks idle, finish any job still running against the
participant, with the last thing it said as the result and `error_code =
"turn_end_unseen"`. That covers a turn boundary the parser never saw — an
aborted turn, a badly timed rotation — which otherwise leaves the agent that
sent the prompt waiting on a promise nothing can resolve.

It stays `DONE` rather than failing, because the caller has a usable answer and
failing the job would block it on the very thing being rescued. Narrow on
purpose: no pane means no rescue, and an unreadable capture decides nothing.
Sixty seconds because firing early hands out a half-written answer, which is
worse than a slow one. The await result says so: a `turn_end_unseen` answer
may be interim narration.

A bare prompt only arms the rescue. The final record can land between a
tick's read and its capture (`be1f903a008c#5911` lost its answer to an 88 ms
gap), so the job ends only on a later tick, at least 2 s on, whose ordinary
read, apply and checkpoint found nothing and whose capture is still a bare
prompt; any progress disarms. A source that knows its native turn state
reports it on every read (`Batch.turn_state`; Vibe Unified does). While that
fact says a turn is in progress, input is queued or the session is busy, the
last text is never salvaged: five quiet, idle-screen minutes after arming the
job crashes `completion_unverified` with no answer, and that turn's late end —
or that of a turn started from input queued then — is logged and answers no
newer job. The fence is a `turn_fences` row written in the same unit as the
crash, restored before a new watcher or daemon reads anything, bounded to 64
per participant and swept with it.
Vibe's journal can end one turn and start the next between two polls; the
reader keeps every `latestTurn` change, and after a generation switch, a
restored checkpoint or a rolled-back batch it replays every retained
generation's journal segment from the acknowledged point. A range those
segments no longer cover — an expired checkpoint says so on its attachment
itself — is reported as `complete=False`, and the observer fails closed:
delivered jobs crash `completion_unverified` rather than take another turn's
answer, before any checkpoint advances. The fact repeats until a batch carrying
it is applied and acknowledged. One exception is proven: matching `latestTurn`
ids in both views mean no other turn ended in between (Vibe keeps only two
journals), and that turn's end stands on the current view alone. A second is
proven: with no open work in either view (no turn in progress, nothing queued,
the session not busy) and a watermark gap of at most three publishes, no other
turn can have ended in between — every turn, even an injected `/retry` one that
types no entry, publishes its start and its end. A journal that
moves backwards is rejected: the
acknowledged point and its open turn stand. Replaying is safe only because a
Vibe provider steer is refused: Enter there queues a separate turn.

---

## 7. Delegation: the job lifecycle

Two verbs create work, and they differ in how the prompt is delivered.

**`spawn_session`** — a durable launch operation reserves the participant and
asks its selected provider or native runtime to create the terminal. The prompt
may be supplied on the child's **argv**, so it does not depend on later
keystroke delivery.

```
mint id  →  worktree (opt)  →  write MCP config  →  provider create  →  bind exact route
```

The order is not arbitrary. The id must exist before the config is written
because the config contains `theater mcp --id <id>`; the terminal identity is
only known after the provider reports its exact result. Nothing is inferred. If
creation fails, the reservation settles without inventing an addressable route.

**`send`** — prompt is delivered through the current provider/native route,
after four gates:

```
addressable?  →  no  →  not_addressable
human at the terminal?  →  yes  →  human_present
participant working?  →  yes  →  busy
already running a send?  →  yes  →  busy
```

A direct parent may interrupt, wait for `IDLE`, and retry `send`.

Then the job is created with handle `<target_id>#<seq>`.

### Completion

The caller does not get a callback. It gets a handle, and calls
`await_sessions(handles, max_wait=150)`.

```
caller                    daemon                    target
  │  send ──────────────────►│
  │◄──────────── handle ─────│── send-keys ──────────►│
  │                          │                        │ (works)
  │  await(handle) ─────────►│                        │
  │      (blocked)           │◄── transcript grows ───│
  │                          │    turn_end detected   │
  │◄──── result ─────────────│  jobs.finish()         │
```

`await_jobs` creates an `asyncio.Event` per handle. The observer detects
`turn_end` in the transcript and calls `jobs.finish()` with the assistant's
final text as the result, which sets the event and wakes the caller. **This
blocks the caller's MCP request only** — the daemon and every other participant
keep running. That is the whole trick: the reply arrives as the return value of
a tool call the agent already made, so no inbound-reply channel is needed.

A multi-handle await returns when **any** requested handle qualifies under the
presence rules above, including running work currently awaiting input. The reply
carries one current-state entry per requested handle, so the caller processes every
qualified entry and re-awaits pending work. Input requests need attention in the
child's native UI; an early return never marks the job finished.

Job states are `running`, `done`, `crashed`, `killed`. `timeout` is
deliberately **not** a state: it is what `await` returns when the caller stops
waiting, not something that happens to the job. A job still running at the
ceiling comes back as `running` and the caller decides whether to re-await.

The agent-facing reply drops `prompt` and `result` from each entry. The prompt
is what the caller already sent, and `result` was only ever a 2000-char clip of
the child's turn; an agent that wants what the child said or did reads bounded
transcript pages via `read_transcript`, continuing only with Theater's returned
cursor when needed.

`recall_read` loads only the newest bounded source page, off the daemon loop,
before applying its response budget. It marks omitted older history explicitly;
an unknown dropped-event count is `null`, not an invented archive total.
Public transcript events retain the boolean `turn_terminal` field and expose
the optional outcome separately as `turn_outcome`; private MCP values are unchanged.

The in-memory events do not survive a daemon restart, and that is correct — a
restarted daemon has no observer attached yet, so an in-flight await would have
to re-poll regardless. `await_jobs` recreates a missing event rather than
failing.

### Response contracts and repair

`response_format` is one argument with two meanings. A bare JSON Schema dict is
a **hint**: the daemon prepends it to the prompt and later parses the answer
with `json.loads`, exactly as before. A dict carrying the reserved `$theater`
key is a **strict contract** — `review`, `debate`, `delegate`, or
`{"$theater": "custom", "name": ..., "schema": ...}`. Admission
(`daemon/response_contracts/`) validates the schema against a deliberately small subset
(2020-12, 32 KiB, 24 levels; `type`, `enum`, `const`, `properties`, `required`,
`additionalProperties`, `items`, `prefixItems`, bounds), resolves the preset or
custom name, and
stores the *resolved* envelope in `jobs.response_format` — the job snapshots its
schema, and omitting `response_format` never inherits one. A custom name is
keyed by `(creator participant id, name)` in `response_contracts`; the same
schema is idempotent, a different one conflicts, and the rows die with the
creator. A caller with no live participant session (the CLI, a frontend) may only
pass a custom schema inline: nothing is registered and no name is shared.

The subset is what bounds validation. No `$ref`, combinator (`anyOf`, `oneOf`,
`allOf`, `not`, `if`), regex, `contains`, or `uniqueItems`, so every answer value
meets exactly one schema node: no exponential recursion, no regex on the daemon
loop, no reference that can point at a non-schema. Per-node lists are capped at
64 entries and an answer at 5,000 values; a stored schema outside the subset is
judged invalid, never evaluated, so no job can be stranded by an exception.

The presets are written for a caller that never reads the transcript: required
fields carry the outcome, optional ones the evidence, extra keys are allowed, and
a preset answer is capped at 16,384 characters (custom schemas keep 64 Ki). A
strict prompt carries its guidance *after* the task, because completion matches a
prompt by its first `PROMPT_MATCH` characters and constant guidance first would
make every strict job look alike; a bare hint still prepends.

At completion the **whole** final answer must be one bare JSON value that
satisfies the schema (`JobManager.finish` is the one choke point). A strict job
that cannot produce one ends `done` with `structured_status =
"unable_to_parse"`; callers never see why. Why lives in `job_contract_audit` and
a bounded `theater.response_contract.failures` counter, so unsupported routes can
be measured before anyone builds more correlation.

**Repair only where the answering turn is provable.** A native-runtime send
records the exact native turn, so terminal evidence for that turn is
unambiguously the job's answer. When it is invalid, `RepairControls` keeps the
public job `running`, writes a `job_repairs` attempt, and — under the
participant lock, after the ordinary presence/preflight gates and an
authoritative-idle precondition — sends a bounded repair prompt through the same
runtime, recording the turn id of the receipt. Only the terminal evidence of
*that* turn (or a definitive refusal) resolves the attempt; two attempts at most,
and the whole repair, from its first attempt, ends at 300 seconds. A repair never
sent just ends; one whose turn may still run ends the job but keeps the fence.
Every other route — transcript completion, legacy and provider terminals — has no
exact turn, so it fails closed to `unable_to_parse` with an `unsupported_route`
audit row. There is deliberately no transcript correlation.

Three details carry the safety:

- `job_repairs.fence` is a **separate durable fence**, not
  `control_operations.execution_barrier` (an idle snapshot clears that). It is
  released only by positive evidence: the repair turn's terminal evidence, a
  definitive rejection, or the native context being gone (participant dead,
  backend generation or session changed). Idle alone, screen rescue, and
  identity loss never release it. A repair whose delivery stayed `unknown` ends
  its job at the ambiguous-delivery deadline but keeps the fence, so Theater's own
  sends to that participant refuse until its evidence arrives or its backend
  restarts — a deliberate trade of liveness for never typing into a live turn.
  GC honours the same rule: it keeps a job with a fenced attempt until its
  participant is dead or its backend generation or session has changed.
- `completion_candidate_jobs_for_target` is the matcher's query: it excludes a
  repairing job, so no later turn is ever matched to it, while
  `active_running_jobs_for_target` still reports it for every busy, steer, and
  interrupt check. `CompletionTracker._finish` also refuses to finish a repairing
  job heuristically.
- A repair outranks queued followups (`dispatch_queue` advances repairs first and
  stays deferred while fenced), an interrupt cancels an unsent repair like any
  undelivered followup, and a restart turns a `dispatched` attempt into
  `unknown` — never replayed.

### Handoffs: `after` and deferred spawn

`spawn(after=<live name | exact job handle>, task_kind=work|independent_review)`
resolves the source **once** to a job handle (`daemon/handoff/resolution.py`), so
a name recycled later cannot redirect it. The caller states the task; Theater
supplies a labelled, bounded **card** (`handoff/card.py`) about the source.

- **Deferred, not blocked.** Admission reserves only rows: the participant
  (name included), the one task job (`handle == participant id`, kept for the
  child's whole life) and a `handoff_gates` row holding the request. No worktree,
  argv or terminal exists until the source reaches a terminal state; then the
  normal launch runs into the reserved participant and job
  (`SpawnAdmission(reserved_participant_id=…)`). A restart re-arms `waiting`
  gates (`HandoffService.recover`); an `opening` gate with no launch reservation
  goes back to `waiting`, one with a reservation is `opened` — a launch is never
  replayed. Killing a still-waiting task cancels the gate (nothing to verify);
  `job.await` on a gate that never launched returns on its terminal state alone,
  because durably-undispatched work has no pane for presence to protect — this
  does not make any participant `ABSENT`.
- **Evidence before publication.** A job that a gate waits on, or that ran in a
  Theater-owned worktree, writes `job_evidence` in the same write unit (or just
  before the autocommit finish) as its terminal state: the bounded answer, the
  transcript provenance, and the **pinned** commit, branch and dirty count. Git
  is read by bounded, lock-free commands *before* the unit opens, next to the
  file hashing (`JobManager.stage_hashes`); a unit that was not staged records
  `unpinned: not_staged` rather than guessing.
- **`independent_review`** gets the source's facts but never its answer, runs in
  an isolated worktree (`worktree=true`, no `base_branch`) based on exactly the
  pinned commit, and is **rejected** (`source_not_reviewable`) when the source
  was dirty, unpinned or left no evidence. `work` may include the source's report,
  labelled unverified; a failed source yields a labelled failure card.
- **`send(after=…)`** adds no queue: it is a QUEUED control row plus a gate
  (`handoff_gates`, same `job_handle`), created in the one write unit that mints
  the job. If the source already ended the card is rendered at once and the send is
  ordinary. Otherwise `_dispatch_head` calls `HandoffService.ready_for_dispatch`
  before presence and delivery: still running returns `skip` (the head holds its
  per-(caller, target) lane, scanned within the queue bound, while other lanes
  proceed); ended renders the card into the job's prompt, opens the gate and
  dispatches normally. A source that vanished fails the send (`handoff_source_gone`).
  A queued row a restart cannot recover is failed, never replayed, and its gate
  closes with the job. `independent_review` is spawn-only (it needs its own worktree).
- **Cancel.** `cancel_job` withdraws a waiting send (its row is still QUEUED) or a
  waiting spawn (gate `waiting`); once a launch has begun it answers
  `delivery_uncertain`/`delivered`. Killing a still-waiting spawn cancels its gate.
- **Provider away, GC, budget.** A launch refused only because the provider is
  offline, reconnecting or busy (before any launch reservation exists) leaves the gate
  `waiting` with the reason in `handoff.error_code` and retries with backoff
  (1 s doubling to 30 s, no deadline). An unregistered provider or one without terminal
  creation is configuration: it is refused at admission, and at launch it ends the gate
  (`handoff_launch_refused`). If a reservation exists the launch is
  already the operation's and is never retried. After a retention sweep marks
  stale jobs crashed directly, `HandoffService.wake()` releases what waited on them.
  The placeholder holds its tree-budget slot, so the launch skips the budget and
  depth recheck. A name in `after` means the participant's own running or latest
  tasked job, never another sender's still-queued message. Terminal Git pins are one
  `git status`, read once per workspace, in a worker thread ahead of the terminal write
  (`prepare_pins`): observer batches, native terminal evidence, rescue, kill and provider
  exit do so. Git never runs on the event loop: any other path that finishes a job there
  records `unpinned: not_staged`, and a job whose prompt was never delivered (queued,
  cancelled, refused) is not pinned at all.
- **Await cycles.** Awaiting a gated task or message also waits on the participant
  running its source job, and a message behind an earlier gated message of the same
  lane inherits that dependency, so awaiting it from the source's own work raises
  `CycleDetected`. Deferring after your own job stays legal: it proceeds once your
  turn ends.
- **Signal.** `theater.handoff.gate.duration` (attributes `result`, `task_kind`,
  `kind=spawn|send`) records how long a gate waited and how it ended.

---

## 8. Safety rails

In `theater/daemon/rails.py`. The depth and budget rails are checked before a
spawn; the two cycle rails before an await.

| Rail | Default | Behaviour |
|---|---|---|
| depth cap | `DEFAULT_DEPTH_CAP = 3` | reject spawns deeper than 3 levels |
| lineage cycle | — | reject if the target is an ancestor of the caller |
| wait cycle | — | reject if the target is already blocked on the caller |
| tree budget | `DEFAULT_BUDGET = 20` | reject the next spawn once the tree hits 20 participants |
| await ceiling | `MAX_AWAIT = 300s` | clamp `max_wait`, whatever the caller asks for |

The lineage check works because **the spawn tree was the await tree**. A child
awaiting its own ancestor is a deadlock by construction, and it is cheap to
refuse. `send` broke that equivalence — any participant can now prompt any
other — so it is an approximation, not a proof: it catches a descendant about
to block on an ancestor whose own await has not started yet, and misses two
peers entirely.

The wait check closes that gap by reading the awaits actually in flight
(`JobManager.wait_graph`, in memory, an edge per blocked call). Adding
caller -> target is refused when target can already reach caller. Two peers
awaiting each other share no ancestry, so this is the only rail that sees
them.

Both need `caller_id`, which `await_sessions` passes. Until v1.5 it
did not, and both were unreachable from MCP — the guard existed and never ran.

The budget rail **rejects the next spawn and nothing else**. It does not kill
anything already running. An earlier `hard_stop_tree` was deleted in v1.1
because it killed nothing — it walked the tree and did no work.

---

## 9. Harness abstraction

Two objects since v1.6. `theater/harness/contracts/harness.py` (re-exported by
the `harness/base.py` facade) defines `Harness`, which knows how to *start* a
CLI; `theater/harness/contracts/observation.py` (re-exported by
`harness/observation.py`) defines `HarnessObserver`, which knows how to *watch*
one. A harness constructs its observer and carries it as `harness.observer`.
`ObservationManifest.screen=None` declares no pane classifier (`observer.has_screen=False`).
Pi uses native signals because its UI is user-overhaulable; pane/provider text sends fail closed,
and qualification owes no `runtime:legacy` proof for a harness without a screen.

| Method | On | Answers |
|---|---|---|
| `plan_launch` | harness | what argv, env, and config files start this thing |
| `find_transcript` | observer | where does it write its transcript |
| `session_id` | observer | what does it call this session |
| `parse` | observer | turn one transcript line into `Event`s |
| `native_children` | observer | does it spawn its own subagents we should show |
| `is_idle_screen` | observer | does this rendered screen mean "waiting for a human" |
| `open_source` | observer | where to read from, when it is not a transcript file |
| `open_source_context` | observer | open from typed participant identity/location facts |

The three transcript methods are abstract on `TranscriptObserver` and absent
from `HarnessObserver`, which is the point of the split. `OpenCodeHarness` used
to implement all four observing methods purely to return nothing, because its
output is a shared SQLite database and none of those questions has an answer for
it — four stubs to say "not applicable" meant the interface was describing one
particular way of observing rather than observation itself.

Every adapter is a named package loaded under one manifest contract. The five
that ship — `claude`, `codex`, `opencode`, `pi`, `vibe` — live entirely under
`theater/harness/builtin/plugins/<harness>/`, each with `manifest.py` exporting
one immutable `MANIFEST`. Local packages use the same shape at
`$THEATER_HOME/plugins/<name>/manifest.py`; the directory name is canonical,
relative sibling imports are isolated, and a local package overrides a shipped
one. Disabled names are skipped before import. A legacy top-level local `.py`
is never executed and is retained only as an actionable migration diagnostic.
There is no built-in tier. The only asymmetry is what happens when one will not
import: a shipped plugin failing is fatal (the install is broken and hiding it
makes the bug report unreadable), a local one is skipped with a warning and
listed by `theater harnesses`.

Manifests are immutable values with explicit typed callbacks; there is no
opaque callback bag or private built-in extension API. A primary transcript or
database source remains the durable authority for identity, completion, and
history. `CompositeSource` may add bounded hook or native-OTel trajectory
enrichment only when declared signal ownership and exact native-key correlation
make it safe. Optional channel failure is bounded health, never a reason to
break durable observation. Hooks use authenticated ingress and launch-local
installation only; native OTel uses the separate loopback/authenticated inbound
channel at `harness/channels/otel/`. Neither may rewrite global hooks or take
over a user's exporter.

Interactive control also stays manifest-driven. `ControlManifest` declares a
bounded `InterruptPlan`; the daemon owns lineage, status, pane-identity, and
human-presence checks, while each plugin owns only the native key sequence its
TUI understands. Interruption never sets participant status directly—the
observer remains authoritative.

MCP foreground waits follow the same boundary: the optional
`McpRenderingManifest.foreground_wait` declares an environment variable, default
timeout, and return margin. The registry resolves it for MCP without a named
harness branch. Native environment constants belong to the plugin; see
[MCP foreground waits](harness-plugins.md#mcp-foreground-waits).

This inbound harness OTel channel is distinct from `theater/observability/`,
which exports Theater's own daemon, CLI, and régie telemetry. Claude ships its
native-hooks channel live — launch-local, probed before install, best-effort
LIFECYCLE enrichment only, the durable transcript still primary. Its main-session
`UserPromptSubmit` and `Stop` hooks carry bounded metadata under invocation delivery IDs;
they require an already trusted session/transcript and reject any present `agent_id`.
Prompt IDs cannot name answering turns: Stop may repeat, be blocked, or leave background work.
Hooks wake observation, while provider checks authorize input and the transcript completes jobs.
Codex, opencode, pi, and vibe declare richer hooks and native OTel explicitly and currently mark
them unavailable; their durable transcript/database sources remain authoritative
until safety and live-evidence gates pass.

That is a v1.4 decision, and the reason is that a plugin was previously the
second of two mechanisms — the other being a TOML block that could describe a
harness without a parser. A config schema can only express the shallow half of
an adapter, so the deep half was untested-by-construction: nothing that shipped
used the extension point. Now the shipped adapters exercise it on every run.

The five are genuinely different, which is the interface's real test. Claude
Code writes one JSONL per project directory. Vibe rotates its session directory
per turn, which is the entire reason `RELOCATE_TIMEOUT` exists. Codex writes
date-sharded rollout files and marks a turn end with an explicit
`task_complete` — or `turn_aborted`, which counts too, since an abandoned turn
still has to release a waiting caller. opencode keeps its session in a SQLite
database rather than transcript files. Pi writes JSONL sessions and rotates
them deliberately on `/new`.

Pi's live source frames records incrementally (8 MiB raw limit) and projects them
to at most 256 KiB before parsing off-loop. It excludes bulk image/signature data,
retains control and accounting fields, and marks omitted text explicitly. Raw
framing, semantic projection, and parsing have separate owning modules. Worker
parsers return state for installation only after a successful await; cancellation
cannot mutate live turn context. Checkpoints retain original byte coordinates and
record order, including skipped oversized records. Available backlog is drained
without normal poll delays. Full-history parsing remains separate and unchanged;
previously skipped usage is not automatically backfilled.

`parse` takes `clip_text: bool` rather than always clipping, because the same
parser serves two consumers with opposite needs: the bus wants a one-line
summary, `read_transcript` wants the bytes as written. `clipper()` picks the
treatment once instead of each parser redefining it inline — a v1.1 fix that
uncovered a Claude Code path clipping unconditionally despite `clip_text=False`.

Runtime wiring is a separate, additive manifest surface. A harness may also
declare `HarnessManifest.runtime` — a `RuntimeManifest` with a read-only
compatibility probe, a per-participant runtime factory, and one declared live
channel. A detached host adds a pure backend planner; a frontend host adds a
passive extension overlay for the ordinary launch. The field is `None` for
every harness that predates it, and `None` preserves legacy behaviour exactly.
Codex and opencode use detached hosts; Pi and Claude use stock-frontend extensions.
Claude's extension owns exact native completion as well as send and interrupt;
its transcript remains the content/history source. Vibe stays legacy; see
[§14](#14-native-runtime-wiring).

---

## 10. Régie and presentation

The state reader uses the SDK's dedicated long-poll lane outside Textual's message
pump. Explicit reconciliation preempts that idle read and installs a fresh snapshot
under the same projection lock. Local pane discovery remains periodic; it does not
poll daemon state. Rendering always uses the latest installed projection.

Initial participant state is displayed before catalog qualification or local pane
discovery finishes. The trajectory view and bridge worker implementation load only
when needed. Presentation requests capture their selected target and run in order
outside Textual's input pump; shutdown drops queued work and finishes an active move.

Régie is an independent `packages/regie` distribution that imports Theater only
through `theater.frontend`. Its Textual app is just another client: it rebuilds
state from immutable snapshots and follows the public journal; killing the UI
does not kill terminals or durable operations.

The optional Régie tmux bridge owns tmux presentation with `break-pane` /
`join-pane`: agents park in their own hidden windows, and staging one moves its
same pane onto the stage window without killing anything. A non-tmux provider
remains visible but is explicitly unstageable. Nothing is restarted merely to
be displayed.

Régie's kill action first unstages the matching terminal identity, releasing
local input focus before requesting termination. A failed release stops the
request. This is presentation handoff, not a presence bypass: the daemon and
provider still enforce fresh absence, ownership, and exact terminal identity.

Régie owns its formatting and presentation helpers, so Theater has no Textual
runtime dependency. The lineage rails
(`├── │`) are the one thing the régie draws that the CLI does not: they need
sibling and ancestor position, which the shared depth-only walk cannot express,
so `packages/regie/src/regie/render/routing.py` keeps its own traversal.

Tmux courtesies belong to Régie's presentation layer rather than the daemon,
because they are properties of *being on screen*: it enables session mouse
input, hides the tmux status line, and owns `<prefix> h` only while the TUI is
running. On exit it unstages and restores each borrowed value in `action_quit`,
before Textual tears down the event loop.

`regie/menu.py` and `regie/app_parts/menu.py` add one `<harness>` choice per
public catalog entry under the Spawn option of the options menu that closes the
tree. Each choice opens the directory prompt before launch. It goes through the public spawn API with no prompt and
no parent, so the régie gains no privileged path to the daemon.

Trajectory is a logical right-hand surface, not another tmux pane. The public
frontend contract exposes bounded snapshots, follows, location, and search;
the daemon owns ingestion, identity, causal links, pricing, and aggregation.

The régie's `trajectory/` package is presentation-only and decodes the wire
values through the public `theater.frontend.trajectory` module. Its controller
owns snapshot and follow clients; state owns the bounded participant window; a
Textual-free projection derives the timeline's records and search matches; the
timeline lays spans out on a shared, compressed clock; and the detail panel
renders one span as foldable sections (`inspection/sheet.py`, rendered by
`inspection/content.py`). This keeps native parsing in plugins, canonical
policy in the daemon, and widget mutation at the UI edge.

`controllers/actions.py` keeps active request/client lifetime separate from visible
action history. Presentation distinguishes terminal-triple matching from full-target
equality. `app_parts/projection.attempt_snapshot` shares expected read errors; its
callers retain their own rendering, retry and timing order.

---

## 11. Module map

```
theater/
├── cli/                entry point, parser, command initialization, render
├── config/             loading, models, validation, describe
├── constants/          immutable values split by domain, including trajectory and régie
├── observability/      one package, one process-level lifecycle (see §13)
│   ├── catalog.py        immutable operation/attribute specs (frozen, slotted)
│   ├── engine.py         timing context, prose rendering, log extras, metric bridge
│   ├── metrics.py        metric specs, histogram/counter registries, cached gauges
│   ├── tracing.py        span lifecycle, explicit W3C inject/extract
│   ├── signals.py        direct structured-log and completed-span transport
│   ├── logging.py        owned handlers, rotation, stderr-generation pruning
│   └── runtime.py        process-level composition and RuntimeHandle shutdown
├── timing.py           compatibility facade — re-exports observability engine
├── trajectory/         bounded harness-neutral domain and wire values
│   ├── records.py        canonical records, details, links, usage, failures
│   ├── requests.py       request-level aggregation
│   ├── tools.py          paired tool-operation aggregation
│   └── causality.py · grouping.py · timing.py · overview.py · page.py
├── models.py           Tier, Status, Participant, Job, error codes
├── client.py           DaemonClient, autostarts the daemon
├── protocol.py         NDJSON framing, PROTOCOL_VERSION = 1
├── paths.py            $THEATER_HOME layout
├── formatting.py       shared CLI/régie rendering, no rich/textual
├── proc.py             process facts from ps / proc / lsof
├── names.py            live participant names, kept across restarts (recyclable masks)
├── provenance.py       transcript-provenance predicates (trusted vs untrusted)
├── transcript_identity.py  shared transcript identity and location canonicalisation
├── resume_floor.py     persisted pre-launch stream-position fact for resume
├── plugin_client.py    typed async client for participant-scoped plugin sidecars
├── plugins/            shared package-name selection, catalog, loading, and diagnostics
├── mcp_plugins/        MCP-server plugin contracts, registry, runner, validation
├── pricing/            token cost estimation from usage records
├── daemon/
│   ├── observation/    watch loop, identity, completion, status policy
│   ├── persistence/    SQLite repositories and store (sync on purpose)
│   │   ├── database.py · repositories/ (participants, jobs, bus, metadata,
│   │   │   receipts, channels, scratchpad, statistics, usage, worktrees,
│   │   │   artifacts, mcp_plugins, runtime_bindings, control_operations,
│   │   │   native_evidence, response_contracts, job_repairs)
│   ├── rpc/            @method wire adapters and entry-point-specific validation
│   ├── operations/     idempotent operation transitions and transaction-local replacement writes
│   ├── runtime/        socket dispatch, lifecycle, maintenance loops
│   ├── controls/       durable control state machine: send, steer, queue, settings, interrupt,
│   │                   and repairs (bounded native re-ask of an invalid strict answer)
│   ├── response_contracts/  strict response_format: admission, presets, validation, audit
│   ├── harness_runtime/  WebSocket-over-Unix transport, detached backends, runtime manager
│   ├── spawning/       launch planning, resume, service
│   ├── worktrees/      repository, unique and named worktree implementations
│   ├── trajectory/     canonical projection, ingestion, cache, aggregation, responses
│   │   ├── runtime.py    composition facade over stream, panel, and mutations
│   │   ├── telemetry/    bounded agent logs, spans, metrics, and deduplication
│   │   └── history_ingest.py · live_ingest.py · bus_ingest.py
│   ├── observer.py · store.py · methods.py · spawner.py · worktree.py
│   │                   compatibility facades for established import paths
│   ├── server.py       lifecycle only: socket, pidfile, wiring
│   ├── registry.py     tier assignment, pane eviction, lineage
│   ├── jobs.py         JobManager, direct terminal writes, asyncio.Event per handle
│   ├── catalogs.py · skill_catalog.py · diagnostics.py   shared read policy
│   ├── request_values.py   shared scalar and request-value validation
│   ├── job_operations.py · scratchpad_operations.py · participants/operations.py
│   │                   application operations shared by RPC and plugin adapters
│   ├── artifacts.py    validated participant-owned files and cleanup
│   ├── gc.py           sweep coordination and batched retention, with caller-owned wake policy
│   ├── rails.py        depth, cycle, and budget guards
│   ├── recall.py · recall_read.py   path-touch history and segment reader
│   ├── schema.py       table metadata, the one place columns are declared
│   └── migrations/     alembic env + versions/
├── harness/
│   ├── contracts/      immutable manifests, typed callbacks, harness/source/observation facts;
│   │                   version_policy.py reads JSON gates
│   ├── manifests/      manifest compiler, validation, and reusable strategies
│   ├── loading/        named-directory discovery and isolated package imports
│   ├── channels/       CompositeSource, HybridSource, bounded hooks, and inbound native OTel
│   ├── normalization/  bounded cross-harness value and timestamp conversion
│   ├── registry/       lookup, install, capabilities, claims
│   ├── transcript/     source, observer, attachment, bounded history reader
│   ├── builtin/plugins/  claude/, codex/, opencode/, pi/, vibe/ package manifests and native code
│   ├── base.py · observation.py · source.py   compatibility facades
│   └── plugins.py      generic loader compatibility facade
├── skills/             declarative SKILL.md validation, discovery, immutable registry
│   └── builtin/        theater-configure · theater-debate · theater-delegate · theater-recover-tmux · pair
├── mcp/                theater + theater_wait server composition, session, toolsets
├── frontend/           public SDK, schemas, DTOs, state synchronizer and provider client
└── tmux/               legacy compatibility/client facts; terminal execution belongs to a provider
```

Qualification sits outside this tree on purpose, in `harness_compat/`. Its live suite runs a real
daemon, the real Régie bridge and a stock CLI against a mock model server, driven only through
`theater.frontend`; its pipeline uses only the public version-policy contract to read each plugin's
`compatibility.json`, installs one supplied release and runs the suite in a disposable code copy,
home and pytest subprocess. Results stay in memory; required/inventory documents and CLI state
are deleted with the sandbox. Each harness's adapter in `harness_compat/adapters/` contributes a
`CompatManifest` (`provision`, `native_edit`, `mcp_call`, `mcp_discovery`, `canaries`): the plugin
carries none, and every scenario is derived from the plugin's manifest. See
[`harness-compat.md`](harness-compat.md).

The modular refactor decomposed the daemon's monolithic observer, methods,
store, and server into packages (`observation/`, `rpc/`, `persistence/`,
`runtime/`, `spawning/`, `worktrees/`, `trajectory/`), split the harness
contracts, transcript mechanics, normalization, and built-in adapters into sub-packages, moved MCP
tool bodies into
`toolsets/`, and moved Régie's controllers, projections, render helpers, and
widgets into the independent `packages/regie` distribution. Compatibility
facades remain only for established import paths.

RPC, frontend and plugin adapters share catalog, diagnostic and application
operations below the wire layer. Adapters retain their distinct validation
phases, authenticated actor handling and wire responses; shared scalar rules
live in `request_values.py`. Plugin dispatch does not import private RPC handlers.

`OperationService.write_replacement_in_unit` returns an ungrouped event only on
compare-and-swap success. `JobManager.write_direct_terminal_in_unit` separately
owns direct terminal row/event writes. Their callers retain the write unit,
clock, journal grouping and notification choice; a direct finish's wake-only
callback does not invoke normal completion listeners.

MCP tool registration is explicit in server composition. Session toolsets resolve
caller identity lazily only when an operation needs it, preserving discovery and
preview calls that require no participant lookup.

---

## 12. Known gaps

- **`budgets` table is unused.** Token and cost accounting is written but never
  read; the budget rail counts participants instead.
- **tmux behaviour is tested only where tmux exists.** `packages/regie/tests/tmux/test_provider.py`
  drives a real private tmux server and asserts on exact pty bytes, but it is
  marked `tmux` and self-skips when tmux is absent — a sandbox without tmux
  silently loses that coverage (see AGENTS.md).
- **`AWAITING_INPUT` is a display hint.** Never let it gate a control decision.
- **Human presence is focus-derived and fail-closed.** Terminal focus and the
  selected input pane protect; mouse position does not. Unknown facts protect,
  while copy mode independently blocks unsafe legacy input. Reporting is asynchronous.
- **Trust and approval detection can miss prompts.** Recognized screen dialogs
  and native input requests report `AWAITING_INPUT`; unknown rendered dialogs may
  still look like work. Inspect the native UI when a child appears stuck.
- **The native-UI idle race is accepted, not solved.** Theater serializes its
  controls per participant and rejects known-busy targets, but a human typing
  in the native UI at the same instant can absorb a Theater send into that
  human-started turn. Theater records the actual returned turn and never
  binds two jobs to it; the race itself is a documented limitation of the
  native protocol — see §14.

---

## 13. Observability

Theater ships an opt-in observability stack: structured stdlib logging, optional
OpenTelemetry export (traces, metrics, logs), and W3C trace-context propagation
across the NDJSON transport. All of it lives in one package,
`theater/observability/`, with one process-level lifecycle.

### Package ownership and dependency rules

```
theater/observability/
├── __init__.py   small public API, no SDK import
├── catalog.py    immutable operation/attribute specifications (frozen, slotted)
├── correlation.py content-free call IDs, independent of optional tracing
├── engine.py     timing context, exact prose rendering, log extras, metric bridge
├── metrics.py    histogram registry, views, cached gauges, GaugeSampler
├── tracing.py    span lifecycle, explicit W3C inject/extract
├── signals.py    direct structured-log and completed-span transport
├── logging.py    owned handlers, crash capture, rotation, stderr pruning
└── runtime.py    process-level composition and RuntimeHandle shutdown
```

`theater/timing.py` is a compatibility facade that re-exports the engine and
preserves existing calls, so call sites that import `timing` continue to work
unchanged.

Spawn/kill lifecycle stages log their operation and participant IDs at INFO,
including workspace preparation, launch, presence admission, provider execution,
control-lock wait, backend exit, and cleanup. Frontend runtime connection latency
is measured from listener creation, separately from terminal creation and transcript
attachment. Public mutation RPC timing measures admission;
Régie records request-to-admission, completion observation, and tree update separately.
Its startup milestones begin at the Python entry point (before launcher imports),
and carry that monotonic origin through a new tmux UI launch. They exclude interpreter
startup. Launcher preflight phases and presentation queue/execution times are logged
separately, so daemon RPC latency is not mistaken for end-to-end UI latency.

Catalog compatibility probes are daemon-local, coalesced, and cached for at most
60 seconds, with executable identity, callback, and configuration invalidation.
Filesystem fingerprinting and probes run on workers. Launch admission evaluates the plugin's
current policy independently of catalog display results. Launch admission probes version banners
afresh through `theater.harness.contracts.version_probe`: package updates need not change a CLI's
entrypoint identity, so cached catalog banners cannot authorize launches.

Dependency direction is strictly layered: `constants/observability.py` imports
no feature package; `catalog.py` imports only dataclasses, enums, and constants;
`metrics.py`, `tracing.py`, `signals.py`, and `engine.py` may import `catalog.py`;
`runtime.py` composes logging, metrics, tracing, and direct signals. Lower modules
never import `runtime`.
Domain objects (`Registry`, `JobManager`, repositories) never import OpenTelemetry.
Required `opentelemetry-api` types describe spans, contexts and instruments. Optional
SDK annotations stay under `TYPE_CHECKING`. At runtime, only setup helpers in
`runtime.py` import SDK/exporter modules, after configuration enables export.

### Process logging roles

The daemon has two log files that must never share an inode:

- **`var/logs/daemon/daemon.log`** — the routine human-readable log. A `RotatingFileHandler`
  attaches directly to the `theater` logger with the existing formatter
  (`%(asctime)s %(levelname)-7s %(name)s %(message)s`). Rotation is **always
  active**, regardless of whether OTLP export is enabled — this is the fix for
  the 25 MB/9 h unbounded growth that motivated the whole design. Default 10 MB
  per file, 3 backups. `theater.propagate = False` prevents duplicate root
  output. A direct foreground daemon (`theater daemon`) also attaches a stderr
  handler with the same formatter; an autostarted daemon does not mirror routine
  logs into raw stderr.
- **`var/logs/daemon/stderr/<token>.log`** — raw crash output. When `DaemonClient`
  autostarts a daemon, the parent generates 12 lowercase hex chars with
  `secrets.token_hex(6)`, creates a mode-0600 file in that directory, and
  passes the same open fd as the child's stdout and stderr. The child does not
  reopen or redirect stderr — it inherited the correct descriptor. Token
  exists only for safe cleanup, pruning, and error reporting.

A `RotatingFileHandler` renames its file on rollover; an inherited raw fd would
continue writing to the renamed inode, which is why the two must never be the
same file.

Generation files are pruned by mtime immediately after the winner acquires the
lock, before config and handler setup. Retention count includes the current
generation; the current path is pinned regardless of mtime. Only `LockHeld`
(the singleton race loser) deletes its own generation — every other failure
keeps it, whether before or after lock acquisition.

Each régie writes a rotating `var/logs/regie/pane-<id>.log`, with a
`var/logs/regie/pid-<pid>.log` fallback when no pane identity is available. Per-pane
files prevent two régie processes from rotating the same inode. Startup keeps
the current and live-pane generations, plus a small bounded number of newest
inactive generations; each base file and its `.1`, `.2`, … backups count as one
generation. Its event-loop lag monitor and unhandled Textual exceptions use
Régie's own local logging lifecycle. Régie's trace calls use the OTel API, but
its standalone processes do not yet configure an exporter.
Routine state resnapshot and snapshot-expiry responses remain explicit wire refusals,
but carry `theater.rpc.recovery` instead of marking the server span as failed.
Malformed requests, unexpected failures, and other refusals keep their error status.
MCP normally attaches only the optional OTel `LoggingHandler`. Opt-in
`observability.mcp_timing = true` or `theater mcp --timing` also writes timings
to stderr. `--timing-log PATH` writes a rotating local file instead, with the
configured byte limit and backup count; each concurrent process needs its own path.
Stdout remains protocol-only. MCP settings are read at MCP process startup.

`logging.basicConfig` was removed from the daemon start path; `runtime.configure()`
delegates all owned handler work to `observability/logging.py`.

### Opt-in OTLP export

Export is off by default (`otlp_enabled = false`). When off, Theater starts no
exporter thread and makes no network call; daemon log rotation still runs.

Accepted observer batches can emit agent metrics, logs, and spans independently of
any open trajectory viewer; the bounded Régie cache is never a telemetry source.
Generic signal transport lives in `observability`; feature projection lives in
`daemon/trajectory/telemetry`. `agent_metrics` projects request, TTFT, tool-duration,
token, cost, and failure metrics. Token and cost increments emit only after the usage
repository accepts the corresponding idempotency key. Model and tool labels, plus
emitted-record deduplication state, have hard process bounds.

`agent_logs` emits each accepted highest record revision, metadata only by default.
`agent_log_content` is opt-in because bounded content can include prompts, responses,
paths, and tool payloads. `agent_spans` emits only honest absolute intervals; a retained
call and later result may form one interval, but duration-only data never fabricates a
timestamp. Request/tool relationships use links, and only interval-compatible nested
tools use parentage. Signal failures are contained and never affect observation.

The agent metric catalog contains request duration and TTFT, tool duration, durable
token and cost totals, failure totals, and terminal request/tool-call totals. Metric
labels have explicit cardinality bounds. Logs and traces retain bounded exact model and
tool identities. Projection keeps a bounded, content-free record snapshot per
participant/source epoch so records split across observer batches can still pair. The
deduplication guarantee is process- and retention-bounded; a daemon restart or LRU
eviction may export an old operation again.

Enable it by installing the optional dependency and setting the config key:

```sh
pip install -e '.[observability]'
```

```toml
[observability]
otlp_enabled = true
```

Missing optional packages with `otlp_enabled = true` is fatal with an
actionable error: `install theater[observability] or disable
observability.otlp_enabled`.

#### Protocol and endpoint semantics

`otlp_protocol` is `grpc` or `http`. `otlp_endpoint` is a collector **base**
endpoint, not a signal-specific URL.

| Protocol | Default endpoint | Signal URLs |
|---|---|---|
| gRPC | `http://localhost:4317` | passed unchanged to all three exporters |
| HTTP | `http://localhost:4318` | `/v1/traces`, `/v1/metrics`, `/v1/logs` appended |

Do not silently pair gRPC with port 4318. A configured endpoint must be an
absolute `http` or `https` URL with a host and no query or fragment; a path
prefix is allowed and receives the HTTP signal suffixes. Blank configured
endpoints are rejected.

Only the tracer provider is published globally — MCP SDK middleware obtains its
tracer through the global API. Meter and logger providers stay private to
Theater. `configure()` returns an idempotently closable `RuntimeHandle`; a
module guard rejects a second configuration attempt in the same process,
including after shutdown. Global tracer providers cannot be reset safely.

Resource attributes on every owned provider: `service.name` (default `theater`),
`service.version` (installed distribution version, fallback `unknown`), and
`theater.process.role` (`daemon` or `mcp`). The SDK also supplies a
`service.instance.id`, separating independent process metric streams.
The optional [local development stack](../dev/observability/README.md) consumes
these signals without coupling any application package to Docker.

### Trace chain and additive NDJSON `_meta`

MCP uses a bounded pool of four private daemon connections; each socket retains
one aligned request at a time and never retries a failed mutation. Initial
participant registration is serialized. Public frontend/provider connections
are stateful and are not pooled. Pool admission and individual RPC phases are
measured separately. MCP lifespan shutdown drains calls and closes the pool.

Timing spans retain raw OTel timestamps alongside monotonic duration, wall
duration, and clock-gap attributes. A large gap flags possible suspend or clock
adjustment, not proven blocking code. Event-loop warnings describe late wakeups.
Long-lived runtime health monitors drop the initiating request's trace context,
so later reconnects cannot stretch a completed spawn trace across their lifetime.

Theater carries W3C trace context from MCP to the daemon over the existing
NDJSON transport by adding an optional top-level `_meta` object to requests.
This is additive — no `PROTOCOL_VERSION` bump — because old daemons already
ignore unknown top-level keys and new daemons accept requests without `_meta`.
Trace metadata never goes inside `params`, where handlers could see or reject
it.

An explicit `TraceContextTextMapPropagator` is used rather than the global
composite propagator; Theater propagates only `traceparent` and `tracestate`,
never baggage. Injection returns an empty mapping when no valid current span
context exists; callers omit `_meta` when empty. Extraction requires a
non-empty mapping, catches malformed-carrier errors, and returns `None` unless
the extracted span context is valid.

The expected trace chain when a client MCP supports SEP-414 and supplies valid
context:

```
client MCP span
  MCP SDK SERVER span        (built-in OpenTelemetryMiddleware, untouched)
    Theater daemon RPC CLIENT span
      daemon RPC SERVER span
        internal Theater spans
```

Theater reuses MCP SDK 2.0's default `OpenTelemetryMiddleware` as-is. Its separate
`mcp/instrumentation.py` middleware records a timing metric and log, not another
MCP span. External client support is an integration fact to verify, not a
guaranteed property of every harness.

The measurement boundaries deliberately differ:

| Measurement | Included | Excluded |
|---|---|---|
| `theater.mcp.tool.duration` | SDK tool validation, Theater handling, result conversion | Harness scheduling, stdio delivery, harness persistence/UI work |
| `theater.rpc.client.duration` | Client lock wait, connection setup, request/reply and remote-error conversion | Harness work, MCP result conversion |
| `theater.rpc.duration` | Daemon handler execution | Socket delivery, outer request parsing, reply serialization |

`RPC_CLIENT` (`TraceKind.CLIENT`) wraps the whole `DaemonClient.call()` and
records `lock_wait_ms`, `connect_ms`, and `roundtrip_ms` as log/span attributes.
Completed phases remain visible on errors and cancellation; a phase not reached
is absent. These intervals nest: do not sum MCP, client, and daemon durations.
`RPC_SERVER` (`TraceKind.SERVER`) owns the daemon handler histogram;
`RPC_AWAIT` retains its separate `jobs.await` histogram. Intentional waits do
not produce slow-call INFO logs. Diagnostic mode still records them at DEBUG.

Every MCP tool call gets one content-free UUID in a task-local correlation scope.
`DaemonClient` forwards it in additive `_meta.theater_call_id`; the daemon accepts
only 32 lowercase hex characters for diagnostic attribution, never authority.
Timing lines share `call=<id>` and each RPC also records `request=<id>`. This
works without OTLP and without putting metadata into tool arguments or results.
Call/request IDs are not metric labels, unknown tool names collapse to one label,
and the instrumentation records no prompts, arguments, or result contents.
Without harness-side timing, Theater cannot measure time outside its boundaries.

Worker submission waits for one of four execution slots before entering the
executor. Cancelling a caller does not release capacity held by a running worker.
`theater.worker.task.duration` measures the caller's total wait;
`theater.worker.wait.duration` and `theater.worker.execution.duration` separate
admission backpressure from actual execution. Store access remains on the daemon loop.

### Daemon-only SQLite gauge sampling

Three observable gauges provide runtime metrics: `theater.participants.live`,
`theater.participants.addressable`, and `theater.jobs.active`. They are backed
only by cached integers — never by live queries.

`GaugeSampler` runs on the daemon event loop because Store's SQLite connection
is loop-thread-only. It updates a lock-protected cache at each sample interval.
OTel exporter callbacks run on exporter threads and read **only that cache**;
they never query SQLite or call domain services. This keeps export failure
from blocking observation and keeps SQLite access on the thread that owns it.

The sampler starts only after reconciliation and only when an active Theater
metric bridge exists (which implies successful OTLP setup). A directly
constructed test or embedded daemon may carry an enabled config without
process bootstrap, so the gate is the bridge, not the config flag. Until a
source has produced a value, its callback emits no observation rather than a
false zero. Per-gauge read failures are caught and logged independently so one
broken query does not suppress others. `stop()` is awaited before `Store.close()`.

### Accepted limitation: raw stderr generation

Raw stderr generation files are intentionally not rotated while a daemon is
alive. They normally contain only interpreter or native crash output and
accidental direct writes; routine Python logs go to the bounded rotating
`var/logs/daemon/daemon.log`. Per-generation retention (3 files total, including current) bounds
old files, not one pathological current generation. Rotating an arbitrary
inherited file descriptor requires a pipe or fd-reopen protocol; phase 1
deliberately avoids that complexity. The observed growth source — 25 MB/9 h of
routine logs — is moved to the bounded rotating `var/logs/daemon/daemon.log`.

---

## 14. Native runtime wiring

The harness seam in §9 starts and watches CLIs through a pane. This section
documents the additive second wiring: a harness plugin that can speak a
native control protocol declares it, and the daemon drives the agent through
a private per-participant connection or a passive frontend extension while
the stock native CLI UI stays attached to the same live session. Codex uses
the detached app-server; OpenCode uses an authenticated detached server with a
stock attached UI. Pi uses its public extension for send, interrupt, lifecycle,
and confirmed thinking updates. Claude uses a launch-local function-hook plugin for
native send, exact-turn interrupt and completion, while keeping its stock UI and
command-hook observations. Vibe stays legacy.

**MCP's constraint still holds.** MCP remains outbound-only (§1): a server
still cannot wake an agent, and nothing here changes that. Native runtime
control is a separate path — daemon → private per-participant socket or a
passive extension → daemon-owned Unix listener — parallel to tmux
`send-keys`, not a change to MCP or a new participant tier. The daemon keeps
sole ownership of SQLite and pane mutation.

### Ownership

| Layer | Owns |
|---|---|
| harness plugin (`RuntimeManifest`) | native protocol, capability detection, configuration mapping, session identity, event normalization |
| shared runtime helpers (`daemon/harness_runtime/`) | bounded native transport, frontend listener, and detached backend ownership |
| daemon runtime manager (`HarnessRuntimeManager`) | one `HarnessRuntime` instance per participant, backend generations, close-without-kill |
| daemon control service (`ControlService`) | authorization, idle checks, job correlation, the followup queue, delivery recovery |
| observation / trajectory | unchanged harness-neutral policy, with exact live evidence routed through the same reducer |

`HarnessManifest.runtime` is `RuntimeManifest | None`, and `None` is every
harness that predates runtime wiring: a local plugin overriding a shipped one
without a `runtime` field is legacy by construction. The manifest is pure
declaration — a read-only compatibility probe, a runtime factory, and a
single declared live channel. Detached hosts add a backend planner; frontend
hosts add a passive installer. The factory receives an immutable
`RuntimeContext`: participant/configuration facts plus injected I/O,
deliberately no Store and no Registry, so a plugin cannot re-implement daemon
policy per harness. History reads reach neither a runtime nor a backend — the
manager's `get` is creation-free.

The frozen `HarnessRuntime` operations:

```python
open_session(...)       # new, fork, or reconnect the exact native session
frontend_plan(...)      # native UI attachment only, never a prompt
snapshot(...)
send(...)
steer(...)
interrupt(...)
update_settings(...)
aclose()                # disconnect only; never terminates the backend
```

`aclose()` is the load-bearing one: a daemon restart disconnects Theater's
connections and leaves the backend and its UI running, so the next daemon
reconnects to the same conversation instead of starting another one.

### Topology and startup order

Detached hosts run one isolated backend per participant and attach one stock UI:

```text
Codex:    codex app-server --listen unix://<private-socket>
          codex --remote unix://<private-socket> resume <thread-id>
OpenCode: opencode serve --hostname 127.0.0.1 --port 0
          opencode --server http://127.0.0.1:<port> -s <session-id>
```

Codex uses WebSocket frames over its private Unix endpoint. OpenCode announces a
bounded loopback HTTP endpoint on stdout and uses authenticated HTTP/SSE. The
participant's pane shows the stock native CLI UI, not a Theater render. MCP
configuration, configured sidecars, approval, model, reasoning, and the working
directory are applied to the backend that runs the agent, never only to the frontend.

The detached spawn order (frozen in `RuntimeLifecyclePhase`):

1. Validate spawn policy, requested wiring, native compatibility
   (probe), and resume identity.
2. Reserve participant, worktree, spawn job, backend generation, and
   private artifacts; persist the binding in `INTENDED` with its wiring,
   generation, endpoint, and launch-policy facts before any process exists.
3. Launch the detached backend and persist the verified pid plus its
   strong numeric start identity (`STARTED`).
4. Create the one runtime instance. A frontend-first runtime prepares its UI
   before the terminal and then observes the exact UI-created session. A
   session-first runtime creates or forks the exact session before preparing
   an attach plan for that ID.
5. Ask the selected provider to create the promptless UI terminal and bind its
   exact identity.
6. Persist the exact session selected by the declared order; working-directory
   resemblance is never a discovery source.
7. Persist the exact native session identity (`BOUND`), then `ATTACHED`,
   from observed readiness evidence — no blind fixed sleep.
8. If a prompt was requested, submit it exactly once through the control
   service, reusing the spawn job — no second job exists (`ACTIVE`).

A promptless spawn completes after step 7. The whole pre-dispatch sequence is
bounded by a 30-second deadline. A failure before dispatch cleans up only
verified participant-owned resources — the backend first, then the terminal,
runtime credential, and binding — and may start the already-validated ordinary
launch.
A cancellation never falls back. A failure after dispatch may have begun preserves
everything and exposes the uncertain outcome; no prompt is resent across that boundary.

### Completion-owning frontend launch

Claude's frontend overlay installs private launch-local plugin files and `--plugin-dir`
arguments. The daemon launches the ordinary UI without an argv prompt, authenticates the
extension's bounded HTTP exchanges on its private Unix socket, and waits for a usable native
session (a bounded readiness wait) before dispatching the spawn prompt through the existing
control service. Pi's passive frontend keeps its ordinary launch sequence and newline-JSON
transport.

Native Claude prompts are plugin-submitted. Verified on Claude 2.1.312, the model receives:

```
The theater-native-control plugin sent a message:
<prompt>

This is how Claude Code surfaces a prompt a plugin submits between turns — it starts this
turn in the user's place. Address the message above.
```

The `wiring="legacy"` option keeps pane delivery as the user's own turn.

Fallback is startup-only, in two cases. A planning-time frontend setup failure re-plans an
ordinary legacy launch with the argv prompt — nothing has been launched yet. Once the
promptless launch is committed, a fallback keeps that UI and delivers the spawn prompt
through the provider route as soon as its composer is ready, within a bounded deadline: the
route refuses with `Busy`/`AwaitingDecision` until then, a refused attempt leaves nothing
durable, and the daemon retries those temporary refusals. A UI held by a human-only dialog
(e.g. workspace trust) past the deadline fails the spawn instead of waiting indefinitely.
An established native route never replays a possibly accepted command into the pane.
Disconnecting a completion-owning frontend preserves its observation registration, and the
same ownership is pinned in the existing launch-policy JSON, so a new daemon suppresses
transcript heuristics even before the frontend reconnects. Losing transport cannot transfer
completion authority to transcript or screen heuristics.

The plugin refuses a send while another prompt is entering, and owns only a unique main-loop
turn that starts from its submitted text inside the submission call. It journals bounded,
unacknowledged outcomes into the participant's Theater directory — never Claude's shared
plugin store — and deletes them only after the daemon's evidence sink commits. Hybrid sources
forward that acknowledgement to their live source. On restart, the same UI reconnects and
supplies exact outcomes, not replayed prompts. A manual conversation switch invalidates the
old control scope rather than redirecting its queue.

### Detached backend survival and reconnect

The backend runs in its own session (`start_new_session=True`) with stdout
and stderr in participant-owned log files — never in daemon pipes — so its
lifetime never depends on the daemon. Daemon shutdown runs
`HarnessRuntimeManager.aclose()`: every runtime disconnects, nothing
terminates. Only explicit participant kill, or a confirmed exit, reaches
`teardown` — the single path that signals a backend — and it verifies the
process identity (pid plus the persisted start time and observed process
name) before signalling, so a recycled pid is never signalled. A worktree stays
retained after its participant's backend stops; explicit workspace cleanup is
the only deletion path and first re-verifies the recorded ownership facts.

At daemon startup, `reconcile_runtime_bindings` runs before ordinary
observation assumes a backend is missing, in this order:

1. Fail never-dispatched queued/reserved work with `daemon_restarted` —
   never replay it.
2. Adopt the persisted backend only when pid and start identity verify
   against the live process; a mismatch means the backend is gone, never a
   signal to whatever recycled the pid.
3. Reconnect (`SessionOpenMode.RECONNECT`) the exact persisted native
   session via `thread/resume`; an identity mismatch fails closed — Theater
   never attaches by working-directory resemblance.
4. Consume stored terminal evidence: finish the same job exactly once.
5. Reconcile ambiguous delivery without retry.

A daemon that died before the backend's identity was persisted, or before
the session identity was bound, cannot safely name what is running: an orphan
diagnostic is exposed on the bus, no second UI is launched for it, and
nothing it cannot positively identify is ever signalled. A dead backend fails
affected jobs with `backend_gone` and follows ordinary participant lifecycle
policy.

Codex resume suppresses full turn hydration and reads a separate bounded
initial page. One owned history task then processes 16 summaries per page,
yielding after each 64-page pass while retaining its cursor. Backpressure
bounds pending evidence; transient failures retry without replaying prompts.
The pass boundary never abandons an older accepted turn.

### Capability and fallback rules

`RuntimeCapabilities` fails closed: the default supports nothing, and every
unavailable capability carries an explicit `CapabilityUnavailableReason` — an
honest refusal, never an optimistic default. A capability refused at
execution is final: the control is refused with the recorded reason, never
retried, never degraded to another transport. Settings are separately
capability-gated because Codex's `thread/settings/update` is experimental;
Theater does not emulate them by storing settings that might apply to an
unrelated future turn.

`wiring="auto" | "native" | "legacy"` is an additive spawn parameter on the
CLI (`--wiring`), the spawn RPC, and MCP `spawn_session`. Approval remains
per-spawn with no default anywhere and no connection to wiring.

- `legacy` is the explicit opt-out: the pane path, unchanged.
- `native` and `auto` are preferences: they select a compatible runtime when
  available and otherwise retain the ordinary launch. `auto` also respects
  the daemon's rollout gate.

**Automatic native selection is enabled** — the Wave 5 release gate passed at
the verified integrated base. `NATIVE_AUTO_SELECTION_ENABLED = True` in
`daemon/runtime/wiring.py` is the rollout constant: `auto`, the spawn default,
selects native only for new sessions whose harness runtime probe accepts the
installed release. Automatic selection means *Theater-verified* compatibility,
never presumed vendor stability: Codex, OpenCode, and Pi each publish a tested
range with explicit exclusions in plugin-local `compatibility.json` and re-check their native
handshake. Unsupported versions are refused at launch. Explicit
`wiring="legacy"` remains the
per-spawn opt-out, and harnesses — including local overrides — without a
runtime manifest are legacy by construction. Existing participants stay
pinned to their persisted wiring: rollback flips the constant, sends future
`auto` spawns to legacy, and never rewires a live participant. The UI-first
promptless frontend, prompt-once dispatch, per-spawn approval with no default
anywhere, native-UI approval ownership, the guarded idle race, and MCP's
no-server-initiated-turn constraint are all unchanged by the rollout.

A natively-wired participant whose runtime is disconnected fails closed for
capabilities selected for the native transport: those controls are never
retried automatically. Manifest-declared legacy fallback capabilities keep
their pane route and its existing guards. A legacy participant keeps its
legacy transport: no runtime or binding. Shared presence guards apply to both
transports.

Frontend hosts use independent LIVE channel credentials, with the secret in
a participant-owned private file. The native UI connects to the daemon's
Unix listener; neither connection loss nor daemon restart replaces its
conversation. The bounded duplex broker correlates each request once and
never replays a request after timeout or disconnection. A frontend observer
with `drives_job_completion=False` enriches status while durable transcript
evidence still owns completion. Trusted identity is checked again after
composed observation awaits. The launch policy pins the host and every
control route so a plugin update cannot reroute an existing participant.

### Controls: the durable state machine

`ControlService` owns every Theater-originated control — ordinary send,
steer, queued followups, settings, interrupt. Injected `ControlGates` supplies
authorization, fresh presence checks, transcript preflight, settings validation
and provider control facts. Native delivery uses one `HarnessRuntime` per
participant; terminal delivery uses fenced provider callbacks. The provider owns
terminal I/O, including tmux execution. Exactly one `asyncio.Lock` per
participant: participant B's controls proceed while participant A's runtime
call blocks, and nothing global is ever held across native I/O.

Every control is a durable operation before transmission:

```text
RESERVED    persisted before transmission
QUEUED      a Theater-owned followup waiting for an authoritative idle check;
            its position comes from the persisted send-sequence allocator
DISPATCHED  persisted *before* transmission begins — an interrupted
            transmission stays potentially delivered
SETTLED     the terminal delivery result
```

Job state stays `running`/`done`/`crashed`/`killed` and is never implied by a
delivery phase. A native request id is a correlation fact, never a durable
idempotency guarantee, and a persisted operation id never justifies retrying
a native mutation.

The public surfaces — the wire protocol stays version 1, and the four new
methods are additive:

| RPC | CLI | MCP | Semantics |
|---|---|---|---|
| `participant.steer` | `theater steer` | `send(if_busy="amend")` | amend exactly the current job's active turn |
| `participant.queue_followup` | `theater queue` | `send(if_busy="queue")` | awaitable send job with a queued delivery phase |
| `participant.settings.update` | `theater settings` | `update_session_settings` | idle-only model/reasoning change |
| `participant.controls` | `theater controls` | `get_session_controls` | capabilities, health, settings, active turn, queued handles |
| `participant.interrupt` | `theater interrupt` | `interrupt_session` | cancel the active turn *and* every undelivered followup |

A plain `send` (`if_busy` omitted, "auto") delivers once when safe and otherwise admits the
message as one durable job plus one `QUEUED` control row in a single write unit — same handle
either way, `origin: "send"` in the row payload. The temporary refusals that queue it are busy,
human present, awaiting a decision, and a repair fence; permanent ones (transcript trust,
prompt bounds, route) refuse before anything is accepted. Admission does not check presence —
the queued row touches no pane — but dispatch re-gates fresh presence, so an attended target
receives it only after the human leaves, and nothing is replayed after an uncertain delivery.
There is no default TTL. One sender holds a bounded share of a target's queue
(`CONTROL_QUEUE_SENDER_MAX_PENDING`) and all peers together a bounded share
(`CONTROL_QUEUE_PEER_MAX_PENDING`), so the parent's explicit followups keep their slots; a
participant never queues a message to itself (a busy self-send keeps ordinary send's refusal);
dispatch takes the lowest-sequence head of each sender's
lane, so one sender never overtakes itself. A peer's queued send authorizes at dispatch as the
open ordinary send it is. `cancel_job` (`jobs.cancel`) lets the requester withdraw it while its
control row is still `QUEUED` (under the participant lock the dispatcher holds); afterwards
it answers `delivered`, `delivery_uncertain`, or `finished`.

On MCP, `send(if_busy=...)` routes a busy direct child daemon-side: `queue`, `amend` (steer,
else queue only after a definite refusal; an uncertain steer is never retried), or `replace`
(interrupt, wait up to 30 s for an observed idle, then send with a card naming the child's
still-running jobs). An idle target always gets a plain send.

- **Ordinary send** keeps the legacy gates and adds the authoritative
  runtime-snapshot idle check: pending native interactions, an active turn,
  active jobs, and queued followups all refuse. A queued followup can never
  be jumped by an ordinary send. If a simultaneous native-UI submission
  absorbs the prompt into a human-started turn, the runtime reports the
  actual returned turn and Theater records it — never a fabricated second
  turn, and never two Theater jobs on one native turn; a conflicting binding
  fails closed.
- **The followup queue** lives entirely in Theater — Codex's `thread/queue/*`
  is never used. Bound: 32 pending followups per participant, enforced before
  the job is created. A queued job carries no touch accumulator; it attaches
  when the item dispatches, so a pending followup can never receive path
  touches, results, or rescue attention by accident. Dispatch is FIFO, one
  prompt at a time, after an authoritative idle check, and it revalidates the
  original caller's ownership. Temporary conditions (busy, human present,
  pending interaction) defer the item; definitive ones (lost ownership, dead
  target, refusal, a backend relaunch across the reserved generation) finish
  it with an explicit error — never a replay into the new backend.
- **Steer** requires an active native turn mapped to a running Theater job
  and sends its exact `expectedTurnId`. It amends that job — no new handle,
  the original prompt and response-format contract preserved. A stale-turn
  refusal stays a refusal; a human-started turn owns no Theater job, so
  steering refuses rather than creating a synthetic one.
- **Settings** are idle-only, supplied-fields-only, and readback-confirmed:
  effective values are reported only after the native backend confirms them,
  and an uncertain application stays visibly uncertain. Approval and sandbox
  policy are immutable here — the service has no parameter that could carry
  them.
- **Interrupt** cancels the queue durably first, under the same
  per-participant lock as dispatch so no cancelled item can start
  afterwards, then requests interruption of the exact active turn
  (`turn/interrupt`). The active job finishes only from terminal evidence,
  mapped to `killed` with an `interrupted` error code; the participant stays
  alive. An interrupt while already idle still clears the queue. A human
  pressing interrupt in the native UI has the same queue effect through
  `handle_native_ui_interrupt` — the human already interrupted; Theater
  cancels what it owns.

Provider interrupts also clear the queue first and send no keys to an idle
participant without active jobs or unresolved execution barriers. Active work
uses the harness manifest's bounded key sequence, including inter-key delays;
Régie rechecks identity and human presence between keys. Partially delivered
sequences remain uncertain and are never replayed. Closing a terminal, whether
by human Ctrl-C or another exit, follows provider-exit retirement instead.

**The accepted race.** Idle checks are guarded, not atomic against
simultaneous human input in the native UI. Theater serializes its own
controls per participant and rejects known-busy targets, but it cannot
prevent a human typing at the same instant — and Codex's `turn/start` can
steer an already-active turn. There is deliberately no input gateway and no
use of the native persistent queue; the recorded actual turn is the honest
outcome (see §12).

### Terminal evidence: durable before visible

A live channel is never a transcript surrogate. `HybridSource` composes the
durable reader — which keeps attachment, identity, resume floors, history,
and the persisted checkpoint cursor exactly as before — with the runtime's
single live `Source`, which owns current-turn deltas, status while healthy,
and exact terminal evidence. `Batch.terminal_evidence` is optional and
default-empty: legacy durable sources never populate it, existing event
constructors remain valid, and the batch is bounded at 512 outcomes.

The completion rule: **evidence commits before the job finish becomes
visible.** The observer routes live terminal evidence synchronously through
`ControlService.record_terminal_evidence`, which persists the
`NativeTurnOutcome` — keyed by participant, backend generation, native
session, and native turn — *before* finishing exactly its mapped job. The
crash window between the evidence commit and the job finish is the
intentional recoverable point: restart closes it exactly once from the
stored row (`finish_jobs_from_pending_evidence`), never from an
oldest-running heuristic, never by replaying the prompt. Evidence is
first-write-wins: repeated or delayed evidence cannot rewrite a terminal
state, and the queue-cancellation side effect of an interrupted turn runs
only for the first processing. A turn that maps to no Theater job (a human
turn) completes nothing; an ambiguous mapping fails closed.

Evidence persists its live/history origin and optional native completion
time. Historical interruptions cancel only causally related queued work:
native time establishes ordering; exact queue-predecessor identity resolves
missing or same-second timestamps. Ingestion time is never interruption
time, and queued predecessors never become delivered-turn job bindings.

A delayed durable record enriches history but cannot reopen a turn the live
channel reported terminal, and cannot regress the status a healthy live
channel last reported. Heuristic completion — rescue, identity loss, source
errors — is suppressed for live-wired jobs: only exact evidence finishes
them. The Codex durable parser remains canonical for billing; native
cumulative usage totals are never projected into per-response usage.

`Source.terminal_evidence_snapshot()` is the cancellation-safe handoff: the
bounded (512) set of outcomes consumed from an upstream live source but not
yet acknowledged as durably routed. The observer drains it when a composed
read is cancelled before its batch reaches the watch loop, so cancellation
can never drop the sole copy of evidence that can never be produced again;
rollback likewise retains it for replay. Legacy and durable-only sources
inherit the empty snapshot.

`Source.buffered_terminal_evidence()` separately snapshots unread native
outcomes (at most 512). Live recovery persists these after closing the old
runtime and before replacing its registration, with generation and session
checks; failed persistence keeps the old snapshot available for retry.

### Restart and unknown delivery

At restart, `RESERVED` operations never began transmission: they settle
`rejected` and their still-running jobs finish `crashed` with
`daemon_restarted` — safe to send again. A jobless `DISPATCHED` operation
settles `unknown`; job-bearing dispatched work is left untouched for exact
reconciliation. Nothing is replayed automatically; the caller decides.

An uncertain delivery — a lost acknowledgement, or a receipt naming another
operation — stays running: no resend, no tmux fallback. Reconciliation reads
only exact native facts: stored terminal evidence, or the authoritative
snapshot while the same turn is still live on the same backend and session.
Thirty seconds past the transmission, the affected job finishes `crashed`
with `delivery_unknown` and an explicit warning that native work may have
been accepted and may still be running. Late evidence must not rewrite
terminal job state.

### What did not change

- The three quiet timers (`RELOCATE`, `AWAITING_INPUT`, `RESCUE`) are
  untouched, and the reducer's policy is still the only job 2. A live
  source is just a `Source`: the seam (§6) holds on the new wiring too.
- Observability keeps its one process-level lifecycle (§13). A
  `WakeupSignal` — cleared before each read, with the ordinary poll interval
  as fallback — makes live delivery prompt without a task per message; a
  live stream does not remove the régie's polling.
- The daemon remains the sole SQLite writer and durable operation coordinator.
  Providers own terminal/process execution and signal only verified identities.
  MCP servers and Régie use their respective public/private transports; Régie's
  steer/queue/settings/interrupt actions run on per-operation connections, so a
  slow control never blocks state following or another participant's action.
