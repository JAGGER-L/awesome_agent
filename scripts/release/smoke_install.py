"""Exercise a verified release through the native installer on a supported host."""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.release.build_bundle import BundleError, read_version
from scripts.release.verify_bundle import BundleVerificationError, verify_release_assets

ROOT = Path(__file__).resolve().parents[2]


class SmokeError(RuntimeError):
    """A bounded diagnostic that never includes child output or private paths."""


@contextmanager
def _serve(bundle: Path) -> Iterator[str]:
    # Serve immutable bytes, never a directory, request-derived path or redirect.
    payloads = {
        "/" + path.name: path.read_bytes()
        for path in (bundle, bundle.with_name("SHA256SUMS"))
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = payloads.get(self.path)
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def _environment(root: Path) -> dict[str, str]:
    home = root / "home"
    home.mkdir()
    # Allowlist host plumbing only. Never forward API keys or package credentials.
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home),
        "APPDATA": str(home),
        "AWESOME_HOME": str(home / ".awesome"),
        "TEMP": str(root),
        "TMP": str(root),
        "TMPDIR": str(root),
        "UV_CACHE_DIR": str(root / "uv"),
        "UV_LINK_MODE": "copy",
        "UV_NO_CONFIG": "1",
        "UV_SYSTEM_CERTS": "true",
        "NPM_CONFIG_CACHE": str(root / "npm"),
        "NPM_CONFIG_USERCONFIG": str(home / ".npmrc"),
        "NPM_CONFIG_AUDIT": "false",
        "NPM_CONFIG_FUND": "false",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "NO_PROXY": "127.0.0.1",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
    }
    if sys.platform == "win32":
        system = Path(os.environ["SYSTEMROOT"])
        windows = system / "System32"
        env.update(
            SystemRoot=str(system),
            WINDIR=str(system),
            ComSpec=str(windows / "cmd.exe"),
            PATHEXT=".COM;.EXE;.BAT;.CMD",
            PATH=os.pathsep.join(
                map(
                    str, (windows, windows / "wbem", windows / "WindowsPowerShell/v1.0")
                )
            ),
        )
    return env


def _user_path() -> str | None:
    # A temporary HOME cannot redirect Windows user-level environment writes.
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                value, _ = winreg.QueryValueEx(key, "Path")
                return str(value)
        except FileNotFoundError:
            pass
    return None


def _run(
    step: str, args: list[str], env: dict[str, str], cwd: Path, timeout: int
) -> bytes:
    with subprocess.Popen(
        args,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=sys.platform != "win32",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
            if process.poll() is None:
                if sys.platform == "win32":
                    subprocess.run(
                        [
                            str(Path(env["SystemRoot"]) / "System32/taskkill.exe"),
                            "/PID",
                            str(process.pid),
                            "/T",
                            "/F",
                        ],
                        check=False,
                        capture_output=True,
                        timeout=15,
                    )
                else:
                    os.killpg(process.pid, signal.SIGKILL)
            raise SmokeError(f"{step} timed out or was interrupted") from error
        if process.returncode:
            # Avoid forwarding private paths or package-manager diagnostics.
            for detail in (
                "checksum",
                "isolated",
                "private Python",
                "private Core",
                "private TUI",
                "version check",
                "staged Core",
                "network",
                "timed out",
                "npm error",
                "failed to download",
                "curl:",
            ):
                if detail.lower().encode() in stderr.lower():
                    step = f"{step} ({detail})"
                    break
            raise SmokeError(f"{step} failed (exit {process.returncode})")
        return stdout.strip()


def _install(assets: Path, root: Path, version: str) -> None:
    windows = sys.platform == "win32"
    name = "install.ps1" if windows else "install.sh"
    installer = assets / name
    if installer.read_bytes() != (ROOT / name).read_bytes():
        raise SmokeError("installer differs from reviewed source")
    workspace = root / "workspace"
    workspace.mkdir()
    env = _environment(root)
    target = root / "install"
    if windows:
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if not shell:
            raise SmokeError("PowerShell is unavailable")
        command = [shell, "-NoProfile", "-NonInteractive", "-File", str(installer)]
    else:
        command = ["/bin/sh", str(installer)]
    with _serve(assets / f"awesome-{version}.zip") as base:
        candidate = dict(
            env,
            AWESOME_INSTALL_CANDIDATE="1",
            AWESOME_INSTALL_CANDIDATE_ASSET_BASE=base,
            AWESOME_INSTALL_ROOT=str(target),
            AWESOME_INSTALL_UPDATE_PATH="0",
        )
        original_path = _user_path()
        try:
            _run("candidate installation", command, candidate, workspace, 1200)
        finally:
            if _user_path() != original_path:
                raise SmokeError("Windows user PATH changed during installation")

    launcher = target / "bin" / ("awesome.cmd" if windows else "awesome")
    if not launcher.is_file() or not launcher.resolve().is_relative_to(target):
        raise SmokeError("installed launcher missing or outside installation")
    if any((root / "home" / p).exists() for p in (".profile", ".zprofile")):
        raise SmokeError("installer modified a shell profile")
    # Start a new process without the installer switches or development PATH.
    cli = [str(launcher)]
    if windows:
        env["PATH"] = str(launcher.parent) + os.pathsep + env["PATH"]
        cli = [env["ComSpec"], "/d", "/c", "awesome.cmd"]
    actual = _run("installed version", [*cli, "--version"], env, workspace, 60)
    if actual != version.encode("ascii"):
        raise SmokeError("installed version mismatch")
    status = _run("workspace trust", [*cli, "trust", "status"], env, workspace, 60)
    if not status.startswith(b"Not trusted "):
        raise SmokeError("unexpected initial trust state")


def smoke_install(release: Path) -> str:
    version = read_version(ROOT)
    verify_release_assets(release, version)
    with TemporaryDirectory(prefix="awesome-smoke-") as temporary:
        root = Path(temporary).resolve(strict=True)
        # Snapshot the four reviewed files before serving or executing anything.
        assets = root / "assets"
        assets.mkdir()
        for name in (
            "install.ps1",
            "install.sh",
            "SHA256SUMS",
            f"awesome-{version}.zip",
        ):
            shutil.copyfile(release / name, assets / name)
        verify_release_assets(assets, version)
        _install(assets, root, version)
    return version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    args = parser.parse_args()
    try:
        version = smoke_install(args.release)
    except (SmokeError, BundleVerificationError, BundleError) as error:
        print(f"Installation smoke failed: {error}", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError):
        print("Installation smoke failed during host I/O or cleanup.", file=sys.stderr)
        return 1
    print(f"Awesome {version}: isolated install, version and untrusted workspace OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
