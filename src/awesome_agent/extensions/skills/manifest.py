from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from yaml.events import (
    AliasEvent,
    CollectionEndEvent,
    CollectionStartEvent,
    ScalarEvent,
)
from yaml.nodes import MappingNode

from awesome_agent.extensions.skills.models import SkillDescriptor, SkillSource

_MAX_YAML_DEPTH = 64
_MAX_YAML_NODES = 4_096
_MAX_YAML_ALIASES = 64
_ALLOWED_FIELDS = frozenset(
    {
        "name",
        "description",
        "allowed-tools",
        "license",
        "compatibility",
        "metadata",
    }
)


class SkillFieldError(ValueError):
    """A manifest needs an explicit text field or an unambiguous mapping."""

    def __init__(self) -> None:
        super().__init__(
            "Check SKILL.md. Use unique string keys and quote text that YAML "
            "treats as a number, boolean or null, including allowed-tools items."
        )


class _ManifestLoader(yaml.SafeLoader):
    pass


def _string_mapping(
    loader: _ManifestLoader, node: MappingNode, deep: bool = False
) -> dict[str, Any]:
    loader.flatten_mapping(node)
    result: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in result:
            raise SkillFieldError
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_ManifestLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _string_mapping
)


def decode_skill_manifest(data: bytes) -> str:
    if b"\x00" in data:
        raise ValueError("Binary Skill manifests are not supported")
    return (
        data.decode("utf-8", errors="strict").replace("\r\n", "\n").replace("\r", "\n")
    )


def parse_skill_manifest(
    text: str,
    *,
    source: SkillSource,
    root_path: Path,
    expected_name: str | None,
) -> SkillDescriptor:
    metadata = _frontmatter(text)
    unknown = metadata.keys() - _ALLOWED_FIELDS
    if unknown:
        raise ValueError(f"Unsupported Skill fields: {sorted(unknown)}")
    for field in ("name", "description", "license", "compatibility"):
        if field in metadata and not isinstance(metadata[field], str):
            raise SkillFieldError
    name = metadata.get("name", "")
    if expected_name is not None and name != expected_name:
        raise ValueError("Skill name must match its directory")
    allowed = metadata.get("allowed-tools", [])
    allowed_tools: tuple[str, ...]
    if isinstance(allowed, str):
        allowed_tools = (allowed,)
    elif isinstance(allowed, list) and all(isinstance(item, str) for item in allowed):
        allowed_tools = tuple(allowed)
    else:
        raise SkillFieldError
    raw_metadata = metadata.get("metadata", {})
    if not isinstance(raw_metadata, dict):
        raise ValueError("metadata must be a mapping")
    return SkillDescriptor(
        name=name,
        description=metadata.get("description", ""),
        source=source,
        root=root_path,
        license=metadata.get("license"),
        compatibility=metadata.get("compatibility"),
        metadata=raw_metadata,
        allowed_tools=allowed_tools,
    )


def _frontmatter(text: str) -> dict[str, Any]:
    if not text.startswith("---\n"):
        raise ValueError("SKILL.md requires YAML frontmatter")
    parts = text.split("---", 2)
    if len(parts) != 3:
        raise ValueError("SKILL.md frontmatter is incomplete")
    source = parts[1]
    try:
        _validate_yaml_events(source)
        parsed = yaml.load(source, Loader=_ManifestLoader)
        _validate_yaml_value(parsed)
    except (RecursionError, yaml.YAMLError) as error:
        raise ValueError("Skill frontmatter is not bounded valid YAML") from error
    if not isinstance(parsed, dict):
        raise ValueError("Skill frontmatter must be a mapping")
    return parsed


def _validate_yaml_events(source: str) -> None:
    depth = 0
    nodes = 0
    aliases = 0
    for event in yaml.parse(source, Loader=yaml.SafeLoader):
        if isinstance(event, CollectionStartEvent):
            depth += 1
            nodes += 1
            if depth > _MAX_YAML_DEPTH:
                raise ValueError("Skill frontmatter exceeds the YAML depth limit")
        elif isinstance(event, CollectionEndEvent):
            depth -= 1
        elif isinstance(event, ScalarEvent):
            nodes += 1
        elif isinstance(event, AliasEvent):
            aliases += 1
            nodes += 1
            if aliases > _MAX_YAML_ALIASES:
                raise ValueError("Skill frontmatter exceeds the YAML alias limit")
        if nodes > _MAX_YAML_NODES:
            raise ValueError("Skill frontmatter exceeds the YAML node limit")
    if depth != 0:
        raise ValueError("Skill frontmatter has unbalanced YAML collections")


def _validate_yaml_value(value: object) -> None:
    nodes = 0
    active: set[int] = set()

    def walk(current: object, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_YAML_NODES:
            raise ValueError("Skill frontmatter exceeds the YAML node limit")
        if depth > _MAX_YAML_DEPTH:
            raise ValueError("Skill frontmatter exceeds the YAML depth limit")
        if isinstance(current, dict):
            identity = id(current)
            if identity in active:
                raise ValueError("Skill frontmatter contains a recursive YAML alias")
            active.add(identity)
            try:
                for key, item in current.items():
                    walk(key, depth + 1)
                    walk(item, depth + 1)
            finally:
                active.remove(identity)
        elif isinstance(current, (list, set, tuple)):
            identity = id(current)
            if identity in active:
                raise ValueError("Skill frontmatter contains a recursive YAML alias")
            active.add(identity)
            try:
                for item in current:
                    walk(item, depth + 1)
            finally:
                active.remove(identity)

    walk(value, 0)
