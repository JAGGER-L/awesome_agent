# CLI and keyboard reference

The public `awesome` executable provides an Ink terminal interface, a headless
single-Turn mode, Workspace trust management and local User Skill package management. The official
installers bundle a private Node.js 22.23.1 runtime, so an installer user does
not need Node preinstalled. Running from source or installing the npm package
directly requires Node.js 22.23.1 or newer. The Ink interface additionally
requires interactive stdin and stdout. `awesome run`, `awesome trust` and non-prompting
`awesome skills` commands are the supported non-interactive surfaces. The
client starts one private `awesome-core` process discovered through its launch
environment; Core performs every model, state, tool, and Skill-package
operation.

## Launch syntax

```text
Usage: awesome [--continue | --resume [thread_id]]
       awesome run <prompt> [--new | --thread <id>] [options]
       awesome trust status
       awesome trust revoke <workspace_key>
       awesome skills list
       awesome skills install <local-directory-or-zip> [--replace]
       awesome skills remove <name> [--yes]

Options:
  --continue            Resume the most recent thread in this workspace
  --resume [thread_id]  Choose a recent thread or resume the given thread
  -V, --version         Print the installed product version
  -h, --help            Show this help

Headless run options:
  --new                  Create a new thread (default)
  --thread <id>          Run in the selected existing thread
  --format <text|json>   Select final output format (default: text)
  --trust-workspace      Persist trust for this canonical path across sessions
  --permission-mode <request_approval|accept_edits|full_access>
                         Select the process-local permission mode
  --allow-network        Declare network intent for this process only

Workspace trust:
  status                 Show the current canonical path, key and saved trust
  revoke <workspace_key> Remove trust here only. Close active sessions first.
                         History, credentials and extension settings remain.

Skill management:
  list                   List installed User Skills
  install <path>         Install a local directory or ZIP as a User Skill
  --replace              Replace an installed Skill with the same name
  remove <name>          Remove an installed User Skill
  --yes                  Confirm removal without an interactive prompt
```

| Invocation | Result |
| --- | --- |
| `awesome` | Create and select a new Thread in the current directory's workspace. |
| `awesome --continue` | Select the most recently updated Thread in this workspace. |
| `awesome --resume` | Open the recent-Thread picker. |
| `awesome --resume <thread_id>` | Resume one exact or accepted abbreviated Thread ID. |
| `awesome run "<prompt>"` | Run one Turn in a new Thread and print its final answer. |
| `awesome run "<prompt>" --thread <id>` | Run one Turn in the exact existing Thread. |
| `awesome trust status` | Show the canonical startup directory, key and saved trust. |
| `awesome trust revoke <workspace_key>` | Revoke only this directory's trust using the complete key. |
| `awesome skills list` | List valid installed User Skill packages by name. |
| `awesome skills install <path>` | Validate, stage, and publish one local directory or ZIP with a no-replace rename. |
| `awesome skills install <path> --replace` | Replace an installed package through a recoverable quarantine transaction. |
| `awesome skills remove <name> [--yes]` | Quarantine and remove one installed User Skill, prompting unless `--yes` is present. |
| `awesome -V`, `awesome --version` | Print the numeric product version and exit. |
| `awesome -h`, `awesome --help` | Print help and exit. |

Interactive launch flags cannot be combined in either order. Bare `--resume`
opens the picker. An explicit ID or prefix must contain a non-whitespace
character, cannot start with a hyphen after leading whitespace, and can be
at most 128 characters long. Core resolves the ID or unique prefix.
For example, `awesome --resume --help` exits with code 2 before Core starts.

Headless options apply only after `run`. Choose at most one of `--new` and
`--thread`. No other public launch
flags are accepted. Unknown or malformed arguments print the same usage
contract to stderr and exit with code 2. `skills list`, `skills install`, and
`skills remove --yes` do not require a TTY. A removal without `--yes` requires
interactive stdin and defaults to No; non-interactive use without `--yes` is
rejected before Core starts.

The startup directory is the workspace. Trust, local state compatibility, and
Core/TUI protocol compatibility are resolved before normal input is admitted.
See [files and state](files-and-state.md) and
[Protocol v5](protocol.md).

## Review or revoke trust

In the project directory, run `awesome trust status` and verify the canonical
path. Trust persists across restarts, including headless `--trust-workspace`.
Close sessions using this directory, then copy the full `awesome trust revoke
<workspace_key>` line printed by status. The key confirms the target.
A prefix, a different directory's key and `--yes` cannot authorize removal.

Both commands work without a TTY, then exit. They never activate the
Workspace. A busy session or incompatible database blocks removal. Repeating
removal for an untrusted directory reports “Not trusted”. The next startup
asks for trust again. History, credentials, journal and extension settings
remain. Headless runs without fresh consent exit 3 if trust is required.

## Local Skill package management

