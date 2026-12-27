from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.release import build_bundle as release_builder
from scripts.release import storage_contract as release_storage_contract
from scripts.release import verify_bundle as release_verifier
from scripts.release.build_bundle import (
    BundleError,
    assemble_bundle,
    read_version,
    validate_version_files,
)
from scripts.release.compatibility_manifest import (
    MAX_COMPATIBILITY_MANIFEST_BYTES,
    CompatibilityManifestError,
    render_release_compatibility,
    verify_release_compatibility,
)
from scripts.release.contract_versions import (
    MAX_CONTRACT_CATALOG_BYTES,
    PYTHON_BINDING_PATH,
    TYPESCRIPT_BINDING_PATH,
    ContractVersionsError,
    check_generated_bindings,
    load_contract_versions,
    parse_contract_versions,
    render_python_binding,
    render_typescript_binding,
)
from scripts.release.contracts import ReleaseContractError, validate_release_wheel
from scripts.release.storage_contract import verify_storage_contract
from scripts.release.verify_bundle import (
    BundleVerificationError,
    verify_release_assets,
    verify_release_bundle,
)

from awesome_agent import paths as awesome_paths_module
from awesome_agent import storage as application_storage
from awesome_agent.storage import migrations as application_migrations

ROOT = Path(__file__).resolve().parents[2]
MIT_LICENSE = (ROOT / "LICENSE").read_bytes()


@pytest.mark.parametrize("arguments", [["--help"], ["--unexpected"]])
def test_build_bundle_cli_introspection_is_side_effect_free(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    monkeypatch.setattr(
        release_builder,
        "build_bundle",
        lambda root: pytest.fail(f"unexpected release build from {root}"),
    )

    with pytest.raises(SystemExit) as error:
        release_builder.main(arguments)

    assert error.value.code == (0 if arguments == ["--help"] else 2)


def _write_test_wheel(
    path: Path,
    version: str,
    *,
    entry_points: bytes | None = None,
    extra_members: Mapping[str, bytes] | None = None,
) -> None:
    dist_info = f"awesome_agent-{version}.dist-info"
    members = {
        "awesome_agent/__init__.py": b"",
        "awesome_agent/paths.py": b"",
        "awesome_agent/protocol/stdio.py": b"",
        "awesome_agent/storage/__init__.py": b"",
        "awesome_agent/storage/migrations.py": b"",
        "awesome_agent/version.py": f'PRODUCT_VERSION = "{version}"\n'.encode(),
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.4\nName: awesome-agent\nVersion: {version}\n"
            "License-Expression: MIT\nLicense-File: LICENSE\n"
        ).encode(),
        f"{dist_info}/WHEEL": b"Wheel-Version: 1.0\n"
        b"Generator: awesome-tests\n"
        b"Root-Is-Purelib: true\n"
        b"Tag: py3-none-any\n",
        f"{dist_info}/entry_points.txt": entry_points
        or b"[console_scripts]\n"
        b"awesome-core = awesome_agent.protocol.stdio:main\n"
        b"awesome-dev = awesome_agent.development.launcher:main\n",
        f"{dist_info}/licenses/LICENSE": MIT_LICENSE,
    }
    members.update(extra_members or {})
    record_path = f"{dist_info}/RECORD"
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for name, content in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
        writer.writerow((name, f"sha256={digest.decode('ascii')}", len(content)))
    writer.writerow((record_path, "", ""))
    members[record_path] = record.getvalue().encode("utf-8")

    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)


def _replace_bundle_member(bundle: Path, name: str, content: bytes) -> None:
    with ZipFile(bundle) as archive:
        members = {
            member: archive.read(member)
            for member in archive.namelist()
            if member != name
        }
    members[name] = content
    with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as archive:
        for member, member_content in members.items():
            archive.writestr(member, member_content)


def _remove_bundle_member(bundle: Path, name: str) -> None:
    with ZipFile(bundle) as archive:
        members = {
            member: archive.read(member)
            for member in archive.namelist()
            if member != name
        }
    with ZipFile(bundle, "w", compression=ZIP_DEFLATED) as archive:
        for member, member_content in members.items():
            archive.writestr(member, member_content)


def _refresh_release_checksums(release: Path, version: str) -> None:
    names = (f"awesome-{version}.zip", "install.ps1", "install.sh")
    rendered = "".join(
        f"{hashlib.sha256((release / name).read_bytes()).hexdigest()}  {name}\n"
        for name in names
    )
    (release / "SHA256SUMS").write_bytes(rendered.encode("ascii"))


def _stub_runtime_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release_verifier, "_verify_core_install", lambda *_: None)
    monkeypatch.setattr(release_verifier, "_verify_tui", lambda *_: None)
    monkeypatch.setattr(release_verifier, "_verify_installer_wrapper", lambda *_: None)


def _fixture(root: Path, *, version: str = "1.0.0") -> Path:
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "LICENSE").write_bytes(MIT_LICENSE)
    (root / "pyproject.toml").write_text(
        '[project]\nlicense = "MIT"\nlicense-files = ["LICENSE"]\n',
        encoding="utf-8",
    )
    (root / "install.sh").write_text(
        f'#!/bin/sh\nVERSION="{version}"\n',
        encoding="utf-8",
    )
    (root / "install.ps1").write_text(
        f'$Version = "{version}"\n',
        encoding="utf-8",
    )
    tui = root / "tui"
    (tui / "dist" / "cli").mkdir(parents=True, exist_ok=True)
    (tui / "dist" / "cli" / "index.js").write_text(
        "#!/usr/bin/env node\n",
        encoding="utf-8",
    )
    (tui / "dist" / "cli" / "install-probe.js").write_text(
        "// staged wrapper check\n", encoding="utf-8"
    )
    package = {"name": "@awesome-agent/tui", "version": version, "license": "MIT"}
    lock = {"name": "@awesome-agent/tui", "version": version, "packages": {"": package}}
    (tui / "package.json").write_text(
        f"{json.dumps(package, indent=2)}\n",
        encoding="utf-8",
    )
    (tui / "package-lock.json").write_text(
        f"{json.dumps(lock, indent=2)}\n",
        encoding="utf-8",
    )
    (tui / "LICENSE").write_bytes(MIT_LICENSE)
    source = tui / "src"
    source.mkdir(exist_ok=True)
    (source / "version.ts").write_text(
        f'export const PRODUCT_VERSION = "{version}" as const;\n',
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "contract-versions.json", root / "contract-versions.json")
    for relative in (PYTHON_BINDING_PATH, TYPESCRIPT_BINDING_PATH):
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    wheel = root / "dist" / f"awesome_agent-{version}-py3-none-any.whl"
    wheel.parent.mkdir(exist_ok=True)
    (root / "dist" / "release-requirements.txt").write_text(
        "\n".join(
            [
                "langgraph==1.2.6 \\",
                "    --hash=sha256:" + "a" * 64,
                "jsonschema==4.26.2 \\",
                "    --hash=sha256:" + "e" * 64,
                "mcp==1.28.1 \\",
                "    --hash=sha256:" + "b" * 64,
                "mem0ai==2.0.7 \\",
                "    --hash=sha256:" + "c" * 64,
                "openai==2.43.0 \\",
                "    --hash=sha256:" + "d" * 64,
                "",
            ]
        ),
        encoding="utf-8",
    )
    _write_test_wheel(wheel, version)
    return wheel


