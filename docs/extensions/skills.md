# Skills

A Skill is a named package of reusable instructions with optional text
resources. Skills are best for repeatable procedures such as review, debugging,
testing, or a repository-specific release checklist. They are context, not
executable plugins, and they cannot grant tool authority.

## Sources and precedence

Awesome discovers three sources after workspace trust:

| Source | Location | Typical owner | Session identity pinning |
| --- | --- | --- | --- |
| Bundled | inside the installed Python package | Awesome release | Yes |
| User | `<AWESOME_HOME>/skills/<name>/` | Current OS user | Yes |
| Workspace | `<workspace>/.awesome/skills/<name>/` | Repository/workspace | Yes, including the trusted workspace chain |

Discovery runs bundled, then user, then workspace. A later package with the
same name shadows the earlier package and produces a diagnostic, so effective
precedence is workspace > user > bundled. Disable a name in either user or
workspace configuration to remove that name from the effective catalog.

The current bundled catalog contains `debug`, `git-workflow`, `review`, and
`test`. Treat this as a release detail; `/skills` is the authoritative catalog
for the running installation.

## Create a Skill

Create a directory whose name matches the frontmatter `name`, then add
`SKILL.md`:

```text
<AWESOME_HOME>/skills/review-api/
|-- SKILL.md
`-- references/
    `-- checklist.md
```

A complete valid example is:

```markdown
---
name: review-api
description: Review an HTTP API change for compatibility and operational risk
allowed-tools: [ls, read_file, glob, grep]
license: MIT
compatibility: Awesome Agent 1.3.x
metadata:
  owner: platform-team
  maturity: stable
---
# Review an API change

Start from the public request and response contract. Inspect callers before
implementations. Report breaking behavior, authorization mistakes, error-shape
changes, missing cancellation, and missing tests.

Read `references/checklist.md` only when the change exposes an HTTP endpoint.
```

Supported frontmatter keys are exact; unknown fields invalidate the package.
The table gives the normative authoring types:

| Field | Required | Contract |
| --- | --- | --- |
| `name` | Yes | Lowercase letter followed by up to 63 lowercase letters, digits, or hyphens; exactly equals the directory name |
| `description` | Yes | 1–500 characters |
| `allowed-tools` | No | One string or a list of at most 128 unique tool names matching `[a-z][a-z0-9_.-]{0,199}`; descriptive metadata only |
| `license` | No | String, at most 500 characters |
| `compatibility` | No | String, at most 500 characters |
| `metadata` | No | Mapping whose values are JSON-compatible |

Use unique string keys. Text fields and every `allowed-tools` item must be
YAML strings. Quote values such as `"yes"`, `"on"`, `"123"` and `"null"`.
JSON-compatible booleans and numbers remain valid inside `metadata` values.
For example, use `description: "123"` and `metadata: {revision: 2}`.

**Upgrading older packages.** Review `/skills` for `invalid_skill`. An
ambiguous scalar or duplicate key leaves that package inactive and blocks
a lower-priority package of the same name. The original files stay in place.
Correct the manifest, or prepare a fixed copy and run
`awesome skills install <fixed-directory> --replace` for an installed User
package. Restart Core, then check the effective catalog. New installs and
replacements validate the manifest before publishing any files. The source
directory can have a different name. The installed directory must match
the manifest's `name`.

The file must start with `---` YAML frontmatter. The YAML parser is bounded to
64 levels, 4,096 nodes, and 64 aliases; recursive aliases are invalid. `SKILL.md`
must be UTF-8, non-binary, and no larger than 1 MiB.

Keep the body imperative and testable: state when the Skill applies, required
inputs, ordered work, stop conditions, verification, and expected output. Put
large background material in resources so it is loaded only when needed.

## Install and manage User Skills

Use the standalone CLI when you want Awesome to manage the User source safely:

```text
awesome skills list
awesome skills install <local-directory-or-zip> [--replace]
awesome skills remove <name> [--yes]
```

`list` reports valid packages installed directly under `<AWESOME_HOME>/skills`;
it does not merge Bundled or Workspace sources. Use `/skills` inside a session
to inspect the effective catalog after precedence, disabled names, and
diagnostics are applied.

The install source is local and may be either a directory that is itself the
package root or a ZIP whose archive root directly contains `SKILL.md`. A single
top-level wrapper directory is not stripped. Relative source paths are resolved
from the directory where the command starts. The first release does not accept
URLs or provide a remote registry, signatures, or automatic updates.

Before publishing anything, Core validates the complete package and its
manifest. A package may contain at most 512 entries and 32 MiB of expanded file
content; each file is limited to 1 MiB. A ZIP file is additionally limited to
32 MiB. Traversal, absolute paths, duplicate or colliding paths, links,
junctions, reparse points, non-regular files, encrypted ZIP entries, and binary
or invalid `SKILL.md` content are rejected. Local source traversal and cleanup
of installed or quarantined packages also reject crossing a filesystem or mount
boundary, including POSIX mount and bind boundaries; Windows volume mounts are
covered by reparse-point rejection. The TUI launcher does not duplicate these
package rules.

List, install, replace, and remove operations are serialized across processes.
For a fresh install, Core fully validates a private stage, records a `prepared`
transaction, and publishes it to an absent target with one same-directory,
no-replace atomic rename. Existing names require `--replace`.

Replace and remove are recoverable transactions, not single atomic
replacements. Replace records `prepared`, renames the existing target to a
private quarantine, records `quarantined`, renames the validated stage to the
target, and records `published` before deleting the quarantine. Those are two
separate forward renames, so recovery rolls back to the original package before
the published marker and rolls forward quarantine cleanup after it. Remove
records the same phases around target-to-quarantine, marks the removal
published, and then deletes the quarantine; recovery restores the target before
publication or finishes cleanup after publication.