Skill package commands start the same private Core but call their dedicated
Protocol v5 RPC before `initialize`. They do not enter Ink, create a Thread or
Turn, load a model, or expose package management as an Agent tool. The command
keeps stdout empty on every nonzero exit and writes bounded diagnostics to
stderr. If an install, replacement, or removal RPC succeeds but Core does not
shut down cleanly, stderr reports both facts: the package change completed and
requires a restart, while process cleanup failed. The command exits with code 1;
do not retry that mutation blindly.

```text
awesome skills list
awesome skills install ./review-skill
awesome skills install ./review-skill.zip --replace
awesome skills remove review-skill
awesome skills remove review-skill --yes
```

`list` reports only valid User packages under `<AWESOME_HOME>/skills`, sorted
by name. Bundled and Workspace Skills remain visible through the in-product
`/skills` catalog but are not installation targets.

`install` accepts one local directory or ZIP. A relative source path is resolved
from the launch directory. Core performs the package, manifest, path, link,
size, entry-count, and duplicate-path checks; the Node CLI deliberately does
not duplicate that security logic. Source traversal and installed-package
cleanup also reject crossing filesystem or mount boundaries, including POSIX
mount and bind boundaries; Windows volume mounts are covered by reparse-point
rejection. For a fresh name, the package is fully staged and validated before
one same-directory no-replace rename publishes it to the absent target. An
existing name fails unless `--replace` is explicit.
Replace is not one atomic replacement: Core records transaction phases, renames
the current target to quarantine, then renames the stage to the target. Recovery
rolls back before publication or rolls forward quarantine cleanup afterward.

`remove` accepts one canonical Skill name. Core renames the target to quarantine,
marks the removal published, and then deletes the quarantine; recovery restores
the target before publication or finishes cleanup after publication. Without
`--yes`, the concise `Remove Skill <name>? [y/N]` prompt is written to stderr and
the response is read from interactive stdin; only `y` or `yes` continues. Piped
or redirected input must use `--yes` or the command exits with code 2 without
starting Core.

Successful install, replace, and removal exit with code 0. A package or Core
failure exits with code 1; malformed arguments and known startup prerequisites
exit with code 2. The official command performs one pre-initialize RPC and
closes its Core. Already initialized Sessions retain their immutable Skill
catalog, so restart them before selecting or loading the changed package. A
private client may instead mutate a still-uninitialized Core and then initialize
that same process; initialization discovers the changed package tree. Remote
registries, URLs, signatures, and automatic updates are not supported in this
command family.

## Headless run

`awesome run` executes exactly one natural-language Agent Turn without Ink:

```text
awesome run "Summarize the failing tests" --trust-workspace
awesome run "Continue the analysis" --thread <thread_id> --format json
awesome run "Apply the reviewed fix" --permission-mode accept_edits
```

The quoted prompt is one required argument. A new Thread is the default;
`--thread <id>` selects one exact existing Thread instead. Startup uses the
same trust, state preflight, configuration, Thread/Turn lifecycle, private
Core, and Application facade as the interactive surface. It does not create a
second runtime or a public remote API.

Pass the complete `thread_id` from a previous `--format json` result. For example,
store that field in `id` and use `awesome run "Continue" --thread "$id"`.
Interactive `--resume` accepts unique prefixes. With `run --thread`, a unique
prefix or missing Thread exits 1. An ambiguous prefix requires selection and exits 3. No permission change
or Turn submission follows any of these failures, and stdout stays empty.

`--trust-workspace` accepts the trust prompt for the canonical startup
Workspace. Without it, required trust or any other unresolved startup
interaction exits with code 3. `--permission-mode` requests one of the three
normal modes for the selected Thread. The `full_access` spelling is itself the
explicit warning confirmation for this headless process; it remains
Thread/session scoped and cannot override hard denials. If the Turn later
requires any interaction that the runner cannot resolve, Awesome requests
cancellation and exits with code 3.

`--allow-network` authorizes this process to resolve only an exact
`network.read` prompt for the active headless Turn as `allow_once`. It does not
enable Web by itself, cannot create a Thread grant or resolve another
interaction, and never bypasses a hard denial.

A partial stream, length-truncated answer, filtered result or missing finish
fails with exit code 1 and empty stdout, even if text was visible during the
Turn. A complete summary generated with tools disabled at the budget limit can
still succeed.

With `--format text`, stdout contains only the durable final assistant text
followed by one newline. With `--format json`, stdout contains one compact JSON
document followed by one newline:

```json
{"version":2,"type":"awesome.run.result","thread_id":"...","turn_id":"...","text":"... [[S1]]","citations":[{"id":"S1","title":"Example","url":"https://example.com/source"}],"termination_reason":"completed","usage":{"input_tokens":0,"output_tokens":0,"reasoning_tokens":0,"cache_read_tokens":0,"cache_write_tokens":0,"model_calls":0,"tool_calls":0,"provider_retries":0,"compressions":0,"web_requests":1,"active_execution_seconds":0}}
```

