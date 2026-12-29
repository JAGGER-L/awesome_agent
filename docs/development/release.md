# Release

A release is one reviewed source revision, one product version, one build of the
bundle, cross-platform verification of that same artifact, and checksums and
provenance that match the published assets. Rebuilding on each platform would
test source reproducibility but would not prove that users received the bytes
already verified elsewhere.

## Release invariants

- `VERSION` is the only manually maintained product version source.
- `contract-versions.json` is the only manually maintained catalog of the
  independently versioned public contracts. Its generated Python and
  TypeScript bindings are exact, dependency-free projections for each
  language's runtime consumers.
- Python metadata, TUI package/lock/generated source, Protocol fixture manifest,
  installers, archive name, and embedded payload agree with `VERSION`; the
  bundled compatibility manifest combines that version with the exact contract
  catalog.
- Root, Python wheel, and TUI package metadata and license files all declare and
  carry the same MIT license. The grant text is exact; only the single copyright
  line may vary.
- The release revision is on `main`. The latest GitHub Actions `Required` and
  `Security required` check-runs for the exact `GITHUB_SHA` have both succeeded.
- Deterministic tests need no live credential or network service.
- The bundle is built once on Ubuntu and the downloaded bytes are verified on
  Windows and macOS.
- `SHA256SUMS` covers exactly the three published executable/archive assets.
- Tag provenance is attested only after unprivileged platform verification.
- A published tag or asset is never silently moved or replaced; corrections use
  a new version.

## Roles of the artifacts

`scripts/release/build_bundle.py` creates exactly four files:

```text
dist/release/
  install.sh
  install.ps1
  awesome-<version>.zip
  SHA256SUMS
```

The archive contains one deterministic top-level directory with:

- `VERSION`;
- `compatibility.json`, the canonical release identity for independently
  versioned public contracts;
- the root MIT `LICENSE`;
- the validated pure-Python Awesome wheel;
- an exact, SHA-256-hashed production requirements lock;
- the built TUI entry point, package metadata, npm lock, and matching license.

The installers are published beside the archive because the one-line install
URLs target those assets directly. They validate checksums and install private
Python/Node runtimes under the product installation root; they are not
source-checkout development scripts. That root is distinct from `AWESOME_HOME`,
which owns configuration, credentials, state, and Memory. The default install
roots are `~/.local/share/awesome` on POSIX and
`%LOCALAPPDATA%\Programs\Awesome` on Windows.

The public bootstrap asset is reached through `latest`, but its embedded
`VERSION` must bind every application payload request to
`releases/download/v<version>`. Each installer holds one exclusive lock from
pre-staging recovery through final cleanup, stages under the install root for
same-filesystem renames, and commits by removing `.install-transaction` only
after the application and launcher have been replaced. `app.rollback` is
recovery state, not a second installed version.

## 1. Choose and prepare the version

Choose a new semantic version. Do not reuse an existing Git tag or GitHub
Release version.

1. Update `VERSION` to exactly `MAJOR.MINOR.PATCH` plus one newline.
   Run `uv sync --locked --extra memory --dev` before generating fixtures.
   The editable Core installation reads its version from package metadata.
   The uv cache keys include both `pyproject.toml` and `VERSION`, so a version
   change refreshes the metadata even in an existing development environment.
2. Synchronize TUI-owned copies:

   ```powershell
   npm --prefix tui run version:sync
   ```

3. If this release changes a serialized contract, update
   `contract-versions.json` and regenerate its language bindings with the first
   command below. In every release, verify that the checked-in bindings are
   current with the second command:

   ```powershell
   uv run python scripts/release/contract_versions.py --write
   uv run python scripts/release/contract_versions.py
   ```

4. Update the version constants in both root installers.
5. Regenerate Protocol fixtures so the manifest records the product version:

   ```powershell
   uv run python scripts/generate_protocol_fixtures.py
   ```