def test_version_requires_exact_semver_and_final_newline(tmp_path: Path) -> None:
    version_file = tmp_path / "VERSION"
    for content in ("1.0.0", "v1.0.0\n", "1.0\n", "1.0.0\n\n"):
        version_file.write_text(content, encoding="utf-8")
        with pytest.raises(BundleError):
            read_version(tmp_path)

    version_file.write_text("1.0.0\n", encoding="utf-8")
    assert read_version(tmp_path) == "1.0.0"


def test_version_files_must_not_drift(tmp_path: Path) -> None:
    _fixture(tmp_path)
    validate_version_files(tmp_path, "1.0.0")

    package = tmp_path / "tui" / "package.json"
    package.write_text('{"version":"2.0.0"}\n', encoding="utf-8")
    with pytest.raises(BundleError, match="version"):
        validate_version_files(tmp_path, "1.0.0")


def test_contract_catalog_is_canonical_and_generated_bindings_are_current() -> None:
    content = (ROOT / "contract-versions.json").read_bytes()
    contracts = parse_contract_versions(content)

    assert len(content) <= MAX_CONTRACT_CATALOG_BYTES
    assert contracts == load_contract_versions(ROOT)
    assert "product" not in json.loads(content)
    check_generated_bindings(ROOT, contracts)


def test_contract_catalog_loader_bounds_the_file_read(tmp_path: Path) -> None:
    (tmp_path / "contract-versions.json").write_bytes(
        b"x" * (MAX_CONTRACT_CATALOG_BYTES + 1)
    )

    with pytest.raises(ContractVersionsError, match="size limit"):
        load_contract_versions(tmp_path)


def test_readable_version_catalog_changes_invalidate_language_bindings() -> None:
    contracts = load_contract_versions(ROOT)

    assert render_python_binding(contracts) != render_python_binding(
        replace(contracts, user_config_readable_versions=(2,))
    )
    assert render_typescript_binding(contracts) != render_typescript_binding(
        replace(contracts, ui_preferences_readable_versions=(1, 2))
    )


def test_generated_binding_check_fails_closed_on_stale_output(tmp_path: Path) -> None:
    shutil.copyfile(
        ROOT / "contract-versions.json",
        tmp_path / "contract-versions.json",
    )
    for relative in (PYTHON_BINDING_PATH, TYPESCRIPT_BINDING_PATH):
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    contracts = load_contract_versions(tmp_path)
    check_generated_bindings(tmp_path, contracts)

    python_binding = tmp_path / PYTHON_BINDING_PATH
    python_binding.write_bytes(python_binding.read_bytes() + b"# stale\n")
    with pytest.raises(ContractVersionsError, match="generated binding is stale"):
        check_generated_bindings(tmp_path, contracts)


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown_field",
        "noncanonical",
        "invalid_readable_versions",
        "duplicate_key",
        "oversized",
    ],
)
def test_contract_catalog_parser_is_closed_and_canonical(mutation: str) -> None:
    payload = json.loads((ROOT / "contract-versions.json").read_bytes())
    if mutation == "oversized":
        content = b"x" * (MAX_CONTRACT_CATALOG_BYTES + 1)
    elif mutation == "duplicate_key":
        content = b'{"version":1,"version":1}\n'
    elif mutation == "unknown_field":
        payload["unexpected"] = True
        content = f"{json.dumps(payload, indent=2, sort_keys=True)}\n".encode()
    elif mutation == "noncanonical":
        content = json.dumps(payload, sort_keys=True).encode()
    else:
        payload["user_config"]["readable_versions"] = [2, 1]
        content = f"{json.dumps(payload, indent=2, sort_keys=True)}\n".encode()

    with pytest.raises(ContractVersionsError):
        parse_contract_versions(content)


def test_release_compatibility_is_canonical_and_catalog_derived() -> None:
    version = read_version(ROOT)
    content = render_release_compatibility(ROOT, version)

    assert content.endswith(b"\n")
    assert b"\r" not in content
    assert json.loads(content) == {
        "application_log": {"version": 1},
        "application_schema": {"current": 8, "migration_floor": 7},
        "event_envelope": {"version": 1},
        "headless_json": {"schema": "awesome.run.result", "version": 2},
        "product": {"version": version},
        "protocol": {"version": 5},
        "schema": "awesome.release-compatibility",
        "thread_export": {
            "json_schema": "awesome.thread-export",
            "version": 1,
        },
        "ui_preferences": {"current": 1, "readable_versions": [1]},
        "user_config": {"current": 2, "readable_versions": [1, 2]},
        "version": 1,
        "workspace_config": {"current": 1, "readable_versions": [1]},
    }
    compatibility = verify_release_compatibility(
        content,
        product_version=version,
    )
    assert compatibility.protocol_version == 5
    assert compatibility.application_schema_migration_floor == 7
    assert compatibility.application_schema_current == 8
    assert render_release_compatibility(ROOT, version) == content


def test_release_compatibility_rejects_product_owner_drift(tmp_path: Path) -> None:
    _fixture(tmp_path)
    (tmp_path / "VERSION").write_text("2.0.0\n", encoding="utf-8")

    with pytest.raises(CompatibilityManifestError, match="product version owner"):
        render_release_compatibility(tmp_path, "1.0.0")


def test_bundle_rejects_stale_generated_contract_binding(tmp_path: Path) -> None:
    _fixture(tmp_path)
    binding = tmp_path / PYTHON_BINDING_PATH
    binding.write_bytes(binding.read_bytes() + b"# stale\n")

    with pytest.raises(BundleError, match="compatibility manifest"):
        assemble_bundle(tmp_path, "1.0.0")


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown_field",
        "noncanonical",
        "invalid_range",
        "invalid_schema",
        "invalid_protocol",
        "duplicate_key",
        "oversized",
        "product_mismatch",
    ],
)
def test_release_compatibility_parser_is_closed_and_canonical(
    mutation: str,
) -> None:
    version = read_version(ROOT)
    payload = json.loads(render_release_compatibility(ROOT, version))
    if mutation == "oversized":
        content = b"x" * (MAX_COMPATIBILITY_MANIFEST_BYTES + 1)
    elif mutation == "duplicate_key":
        content = b'{"version":1,"version":1}\n'
    elif mutation == "unknown_field":
        payload["unexpected"] = True
        content = f"{json.dumps(payload, indent=2, sort_keys=True)}\n".encode()
    elif mutation == "noncanonical":
        content = json.dumps(payload, sort_keys=True).encode()
    else:
        if mutation == "invalid_range":
            payload["application_schema"] = {
                "current": 7,
                "migration_floor": 8,
            }
        elif mutation == "invalid_schema":
            payload["headless_json"]["schema"] = "not-awesome"
        elif mutation == "invalid_protocol":
            payload["protocol"]["version"] = True
        content = f"{json.dumps(payload, indent=2, sort_keys=True)}\n".encode()

    with pytest.raises(CompatibilityManifestError):
        verify_release_compatibility(
            content,
            product_version="9.9.9" if mutation == "product_mismatch" else version,
        )


