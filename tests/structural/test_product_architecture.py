from __future__ import annotations

import ast
import json
import re
import tomllib
from importlib.metadata import version as distribution_version
from pathlib import Path

from pytest import MonkeyPatch

import awesome_agent
from awesome_agent.application.commands import COMMAND_OWNERS, CommandName
from awesome_agent.application.contracts import (
    PROTOCOL_VERSION as APPLICATION_PROTOCOL_VERSION,
)
from awesome_agent.contract_versions import (
    APPLICATION_SCHEMA_CURRENT,
    PROTOCOL_VERSION,
)
from awesome_agent.protocol import PROTOCOL_VERSION as EXPORTED_PROTOCOL_VERSION
from awesome_agent.storage import APPLICATION_SCHEMA_VERSION
from awesome_agent.version import PRODUCT_VERSION

ROOT = Path("src/awesome_agent")
TUI_ROOT = Path("tui")
REPOSITORY_ROOT = Path(".")
CURRENT_PACKAGES = {
    "agent",
    "application",
    "config",
    "context",
    "conversation",
    "core",
    "development",
    "extensions",
    "memory",
    "modeling",
    "protocol",
    "providers",
    "safety",
    "storage",
    "web",
}
EXPECTED_DIRECT_DEPENDENCIES = {
    "jsonschema",
    "httpx",
    "langgraph",
    "langgraph-checkpoint-sqlite",
    "mcp",
    "openai",
    "pydantic",
    "python-dotenv",
    "pyyaml",
}
CURRENT_COMMANDS = {
    "auth",
    "compact",
    "config",
    "context",
    "copy",
    "diff",
    "doctor",
    "export",
    "fork",
    "help",
    "mcp",
    "memory",
    "model",
    "new",
    "permissions",
    "quit",
    "redo",
    "rename",
    "resume",
    "retry",
    "search",
    "skills",
    "status",
    "theme",
    "thinking",
    "tools",
    "undo",
    "usage",
    "workspace",
    "web",
}
SUPERSEDED_PRODUCT_PACKAGES = {
    "api",
    "artifacts",
    "persistence",
    "runtime",
    "sandbox",
    "surfaces",
    "tui",
    "worker",
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    result: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            result.add(node.module)
    return result


def _from_imports(path: Path, module: str) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == module
        for alias in node.names
    }


def test_product_entrypoints_are_python_host_and_ink_cli() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    package = json.loads((TUI_ROOT / "package.json").read_text(encoding="utf-8"))

    assert project["project"]["scripts"] == {
        "awesome-core": "awesome_agent.protocol.stdio:main",
        "awesome-dev": "awesome_agent.development.launcher:main",
    }
    assert package["bin"] == {"awesome": "dist/cli/index.js"}
    assert (ROOT / "protocol" / "stdio.py").is_file()
    assert (TUI_ROOT / "src" / "cli" / "index.ts").is_file()


def test_superseded_product_packages_cannot_reappear() -> None:
    present = {
        path.name
        for path in ROOT.iterdir()
        if path.is_dir() and not path.name.startswith("__")
    }

    assert present == CURRENT_PACKAGES
    assert present.isdisjoint(SUPERSEDED_PRODUCT_PACKAGES)


def test_langgraph_compilation_belongs_to_agent_graph() -> None:
    current_source = tuple(
        path for package in CURRENT_PACKAGES for path in (ROOT / package).rglob("*.py")
    )
    state_graph_importers = {
        path.relative_to(ROOT).as_posix()
        for path in current_source
        if any(
            imported == "langgraph.graph" or imported.startswith("langgraph.graph.")
            for imported in _imports(path)
        )
    }
    compile_graph_mentions = {
        path.relative_to(ROOT).as_posix()
        for path in current_source
        if "compile_agent_graph" in path.read_text(encoding="utf-8")
    }

    assert state_graph_importers == {"agent/graph.py"}
    assert compile_graph_mentions == {
        "agent/__init__.py",
        "agent/graph.py",
        "application/composition.py",
    }


def test_direct_dependencies_match_current_production_contracts() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    dependencies = {
        re.split(r"[<>=!~\[]", value, maxsplit=1)[0].casefold()
        for value in project["project"]["dependencies"]
    }

    assert dependencies == EXPECTED_DIRECT_DEPENDENCIES
    assert set(project["project"]["optional-dependencies"]) == {"memory"}
    assert project["project"]["optional-dependencies"]["memory"] == ["mem0ai>=2.0.7,<3"]


def test_external_adapters_are_wired_at_composition() -> None:
    provider_importers = {
        path.name
        for path in (ROOT / "application").glob("*.py")
        if any(
            imported == "awesome_agent.providers"
            or imported.startswith("awesome_agent.providers.")
            for imported in _imports(path)
        )
    }

    assert provider_importers == {"composition.py"}


