# agent-session-sync

Automatic conversation handoffs across **Codex CLI, Claude Code, Meta Muse Code,
Google Antigravity CLI (`agy`), and GitHub Copilot CLI**.

Start work in one tool and continue in another without explaining the whole task
again. Detects installed harnesses on Linux, macOS, and Windows, caches their
locations and versions, and keeps portable conversation archives. Python 3.8+;
no third-party dependencies in the core.

## Install and enable automatic handoffs

```sh
curl -fsSL https://raw.githubusercontent.com/faratech/agent-session-sync/main/install.py | python3 -
agent-session-sync doctor
agent-session-sync --install --dry-run
agent-session-sync --install
```

The installer needs only Python 3.8+. It installs a managed copy under
`~/.local/share/agent-session-sync` with launchers in `~/.local/bin` (on Windows,
`%LOCALAPPDATA%\agent-session-sync` with `.cmd` launchers in its `bin`), pinned to
one commit (`--ref TAG`, default the newest release). It [updates
itself](#automatic-updates) unless you chose a tag or branch.
When agent-session-sync is already a uv or pipx tool, it upgrades that tool instead.
Alternatively `uv tool install .` or `pipx install .` from a checkout, or run the
checkout directly: `python3 agent-session-sync.py doctor`. Keep the package
directory beside the script; downloading only the script is no longer sufficient.

### Update an existing installation

Run the same installer, or `agent-session-sync update`, on any machine where the
tool is installed, including v1 single-script installs:

```sh
curl -fsSL https://raw.githubusercontent.com/faratech/agent-session-sync/main/install.py | python3 - --dry-run
curl -fsSL https://raw.githubusercontent.com/faratech/agent-session-sync/main/install.py | python3 -
agent-session-sync update                # v2 installs; --ref and --dry-run work too
agent-session-sync update --check        # only say whether a newer release exists
```

Both install the newest [release](https://github.com/faratech/agent-session-sync/releases);
`--ref main --unsigned` installs the development version instead. Both refuse anything
that is not a [signed release](#signed-releases) unless you add `--unsigned`.

The installer detects the automation already in place (v1 or v2 cron lines,
scheduled tasks, harness hooks, the memory companion) and re-points exactly that
automation at the new code, keeping its state directory and captured
configuration. The state directory is the one the installed commands name, even
when the environment now points elsewhere. If they name more than one, the
installer lists them, changes nothing, and asks for `--state-dir PATH`. On
Windows it cannot read the directory from a scheduled task; without hooks, pass
`--state-dir` if you installed with one.
`agent-session-sync update` also keeps the location of a managed install made
with the installer's `--prefix PATH`, unless a uv or pipx tool exists: that is
upgraded instead (see above).
Machines that only use the CLI get new code and no automation.
Automation that runs from a git checkout of this repository is left alone (update
it with `git pull`); `--managed` moves it to the managed install. v1's own
`--update` cannot install v2; run the installer once on those machines.

### Automatic updates

A managed install, which is what the installer makes, keeps itself up to date. Once a
day, a scheduled or hook-started sync asks GitHub for the newest release when it is
done. If that is newer, it runs the release's installer:

- only a published release with a higher version and a valid
  [signature](#signed-releases) is installed;
- the new version must start here and accept your configuration before it takes the
  place of the old one;
- only the program is replaced. Hooks and the schedule stay exactly as they are; if a
  release changes those, its notes say so, and `agent-session-sync update` renews them;
- without an answer from GitHub it tries again an hour later, silently.

On Linux and macOS, `sync.log` says when an update was made or failed; on every system
`agent-session-sync doctor` shows the version and the last error. To turn this off, set
`"auto_update": false` in the configuration the automation uses, `automation-config.json`
in the state directory. A version you chose with `--ref` stays until you install another
one, as `agent-session-sync update` does. Two exceptions do not count as a choice: a full
commit hash given to the installer, and `update --ref` typed in release 2.4.0, which does
not pass it on; from there use the installer with a tag. Checkouts and uv or pipx tools
never update themselves; run `agent-session-sync update` for those tools.

### Signed releases

Since 2.5.0 each release carries a list of its files, `release.json`, signed with a key that
is not on GitHub. `update`, the daily check and the installer have the public key. They check
the signature, and every file against the list, before they run anything they downloaded. So
someone who takes over the repository or its workflows, or who reads and changes the
connection, cannot make an installed copy run their code. A refused release changes nothing;
`sync.log` and `agent-session-sync doctor` name the reason.

What this does not cover:

- the first `install.py` you download, and the update from 2.4.1 or earlier, which checks
  nothing. Both rely on GitHub and the connection;
- `--unsigned`, which installs any branch, tag or commit, such as `main` or a release before
  2.5.0, on the same terms.

Each list also has a GitHub build attestation, which you can check with
`gh attestation verify release.json --repo faratech/agent-session-sync`.
[docs/releasing.md](docs/releasing.md) describes how releases are signed.

### What an installation adds

Installation adds a two-minute scheduler (cron on Linux/macOS, Task Scheduler on
Windows) and hooks for detected Claude, Muse, Antigravity, and Copilot
installations. Start a new harness session to load its hooks. Codex history is
picked up by the scheduler and by the other harnesses' hooks. The Windows task
also runs on battery, as cron does. Without Git Bash, Claude on Windows runs its
hooks in PowerShell and gets them in that form; install again if you remove Git Bash.

Hooks answer their harness at once. Only a start hook that injects context (see
below) does work while the harness waits. It reuses a handoff that is already
complete. If another sync holds the lock for more than ten seconds, it injects
nothing: only the index can say whether an injection is still due. Every other
sync runs in a detached `sync` process. When a sync is already running, the request is queued as a file in
`pending/`, and the process holding the lock takes it before releasing the lock.
Queued requests are handed on only when a successor can make progress. A failure
to open the index never starts a chain of processes.
Each hook syncs the workspace recorded for its own session, even after the agent
has `cd`'d into a subdirectory. Because those detached syncs also prune, retention
works on machines without a scheduler.

No per-switch handoff command is required:

| Harness | Incoming conversations |
|---|---|
| Codex CLI | Imported native session in `codex resume` |
| Claude Code | Imported native session in `claude --resume` |
| Meta Muse Code (`muse`) | Latest foreign conversation for the project injected by a new-session hook |
| Antigravity (`agy`) | Latest foreign conversation for the workspace injected by a new-session hook |
| GitHub Copilot CLI (`copilot`) | Latest foreign conversation for the project injected by a new-session hook |

`codex resume` lists only the threads in Codex's own database, and Codex does not
notice a new rollout by itself. After a sync that imported a conversation, this tool
therefore runs `codex app-server` for a moment and has Codex read the new threads,
which adds them to that list. This uses no credentials, network or model, and happens
after the sync lock is released. Each new state of a conversation is a new import, so
while you keep working in the other app, the list gets the next one when you pause for
five minutes, or after half an hour. Imports that are still missing are tried again
once an hour. Set `list_codex_imports` to `false` in the config file to leave this out;
`codex resume <id>` opens an import that is not listed too.

Only a conversation active within the last `auto_handoff_max_age_hours` (default
2; `null` removes the limit) is injected. An older one is usually unrelated to the
task a new session starts. A session that started with injected context is
exported with its own turns and title, and records the injected conversation as
its parent instead of merging that history in front of its own. An explicit
`open` or `handoff --launch` continues the source as before, and its start hook
injects nothing more. A title you give a continued import yourself is kept. Context hooks leave
explicit resumes and existing conversations alone. They
don't call a model or change permissions. Selection stays within the same
workspace; a newer conversation in the target harness takes precedence over an
older foreign one. You can also open a harness with the latest foreign context:

```sh
agent-session-sync open muse --project .
agent-session-sync open agy --project . --dry-run
```

## Discovery and caching

`doctor` reports executable paths, versions, data roots, and transfer modes.
Discovery searches `PATH`, common user installations, npm/pnpm and Cargo
locations, Homebrew, and Windows npm, Scoop, WinGet, and App Paths. Windows
`.exe`, `.cmd`, and `.bat` launchers are recognized; the current directory is not
searched there.

Every run looks for the executables, so newly installed and removed ones are
noticed at once. Only `doctor`, `discover` and `--refresh` ask them for their
version; a hook never waits for that. The versions are reused for 24 hours from the
private `discovery.json` in the state directory, until an executable, `PATH`/`PATHEXT`
or a profile changes. Dry runs don't run version probes or write the cache.

```sh
agent-session-sync doctor --refresh
agent-session-sync doctor --json
```

| Harness | Default data root | Override |
|---|---|---|
| Codex | `~/.codex` | `CODEX_HOME` |
| Claude | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Muse | `$XDG_DATA_HOME/muse`, otherwise `~/.local/share/muse` | `MUSE_HOME` |
| Antigravity | `~/.gemini/antigravity-cli` | `AGY_HOME` |
| Copilot | `~/.copilot` | `COPILOT_HOME` |

Installation captures data-root configuration for scheduler and hook processes,
whose environments can differ from your terminal. Reinstall automation after
changing that captured configuration.

## Inspect, export, or choose a conversation

```sh
agent-session-sync                      # sync detected harnesses once
agent-session-sync --dry-run -v          # preview without persistent writes
agent-session-sync list --project .
agent-session-sync list --harness muse --days 90
agent-session-sync show <session-id>
agent-session-sync handoff <session-id> --to copilot
agent-session-sync handoff <session-id> --to claude --launch
agent-session-sync export <session-id> --output conversation.json
agent-session-sync export <session-id> --format markdown
agent-session-sync import conversation.json
agent-session-sync import trajectory.json --harness muse --project .
```

Use a native ID, an unambiguous prefix, or `harness:profile:native-id`.
Ambiguities fail before any handoff is written. `--json` produces machine-readable
output, errors included (`{"error": ...}`); `--quiet` suppresses normal output.
Both apply to `update` too, which then reports the installer's output only as JSON
or on failure. The exit status is 0 on success, 1 on an error, and 2 on a usage
error. Global options work on either side of a command. Explicit handoffs accept `--mode auto|native|context`, `--note TEXT`,
and `--budget BYTES` (default 32768, minimum 1024).

Manual imports receive a stable `imported-...` profile, preserving their origin
identity while keeping them separate from live native caches. Use the full key
printed by `import` when the original native ID also exists. Reimporting the same
snapshot is idempotent; the `imported-` profile prefix is reserved.

## Conversation fidelity and safety

Each handoff contains `context.md` (bounded recent context), `transcript.md`
(complete portable conversation), `manifest.json` (provenance and fidelity
notices), and a pinned JSON archive (see [Archive format](#archive-format)). Context includes the original
request excerpt, workspace metadata, recent turns, and an optional note.
Destinations share the archived readable transcript through hard links where
supported, with a guarded copy fallback on other filesystems.

Tool arguments and results stay structured in the archive. Targets receive
historical text blocks, avoiding mismatched tool-call protocols. Large tool
blocks and oversized turns can be shortened in context. Attachments remain
references; binary assets are not copied. Hidden reasoning, injected workspace
instructions, and harness-generated turns (task notifications, goal
continuations, tool-task output, API errors, interruption markers) are excluded.
Prompts typed while an agent is working, skill and custom command names, and
slash-command arguments such as `/goal <objective>` are kept, and Claude
conversations are followed across `/compact` boundaries and parallel tool calls.
No model-generated summary is required.

Bounded context prioritizes the latest user request and assistant conclusion over
older tool output. The complete handoff note is kept in the manifest and survives
continuation recovery. Renderer identities are versioned so upgrades can create
new artifacts while preserving older snapshots.

Sources are read-only. A → B → A creates a new linked conversation; earlier
sessions remain available. Unchanged imports aren't imported again, while
continuations are combined with their archived parents. Native handoffs are
snapshots: a changed source revision creates another imported session. Prune
removes the superseded ones nobody resumed (see [Retention](#retention)). An
imported session's first prompt starts with the conversation's title and source
harness, so resume pickers tell imports apart.

Writes are atomic and deterministic, and sync runs share a lock. Continued or
unfamiliar destinations are never overwritten, and a native history that already
exists is never rewritten. Symlinked destinations are written through. An unfinished final JSONL record
is deferred. A record torn by an interleaved writer, or cut short by a crash
before the writer continued, is dropped and reported as a session issue; every
complete record on the same line is kept. Other malformed transcripts are refused.
Dry runs create no state, locks, archives, or hooks.

Antigravity's full transcript is preferred over its compact transcript. Its
workspace comes from `history.jsonl`, `cache/conversation_metadata.json`, and
`cache/last_conversations.json`, and hooks capture associations for new sessions.
Conversations still without a workspace are skipped during automatic sync; use
`workspace_map` or an explicit `--project` handoff for them. Conversations of
Antigravity subagents are not sessions of their own: they are not listed or
synced, and cannot be handed off by id. Hand off the conversation that started
them instead.

A Claude session that a program started with a prompt of its own, and in which nobody
typed anything, is left out of automatic sync, of injected context and of the
conversation `open` picks. `list` shows it, and `handoff` with its id still transfers
it. Runs of `claude -p` and of SDK programs that pass on what a person asked are
ordinary conversations.

## Configuration and additional harnesses

Configuration defaults to `$XDG_CONFIG_HOME/agent-session-sync/config.json`
(normally `~/.config/...`), or `%LOCALAPPDATA%\agent-session-sync\config.json` on
Windows. Override with `--config PATH` or `AGENT_SESSION_SYNC_CONFIG`.

Relative data roots, settings paths, and explicit executable paths are resolved
from the configuration file's directory. A missing explicitly selected file is
an error. UTF-8 input files may include a BOM; protocol and JSON output use UTF-8
independently of the terminal's locale.
Local `file:` workspace URIs are decoded before launching or writing native
sessions. Windows network URIs retain their UNC host; nonlocal file URIs on
Linux and macOS are reported rather than treated as local directories.

```json
{
  "harnesses": {
    "muse": {"home": "/custom/muse", "executable": "/custom/bin/muse"},
    "agy": {"workspace_map": {"conversation-uuid": "/work/my-project"}}
  },
  "profiles": [
    {"harness": "codex", "name": "work", "home": "/work/codex-home"}
  ]
}
```

Without `routes`, sync connects detected harnesses. To restrict it:

```json
{
  "routes": [
    {"from": "codex", "to": "muse", "project": "/work/my-project"},
    {"from": "muse", "to": "codex"}
  ]
}
```

An empty route list disables automatic transfers. Explicit handoffs still work.
`auto_handoff: false` globally or per harness disables startup context injection;
`enabled: false` per harness excludes it from discovery.

Muse discards a hook answer over 16 KiB, so its contexts are rendered to fit (about
12 KB instead of 32 KB), by sync and by the start hook alike. A context that still
would not fit is not injected, and the session is not linked to it. Sessions that
earlier releases linked to a context Muse discarded are no longer linked. A
per-harness `hook_output_limit` (bytes, at least 1024; `null` for none) sets this
ceiling for any harness.

Profiles sharing a startup-hook settings file are identified by their transcript
paths. If a harness omits that path at startup, automatic context injection is
skipped rather than assuming the default profile. Use separate profile settings
files or `open harness@profile` in that case.

Additional CLIs can use portable files, executable adapters, or installed Python
entry points. See [the adapter contract](docs/adapters.md) and
[the executable example](examples/portable_adapter.py). Private formats need an
adapter or an export; TUIs aren't scraped.

## State, upgrades, and removal

Override state with `AGENT_SESSION_SYNC_STATE_DIR` or `--state-dir`. Defaults:
`/var/lib/agent-session-sync` for POSIX root; `$XDG_STATE_HOME/agent-session-sync`
(otherwise `~/.local/state/...`) for other POSIX users;
`%LOCALAPPDATA%\agent-session-sync` for Windows.

`sessions.sqlite3` holds the index and transfer ledger. Session documents larger
than 4 KB are stored zlib-compressed in it (index version 3; older releases refuse
the file rather than misread it). Archives and handoffs are ordinary local files. The v1 `state.json` is backed up as `state-v1.json.bak`
before migration. Registered legacy files and IDs remain intact; new native
handoffs use independent snapshots, so a live legacy continuation is never
replaced during migration. Keep archives and the ledger together to preserve
lineage. Project-scoped scans use workspace hints to avoid decoding unrelated
cached histories, including transcripts that have only grown since they were last
parsed; completed transfers repair missing generated artifacts. A transcript that
grows while it is read is read up to its size at open, since JSONL histories are
append-only.

Codex and Claude transcripts are read line by line. Records that are no part of the
conversation (encrypted reasoning, token counts, request logs, second copies of a
tool's output) are left out on the way, so memory use follows what is kept and not the
size of the file. What is kept of one conversation is limited to 256 MiB, and a file to
2 GiB, or to 256 MiB for the other harnesses, whose records are all kept. A compressed
Codex rollout counts with its decompressed size. A scan reports an oversized transcript
by path and continues with other sessions. The harness's original file stays in place.

A transcript of 32 MB or more that changed in the last two minutes is still being
written. Its full document isn't cached, because it would be stale within seconds.
Snapshots of a session that large are taken at most once per `hot_handoff_minutes`
(default 30; `null` removes the limit), unless its own hook asked for the sync or it
has been quiet for ten minutes. This is because each snapshot of a long session
writes a complete archive.

### Archive format

An archive is `archives/<conversation>/<revision>.json`, the complete portable
session (schema version 1), with a readable `.md` beside it. It is ordinary
uncompressed JSON. Archive format version 3 stores nothing large twice:

- **Images.** Screenshots used to repeat in every snapshot of a conversation. Each
  inline image of 64 KB or more is stored once, as the decoded image file
  `archives/blobs/<sha256>.<ext>`, and the blob's path relative to the archive file
  takes its place. An image is a `data:image/...;base64,` string or the `data` of a
  `{"type": "base64", "media_type": "image/..."}` source, as Claude records it. The
  top-level `blobs` list names every replaced value.
- **Tool results.** The text of a tool result (`text`) is mostly a copy of the result
  as the harness recorded it (`data.output`). Such an event has
  `"text_from": "data.output"` and no `text`: read the output there.

```json
{
  "archive_version": 3,
  "blobs": [{"path": ["events", 3, "data", "output", 1, "image_url"],
             "file": "../blobs/<sha256>.png",
             "prefix": "data:image/png;base64,",
             "sha256": "<sha256>"}],
  "events": [{"kind": "tool_result", "text_from": "data.output",
              "data": {"output": "42 tests passed ..."}, ...}, ...],
  "schema_version": 1
}
```

To restore the session, first replace each listed value with `prefix` (empty for a
base64 source) plus the base64 of the file; only listed paths are references. Then
the text of an event with `text_from` is the text of its `data.output`:

- The text of a string is the string.
- The text of a list is that of its items, without the empty ones, joined by line
  breaks. Items other than strings and objects are skipped, also a list in a list.
- An object whose `type` (or `kind`, if it has no `type`) is `text`, `input_text` or
  `output_text` is a text block: its text is its `text`, if that is a string.
- The text of any other object is that of its `content`.
- Everything else has an empty text, and so has a list or object inside 16 others.

This rule belongs to version 3 and does not change. Sync applies it before it leaves a
text out, and stores the text (as it does one under 64 characters) when the result is
not exactly the same.

An archive with nothing to move or leave out is written exactly as version 1.
Archives of version 1 and of version 2 (releases 2.2.0 to 2.4.0: `data:image/` strings
only) still load, and one that exists for a revision is kept as it is. A missing or
changed blob is an error when an archive is read; the next handoff of the same revision
writes a missing one again. `import` accepts every version and resolves blobs beside
the file given. `export` always writes the version 1 session, which older releases can
import. The `.md` transcripts are the same in all versions.

A release never overwrites an archive of a version it does not know, and reports an
error for a conversation that needs one, also for the continuation of an import whose
earlier history is in it. Releases 2.2.0 to 2.4.0 do not report that last case: if you
go back to one of them, a continued import whose history is in a version 3 archive is
handed on with only the shortened context it was imported with and its new turns. The
archives stay, so new handoffs are complete again after an upgrade.

### Retention

Each time a conversation changes, sync writes a complete new archive snapshot and
one handoff folder per destination. Older copies are pruned automatically, at
most once an hour, after a scheduled or hook-triggered sync. Only files nothing
can use are removed. These are always kept:

- the newest transfer of every source/destination route;
- any transfer a conversation was continued from (its continuation is rebuilt
  from that parent archive);
- the transfer the current inbox pointer names;
- any transfer whose context a start hook gave to a session that was active inside the
  retention window;
- the newest snapshot of every conversation;
- every image blob a remaining archive references.

Everything else goes once it is older than `retention_days` (default 3). Inside
that window everything from the last hour stays. Before that, only the newest
transfer of each route in each 6-hour block stays. An active conversation is
copied every few minutes, so keeping every copy for days lets one long session
fill a disk. Set `retention_days` in the config file to change the window, or set it
to `0` to turn automatic pruning off. To prune by hand:

```sh
agent-session-sync prune --dry-run          # report what would be removed
agent-session-sync prune --keep-days 7      # remove copies older than 7 days
agent-session-sync prune --compact-store    # also convert older archives and compress the index
```

`--compact-store` is a one-time conversion for state written by earlier releases.
Under the sync lock it rewrites archives of versions 1 and 2 as version 3 where that
makes them smaller (checking that each restores the same session, and keeping its
modification time), compresses large index rows, and runs `VACUUM`. New archives
and rows are written compactly without it. Image blobs no archive references are
removed by prune once they are an hour old.

Prune also removes superseded native imports from Claude and Codex history, so a
resume picker keeps one copy of each conversation. A copy is removed only when all
of these hold:

- a newer import of a later revision of the same conversation went to the same
  destination and finished;
- its bytes are exactly what sync wrote (it was never resumed or continued);
- it is over an hour old.

A handoff you ask for yourself (`handoff`, `open`, `sync --session`) is kept until
it leaves the retention window, along with its note. Handoffs made before 2.2.0
carry no such mark. An import of the newest revision made by an earlier release
also stays through the retention window. An import of the newest revision with a
different note or budget stays as long as that revision is the newest.

A Codex import that Codex later migrated to its paginated history format no longer
holds the bytes sync wrote. It still counts as unchanged when it parses to exactly the
imported turn and records no prompt of its own; it also stays recognized as the
import after its handoff folder is pruned.

Claude copies are deleted. Codex copies are removed with `codex delete --force`,
which also drops them from Codex's own thread index. Because that command acts on
the whole thread, it runs only in these conditions:

- the copy is the only rollout of its id, with none resumed elsewhere or archived;
- Codex's index shows nothing beyond the import's own turn, and the thread was not
  renamed, pinned, archived or filed into a section or project, and holds no queued
  messages, goals, attachments or spawned threads;
- the Codex executable is available.

With no Codex index to check, nothing is deleted. Codex deletions take seconds each, so
they run after the sync lock is released, and each copy is checked again right before
it goes.

Releases before 2.3.0 also imported conversations that sync leaves out now: Claude
sessions a program started and nobody typed in, and Antigravity subagents. Prune keeps
the newest import of each. To remove them once:

```sh
agent-session-sync clean-imports --dry-run  # list every copy that would go
agent-session-sync clean-imports            # remove them
```

It removes a copy under the same conditions as prune (unchanged, over an hour old, no
sign of use in Codex, allowed by `prune_native_copies`) and only while its source
conversation is still on disk and can be read in full. A copy stays when you asked for
that handoff, when you renamed the source, when the copy holds a prompt, or when a
release before 2.2.0 made it, because those did not record which handoffs you asked
for. The command does not hold up syncs, checks each copy again right before it goes,
and can be stopped and run again.

Set `prune_native_copies` to `false` to keep every copy, or to a list such as
`["claude"]` to limit it to some destinations. Prune also drops index entries for
transcripts that were deleted. They are a cache and are rebuilt if a file comes
back. It keeps entries that hold a continued import's lineage, and entries whose
directory is gone (an unmounted or moved home).

Codex compresses cold rollouts into `rollout-*.jsonl.zst`. These are read with
Python 3.14's `compression.zstd`, the `zstandard` package, or the `zstd` command.
Without any of these, compressed rollouts are skipped. An import you archive in
Codex counts as present and is not written back, including after an upgrade that
renders imports differently, and including when an earlier release had written it
back. When Codex compresses a rollout this tool has already
read, the earlier parse is reused instead of decompressing it again.
A compressed import counts as present, so it is never written again. Earlier
releases did write some back beside the compressed copy. Prune removes such a plain
copy while it still holds exactly what sync wrote; the compressed file always stays.

A Codex thread that was forked, or whose earlier prompt was edited, continues an older
rollout instead of copying it. Such a thread is read together with the rollouts it
continues, up to the point it left them, within the same 256 MiB of kept records. If
one of them is missing or does not fit, the newer turns are handed off with an issue
saying so.

Sync and the start hook's injection stop writing new handoffs when the state
directory's disk has less than `min_free_gb` free (default 5; `0` turns the check
off). They report a "low disk space" error instead of filling the disk. An injection
that already exists is still served.

Transfer records stay in `sessions.sqlite3`. A pruned handoff is never re-rendered,
because the next sync only checks each route's newest transfer.

The state directory can be moved while nothing uses it: archives and handoffs are
found by conversation and transfer, not by the path they were written to. Install the
automation again with the new `--state-dir` afterwards, because hooks and the
scheduler name the directory. A conversation that began from a handoff before the move
still names the archive's old path in its own text. If the index is lost, existing
imports are adopted as they are, and prune never deletes one it cannot prove unchanged.

`sync.log` and `memory-sync.log` are cut to their last 256 KB once they pass 1 MB. A
scheduled or hook-started sync (`--quiet`) prints a standing error once a day; its exit
status is 1 every time.

```sh
agent-session-sync update               # managed, uv, or pipx installs
git pull                               # checkout
agent-session-sync --uninstall --dry-run
agent-session-sync --uninstall
agent-session-sync --uninstall --purge   # also remove state and archives
```

Uninstall removes this utility's automation; native session histories remain.
Settings are backed up before modification and unrelated entries are preserved.
An Antigravity hook you paused with `"enabled": false` stays paused, and install
says so.
`--no-cron` and `--no-hooks` select one part. `update` (or `--update`) runs the
installer of the newest release; see "Update an existing installation". Install and
uninstall wait for a running sync, up to five minutes; `--purge` does not wait.

Recorded hook destinations support cleanup after disabling or removing profiles.
Purge coordinates with running syncs and retains lock sentinels. When automation
is intentionally retained with `--no-cron` or `--no-hooks`, its captured config is
also retained.

## Memory companion

Memory sync stays separate and opt-in:

```sh
python3 memory-sync.py --dry-run -v
memory-sync --dry-run -v                 # installed package
agent-session-sync --install --memories
agent-session-sync --uninstall --memories
```

It owns two generated memory files and pointers, with a separate lock and registry.
Missing outputs and pointers are repaired while unchanged bundles keep their
mtime. Index mode reads each source once; auto mode accounts for the complete
bundle's size. Missing source exports leave the last snapshot unchanged.
Scheduled memory jobs capture their default-profile data roots and state path.
Codex SQLite memories aren't read. Plain session uninstall leaves memory
automation running. Earlier options are documented in
the [v1 reference](docs/v1-reference.md#memory-sync-opt-in-companion).

## Development

```sh
python3 -m unittest discover -s tests -v
python3 tests/smoke_harnesses.py -v       # optional installed CLIs; offline mocks/echo
```

Fixtures contain invented conversations shaped after documented formats and local
record-shape inspection. Tests cover all 20 directed handoffs, parsing,
continuations, ownership, discovery caching, dry runs, hook protocols, the
installer's in-place updates, and a regression test for every fixed issue
(`tests/test_issue_regressions.py`). CI runs on Linux, macOS, and Windows with
Python 3.8 and 3.13. Harness formats can change; detected
versions aren't a claim of verified compatibility with every release.
See [format references](docs/adapters.md#format-references).

MIT licensed.