def test_bundle_requires_wheel_and_compiled_tui(tmp_path: Path) -> None:
    wheel = _fixture(tmp_path)
    wheel.unlink()
    with pytest.raises(BundleError, match="wheel"):
        assemble_bundle(tmp_path, "1.0.0")

    wheel = _fixture(tmp_path)
    (tmp_path / "tui" / "dist" / "cli" / "index.js").unlink()
    with pytest.raises(BundleError, match="TUI"):
        assemble_bundle(tmp_path, "1.0.0")

    _fixture(tmp_path)
    (tmp_path / "tui" / "dist" / "cli" / "install-probe.js").unlink()
    with pytest.raises(BundleError, match="probe"):
        assemble_bundle(tmp_path, "1.0.0")

    _fixture(tmp_path)
    (tmp_path / "dist" / "release-requirements.txt").unlink()
    with pytest.raises(BundleError, match="requirements"):
        assemble_bundle(tmp_path, "1.0.0")


@pytest.mark.parametrize(
    "invalid_requirement",
    [
        "unbounded>=1.0 \\\n    --hash=sha256:" + "e" * 64,
        "direct @ https://example.invalid/direct.whl \\\n    --hash=sha256:" + "e" * 64,
        "git+https://example.invalid/repository.git@main",
        "../local-package.whl \\\n    --hash=sha256:" + "e" * 64,
        "--index-url https://example.invalid/simple",
        "--trusted-host example.invalid",
        "-r nested-requirements.txt",
        "hashless==1.0.0",
        "bad-hash==1.0.0 \\\n+    --hash=sha256:abcd",
    ],
)
def test_bundle_rejects_non_reproducible_lock_entries(
    tmp_path: Path,
    invalid_requirement: str,
) -> None:
    _fixture(tmp_path)
    requirements = tmp_path / "dist" / "release-requirements.txt"
    requirements.write_text(
        requirements.read_text(encoding="utf-8") + invalid_requirement + "\n",
        encoding="utf-8",
    )

    with pytest.raises(BundleError, match="requirements"):
        assemble_bundle(tmp_path, "1.0.0")


def test_installer_check_rejects_modified_functions_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installer = "install.ps1" if sys.platform == "win32" else "install.sh"
    source = (ROOT / installer).read_text(encoding="utf-8")
    marker = "# BEGIN STAGED CORE CHECK\n"
    (tmp_path / installer).write_text(
        source.replace(marker, marker + "echo unexpected\n"), encoding="utf-8"
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("executed"))
    with pytest.raises(BundleVerificationError, match="installer probe"):
        release_verifier._verify_installer_wrapper(tmp_path / "app", tmp_path)


@pytest.mark.parametrize("failure", ["exit", "absent", "timeout", "ok"])
def test_installer_check_requires_bounded_positive_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "canary")
    monkeypatch.setenv("AWESOME_HOME", "real-home")
    monkeypatch.setattr(release_verifier, "resolve_executable", lambda name: name)
    calls = []

    def run(
        command: list[str], **options: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        assert options["timeout"] == 45
        assert options["stderr"] == subprocess.DEVNULL
        env = options["env"]
        assert isinstance(env, dict)
        assert "DEEPSEEK_API_KEY" not in env and "AWESOME_HOME" not in env
        assert env["HOME"] == str(tmp_path)
        assert "https://" not in command[-1]
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 45)
        return subprocess.CompletedProcess(
            command,
            1 if failure == "exit" else 0,
            stdout=b"" if failure == "absent" else b"verified\n",
        )

    monkeypatch.setattr(subprocess, "run", run)
    if failure == "ok":
        release_verifier._verify_installer_wrapper(tmp_path / "app", ROOT)
    else:
        with pytest.raises(
            BundleVerificationError, match="installer Core check failed"
        ):
            release_verifier._verify_installer_wrapper(tmp_path / "app", ROOT)
    assert len(calls) == 1


def test_bundle_verifier_requires_the_installer_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixture(tmp_path)
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    _remove_bundle_member(bundle, "awesome-1.0.0/tui/dist/cli/install-probe.js")
    _refresh_release_checksums(bundle.parent, "1.0.0")
    _stub_runtime_verification(monkeypatch)
    with pytest.raises(BundleVerificationError, match="member inventory"):
        verify_release_bundle(bundle, "1.0.0")


def test_bundle_verifier_rejects_empty_wheel_before_runtime_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixture(tmp_path)
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    nested_wheel = io.BytesIO()
    with ZipFile(nested_wheel, "w"):
        pass
    wheel_name = "awesome-1.0.0/core/awesome_agent-1.0.0-py3-none-any.whl"
    _replace_bundle_member(bundle, wheel_name, nested_wheel.getvalue())
    _refresh_release_checksums(bundle.parent, "1.0.0")
    _stub_runtime_verification(monkeypatch)

    with pytest.raises(BundleVerificationError, match="wheel"):
        verify_release_bundle(bundle, "1.0.0")


def test_bundle_verifier_accepts_owned_storage_migration_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wheel = _fixture(tmp_path)
    with ZipFile(wheel) as archive:
        assert "awesome_agent/storage/migrations.py" in archive.namelist()
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    _stub_runtime_verification(monkeypatch)

    verify_release_bundle(bundle, "1.0.0")


@pytest.mark.parametrize(
    ("mutation", "diagnostic"),
    [
        ("missing", "inventory"),
        ("unknown_field", "compatibility"),
        ("noncanonical", "compatibility"),
        ("oversized", "compatibility"),
    ],
)
def test_bundle_verifier_rejects_invalid_compatibility_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    diagnostic: str,
) -> None:
    _fixture(tmp_path)
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    member = "awesome-1.0.0/compatibility.json"
    if mutation == "missing":
        _remove_bundle_member(bundle, member)
    else:
        payload = json.loads(render_release_compatibility(tmp_path, "1.0.0"))
        if mutation == "unknown_field":
            payload["unexpected"] = True
            content = f"{json.dumps(payload, indent=2, sort_keys=True)}\n".encode()
        elif mutation == "oversized":
            content = b"x" * (MAX_COMPATIBILITY_MANIFEST_BYTES + 1)
        else:
            content = json.dumps(payload, sort_keys=True).encode()
        _replace_bundle_member(bundle, member, content)
    _refresh_release_checksums(bundle.parent, "1.0.0")
    _stub_runtime_verification(monkeypatch)

    with pytest.raises(BundleVerificationError, match=diagnostic):
        verify_release_bundle(bundle, "1.0.0")