6. Fetch the repository tags and prove that the candidate version is unused and
   that every version and license surface agrees:

   ```powershell
   git fetch --tags origin
   uv run python scripts/release/check_identity.py --tag-policy absent
   ```

   The script deliberately reads local Git refs rather than calling GitHub. CI
   checks out complete tag history before invoking it. A developer checkout must
   therefore fetch tags first. A GitHub Release without a corresponding local
   tag cannot be proven absent in deterministic PR CI; confirm the Releases page
   before publication, and protect the version-tag namespace in repository
   settings.
7. Prepare GitHub Release notes from accepted changes, including user-visible
   behavior, security boundaries, configuration/state compatibility, and known
   limitations.
8. Inspect every version-related diff. A feature branch should not contain an
   accidental version change.

Protocol version and Application schema version are independent. Increment
Protocol only for an incompatible wire change. Increment Application schema
only when persisted semantics cannot be read safely. Neither replaces the need
for a unique product version.

The release identity is therefore a tuple rather than one repeated number.
`contract-versions.json` owns the independently evolving identifiers, while
`VERSION` owns the product release. The builder combines them into
`compatibility.json`, including Protocol and event-envelope versions,
Application diagnostic-log version, Application schema
current/migration-floor values, exact readable user/workspace/UI configuration
versions, headless JSON identity, and Thread export identity. Release
review verifies the tuple; it does not make those values equal.

## 2. Run deterministic release gates

Use the complete gate in [Testing](testing.md). At minimum it includes locked
dependency setup, Ruff, strict mypy, all Python tests, Protocol fixture check,
TUI format/lint/typecheck/tests/build, lock check, audits, wheel build, and npm
pack dry-run.

Run Python dependency audits from an exact exported graph:

```powershell
$Requirements = Join-Path ([System.IO.Path]::GetTempPath()) `
  "awesome-agent-release-requirements-$PID.txt"
