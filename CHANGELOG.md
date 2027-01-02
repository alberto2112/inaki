# Changelog

What changed in each version of the Inaki core, newest first. Versions follow
[Semantic Versioning](https://semver.org/).

This file started with 3.1.0. Earlier entries were reconstructed from the git history and are a
summary: versions were not bumped regularly, so 3.0.0 gathers more than seven months of work.
Breaking changes and the steps they need are explained in
[`docs/migraciones.md`](docs/migraciones.md) (Spanish).

## [3.5.0] - 2027-01-02

### Added

- `grant_parent_workspace`, a parameter of `delegate`, off by default. With it the agent lends its
  own workspace to the sub-agent for that task, never beyond what the agent itself can reach. It can
  also be granted when resuming a paused task.
- A delegation that ran out of time or iterations can be resumed, with all its work intact, by
  calling `delegate(resume="bg-N", task=...)`. Before, only one paused with a question could.
  Delegations that failed before this version cannot be resumed.
- A limit of 7 resumes per delegation, and a stop after two in a row that made no progress. The
  agent has to ask before going on: `force_resume=true` only works in a turn started by the operator
  in a private chat, once per message.

### Changed

- A mistake in the config no longer stops Inaki from starting. Unknown keys and invalid values are
  ignored, the previous layer or the default applies, and the notice names the file and the key: in
  the log, in `inaki status`, in the web UI and on stderr for every command.
- An agent that cannot be loaded is left out and the others start. `inaki backup export` refuses to
  run while there is one, because the copy would be incomplete.
- Inaki still refuses to start when the default could delete data, open another database, widen
  permissions or turn on something meant to be off (`backup.retention_days`, `app.data_dir`, `tools.allowed` and a few more, marked in
  `docs/config-reference.md`), even if the mistake is a typo in the name.
- Leftovers in the config no longer block saving something else from the web UI or `config set`.
- A resumed delegation gets its full iteration budget again instead of what was left of it.
- Every delegation now has its own working directory, and the sub-agent's file tools (`read_file`,
  `write_file`, `patch_file`, `edit_file`) cannot leave it unless the agent lends its workspace.
  Relative paths start there. Before, they reached the whole workspace of the agent that delegated.
  `shell_exec` and other extensions are not confined.
- `input_files` of `delegate` always works. If the working directory cannot be created, the
  delegation fails instead of running without it.
- Delegations get 300 seconds by default instead of 60 (`delegation.timeout_seconds`). A value
  written in the config still applies.

### Security

- A sub-agent can no longer run a tool outside its `tools.allowed`, nor `delegate` or
  `background_tasks`. Before, those tools were only hidden from it, and they ran if it named them.

### Removed

- The setting `delegation.grant_workdir`. If it is still in a config file it is ignored with a
  warning; the line can be deleted.
- The `wait` parameter of `delegate`. With `wait=true` the agent stopped reading messages in that
  conversation until the sub-agent finished. Delegations now always run in the background and the
  result arrives as a `[bg-N]` message. A call that still sends `wait=true` also runs in the
  background, and the agent is told so.

## [3.4.1] - 2027-01-01

### Added

- An operator can choose in a chat of the apps a device that another operator shares with that agent
  (`shared_devices` in `GET /v1/devices?agent_id=`), without having one of their own with the same
  tool. The agent sees it with the name of its owner, `Pixel (Ana)`, and never uses it by default.
  Both have to be operators. It needs the updated apps.
- A computer can be shared with operators: `run_on_user_computer` accepts `owner`. Where its owner
  turned on "without asking", it does not ask for the other operators either.

### Fixed

- With `owner`, a `device` that is not one of that person's is now an error. It used to be ignored.

## [3.4.0] - 2027-01-01

### Added

- `run_on_user_computer`: an agent can run shell commands on the user's own computer, through the
  Inaki desktop app. Off until the user enables it there for that agent; `shell_exec` still runs on
  the server. Stopping the turn kills the command (new event `device.tool_cancel`).
- The gateway keeps the folders of the session list, so every device of a user shows the same ones
  (`/v1/folders`, `PUT /v1/sessions/{id}/folder`, event `folders.changed`, capability `folders`).
  They travel in a backup. Each app starts using them once it is updated too.
- Each device now declares its own tools (`PUT /v1/device/toolset`): name, description, parameters and
  timeouts. A new kind of client can offer tools to the agents without changing the server.
- A chat uses the tools of the device the user writes from, plus those of the devices chosen in that
  chat (`GET /v1/devices`, `/v1/sessions/{id}/devices`, `device_ids` in an ephemeral turn, capability
  `device_toolsets`). Other channels, such as Telegram, still use every connected device. When several
  devices offer the same tool, the agent picks one with `device`.
- A device can change its name after pairing: it sends `name` with the tools it declares.
- A user can remove their own devices (`DELETE /v1/devices/{id}`, capability `device_removal`). The
  device loses its access at once; the conversations stay. `GET /v1/devices` says when each one was
  last used (`last_used`).

### Changed

- **Update the apps together with the server.** An older app gets `410` from
  `PUT /v1/device/agent-tools` and its device tools disappear until it is updated. Chat keeps working.
- To use another user's device (`owner`), an operator needs a device of their own that declares the
  same tool: an agent never sees a tool definition written by another user's device.