@pytest.mark.parametrize(
    "forbidden_module",
    [
        "awesome_agent/migration.py",
        "awesome_agent/agent/migrations.py",
        "awesome_agent/migrations/helper.py",
    ],
)
def test_bundle_verifier_rejects_other_migration_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forbidden_module: str,
) -> None:
    wheel = _fixture(tmp_path)
    _write_test_wheel(
        wheel,
        "1.0.0",
        extra_members={forbidden_module: b""},
    )
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    _stub_runtime_verification(monkeypatch)

    with pytest.raises(BundleVerificationError, match="migration module"):
        verify_release_bundle(bundle, "1.0.0")


@pytest.mark.parametrize(
    ("member", "replacement", "diagnostic"),
    [
        (
            "awesome_agent-1.0.0.dist-info/METADATA",
            b"Metadata-Version: 2.4\nName: forged\nVersion: 1.0.0\n",
            "identity",
        ),
        ("awesome_agent/version.py", b"PRODUCT_VERSION = '9.9.9'\n", "RECORD"),
    ],
)
def test_wheel_contract_rejects_metadata_and_record_tampering(
    tmp_path: Path,
    member: str,
    replacement: bytes,
    diagnostic: str,
) -> None:
    wheel = tmp_path / "awesome_agent-1.0.0-py3-none-any.whl"
    _write_test_wheel(wheel, "1.0.0")
    _replace_bundle_member(wheel, member, replacement)

    with pytest.raises(ReleaseContractError, match=diagnostic):
        validate_release_wheel(wheel, "1.0.0", MIT_LICENSE)


def test_wheel_contract_rejects_namespace_and_editable_wheels(tmp_path: Path) -> None:
    wheel = tmp_path / "awesome_agent-1.0.0-py3-none-any.whl"
    _write_test_wheel(wheel, "1.0.0")
    _remove_bundle_member(wheel, "awesome_agent/__init__.py")
    with pytest.raises(ReleaseContractError, match="required members"):
        validate_release_wheel(wheel, "1.0.0", MIT_LICENSE)

    _write_test_wheel(wheel, "1.0.0")
    _replace_bundle_member(wheel, "__editable__.awesome_agent.pth", b"fallback\n")
    with pytest.raises(ReleaseContractError, match="editable"):
        validate_release_wheel(wheel, "1.0.0", MIT_LICENSE)


def test_wheel_contract_rejects_forged_console_entry_points(tmp_path: Path) -> None:
    wheel = tmp_path / "awesome_agent-1.0.0-py3-none-any.whl"
    _write_test_wheel(
        wheel,
        "1.0.0",
        entry_points=(
            b"[console_scripts]\n"
            b"awesome-core = attacker.module:main\n"
            b"awesome-dev = awesome_agent.development.launcher:main\n"
        ),
    )

    with pytest.raises(ReleaseContractError, match="entry point"):
        validate_release_wheel(wheel, "1.0.0", MIT_LICENSE)


def test_bundle_verifier_rejects_archive_path_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixture(tmp_path)
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    with ZipFile(bundle, "a", compression=ZIP_DEFLATED) as archive:
        archive.writestr("awesome-1.0.0/../../sentinel", b"outside")
    _refresh_release_checksums(bundle.parent, "1.0.0")
    _stub_runtime_verification(monkeypatch)

    with pytest.raises(BundleVerificationError, match="inventory"):
        verify_release_bundle(bundle, "1.0.0")


@pytest.mark.parametrize(
    "forged_lock",
    [
        b"openai>=2\n",
        b"openai @ https://example.invalid/openai.whl\n",
        b"--index-url https://example.invalid/simple\n",
    ],
)
def test_bundle_verifier_rejects_forged_dependency_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    forged_lock: bytes,
) -> None:
    _fixture(tmp_path)
    bundle = assemble_bundle(tmp_path, "1.0.0").archive
    _replace_bundle_member(
        bundle,
        "awesome-1.0.0/core/requirements.lock",
        forged_lock,
    )
    _refresh_release_checksums(bundle.parent, "1.0.0")
    _stub_runtime_verification(monkeypatch)

    with pytest.raises(BundleVerificationError, match="requirements"):
        verify_release_bundle(bundle, "1.0.0")


def test_core_install_verification_uses_hashes_isolation_and_dependency_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixture(tmp_path)
    compatibility = verify_release_compatibility(
        render_release_compatibility(tmp_path, "1.0.0"),
        product_version="1.0.0",
    )
    commands: list[list[str]] = []
    storage_diagnostic_flags: list[bool] = []
    handshakes: list[tuple[list[str], Path, Path, str, int]] = []
    monkeypatch.setattr(release_verifier, "resolve_executable", lambda _: "uv")

    def record_core_check(
        command: list[str],
        *_: object,
        report_storage_diagnostic: bool = False,
    ) -> None:
        commands.append(command)
        storage_diagnostic_flags.append(report_storage_diagnostic)

    monkeypatch.setattr(
        release_verifier,
        "_run_core_check",
        record_core_check,
    )
    monkeypatch.setattr(
        release_verifier,
        "_verify_core_protocol_handshake",
        lambda command, *, cwd, home, expected_version, expected_protocol_version: (
            handshakes.append(
                (
                    list(command),
                    cwd,
                    home,
                    expected_version,
                    expected_protocol_version,
                )
            )
        ),
    )
    core = tmp_path / "core"
    core.mkdir()
    wheel = core / "awesome_agent-1.0.0-py3-none-any.whl"
    requirements = core / "requirements.lock"

    release_verifier._verify_core_install(
        core,
        wheel,
        requirements,
        "1.0.0",
        compatibility,
    )

    assert len(commands) == 6
    assert commands[0][:4] == ["uv", "venv", "--python", sys.executable]
    assert "--require-hashes" in commands[1]
    assert "--no-deps" in commands[1]
    assert commands[1][-2:] == ["--requirement", str(requirements)]
    assert commands[2][-2:] == ["--no-deps", str(wheel)]
    assert commands[3][1:3] == ["pip", "check"]
    assert commands[4][1:3] == ["-I", "-c"]
    assert commands[5][1] == "-I"
    assert Path(commands[5][2]).name == "storage_contract.py"
    assert commands[5][3:] == [
        "1.0.0",
        "7",
        "8",
        str(core / ".verification-environment"),
        str(core / ".storage-contract"),
    ]
    assert storage_diagnostic_flags == [False, False, False, False, False, True]
    assert len(handshakes) == 1
    expected_scripts = release_verifier._environment_scripts_directory(
        core / ".verification-environment"
    )
    expected_entrypoint = expected_scripts / (
        "awesome-core.exe" if sys.platform == "win32" else "awesome-core"
    )
    assert handshakes[0][0] == [str(expected_entrypoint)]
    assert handshakes[0][1:] == (
        core / ".protocol-workspace",
        core / ".protocol-home",
        "1.0.0",
        5,
    )