try {
  uv export --locked --extra memory --no-dev --no-emit-project `
    --format requirements.txt --output-file $Requirements
  uv run pip-audit --require-hashes --progress-spinner off `
    --vulnerability-service pypi --requirement $Requirements
  uv run pip-audit --require-hashes --disable-pip --progress-spinner off `
    --vulnerability-service osv --requirement $Requirements
} finally {
  Remove-Item -LiteralPath $Requirements -ErrorAction SilentlyContinue
}
```

The first command lets pip-audit validate exported hashes through its isolated
pip path. The OSV command is supplemental advisory coverage over the already
validated exact graph; `--disable-pip` there is not a substitute for the first
check.

Also audit the npm lock:

```powershell
npm --prefix tui audit --package-lock-only --audit-level=high
```

An advisory requires an explicit decision: update, constrain, document why it
does not affect the shipped path, or stop the release. Do not suppress the gate
without a reviewed repository policy.

## 3. Build and verify locally

From a clean checkout of the intended release revision:

```powershell
uv run python scripts/release/build_bundle.py
$Version = (Get-Content VERSION -Raw).Trim()
uv run python scripts/release/verify_bundle.py `
  "dist/release/awesome-$Version.zip" $Version
```

The builder itself derives `SOURCE_DATE_EPOCH` from the exact Git commit time,
creates the wheel, exports the hashed requirements, checks version agreement,
generated contract bindings, and TUI output, combines `VERSION` with the
contract catalog, rejects forbidden content, assembles a deterministic ZIP,
copies installers, and writes checksums. Packaging tests prove that Hatch
produces the same wheel bytes for the same source epoch. The final authority
between two CI runs is still the asset checksum comparison, not the environment
variable.

The verifier checks:

- release-directory inventory and all checksums;
- archive path safety, member inventory, and payload version;
- the closed, bounded, canonical `compatibility.json`, whose declared Protocol
  version drives the installed-Core handshake and whose Application schema
  identity drives installed-wheel storage verification;
- wheel filename, metadata, compatibility, entry points, RECORD hashes, import
  origins, and absence of editable or non-production content;
- exact hashed dependency requirements and isolated installation;
- `uv pip check`, Core import, and console entry point;
- an installed-wheel Protocol v5 lifecycle in a fresh home and workspace:
  `initialize` -> workspace trust -> `application.getState` -> `shutdown`;
- the TUI entry point, version and private installation probe,
- the candidate installer's generated Core wrapper in a path with spaces
  and Chinese characters, using the verification wheel environment and
  the extracted TUI to test a second handshake that denies trust,
- Schema 8 bootstrap, the floor-7 linear `7 -> 8` Thread-lineage migration
  with data preservation and rollback evidence, incompatible-state
  classification, exclusive reset ownership, and preservation of config,
  Skills, and Memory.

The installer runs the same probe after version checks and before renaming
the installed app. The Node process receives an allowlisted environment,
a temporary home and an empty workspace. Its private entry point resolves
the exact staged wrapper, checks the product and Protocol versions, requires
`trust_required`, sends `deny` for that interaction and checks the denial,
shutdown response and zero exit status. The handshake and exit have a shared
20-second deadline. On failure the process adapter requests tree termination.
No credential or provider is required. Missing probe code, a broken launcher
or a timeout blocks replacement.

The verifier checks that the marked wrapper and probe functions match the
reviewed revision before running those functions. It uses a separate wheel
environment. The installer downloads its own private runtime.
On each supported host also test a prepared stage
offline, a failing and a stalled wrapper, preservation of the previous app,
a second install and the public launcher at its final location.

Verification must operate on the built wheel and extracted payload. A fallback
to the editable checkout would prove the wrong artifact and is rejected.
Protocol and Application schema fields therefore have executable artifact
probes. The remaining manifest fields form a strict release inventory: their
shape is checked and, where a runtime binding exists, that generated projection
is checked too; the verifier does not claim a runtime compatibility proof for
each format.

## 4. Collect optional live evidence

With fresh credentials and a stable network, run the explicitly gated DeepSeek,
Kimi, Mem0, and Tavily Search/Fetch checks:

```powershell
$env:AWESOME_RUN_EXTERNAL = "1"
uv run --extra memory pytest -q tests/external/test_release_services.py
Remove-Item Env:AWESOME_RUN_EXTERNAL, Env:DEEPSEEK_API_KEY, `
  Env:MOONSHOT_API_KEY, Env:MEM0_API_KEY, Env:TAVILY_API_KEY `
  -ErrorAction SilentlyContinue
```

Record only service, status, duration, and redacted diagnostic code. Live
evidence supplements deterministic adapter tests; it does not authorize
checking credentials into the repository. If it cannot be collected, state
that gap in the release decision.

## 5. Merge the release preparation

Before merge:

1. ensure the branch contains only accepted release work;
2. confirm Required and Security aggregators pass;
3. confirm no unresolved review or merge conflict;
4. verify the diff contains no secrets, generated caches, debug output, or
   stale documentation;
5. merge the exact reviewed revision to `main`.

From an up-to-date clean `main`, rerun the local identity/fixture checks.
Required CI uses `absent-or-current`: the published revision remains valid,
while the next changed revision must choose a new version.

## 6. Build the candidate and verify the affected behavior

Wait for the `main` push runs named `Required` and `Security required` to
succeed, then manually dispatch `Release gate` from `main`. The workflow has
read-only Checks access and refuses to build unless the latest GitHub Actions
check-run with each of those exact names is successful for the exact
`GITHUB_SHA`. It also uses the `absent` tag policy, so an occupied version tag,
including a tag that does not resolve to a commit, fails closed. Manual dispatch
uploads a candidate artifact but does not attest it.

Download `awesome-release-<commit>` and retain its outer artifact digest, its
four-file inventory, and `SHA256SUMS`. Verify the three entries before testing.

### Choose the evidence before tagging

Compare the exact revision with the previous stable release. Record the changed
behavior, affected platforms, checks that cover it and gaps that remain. Keep
all mandatory CI, security, packaging and provenance checks. Add the checks
below for each applicable risk. A passing automated check counts once for the
behavior it actually exercises.

| Change | Required evidence beyond the common gates |
| --- | --- |
| Docs, layout or a localized fix | Check the affected page, rendering or regression. |
| Agent, models, CLI or sessions | Exercise affected flows with offline fixtures, including cancellation or restart when relevant. |
| Tools, permissions or persistent state | Check refusals and approved effects, or upgrades from supported data and failure recovery, as applicable. |
| Installer, private runtime or launcher behavior | Run an isolated install on a supported host for the changed path. Cover each affected installer family with its contracts. |
| OS integration or public bootstrap | Test the affected system behavior or public route directly. Use a disposable account, VM snapshot or equivalent protection for persistent effects that cannot be safely isolated. |

For shared changes run at least one supported-host install. For platform-specific
gaps require evidence on that platform. Do not label a hosted Windows Server
check as Windows 11 x64 or an Ubuntu check as WSL2. Record untested environments
and optional live checks separately. Missing required evidence or a known
blocking defect stops release. Version bumps alone do not trigger a full retest.

### Run an isolated install

Use the reviewed source revision and the verified four-file directory. This
check downloads the pinned tools, private runtime and dependencies. It needs
no provider credentials.

```text
uv run --locked --extra memory python scripts/release/smoke_install.py dist/release
```

For macOS, enable `smoke_macos` on the manual `Release gate` dispatch to run
this check after bundle verification on the macOS runner. The default is off.
Tag builds do not repeat the test automatically. Compare the bytes in section 7.

The runner checks the inventory, checksums and installer source, serves the
payload and checksum manifest only on `127.0.0.1`, then runs the installer in
a child process with a new temporary home, workspace, cache and `AWESOME_HOME`.
It checks the installed launcher with `awesome --version` and
`awesome trust status` in an untrusted workspace, stops the server and removes
its own test directory. Check the exit status and retain the sanitized result.
This verifies installation and startup, without granting trust or exercising a
real provider, persistent PATH integration or the public download route.

The private test contract requires `AWESOME_INSTALL_CANDIDATE=1`, an
`AWESOME_INSTALL_CANDIDATE_ASSET_BASE` of `http://127.0.0.1:<port>` (port
1–65535, optional trailing slash only), a fresh `AWESOME_INSTALL_ROOT` in the
test directory and `AWESOME_INSTALL_UPDATE_PATH=0`. The runner supplies these
together. Normal installation rejects overrides. Neither host checks nor
integrity checks are waived. Candidate installation must not update user PATH
or a shell profile. Never use an existing installation or real user state as a
test target.

