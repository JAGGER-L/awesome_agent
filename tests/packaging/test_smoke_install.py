from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from scripts.release import smoke_install as smoke
from scripts.release.build_bundle import read_version
from scripts.release.verify_bundle import BundleVerificationError

VERSION = read_version(smoke.ROOT)
BUNDLE = f"awesome-{VERSION}.zip"


def _write_checksums(release: Path) -> None:
    content = "".join(
        f"{hashlib.sha256((release / name).read_bytes()).hexdigest()}  {name}\n"
        for name in ("install.sh", "install.ps1", BUNDLE)
    )
    (release / "SHA256SUMS").write_bytes(content.encode("ascii"))


@pytest.fixture
def release(tmp_path: Path) -> Path:
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / BUNDLE).write_bytes(b"bundle")
    for name in ("install.ps1", "install.sh"):
        (assets / name).write_bytes((smoke.ROOT / name).read_bytes())
    _write_checksums(assets)
    return assets


def test_rejects_invalid_assets_before_serving(
    release: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(smoke, "_serve", lambda _: pytest.fail("unexpected server"))
    (release / BUNDLE).write_bytes(b"changed")
    with pytest.raises(BundleVerificationError):
        smoke.smoke_install(release)
    installer = "install.ps1" if sys.platform == "win32" else "install.sh"
    (release / installer).write_bytes(b"unexpected installer")
    _write_checksums(release)
    with pytest.raises(smoke.SmokeError, match="reviewed source"):
        smoke.smoke_install(release)


@pytest.mark.parametrize(
    "fault",
    ["", "install", "profile", "path", "launcher", "version", "trust"],
)
def test_isolation_and_cleanup(
    release: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-not-be-forwarded")
    monkeypatch.setenv("AWESOME_INSTALL_ROOT", str(release))
    monkeypatch.setenv("NPM_TOKEN", "must-not-be-forwarded")
    steps: list[str] = []
    roots: list[Path] = []

    @contextmanager
    def serve(bundle: Path) -> Iterator[str]:
        assert bundle.read_bytes() == b"bundle"
        assert bundle.parent != release
        roots.append(bundle.parent.parent)
        try:
            yield "http://127.0.0.1:7890"
        finally:
            steps.append("stopped")

    def run(
        step: str, args: list[str], env: dict[str, str], cwd: Path, timeout: int
    ) -> bytes:
        root = roots[0]
        assert 0 < timeout <= 1200
        assert cwd == root / "workspace"
        assert Path(env["HOME"]) == root / "home"
        assert Path(env["AWESOME_HOME"]) == root / "home/.awesome"
        assert not {"DEEPSEEK_API_KEY", "NPM_TOKEN", "PYTHONPATH"} & env.keys()
        steps.append(step)
        if step == "candidate installation":
            assert Path(args[-1]).parent == root / "assets"
            assert env["AWESOME_INSTALL_CANDIDATE"] == "1"
            assert (
                env["AWESOME_INSTALL_CANDIDATE_ASSET_BASE"] == "http://127.0.0.1:7890"
            )
            assert env["AWESOME_INSTALL_UPDATE_PATH"] == "0"
            assert Path(env["AWESOME_INSTALL_ROOT"]) == root / "install"
            if fault == "install":
                raise smoke.SmokeError("download failed")
            if fault == "profile":
                (root / "home/.profile").touch()
            if fault != "launcher":
                folder = root / "install/bin"
                folder.mkdir(parents=True)
                (folder / "awesome.cmd").touch()
                (folder / "awesome").touch()
            return b""
        assert "stopped" in steps
        assert not any(key.startswith("AWESOME_INSTALL_") for key in env)
        if args[-1] == "--version":
            return b"0" if fault == "version" else VERSION.encode()
        assert args[-2:] == ["trust", "status"]
        return b"Trusted" if fault == "trust" else b"Not trusted /test"

    path_snapshot = iter(["original", "changed" if fault == "path" else "original"])
    monkeypatch.setattr(smoke, "_user_path", lambda: next(path_snapshot))
    monkeypatch.setattr(smoke, "_serve", serve)
    monkeypatch.setattr(smoke, "_run", run)
    if fault:
        with pytest.raises(smoke.SmokeError):
            smoke.smoke_install(release)
    else:
        assert smoke.smoke_install(release) == VERSION
        assert steps == [
            "candidate installation",
            "stopped",
            "installed version",
            "workspace trust",
        ]
    assert steps.count("stopped") == 1
    assert not roots[0].exists()
    assert (release / BUNDLE).read_bytes() == b"bundle"