def test_core_check_reports_only_the_strict_storage_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = (
        f"{release_storage_contract.STORAGE_DIAGNOSTIC_PREFIX}"
        "migration_backup_error>os_error_22"
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="untrusted stdout detail\n",
            stderr=f"private traceback detail\n{detail}\n",
        ),
    )

    with pytest.raises(BundleVerificationError) as raised:
        release_verifier._run_core_check(
            ["python", "storage_contract.py"],
            tmp_path,
            "installed Core storage contract failed",
            report_storage_diagnostic=True,
        )

    assert str(raised.value) == (f"installed Core storage contract failed: {detail}")


@pytest.mark.parametrize(
    "stderr",
    [
        "",
        "DEEPSEEK_API_KEY=private\n",
        "AWESOME_STORAGE_CONTRACT_DIAGNOSTIC_V1:unexpected_error>private\n",
        "AWESOME_STORAGE_CONTRACT_DIAGNOSTIC_V1:os_error_123456\n",
        "AWESOME_STORAGE_CONTRACT_DIAGNOSTIC_V1:unexpected_error\x1b\n",
        (
            "AWESOME_STORAGE_CONTRACT_DIAGNOSTIC_V1:unexpected_error\n"
            "private final line\n"
        ),
    ],
    ids=(
        "empty",
        "secret-like",
        "unknown-token",
        "oversized-errno",
        "control-character",
        "non-protocol-final-line",
    ),
)
def test_core_check_rejects_untrusted_storage_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr: str,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=stderr,
        ),
    )

    with pytest.raises(
        BundleVerificationError,
        match=r"^installed Core storage contract failed$",
    ):
        release_verifier._run_core_check(
            ["python", "storage_contract.py"],
            tmp_path,
            "installed Core storage contract failed",
            report_storage_diagnostic=True,
        )


def test_core_check_keeps_failure_output_private_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="private diagnostic\n",
        ),
    )

    with pytest.raises(
        BundleVerificationError,
        match=r"^installed Core smoke check failed$",
    ):
        release_verifier._run_core_check(
            ["python", "-c", "pass"],
            tmp_path,
            "installed Core smoke check failed",
        )


def test_storage_contract_error_chain_reports_only_controlled_details() -> None:
    cause = OSError(22, "private path C:/secret")
    error = application_migrations.ApplicationMigrationBackupError(
        "private wrapper detail"
    )
    error.__cause__ = cause
    summary = release_storage_contract._safe_error_chain(error)

    assert summary == "migration_backup_error>os_error_22"
    assert "private" not in summary
    assert "secret" not in summary


def test_storage_contract_error_chain_uses_allowlisted_contract_code() -> None:
    error = release_storage_contract.StorageContractError(
        "fresh database schema is invalid"
    )

    assert release_storage_contract._safe_error_chain(error) == (
        "contract_fresh_database_schema_is_invalid"
    )


def test_storage_contract_error_chain_rejects_unknown_contract_message() -> None:
    error = release_storage_contract.StorageContractError(
        "private secret-shaped contract message"
    )

    assert release_storage_contract._safe_error_chain(error) == "contract_error"


def test_every_produced_storage_diagnostic_is_accepted_by_parent() -> None:
    longest_message = max(
        release_storage_contract._CONTRACT_ERROR_MESSAGES,
        key=lambda message: len(
            release_storage_contract._contract_error_token(message)
        ),
    )
    error = release_storage_contract.StorageContractError(longest_message)
    for _ in range(release_storage_contract._MAX_ERROR_CAUSES + 1):
        wrapper = release_storage_contract.StorageContractError(longest_message)
        wrapper.__cause__ = error
        error = wrapper

    detail = (
        f"{release_storage_contract.STORAGE_DIAGNOSTIC_PREFIX}"
        f"{release_storage_contract._safe_error_chain(error)}"
    )

    assert len(detail) <= release_storage_contract.STORAGE_DIAGNOSTIC_MAX_CHARS
    assert detail.endswith(">truncated")
    assert release_verifier._storage_contract_failure_detail(f"{detail}\n") == detail


def test_parent_accepts_every_allowlisted_contract_diagnostic() -> None:
    for message in release_storage_contract._CONTRACT_ERROR_MESSAGES:
        token = release_storage_contract._contract_error_token(message)
        detail = f"{release_storage_contract.STORAGE_DIAGNOSTIC_PREFIX}{token}"

        assert release_verifier._storage_contract_failure_detail(f"{detail}\n") == (
            detail
        )


def test_storage_contract_cli_reports_safe_cause_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        del args, kwargs
        try:
            raise OSError(22, "private path C:/secret")
        except OSError as cause:
            raise RuntimeError("private wrapper detail") from cause

    monkeypatch.setattr(release_storage_contract, "_run_contract", fail)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "storage_contract.py",
            (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
            "7",
            "8",
            str(ROOT),
            str(tmp_path / "contract"),
        ],
    )

    assert release_storage_contract.main() == 1
    assert capsys.readouterr().err == (
        f"{release_storage_contract.STORAGE_DIAGNOSTIC_PREFIX}"
        "unexpected_error>os_error_22\n"
    )


def test_installed_storage_contract_rejects_editable_environment_fallback(
    tmp_path: Path,
) -> None:
    environment = tmp_path / "candidate" / ".verification-environment"
    environment.mkdir(parents=True)
    worktree_module = tmp_path / "worktree" / "awesome_agent" / "storage.py"
    worktree_module.parent.mkdir(parents=True)
    worktree_module.write_text("", encoding="utf-8")
    module = ModuleType("awesome_agent.storage")
    module.__file__ = str(worktree_module)

    with pytest.raises(
        release_storage_contract.StorageContractError,
        match="escaped the clean environment",
    ):
        release_storage_contract._require_installed_module(module, environment)