Keep the Windows PowerShell 5.1 and current PowerShell installer contracts and
the portable shell harness. They cover host guards, locks and contention,
interrupted transactions, first-install and upgrade rollback, staged replacement,
deferred cleanup, and link boundaries. A staged Core probe alone does not run
the downloader or commit the installation.

## 7. Tag and verify CI artifacts

Create an annotated or lightweight version tag that exactly matches `VERSION`:

```powershell
$Version = (Get-Content VERSION -Raw).Trim()
git tag "v$Version"
git push origin "v$Version"
```

The `Release gate` workflow again verifies the exact `GITHUB_SHA` Required and
Security check-runs, verifies that the tagged commit is an ancestor of
`origin/main`, requires the tag to be exactly `v<version>`, and requires it to
resolve to the checked-out commit. It then:

1. installs locked Python and TUI dependencies;
2. reruns deterministic release checks and audits;
3. builds and verifies the bundle once on Ubuntu;
4. uploads the four-file artifact;
5. downloads and verifies the same artifact on Windows and macOS;
6. enters the protected `release` environment;
7. rechecks `SHA256SUMS` and creates a GitHub artifact attestation for the
   three checksummed subjects.

Windows and macOS do not rebuild. Each verifier installs the downloaded wheel
and executes the same Protocol v5 lifecycle, so this proves that the packaged
Core starts on every CI runtime rather than merely importing on Ubuntu. A
failed platform verifier invalidates the candidate.

