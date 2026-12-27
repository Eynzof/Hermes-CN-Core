"""One switch for every built-in skill. [CN-fork] P-150

``skills.disabled`` stays the only list the rest of Hermes reads. ``skills.bundled_off_restore`` records that the
switch is off: null = not off; a list = off, holding the built-ins that were already disabled by hand, which
"restore" puts back. ``tools.skills_sync`` calls :func:`keep_new_bundled_off` so a built-in that an update adds or
renames arrives disabled while the switch is off; one the user re-enabled by hand meanwhile is left alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

RESTORE_KEY = "bundled_off_restore"
ACTIONS = ("off", "restore", "on", "enable", "disable")


def _restore_names(config: dict) -> set[str] | None:
    """What "restore" goes back to, or None while the switch is not off."""
    from hermes_cli.skills_config import _normalize_skill_names
    skills = config.get("skills")
    raw = skills.get(RESTORE_KEY) if isinstance(skills, dict) else None
    return None if raw is None else _normalize_skill_names(raw)


def _bundled_names() -> set[str]:
    """Built-ins present in this profile (essential ones included)."""
    from tools.skill_usage import _read_bundled_names, read_suppressed_names
    return _read_bundled_names() - read_suppressed_names()


def switch_status(config: dict) -> dict[str, Any]:
    from agent.skill_utils import REQUIRED_BUNDLED_SKILLS
    from hermes_cli.skills_config import get_disabled_skills
    bundled, restore = _bundled_names(), _restore_names(config)
    return {
        "off": restore is not None,
        "total": len(bundled),
        "enabled": len(bundled - get_disabled_skills(config)),
        "restore_disabled": sorted(((restore or set()) & bundled) - REQUIRED_BUNDLED_SKILLS),
        "essential": sorted(REQUIRED_BUNDLED_SKILLS & bundled),
    }


def apply_switch(config: dict, action: str, names: Iterable[str] = ()) -> dict[str, Any]:
    """Run *action* and save the config once. ``enable`` / ``disable`` act on *names* (one category), which must
    all be built-ins: this route never touches the user's own skills. Required core skills are always skipped
    when disabling. Raises ``ValueError`` otherwise."""
    from agent.skill_utils import REQUIRED_BUNDLED_SKILLS
    from hermes_cli.skills_config import get_disabled_skills, save_disabled_skills
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    bundled, disabled, restore = _bundled_names(), get_disabled_skills(config), _restore_names(config)
    chosen = set(names)
    if action in ("enable", "disable"):
        if not chosen:
            raise ValueError("names is required")
        if unknown := sorted(chosen - bundled):
            raise ValueError(f"not built-in skills: {', '.join(unknown)}")
        disabled = disabled | (chosen - REQUIRED_BUNDLED_SKILLS) if action == "disable" else disabled - chosen
    elif action == "off":
        # Pressing it again keeps the first snapshot: the current list is mostly this switch's own work.
        restore = ((disabled & bundled) if restore is None else restore) - REQUIRED_BUNDLED_SKILLS
        disabled = (disabled | bundled) - REQUIRED_BUNDLED_SKILLS
    elif action == "restore":
        if restore is None:
            raise ValueError("nothing to restore")
        disabled, restore = (disabled - bundled) | ((restore & bundled) - REQUIRED_BUNDLED_SKILLS), None
    else:
        disabled, restore = disabled - bundled, None
    skills = config.get("skills")
    if not isinstance(skills, dict):
        skills = config["skills"] = {}
    skills[RESTORE_KEY] = None if restore is None else sorted(restore)
    save_disabled_skills(config, disabled)
    return switch_status(config)


def keep_new_bundled_off(new_names: Iterable[str]) -> list[str]:
    """Disable the built-ins a sync just added, when the switch is off; the names it disabled."""
    from agent.skill_utils import is_required_skill
    from hermes_cli.config import load_config
    from hermes_cli.config_backend import CONFIG_MUTATION_LOCK
    from hermes_cli.skills_config import get_disabled_skills, save_disabled_skills
    names = {name for name in new_names if not is_required_skill(name)}
    if not names:
        return []
    with CONFIG_MUTATION_LOCK:
        config = load_config()
        if _restore_names(config) is None:
            return []
        before = get_disabled_skills(config)
        save_disabled_skills(config, before | names)
        return sorted(get_disabled_skills(config) - before)