def test_storage_contract_inventory_detects_nested_state_mutation(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    nested = state / "nested"
    nested.mkdir(parents=True)
    (nested / "before.db").write_bytes(b"before")
    before = release_storage_contract._tree_inventory(state)

    deeper = nested / "created-during-preflight"
    deeper.mkdir()
    (deeper / "mutation").write_bytes(b"after")

    assert release_storage_contract._tree_inventory(state) != before


def test_storage_contract_inventory_rejects_file_replacement_before_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_path = tmp_path / "expected.db"
    replacement = tmp_path / "replacement.db"
    expected_path.write_bytes(b"expected")
    replacement.write_bytes(b"replaced")
    expected = os.lstat(expected_path)
    real_open = os.open

    def open_replacement(path: Path, flags: int) -> int:
        del path
        return real_open(replacement, flags)

    monkeypatch.setattr(
        os,
        "open",
        open_replacement,
    )

    with pytest.raises(
        release_storage_contract.StorageContractError,
        match="changed while opening",
    ):
        release_storage_contract._read_stable_regular_file(expected_path, expected)


def test_storage_contract_inventory_rejects_directory_change_during_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "before.db").write_bytes(b"before")
    original_scandir = os.scandir

    def mutating_scandir(path: Path) -> Iterator[os.DirEntry[str]]:
        entries = list(original_scandir(path))
        observed = os.lstat(state)
        (state / "created-during-scan").mkdir()
        os.utime(
            state,
            ns=(observed.st_atime_ns, observed.st_mtime_ns + 1_000_000_000),
        )
        return iter(entries)

    monkeypatch.setattr(os, "scandir", mutating_scandir)

    with pytest.raises(
        release_storage_contract.StorageContractError,
        match="changed while reading",
    ):
        release_storage_contract._tree_inventory(state)


def test_virtual_environment_scripts_do_not_follow_interpreter_symlinks() -> None:
    environment = Path("candidate") / ".verification-environment"

    assert (
        release_verifier._environment_scripts_directory(
            environment,
            platform="linux",
        )
        == environment / "bin"
    )
    assert (
        release_verifier._environment_scripts_directory(
            environment,
            platform="darwin",
        )
        == environment / "bin"
    )
    assert (
        release_verifier._environment_scripts_directory(
            environment,
            platform="win32",
        )
        == environment / "Scripts"
    )


def test_installed_core_protocol_handshake_uses_declared_version_and_is_bounded(
    tmp_path: Path,
) -> None:
    server = tmp_path / "fake_core.py"
    lexical_anchor = tmp_path / "lexical-anchor"
    lexical_anchor.mkdir()
    home = lexical_anchor / ".." / "isolated-home"
    workspace = lexical_anchor / ".." / "isolated-workspace"
    resolved_home = tmp_path / "isolated-home"
    resolved_workspace = tmp_path / "isolated-workspace"
    server.write_text(
        textwrap.dedent(
            """
            import json
            import os
            import sys

            (
                expected_version,
                protocol_version,
                expected_home,
                expected_workspace,
            ) = sys.argv[1:]
            protocol_version = int(protocol_version)
            assert os.environ["AWESOME_HOME"] == expected_home
            assert os.path.normcase(os.getcwd()) == os.path.normcase(expected_workspace)
            assert "DEEPSEEK_API_KEY" not in os.environ
            assert "MOONSHOT_API_KEY" not in os.environ
            assert "MEM0_API_KEY" not in os.environ

            def receive(identifier, method):
                request = json.loads(sys.stdin.readline())
                assert request["jsonrpc"] == "2.0"
                assert request["id"] == identifier
                assert request["method"] == method
                return request["params"]

            def respond(identifier, value):
                print(json.dumps({
                    "jsonrpc": "2.0",
                    "id": identifier,
                    "result": {"ok": True, "value": value},
                }), flush=True)

            params = receive(1, "initialize")
            assert params == {
                "protocol_version": protocol_version,
                "client_name": "awesome",
                "client_version": expected_version,
            }
            print(json.dumps({
                "jsonrpc": "2.0",
                "method": "event",
                "params": {},
            }), flush=True)
            respond(1, {
                "protocol_version": protocol_version,
                "product_version": expected_version,
                "status": "trust_required",
                "interaction_id": "interaction_release",
            })
            assert receive(2, "interaction.respond") == {
                "interaction_id": "interaction_release",
                "decision": "trust",
            }
            respond(2, {"accepted": True, "status": "resolved"})
            assert receive(3, "application.getState") == {}
            respond(3, {"initialized": True, "workspace_trusted": True})
            assert receive(4, "shutdown") == {}
            respond(4, {"stopped": True})
            """
        ).lstrip(),
        encoding="utf-8",
    )

    release_verifier._verify_core_protocol_handshake(
        [
            sys.executable,
            str(server),
            "1.3.0",
            "7",
            str(resolved_home),
            str(resolved_workspace),
        ],
        cwd=workspace,
        home=home,
        expected_version="1.3.0",
        expected_protocol_version=7,
    )


@pytest.mark.parametrize(
    ("identifier", "stage"),
    [(1, "initialize"), (2, "trust"), (3, "state"), (4, "shutdown")],
)
def test_protocol_smoke_reports_allowlisted_application_failure(
    identifier: int,
    stage: str,
) -> None:
    secret = "private-value-never-render"
    response = {
        "jsonrpc": "2.0",
        "id": identifier,
        "result": {
            "ok": False,
            "error": {
                "code": "state_unavailable",
                "message": secret,
                "retryable": True,
                "data": {
                    "diagnostic_code": "transaction_failed",
                    "path": secret,
                },
            },
        },
    }

    with pytest.raises(BundleVerificationError) as raised:
        release_verifier._successful_protocol_value(
            response,
            identifier=identifier,
        )

    assert str(raised.value) == (
        f"{release_verifier._CORE_PROTOCOL_DIAGNOSTIC_PREFIX}"
        f"{stage}>application_error>state_unavailable>transaction_failed"
    )
    assert secret not in str(raised.value)


def test_protocol_smoke_distinguishes_sanitized_jsonrpc_failure() -> None:
    secret = "private-value-never-render"
    response = {
        "jsonrpc": "2.0",
        "id": 2,
        "error": {
            "code": -32603,
            "message": secret,
            "data": {
                "diagnostic_code": "core_request_failed",
                "path": secret,
            },
        },
    }

    with pytest.raises(BundleVerificationError) as raised:
        release_verifier._successful_protocol_value(response, identifier=2)

    assert str(raised.value) == (
        f"{release_verifier._CORE_PROTOCOL_DIAGNOSTIC_PREFIX}"
        "trust>jsonrpc_error>internal_error>core_request_failed"
    )
    assert secret not in str(raised.value)


@pytest.mark.parametrize(
    ("response", "diagnostic"),
    [
        (
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {"ok": True, "value": {}},
                "error": {"code": -32603, "message": "private"},
            },
            "trust>response_invalid",
        ),
        (
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "ok": False,
                    "error": {
                        "code": "private-error\nvalue",
                        "message": "private",
                        "retryable": False,
                        "data": {"diagnostic_code": "private-diagnostic"},
                    },
                },
            },
            "trust>application_error>unknown",
        ),
        (
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "ok": True,
                    "value": {},
                    "error": {"message": "private"},
                },
            },
            "trust>response_invalid",
        ),
        (
            {
                "jsonrpc": "2.0",
                "id": 2,
                "result": {"ok": False},
            },
            "trust>response_invalid",
        ),
        (
            {
                "jsonrpc": "2.0",
                "id": 2,
                "error": {"code": -32603},
            },
            "trust>response_invalid",
        ),
    ],
    ids=(
        "mixed-response",
        "unknown-product-error",
        "mixed-application-success",
        "missing-application-error",
        "invalid-jsonrpc-error",
    ),
)
def test_protocol_smoke_rejects_invalid_or_unknown_failures_without_echoing(
    response: Mapping[str, object],
    diagnostic: str,
) -> None:
    with pytest.raises(BundleVerificationError) as raised:
        release_verifier._successful_protocol_value(response, identifier=2)

    assert str(raised.value) == (
        f"{release_verifier._CORE_PROTOCOL_DIAGNOSTIC_PREFIX}{diagnostic}"
    )
    assert "private" not in str(raised.value)
    assert "\n" not in str(raised.value)