The JSON document is versioned independently from Protocol v5. Version 2 adds
the ordered `citations` array and `usage.web_requests`; it reports the durable
answer and Turn facts, not a stream of protocol events. On every
nonzero exit, stdout is empty and diagnostics go to stderr.

| Exit code | Meaning |
| ---: | --- |
| `0` | The Turn completed and the final text or JSON document was written. |
| `1` | The run failed, including an unexpected Core launch, model/configuration, Turn, transport, or durable-result failure. |
| `2` | Arguments or a known CLI/runtime prerequisite were invalid, including a recognized Core executable startup failure. |
| `3` | Trust, state reset, Thread selection, approval, or another interaction remains unresolved. |
| `130` | SIGINT was received; Awesome first requests cancellation of the active Operation, then shuts down Core. |

SIGINT never prints a partial answer. The runner makes a bounded attempt to
confirm cancellation before returning 130; if confirmation times out, stderr
reports that fact and the launcher proceeds to bounded shutdown of the same
Surface and Core process used for the Turn.

## Input classification

The Composer classifies the first non-whitespace character:

| Input | Route |
| --- | --- |
| ordinary text | `turn.submit`; the model receives a new Agent Turn |
| `/name ...` | Slash Command catalog; routed to Application or Ink ownership |
| `! command` | `direct.execute`; no model call or ordinary shell prompt—the exact input is direct authority independent of Thread mode; schema, hard-deny policy, Change Journal, timeout, cancellation, and audit still apply |
| empty/whitespace | No submission |

Slash arguments support single or double quotes and backslash escaping:

```text
/rename "Investigate startup race"
/memory add user 'Prefer tests near the changed boundary.'
```

An unmatched quote or trailing escape is `invalid_arguments`. Quoting is
handled by the TUI command tokenizer, not by a shell. For `! command`, everything
after `!` is sent as one direct command string to the host shell policy.

`@path` references in natural-language input are parsed by Core and snapshot a
bounded workspace file or directory selection into the Turn context. They do
not change the launch working directory.

## Composer editing

| Key | Behavior |
| --- | --- |
| Enter | Submit the current input. |
| Shift+Enter or Ctrl+J | Insert a newline. |
| Left / Right | Move by one grapheme. |
| Home / End | Move to the start or end of the current visual line. |
| Ctrl+A / Ctrl+E | Move to the start or end of the whole buffer. |
| Backspace / Delete | Delete before or at the cursor. |
| Ctrl+W | Delete the preceding word. |
| Ctrl+U / Ctrl+K | Delete to the start or end of the current line. |
| Up / Down with an empty Composer | Navigate submitted history, or recall pending input according to current ownership. |

Text is grapheme-aware and display-width-aware. The real terminal cursor is
used; IME pre-edit rendering remains the terminal host's responsibility.

## Command menu and interactions

- Typing `/` opens searchable command candidates.
- Up/Down moves the selection, including through the scrolling ten-row window.
- Tab completes only the canonical `/command` name.
- Enter executes the selected command once.
- Escape closes the command list without changing the draft.
- Pickers and Trust, Approval, Auth, Secret, Recovery, and Fatal surfaces own
  input exclusively while visible. Up/Down chooses, Enter confirms, and Escape
  cancels or denies according to that surface. In Recovery, Escape opens exit
  options without deciding. The initial choice returns to recovery.
- Ctrl+O toggles all bounded expandable detail, including Thinking, tool
  sequences, diagnostics, Diff, Undo, and Redo output.

## Cancellation, pending input, and exit

Ctrl+C has context-dependent behavior:

1. during an active operation, request cancellation;
2. with a non-empty Composer, clear the draft;
3. while idle with an empty Composer, show an exit hint;
4. a second idle Ctrl+C within two seconds exits.

Ctrl+D exits only while the Composer is empty. `/quit` performs the normal Core
shutdown path.

While an operation is active, the TUI stores at most three pending submissions
in a session-only FIFO. Natural-language messages, Slash Commands, and direct
commands share the queue. They are not parsed, sent, bound to a Thread, or
written into transcript history until promoted. With an empty Composer, Up
recalls the newest pending item first; recall order is LIFO but execution order
remains FIFO.

A queued `/new` or `/resume` finishes its authoritative Thread transition before
the next pending item is parsed. A queued `/quit` is a barrier: no later item is
accepted unless `/quit` is recalled before execution.

## Terminal and process failures

Core startup requires a stable Node.js release of at least 22.23.1.
The CLI handles `--version` and `--help` before this check. Interactive launches
also require TTY input and output. `awesome run` works with pipes. Loss of
Core, malformed NDJSON, protocol or version
incompatibility, and unexpected UI exceptions are fatal surfaces. Request-level
product errors remain transcript feedback and do not masquerade as process
failure.

For command grammar, see [Slash Commands](commands.md). For shell safety and
timeouts, see [built-in tools](built-in-tools.md).