Removal asks for confirmation only when stdin is a TTY; scripts must pass
`--yes`, otherwise the command fails before Core starts. These commands affect
only User packages and cannot mutate Bundled or Workspace sources. If a caller
is cancelled after Core starts the owned worker, Core continues awaiting that
worker until the package transaction converges, then re-raises cancellation;
this convergence has no wall-clock cleanup deadline.

The official `awesome skills` command is one-shot: it calls one private package
RPC before initialization and then closes Core. An already initialized Session
never hot-updates its immutable Skill catalog and must be restarted to discover
a package change. A private client that still has the same Core in
`UNINITIALIZED` may instead perform a package operation and then call
`initialize`; that initialization discovers the changed package tree.

## Select and load Skills

```text
/skills                 # inspect the catalog and choose a mode
/skills auto
/skills off
/skills review-api
```

The selection is stored on the current Thread and applies to future Turns. The
three modes have distinct, closed behavior:

| Mode | Frozen context | Model-visible Skill tools |
| --- | --- | --- |
| `auto` | A deterministic catalog of at most 64 effective Skills, bounded to 32 KiB and 4,096 estimated tokens | `load_skill`, `read_skill_resource` |
| `off` | No Skill catalog or body | None |
| `<name>` | Up to 5,000 estimated tokens from that Skill body as mandatory system context | `read_skill_resource` for that Skill only |

To keep Turn preparation bounded, `auto` considers only the first 256 effective
Skills after deterministic name sorting when selecting the final 64. The
catalog marks itself incomplete when later candidates exist or a candidate is
excluded by the byte or token limit.

`auto` lets the model choose from the bounded catalog; it does not silently run
a Skill. `off` is a runtime isolation boundary: even a forged call is rejected
by hard admission before permission policy or the handler. Tool argument
objects are strict and closed, so unknown fields and non-string scalar
substitutes are rejected as `invalid_arguments`.

```yaml
version: 2
skills:
  disabled:
    - review-api
```

The same `skills.disabled` field exists in trusted workspace configuration.
Disabled names from both scopes are combined. Changes are discovered when Core
starts; restart Awesome after adding, replacing, or removing a package.

## Internal loading chain

```text
discover directories
  -> parse bounded frontmatter
  -> resolve shadowing + disabled names
  -> pin package + SKILL.md identity
  -> immutable session catalog + diagnostics
  -> freeze selected identities in Turn context/checkpoint
  -> expose tools allowed by the frozen Skill mode
  -> strip frontmatter + 5,000-token bound
  -> Context Builder
```

`allowed-tools` is frozen and returned as diagnostic metadata when a Skill
loads. It does not filter the model's tool catalog and does not bypass or tighten
[permission policy](../reference/permission-modes.md). Put tool expectations in
the body, but enforce real authority at the Tool Executor boundary.

Skill reads use the built-in `context.read` capability. Permission modes allow
that capability without a prompt only after hard admission proves that the
requested package and operation occur in the Turn's frozen Skill scope. A
Runtime rebuild, recovery, or on-disk package change cannot widen that scope;
an identity mismatch returns `conflict`. Restart an already initialized Session
after changing a package; an uninitialized Core discovers the current package
tree when it is initialized.

Resources use package-relative paths, reject absolute paths and `..`, and must
be UTF-8 non-binary text no larger than 1 MiB. `read_skill_resource` returns at
most 5,000 estimated tokens per call and reports whether truncation occurred.

## Skill identity and Workspace safety

Workspace packages are repository-controlled, so discovery starts from the
trusted workspace anchor and verifies every component of `.awesome/skills`, the
package directory, and `SKILL.md`. Symlinks, junctions, and other reparse points
are rejected before content is accepted.

Every catalog entry has a versioned identity derived from normalized descriptor
metadata and the discovered `SKILL.md` fingerprint and content. Later admission
and handler reads reopen the package without following links and require that
identity. Workspace entries additionally record the workspace anchor and every
directory identity through the package. Replacing a package or `SKILL.md`, or
replacing the workspace chain for a Workspace Skill, therefore fails closed.

A resource read revalidates the pinned chain and containment, rejects every
symlink/junction/reparse component below the package, and uses an
`lstat`/open/`fstat` identity check for the file being read. It does **not** pin
ordinary nested resource directories or resource-file contents at discovery
time. A safe non-reparse resource replacement completed before the read may be
observed; a nested reparse point or replacement during the checked open fails
closed. This distinction prevents path redirection and check/open races without
claiming that the complete package is an immutable content snapshot.

Bundled and User packages use the same package/`SKILL.md` identity requirement;
Workspace packages add the stronger trusted-anchor chain. All resource
traversal rejects escaping and symlink/reparse components.

## Diagnostics and recovery

One invalid package produces one catalog diagnostic and does not hide valid
packages. `/skills` reports `invalid_skill`, `unsafe_workspace_skill_path`,
`disabled`, and `shadowed` conditions with bounded source information.

When a Skill fails:

1. Run `/skills` and identify the source, effective name, and diagnostic.
2. Confirm the directory name equals frontmatter `name` and remove unknown
   fields.
3. Check UTF-8, size, and link/reparse boundaries.
4. Restart Awesome to create a fresh catalog snapshot.
5. Select the Skill explicitly and inspect `/context` to verify inclusion.

Use [Memory](memory.md) instead when content is a fact that should evolve
independently of a procedure. Use [MCP](mcp.md) only when the procedure needs a
new external capability rather than existing Awesome tools.