Download the successful tag artifact. Verify its inventory, attestation and all
three entries in `SHA256SUMS` against the approved candidate. Reuse evidence
only for identical bytes and equivalent conditions. Investigate any mismatch
before publication. Recheck affected paths on the tag artifact, including an
isolated install if the installer or installed payload changed. Unexplained
differences block publication. The same source SHA or `SOURCE_DATE_EPOCH`
alone does not prove byte identity.

## 8. Publish the GitHub Release

The workflow does not create a GitHub Release automatically. After the tagged
workflow and attestation succeed:

1. download `awesome-release-<commit>` from the successful workflow;
2. verify `SHA256SUMS` locally once more;
3. create a **draft** GitHub Release `v<version>` at the existing tag and paste
   the reviewed release notes;
4. upload exactly `install.sh`, `install.ps1`, `awesome-<version>.zip`, and
   `SHA256SUMS` from that workflow artifact;
5. while it is still a draft, compare remote names, sizes, and all three SHA-256
   values with the verified artifact and verify the attestation refers to the
   same subjects;
6. publish it as a stable, non-prerelease Release. This publication event is the
   only source deployment trigger for the GitHub Pages documentation site.

Do not rebuild, edit, recompress, or regenerate an asset between CI verification
and upload.

## 9. Rollout recheck

Check the stable tag and `latest` routes, download all four public assets and
compare names, sizes and hashes with the verified tag artifact. Verify provenance
for the three subjects and that the bootstrap scripts fetch this version.
Wait for the Docs site workflow and check the public base URL, representative
English and Chinese pages, `llms.txt` and a non-canonical route that returns 404
without redirection.

Repeat installation through the public entry point if its routing or bootstrap
behavior changed or a delivery failure is suspected. Protect user state as in
section 6. Repeat product flows only for new risks. Follow the defective-release
procedure on failure and never silently replace an asset.

## Repository controls outside source

Maintainers must separately verify:

- branch rules require `Required` and `Security required`;
- the version-tag namespace is protected against movement/deletion;
- the `release` environment permits only version tags and requires the intended
  reviewer policy;
- Actions are restricted to the reviewed allowlist;
- GitHub Dependency Graph and Dependabot are enabled;
- secret scanning and push protection are enabled;
- the GitHub Pages deployment environment permits protected version tags and
  its permissions are correct.

These settings cannot be proven by workflow files alone. For a single
maintainer, rules may allow an explicit administrative break-glass path, but a
normal merge/release should still wait for required checks.

## Failed or defective release

If a tag workflow fails, fix the source on a new commit and choose a new version
when any public tag or asset already exists. Never move a published tag to make
the old name point at different code.

If a release is published with a serious defect:

1. mark the release and notes clearly;
2. stop recommending its installers;
3. assess credential, state-schema, and workspace impact;
4. prepare a fixed higher version through the same full gate;
5. publish recovery or upgrade guidance that does not ask users to delete local
   state blindly.

Downgrading a binary across a newer Application schema is not a supported
recovery technique. The older binary will fail closed on newer state.

## Release record

Retain in the GitHub Release or maintainer handoff:

- version, tag, and commit SHA;
- Required/Security/Release gate run links;
- artifact attestation and checksums;
- deterministic and optional live evidence;
- risk assessment, platform and isolated-install results where applicable,
  tagged-asset comparison, any targeted reruns and public rollout checks.
- unverified evidence and residual risk;
- the generated compatibility-manifest tuple and state/Protocol compatibility
  notes;
- exact published asset inventory.

Do not include secret values, private machine paths, raw provider responses, or
unbounded CI logs.