## [3.3.0] - 2026-12-31

### Added

- `GET /v1/me` sends the server `version`, so the app can show which one each server runs.
- A tool can declare `aliases`: names that models tend to invent for it. A call to one of them runs
  the real tool instead of failing, and the history keeps the real name. The `shell_exec` extension
  uses it for `bash`, `run_command` and others (update `inaki-ext` too).

## [3.2.2] - 2026-12-29

### Fixed

- Editing a one-shot task that already ran no longer runs it again, from `inaki scheduler edit` or
  from the agent's `scheduler` tool. Only a new date, or making it recurring, schedules it again.
- `inaki scheduler edit` saves only what changed: renaming a failed or missed task no longer
  re-arms it.
- An agent with Telegram no longer loses the description of its sub-agents (what each one does and
  its tools). The first Telegram turn removed it from the prompt on every channel until the next
  restart or reload, and the model only saw their ids.
- The broadcast context of a Telegram group can no longer end up in the prompt of another turn that
  the same agent runs at the same time.
- Voice transcriptions, broadcast messages, search queries and memory extraction replies no longer
  appear in the normal logs, only with `inaki --debug daemon`.
- Only the operator can add, re-index or delete documents with the agent's `knowledge_admin` tool.
  Before, any user could index any file the daemon could read. Listing stays open to everyone.

## [3.2.1] - 2026-12-29

### Changed

- `inaki scheduler` and `inaki knowledge` print their help and messages in Spanish, like the rest
  of the CLI.

### Fixed

- Commands that only work on the local instance (`scheduler`, `users`, `knowledge`, `backup`,
  `config`, `agents`, `gateway`, `service`, `init`) reject `--remote` and `INAKI_REMOTE`. Before,
  they ignored it and changed the local instance.
- `inaki chat --agent list` lists the agents instead of opening a chat with an agent named "list".
- `inaki scheduler list --json` prints `[]` when there are no tasks.
- Outdated CLI help (`consolidate --agent`, `daemon`, `--home`, `--remote`).
- Documentation reviewed against the code: outdated statements, broken links and examples that no
  longer worked.

## [3.2.0] - 2026-12-29

### Added

- `inaki sessions create` creates a gateway session from the terminal, without the daemon. An app
  that is already connected shows it the next time it loads the session list.

## [3.1.0] - 2026-12-28

### Added

- Every conversation can have its own instructions on any channel, not only in gateway sessions:
  a Telegram chat or group takes them too. They apply from the next turn and win over the
  agent's hot memory.
- `inaki sessions instructions` shows, sets or clears them from the terminal, without the daemon.
- This changelog.

### Changed

- Conversation instructions moved from `gateway.db` to each agent's `history.db`. The gateway
  moves the existing ones when it starts. The `/v1` API keeps its shape.
- `/v1/sessions/{id}/instructions` answers 404 `agente_no_disponible` when the session's agent is
  no longer reachable, like the messages route.

### Fixed

- LLM calls wait and retry on 429, 503 and 529 instead of failing the turn, and the result of a
  background delegation is delivered only once.
- A sub-agent that runs out of iterations returns what it has, marked as incomplete, instead of
  an error with no content.

## [3.0.0] - 2026-12-28

Everything since 2.1.1 (2.2.1 was an intermediate version bump made minutes before this one, with no
changes of its own). The major number acknowledges the breaking changes accumulated since then.

### Breaking

- Channels start only with an explicit `enabled: true`.
- Each agent is a folder (`SOUL.md` plus `config.yaml`), and its hot memory and digest live in it.
- People are identified once per instance (`inaki users`); `allowed_user_ids` and
  `operator_user_ids` are gone.
- Databases are anchored in `app.data_dir`, and unknown config keys stop the startup.
- Migrations for installations older than 2026-12-13 were removed.
- `web_search` is an extension, no longer a builtin tool.

### Added

- Gateway channel for client apps (Android): persistent and ephemeral sessions, media, device
  tools, slash commands and message queue.
- Backups of the instance or of some agents, from the CLI, the web, a tool or the app.
- Setup and config in the browser: first run, effective config per layer and prompt editor.
- Background delegations that survive a restart and can pause to ask a question.
- Memory reconciliation, one `memory` tool and search in the raw history.
- Mid-turn messages, `/stop`, and tools pinned or loaded on demand.
- Native Anthropic provider and `custom` OpenAI-compatible endpoints.
- `inaki init`, `inaki service install`, relocatable home (`--home`), and terminal diagnostics:
  `status`, `logs`, `history`, `memory` and `sessions`.

### Changed

- The code is organized as a kernel, feature modules and a composition root, with the
  dependencies between them checked by `lint-imports`.

## [2.1.1] - 2026-05-03

### Added

- `inaki` reports its version.

### Fixed

- Telegram broadcasts are stored before the rate limiter, which now only applies to assistant
  responses.

## [2.1.0] - 2026-05-03

### Added

- Photo recognition: faces, scene description and enrollment.
- Multi-agent Telegram broadcast between machines on the same LAN.
- Sub-agents, pluggable knowledge sources and an OpenAI Responses provider.
- Memory and history isolated per channel and chat, with memory management tools.
- Remote CLI and `/reload` without restarting the service.

## [2.0.0] - 2026-04-09

First version in this repository.