def test_command_inventory_is_current() -> None:
    assert set(COMMAND_OWNERS) == set(CommandName)
    assert {name.value for name in CommandName} == CURRENT_COMMANDS


def test_product_version_has_one_manual_source(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("AWESOME_VERSION", "9.9.9")
    expected = (REPOSITORY_ROOT / "VERSION").read_text(encoding="utf-8")

    assert expected == "1.4.0\n"
    assert distribution_version("awesome-agent") == "1.4.0"
    assert PRODUCT_VERSION == "1.4.0"
    assert awesome_agent.__version__ == PRODUCT_VERSION

    project = tomllib.loads(
        (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert project["project"]["dynamic"] == ["version"]
    assert "version" not in project["project"]
    assert project["tool"]["hatch"]["version"]["path"] == "VERSION"
    cache_keys = project["tool"]["uv"]["cache-keys"]
    assert {"file": "pyproject.toml"} in cache_keys
    assert {"file": "VERSION"} in cache_keys

    package = json.loads((TUI_ROOT / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((TUI_ROOT / "package-lock.json").read_text(encoding="utf-8"))
    assert package["version"] == "1.4.0"
    assert lock["version"] == "1.4.0"
    assert lock["packages"][""]["version"] == "1.4.0"
    assert (TUI_ROOT / "src" / "version.ts").read_text(encoding="utf-8") == (
        'export const PRODUCT_VERSION = "1.4.0" as const;\n'
    )


def test_protocol_version_has_one_catalog_and_generated_bindings() -> None:
    catalog = json.loads(
        (REPOSITORY_ROOT / "contract-versions.json").read_text(encoding="utf-8")
    )
    assert catalog["schema"] == "awesome.contract-versions"
    assert catalog["version"] == 1
    assert "product" not in catalog
    assert catalog["protocol"] == {"version": 5}
    assert (
        PROTOCOL_VERSION
        == APPLICATION_PROTOCOL_VERSION
        == EXPORTED_PROTOCOL_VERSION
        == catalog["protocol"]["version"]
    )

    owners = {
        path.relative_to(ROOT).as_posix()
        for path in ROOT.rglob("*.py")
        if any(
            (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "PROTOCOL_VERSION"
            )
            or (
                isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "PROTOCOL_VERSION"
                    for target in node.targets
                )
            )
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }
    assert owners == {"contract_versions.py"}

    assert "PROTOCOL_VERSION" in _from_imports(
        ROOT / "application" / "contracts.py",
        "awesome_agent.contract_versions",
    )

    application_contract = "awesome_agent.application.contracts"
    for consumer in (
        ROOT / "application" / "composition.py",
        ROOT / "protocol" / "jsonrpc.py",
        REPOSITORY_ROOT / "scripts" / "generate_protocol_fixtures.py",
    ):
        assert "PROTOCOL_VERSION" in _from_imports(consumer, application_contract)

    python_consumers = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (
            ROOT / "application" / "composition.py",
            ROOT / "protocol" / "jsonrpc.py",
            REPOSITORY_ROOT / "scripts" / "generate_protocol_fixtures.py",
        )
    )
    assert (
        re.search(
            r'(?:protocol_version\s*=\s*5|["\']protocol_version["\']\s*:\s*5)',
            python_consumers,
        )
        is None
    )

    tui_protocol_version = TUI_ROOT / "src" / "protocol" / "version.ts"
    assert tui_protocol_version.read_text(encoding="utf-8") == (
        'export { PROTOCOL_VERSION } from "../contract-versions.js";\n'
    )
    tui_contracts = (TUI_ROOT / "src" / "contract-versions.ts").read_text(
        encoding="utf-8"
    )
    assert "export const PROTOCOL_VERSION = 5 as const;" in tui_contracts
    methods = (TUI_ROOT / "src" / "protocol" / "methods.ts").read_text(encoding="utf-8")
    startup = (TUI_ROOT / "src" / "surface" / "startup.ts").read_text(encoding="utf-8")
    assert methods.count("z.literal(PROTOCOL_VERSION)") == 2
    assert "protocol_version: PROTOCOL_VERSION" in startup
    tui_production = "\n".join(
        path.read_text(encoding="utf-8") for path in (TUI_ROOT / "src").rglob("*.ts")
    )
    assert re.search(r"\bprotocol_version\s*:\s*5\b", tui_production) is None


def test_application_schema_identity_is_independent_from_product_version() -> None:
    schema_owners = (
        ROOT / "storage" / "compatibility.py",
        ROOT / "storage" / "migrations.py",
    )

    assert APPLICATION_SCHEMA_VERSION == APPLICATION_SCHEMA_CURRENT == 8
    for owner in schema_owners:
        assert not any(
            imported == "awesome_agent.version"
            or imported.startswith("awesome_agent.version.")
            for imported in _imports(owner)
        )


def test_tui_is_one_minimal_node_22_package() -> None:
    package = json.loads((TUI_ROOT / "package.json").read_text(encoding="utf-8"))

    assert package["name"] == "@awesome-agent/tui"
    assert package["version"] == PRODUCT_VERSION
    assert package["type"] == "module"
    assert package["engines"] == {"node": ">=22.23.1"}
    assert package["bin"] == {"awesome": "dist/cli/index.js"}
    assert package["files"] == ["dist", "README.md", "LICENSE"]
    assert package["license"] == "MIT"
    assert (REPOSITORY_ROOT / "LICENSE").read_bytes() == (
        TUI_ROOT / "LICENSE"
    ).read_bytes()
    assert (TUI_ROOT / "package-lock.json").is_file()
    assert set(package["dependencies"]) == {
        "clipboardy",
        "ink",
        "marked",
        "react",
        "zod",
    }
    assert set(package["scripts"]) >= {
        "build",
        "format:check",
        "lint",
        "test",
        "typecheck",
    }


def test_tui_process_authority_is_confined_to_core_adapter() -> None:
    sources = tuple((TUI_ROOT / "src").rglob("*.ts")) + tuple(
        (TUI_ROOT / "src").rglob("*.tsx")
    )
    imports_by_path = {
        path: set(
            re.findall(
                r'\bfrom\s+["\']([^"\']+)["\']',
                path.read_text(encoding="utf-8"),
            )
        )
        for path in sources
    }
    node_importers = {
        path.relative_to(TUI_ROOT).as_posix(): {
            imported for imported in imports if imported.startswith("node:")
        }
        for path, imports in imports_by_path.items()
        if any(imported.startswith("node:") for imported in imports)
    }

    assert sources
    assert node_importers == {
        "src/cli/skills.ts": {"node:readline/promises"},
        "src/cli/runtime-checks.ts": {"node:fs", "node:path"},
        "src/core/process.ts": {"node:child_process", "node:path"},
        "src/preferences/paths.ts": {"node:os", "node:path"},
        "src/preferences/store.ts": {"node:fs/promises", "node:path"},
        "src/pending-input/model.ts": {"node:crypto"},
        "src/transcript/identity.ts": {"node:crypto"},
    }

    approved_node_imports = {
        imported for imports in node_importers.values() for imported in imports
    }
    allowed_external_imports = {
        "clipboardy",
        "ink",
        "marked",
        "react",
        "zod",
        *approved_node_imports,
    }
    external_imports = {
        imported
        for imports in imports_by_path.values()
        for imported in imports
        if not imported.startswith(".")
    }
    clipboard_importers = {
        path.relative_to(TUI_ROOT).as_posix()
        for path, imports in imports_by_path.items()
        if "clipboardy" in imports
    }

    assert external_imports <= allowed_external_imports
    assert clipboard_importers == {"src/adapters/clipboard.ts"}

    reducer_source = "\n".join(
        path.read_text(encoding="utf-8")
        for path in (TUI_ROOT / "src" / "state").glob("*.ts")
    )
    assert "node:" not in reducer_source
    assert "react" not in reducer_source.casefold()


def test_thread_transition_contract_has_one_projection_dependency_chain() -> None:
    projections = (TUI_ROOT / "src" / "protocol" / "product-projections.ts").read_text(
        encoding="utf-8"
    )
    commands = (TUI_ROOT / "src" / "protocol" / "commands.ts").read_text(
        encoding="utf-8"
    )
    transition = (TUI_ROOT / "src" / "app" / "use-thread-transition.ts").read_text(
        encoding="utf-8"
    )

    projection_imports = {
        match for match in re.findall(r'from ["\']([^"\']+)["\']', projections)
    }
    assert projection_imports == {
        "zod",
        "./base.js",
        "./identity.js",
        "./model-catalog.js",
    }
    assert "applicationStateSchema" in commands
    assert "threadReadResultSchema" in commands
    assert "threadTransitionSnapshotSchema" in commands
    assert 'type: "thread.replaced"' in transition
    assert "effects.resetCurrentFrame()" in transition


def test_change_presentation_has_no_legacy_wire_fields() -> None:
    forbidden = ("changed_paths", "reversibility", "workspace.changed")
    roots = (TUI_ROOT / "src", REPOSITORY_ROOT / "protocol" / "fixtures")
    files = (
        path
        for root in roots
        for pattern in ("*.ts", "*.tsx", "*.json")
        for path in root.rglob(pattern)
    )
    text = "\n".join(path.read_text(encoding="utf-8") for path in files)

    for token in forbidden:
        assert token not in text
