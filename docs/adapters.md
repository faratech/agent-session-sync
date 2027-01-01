# Adapter contract

The engine converts sources into `Session` and `Event` objects from
`agent_session_sync.model`. Serialized sessions have `schema_version: 1`;
unknown versions are rejected. Event kinds are `user`, `assistant`, `tool_call`,
`tool_result`, and `attachment`. Put structured tool data in `event.data` and
retain source event identity and timestamps.

## Portable files

The file adapter demonstrates a sixth harness with no engine changes:

```json
{
  "adapters": {
    "mycli": {
      "home": "/work/exports",
      "launch": ["mycli", "--read", "{context}"]
    }
  }
}
```

`home/*.json` files contain portable sessions; without a `home`, the adapter is only a
destination. `{context}` is replaced in a launch
argument with the generated context file's absolute path. Launches use argument
lists, without shell evaluation.

Watched exports remain live inputs even when their provenance came from a manual
import. Removing a watched file removes it from discovery. Explicit manual imports
use an independent `imported-...` namespace and preserve their original source key.

## Executable adapters

A configured executable receives one JSON request on stdin and returns one JSON
response on stdout. Both include `protocol_version: 1`. Nonzero exit, invalid
output, and timeout are errors. Diagnostics belong on stderr.

While a start hook prepares its context, all external adapters together get 10 seconds,
whatever their `timeout`; the next scheduled sync hands their sessions off as usual.
Sessions whose `path` is not a file are matched against `--days` by their newest event,
and one without timestamps is always in scope.

```json
{
  "adapters": {
    "custom": {
      "command": ["python3", "/tools/portable_adapter.py", "/data/exports"],
      "timeout": 30,
      "launch": ["custom-cli", "--context", "{context}"]
    }
  }
}
```

| Request | Response |
|---|---|
| `{"protocol_version":1,"operation":"list"}` | `{"protocol_version":1,"sessions":[{"native_id":"id","path":"/export.json"}]}` |
| `{"protocol_version":1,"operation":"read","native_id":"id","path":"/export.json"}` | `{"protocol_version":1,"session":{...portable session...}}` |

`path` enables filesystem fingerprinting. Use a nonexistent identifier path for
remote sources that must be fetched each run. Executable adapters are read-only;
the core writes archives and contexts. They run only when explicitly configured,
including during previews. See [the example](../examples/portable_adapter.py).

## Python entry points

Declare an `agent_session_sync.adapters` entry point. Enable its name explicitly
with `"plugins": ["adapter-name"]` in user configuration. The entry point is a
factory called with configuration and returning an adapter providing:

- `installation`: `Installation` with harness/profile/home/executable metadata;
- `endpoint`: unique harness or `harness@profile` name;
- `options`, `home`, and `native_import` (false for external adapters);
- `discover()`: iterable of `SessionRef(native_id, path)`;
- `read(ref)`: validated `Session`;
- `launch(context_path)`: argument list for loading context.

Subclass `FileAdapter` or `Adapter` for helpers. External adapters use context
handoffs; built-in native renderers are reserved for Codex and Claude. Profiles
namespace native identities independently.

Profile names beginning `imported-` are reserved. Plugins should send diagnostics
to stderr and keep stdout available for the CLI's JSON and hook protocols.

## Format references

Fixtures are invented; no user transcripts are committed. Codex/Claude retain
the v1 utility's supported event families, adding strict JSONL parsing and Claude
parent-chain selection. Record shapes handled beyond those families, each with a
regression test in `tests/test_issue_regressions.py` or `tests/test_parser_records.py`:

- Codex: prompts from `event_msg` `user_message` or `item_completed` `UserMessage`
  items; empty rollouts are not sessions yet. A forked thread, or one reverted to an
  earlier prompt, writes a rollout with only its own records: `history_base` in its
  `session_meta` names the rollout it continues (by rollout id, the last id in a file
  name) and the offset, in decoded bytes, where the inherited part ends. Those records are
  read first, along the whole chain, from `sessions/` or `archived_sessions/`. Without them
  the session keeps its own turns and an issue starting with `inherited history`. A
  reverted thread keeps its id and its older rollouts
  (`rollout-<time>-<thread>_<rollout>.jsonl` is the next one); only the newest is a session.
  `<image ...>`/`</image>` and `<audio ...>`/`</audio>` text blocks beside an attached
  image or audio clip are labels Codex adds, not part of the prompt. An image keeps its data;
  inline audio is only noted as an attachment. `thread_rolled_back` (older releases)
  removes the last `num_turns` typed prompts and what followed them.
