"""Canonical Skill names for config, manifests, dispatch and snapshots."""

import re

SKILL_NAME_PATTERN = r"^[a-z][a-z0-9-]{0,63}$"


def is_skill_name(value: str) -> bool:
    return re.fullmatch(SKILL_NAME_PATTERN, value) is not None