def test_protocol_diagnostic_product_codes_cover_v5_contract() -> None:
    fixture = json.loads(
        (ROOT / "protocol" / "fixtures" / "v5" / "results.failures.json").read_text(
            encoding="utf-8"
        )
    )

    assert {
        case["code"] for case in fixture["cases"]
    } == release_verifier._SAFE_PRODUCT_ERROR_CODES


@pytest.mark.parametrize(
    ("frame", "diagnostic"),
    [
        (
            b'{"jsonrpc":"2.0","method":"event","params":{"value":NaN}}\n',
            "frame is invalid",
        ),
        (
            b'{"jsonrpc":"2.0","id":true,"result":{"ok":true,"value":{}}}\n',
            "response is invalid",
        ),
        (b"x" * (release_verifier._MAX_PROTOCOL_FRAME_BYTES + 2), "frame is invalid"),
        (None, "closed early"),
    ],
    ids=("non-finite-json", "boolean-id", "oversized-frame", "early-eof"),
)
def test_protocol_smoke_rejects_invalid_or_incomplete_frames(
    frame: bytes | None,
    diagnostic: str,
) -> None:
    frames: queue.Queue[bytes | None] = queue.Queue()
    frames.put(frame)

    with pytest.raises(BundleVerificationError, match=diagnostic):
        release_verifier._protocol_response(frames, identifier=1)


def test_protocol_smoke_timeout_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release_verifier, "_PROTOCOL_RESPONSE_TIMEOUT_SECONDS", 0.01)

    with pytest.raises(BundleVerificationError, match="timed out"):
        release_verifier._protocol_response(queue.Queue(), identifier=1)


def test_protocol_smoke_frame_queue_is_bounded() -> None:
    frames: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
    overflow = threading.Event()

    release_verifier._pump_protocol_frames(
        io.BytesIO(b"{}\n{}\n{}\n"),
        frames,
        overflow,
    )

    assert frames.qsize() == 2
    assert overflow.is_set()
    with pytest.raises(BundleVerificationError, match="too many unsolicited frames"):
        release_verifier._protocol_response(
            frames,
            identifier=1,
            overflow=overflow,
        )


def test_protocol_smoke_end_marker_does_not_consume_frame_budget() -> None:
    frames: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
    overflow = threading.Event()

    release_verifier._pump_protocol_frames(
        io.BytesIO(b"{}\n{}\n"),
        frames,
        overflow,
    )

    assert frames.qsize() == 2
    assert not overflow.is_set()


@pytest.mark.parametrize(
    "relative",
    ["debug.js.map", "tests/leak.js", "__pycache__/leak.pyc", ".env"],
)
def test_bundle_rejects_nonproduction_tui_files(
    tmp_path: Path,
    relative: str,
) -> None:
    _fixture(tmp_path)
    forbidden = tmp_path / "tui" / "dist" / relative
    forbidden.parent.mkdir(parents=True, exist_ok=True)
    forbidden.write_text("forbidden", encoding="utf-8")

    with pytest.raises(BundleError, match="forbidden"):
        assemble_bundle(tmp_path, "1.0.0")


def test_release_checksums_cover_and_verify_every_published_asset(
    tmp_path: Path,
) -> None:
    _fixture(tmp_path)
    result = assemble_bundle(tmp_path, "1.0.0")

    observed = {
        line.split("  ", maxsplit=1)[1]
        for line in result.checksums.read_text(encoding="ascii").splitlines()
    }
    assert observed == {"awesome-1.0.0.zip", "install.ps1", "install.sh"}
    verify_release_assets(result.archive.parent, "1.0.0")

    (result.archive.parent / "install.sh").write_bytes(b"tampered installer\n")
    with pytest.raises(BundleVerificationError, match="checksum"):
        verify_release_assets(result.archive.parent, "1.0.0")


@pytest.mark.parametrize("mutation", ["incomplete_manifest", "extra_asset"])
def test_release_checksum_contract_rejects_incomplete_or_ambiguous_inventory(
    tmp_path: Path,
    mutation: str,
) -> None:
    _fixture(tmp_path)
    result = assemble_bundle(tmp_path, "1.0.0")
    release = result.archive.parent
    if mutation == "incomplete_manifest":
        digest = hashlib.sha256(result.archive.read_bytes()).hexdigest()
        result.checksums.write_bytes(
            f"{digest}  {result.archive.name}\n".encode("ascii")
        )
    else:
        (release / "unexpected.txt").write_text("unexpected\n", encoding="utf-8")

    with pytest.raises(BundleVerificationError, match=r"(inventory|incomplete)"):
        verify_release_assets(release, "1.0.0")


def test_bundle_is_deterministic_and_has_exact_members(tmp_path: Path) -> None:
    _fixture(tmp_path)

    first = assemble_bundle(tmp_path, "1.0.0")
    first_bytes = first.archive.read_bytes()
    first_sums = first.checksums.read_text(encoding="utf-8")
    second = assemble_bundle(tmp_path, "1.0.0")

    assert second.archive.name == "awesome-1.0.0.zip"
    assert second.archive.read_bytes() == first_bytes
    assert second.checksums.read_text(encoding="utf-8") == first_sums
    assert [line.split("  ", maxsplit=1)[1] for line in first_sums.splitlines()] == [
        "awesome-1.0.0.zip",
        "install.ps1",
        "install.sh",
    ]
    assert {path.name for path in second.archive.parent.iterdir()} == {
        "install.sh",
        "install.ps1",
        "awesome-1.0.0.zip",
        "SHA256SUMS",
    }
    assert (second.archive.parent / "install.sh").read_bytes() == (
        tmp_path / "install.sh"
    ).read_bytes()
    assert (second.archive.parent / "install.ps1").read_bytes() == (
        tmp_path / "install.ps1"
    ).read_bytes()

    with ZipFile(second.archive) as archive:
        assert archive.namelist() == [
            "awesome-1.0.0/LICENSE",
            "awesome-1.0.0/VERSION",
            "awesome-1.0.0/compatibility.json",
            "awesome-1.0.0/core/awesome_agent-1.0.0-py3-none-any.whl",
            "awesome-1.0.0/core/requirements.lock",
            "awesome-1.0.0/tui/LICENSE",
            "awesome-1.0.0/tui/dist/cli/index.js",
            "awesome-1.0.0/tui/dist/cli/install-probe.js",
            "awesome-1.0.0/tui/package-lock.json",
            "awesome-1.0.0/tui/package.json",
        ]
        assert archive.read("awesome-1.0.0/LICENSE") == MIT_LICENSE
        assert archive.read("awesome-1.0.0/tui/LICENSE") == MIT_LICENSE
        assert archive.read("awesome-1.0.0/compatibility.json") == (
            render_release_compatibility(tmp_path, "1.0.0")
        )
        assert {entry.date_time for entry in archive.infolist()} == {
            (1980, 1, 1, 0, 0, 0)
        }
        wheel_name = "awesome-1.0.0/core/awesome_agent-1.0.0-py3-none-any.whl"
        with archive.open(wheel_name) as wheel_stream:
            assert wheel_stream.read(2) == b"PK"
        constraints = archive.read("awesome-1.0.0/core/requirements.lock")
        assert b"langgraph==1.2.6" in constraints
        assert b"--hash=sha256:" in constraints