- Claude Code: `compact_boundary` records are crossed through `logicalParentUuid`,
  or the last conversation record before the boundary, and bridged
  `isCompactSummary` records are dropped; parallel tool calls and results and
  `/goal` side branches hang off the active chain; mid-turn prompts are
  `queued_command` attachments (`origin.kind == "human"`, no origin at all with
  `commandMode == "prompt"` as SDK hosts write them, or `Goal set:`
  auto-continuations), whose prompt is a string or a list of text and image
  blocks; `<command-args>` of slash commands, including
  `system`/`local_command` records, are user text, and a skill or custom command
  (recorded with `<command-message>` first) is kept by name without them;
  `<bash-input>`, `<bash-stdout>` and `<bash-stderr>` records of the `!` shell
  mode are a tool call and its result; `origin.kind ==
  "task-notification"` turns, `isApiErrorMessage` records and the `[Request
  interrupted by user]` markers are skipped; `custom-title`, then `ai-title`, names
  the session. A session without any user prompt whose hidden prompt came from a
  host program (`isMeta` with `origin.kind == "unclassified"`, or `turnOrigin ==
  "host_synthetic"`) carries the `HOST_STARTED` issue.
- Muse: an accepted intent links to its run by `intent_id`, and is the user's
  prompt when that run started with an empty one; prompts of runs retracted with
  `no_output_interrupt_restore` were taken back and are skipped; `[Pasted Content N
  chars]` display text is replaced by the run's started prompt; `goal_run_binding`
  continuations and nudges are harness turns, and the `goal_control` objective is
  the user's `/goal`; tool-task `output` events are not assistant replies.
- Antigravity: workspaces come from `history.jsonl`,
  `cache/conversation_metadata.json`, and `cache/last_conversations.json`;
  conversations named by `brain/*/.system_generated/subagents/<id>.json` are
  subagents, not sessions; the partial output of a background command (a
  `RUNNING` tool step) and `SYSTEM_MESSAGE` steps with a `sender=` (task results,
  subagent reports) are tool results, other system messages are skipped.
- Copilot: `session.resume`, like `session.start`, names the workspace and branch
  (`session.context_changed` does not move a session); `user.message` events with
  `isAutopilotContinuation`, or a `source` of `system`, `skill-*`,
  `instruction-discovery*` or `*-continuation`, are skipped, and those of
  `agent-*` too once the session has a user turn.
- All JSONL: a record torn by an interleaved writer, or cut short by a crash
  before the writer continued (including NUL padding), is dropped with a session
  issue; lone UTF-16 surrogates are replaced with U+FFFD.

Changing what a built-in parser produces requires bumping `PARSER_VERSION` in
`agent_session_sync/adapters.py`, so cached parses are refreshed.

- [Muse journal and export](https://dev.meta.ai/docs/cookbook/audit-agent-sessions): schema 1, committed messages/tools, and transaction frames observed locally.
- [Muse settings hooks](https://meta-models.github.io/muse-code-sdk/next/guides/extend/hooks/): matcher groups and `hookSpecificOutput.additionalContext`.
- [Antigravity hooks](https://antigravity.google/docs/hooks/): transcript paths and `SessionStart.injectSteps`; readers handle user, planner, and historical tool-output steps.
- [Copilot events](https://github.com/github/copilot-sdk/blob/main/docs/features/streaming-events.md), [persistence](https://docs.github.com/en/copilot/concepts/security-governance-and-network-settings/session-data), and [user hooks](https://docs.github.com/en/copilot/reference/hooks-reference).

Live smoke checks must use isolated configuration/data roots and an offline echo
provider or local mock server. Tests must not use active user sessions or call a
model provider implicitly.