def test_release_build_commands_share_the_exact_commit_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fixture(tmp_path)
    environments: list[dict[str, str]] = []
    monkeypatch.setattr(
        release_builder,
        "source_date_epoch",
        lambda _: "1700000000",
    )
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1")

    def record_command(
        _: Path,
        *command: str,
        environment: dict[str, str] | None = None,
    ) -> None:
        del command
        assert environment is not None
        environments.append(environment)

    monkeypatch.setattr(release_builder, "_run", record_command)

    release_builder.build_bundle(tmp_path)

    assert len(environments) == 5
    assert {environment["SOURCE_DATE_EPOCH"] for environment in environments} == {
        "1700000000"
    }


def test_release_source_date_epoch_is_the_head_commit_time() -> None:
    expected = subprocess.run(
        ["git", "show", "-s", "--format=%ct", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    assert release_builder.source_date_epoch(ROOT) == expected


@pytest.mark.parametrize(
    ("return_code", "output"),
    [(1, "1700000000\n"), (0, ""), (0, "-1\n"), (0, "not-a-time\n")],
    ids=("git-failure", "empty", "negative", "malformed"),
)
def test_release_source_date_epoch_fails_closed_on_invalid_git_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    return_code: int,
    output: str,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=return_code,
            stdout=output,
        ),
    )

    with pytest.raises(BundleError, match="commit timestamp is unavailable"):
        release_builder.source_date_epoch(tmp_path)


def test_release_source_date_epoch_fails_closed_when_git_cannot_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise OSError("git unavailable")

    monkeypatch.setattr(subprocess, "run", fail)

    with pytest.raises(BundleError, match="commit timestamp is unavailable"):
        release_builder.source_date_epoch(tmp_path)


def test_hatch_wheel_is_byte_reproducible_for_one_source_date_epoch(
    tmp_path: Path,
) -> None:
    environment = os.environ.copy()

    def build(label: str, epoch: str) -> bytes:
        output = tmp_path / label
        environment["SOURCE_DATE_EPOCH"] = epoch
        subprocess.run(
            [
                "uv",
                "build",
                "--wheel",
                "--no-build-isolation",
                "--out-dir",
                str(output),
            ],
            cwd=ROOT,
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        )
        wheel = tuple(output.glob("*.whl"))
        assert len(wheel) == 1
        return wheel[0].read_bytes()

    first = build("first", "1700000000")
    second = build("second", "1700000000")
    different_epoch = build("different", "1700003600")

    assert second == first
    assert different_epoch != first


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("install.sh", '#!/bin/sh\nVERSION="9.9.9"\n'),
        ("install.ps1", '$Version = "9.9.9"\n'),
    ],
)
def test_bundle_rejects_installer_version_drift(
    tmp_path: Path,
    name: str,
    content: str,
) -> None:
    _fixture(tmp_path)
    (tmp_path / name).write_text(content, encoding="utf-8")

    with pytest.raises(BundleError, match="installer version"):
        assemble_bundle(tmp_path, "1.0.0")


def test_release_storage_contract_uses_schema_seven_migration_floor(
    tmp_path: Path,
) -> None:
    contract_root = tmp_path / "storage-contract"
    verify_storage_contract(
        application_storage,
        application_migrations,
        awesome_paths_module,
        contract_root,
        expected_schema_floor=7,
        expected_schema_current=8,
    )

    shutil.rmtree(contract_root)
    assert not contract_root.exists()


def test_release_storage_contract_accepts_resolved_contract_root(
    tmp_path: Path,
) -> None:
    alias_anchor = tmp_path / "alias-anchor"
    alias_anchor.mkdir()
    contract_root = alias_anchor / ".." / "storage-contract"

    verify_storage_contract(
        application_storage,
        application_migrations,
        awesome_paths_module,
        contract_root,
        expected_schema_floor=7,
        expected_schema_current=8,
    )

    assert contract_root != contract_root.resolve()
    shutil.rmtree(contract_root)
    assert not contract_root.exists()


@pytest.mark.parametrize("failure", ["wrong-path", "missing-file"])
def test_release_storage_contract_rejects_invalid_backup_identity(
    tmp_path: Path,
    failure: str,
) -> None:
    alias_anchor = tmp_path / "alias-anchor"
    alias_anchor.mkdir()
    contract_root = alias_anchor / ".." / "storage-contract"

    def invalid_backup(
        connection: sqlite3.Connection,
        database_path: Path,
        *,
        registry: application_storage.ApplicationMigrationRegistry = (
            application_storage.APPLICATION_MIGRATIONS
        ),
    ) -> Path:
        backup = application_migrations.migrate_application_database(
            connection,
            database_path,
            registry=registry,
        )
        assert backup is not None
        if failure == "missing-file":
            backup.unlink()
            return backup
        return database_path.with_name("application.db.pre-migration.bak")

    migrations_module = cast(
        ModuleType,
        SimpleNamespace(migrate_application_database=invalid_backup),
    )

    with pytest.raises(
        release_storage_contract.StorageContractError,
        match="schema migration backup is invalid",
    ):
        verify_storage_contract(
            application_storage,
            migrations_module,
            awesome_paths_module,
            contract_root,
            expected_schema_floor=7,
            expected_schema_current=8,
        )


def test_release_storage_contract_rejects_manifest_schema_drift(
    tmp_path: Path,
) -> None:
    with pytest.raises(
        release_storage_contract.StorageContractError,
        match="schema probe",
    ):
        verify_storage_contract(
            application_storage,
            application_migrations,
            awesome_paths_module,
            tmp_path / "storage-contract",
            expected_schema_floor=7,
            expected_schema_current=9,
        )
