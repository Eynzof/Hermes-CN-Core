"""Value checks for single config sections (voice, timezone, quoted containers), run by
``hermes_cli.config.validate_config_structure`` for doctor and the startup warnings."""

from dataclasses import dataclass
from typing import Any

from hermes_cli.config_issues import ConfigIssue


@dataclass
class FieldIssue(ConfigIssue):
    """Keep the CLI's detailed copy local when it contains a configuration value."""
    field_path: str
    public_message: str
    public_hint: str


def _field_issue(issues: list[ConfigIssue], path: str, severity: str, message: str, hint: str,
                 *, local_message: str | None = None, local_hint: str | None = None) -> None:
    issues.append(FieldIssue(severity, local_message or message, local_hint or hint, path, message, hint))


def validate_source_fields(doc: dict, issues: list[ConfigIssue]) -> None:
    """Check spelling and types that would otherwise disappear in normalization."""
    from hermes_cli.config import (
        _CUSTOM_PROVIDER_LIKE_FIELDS, _ENV_REF_RE, _KNOWN_CONTAINER_TYPES, cfg_get, resolve_turn_limit,
    )
    from hermes_cli.config_providers import _CAMEL_ALIASES

    # Custom top-level settings can intentionally supply environment values.
    for key, canonical in _CAMEL_ALIASES.items():
        if canonical in _CUSTOM_PROVIDER_LIKE_FIELDS and key in doc:
            _field_issue(issues, key, "warning", f"Root-level key '{key}' looks misplaced",
                         f"Use '{canonical}' under 'model' or in a 'custom_providers' entry")

    for key in ("provider", "base_url", "api_key", "api_mode", "default"):
        value = cfg_get(doc, "model", key)
        if value is None or isinstance(value, str) or (key == "default" and isinstance(value, dict)):
            continue  # model.default accepts a nested model specification
        path = f"model.{key}"
        _field_issue(issues, path, "error", f"{path} must be a string", "Use a YAML string for this field")

    reported = {i.field_path for i in issues if isinstance(i, FieldIssue)}
    for path, kind in _KNOWN_CONTAINER_TYPES.items():
        if "." not in path or path in reported:
            continue
        value = cfg_get(doc, *path.split("."))
        if value is None or (isinstance(value, str) and _ENV_REF_RE.fullmatch(value)):
            continue
        if not isinstance(value, list if kind == "list" else dict):
            _field_issue(issues, path, "error", f"{path} must be a {kind}", f"Use a YAML {kind} for this field")

    turns = cfg_get(doc, "agent", "max_turns")
    if turns is not None and not (isinstance(turns, str) and _ENV_REF_RE.fullmatch(turns)):
        try:
            valid = resolve_turn_limit(turns, default=0)
        except (ValueError, OverflowError):
            valid = 0
        if not valid:
            _field_issue(issues, "agent.max_turns", "error", "agent.max_turns is not a valid turn limit",
                         "Use an integer limit or null for unlimited turns")


def _validate_voice(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    voice_cfg = config.get("voice")
    if isinstance(voice_cfg, dict) and "auto_tts_mode" in voice_cfg:
        auto_tts_mode = voice_cfg.get("auto_tts_mode")
        normalized_mode = auto_tts_mode.strip().lower() if isinstance(auto_tts_mode, str) else None
        if normalized_mode not in {"all", "voice_only"}:
            message = "voice.auto_tts_mode must be 'all' or 'voice_only'"
            _field_issue(issues, "voice.auto_tts_mode", "error", message,
                         "Set voice.auto_tts_mode to all (audio with every reply) or "
                         "voice_only (audio only after voice input)", local_message=f"{message}, got {auto_tts_mode!r}")
    if not (isinstance(voice_cfg, dict) and "submit_mode" in voice_cfg):
        return
    submit_mode = voice_cfg.get("submit_mode")
    normalized = submit_mode.strip().lower() if isinstance(submit_mode, str) else None
    if normalized not in {"direct", "draft"}:
        message = "voice.submit_mode must be 'direct' or 'draft'"
        _field_issue(issues, "voice.submit_mode", "error", message,
                     "Set voice.submit_mode to direct (submit immediately) or draft (edit before sending)",
                     local_message=f"{message}, got {submit_mode!r}")


def _validate_timezone(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    """``timezone`` must be an IANA name the runtime can load.

    ``hermes_time._get_zoneinfo()`` swallows an invalid name behind a single WARNING in the
    gateway log, then runs the agent clock AND every cron schedule on server-local time.
    Surface it here, where doctor and the startup check both look. Silent when the
    interpreter has no tz database at all (bare Windows without ``tzdata``) — nothing can be
    judged there.
    """
    if "timezone" not in config:
        return
    tz = config.get("timezone")
    hint = ("Use an IANA zone name such as America/New_York or Asia/Tokyo (see "
            "`timedatectl list-timezones`). With an invalid value the agent clock and cron "
            "schedules silently fall back to server-local time. HERMES_TIMEZONE overrides "
            "this key when set.")
    if tz is not None and not isinstance(tz, str):
        message = "timezone must be an IANA zone name string"
        _field_issue(issues, "timezone", "error", message, hint, local_message=f"{message}, got {tz!r}")
        return
    if not (isinstance(tz, str) and tz.strip()):
        return
    name = tz.strip()
    try:
        import zoneinfo
        zoneinfo.ZoneInfo("UTC")  # is a tz database available at all?
    except Exception:
        return
    try:
        zoneinfo.ZoneInfo(name)
    except Exception:
        _field_issue(issues, "timezone", "error", "timezone is not a valid IANA zone name", hint,
                     local_message=f"timezone {name!r} is not a valid IANA zone name")


def _container_slots() -> dict[str, str]:
    """Dotted key -> ``"list"``/``"mapping"`` for every slot the schema fixes to a container:
    ``DEFAULT_CONFIG`` (sections included) plus the known-container table for roots it omits."""
    from hermes_cli.config import _KNOWN_CONTAINER_TYPES, DEFAULT_CONFIG  # late: the facade imports this module
    slots: dict[str, str] = {}

    def walk(node: dict[str, Any], prefix: str) -> None:
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                slots[path] = "mapping"
                walk(value, path)
            elif isinstance(value, list):
                slots[path] = "list"

    walk(DEFAULT_CONFIG, "")
    slots.update(_KNOWN_CONTAINER_TYPES)
    return slots


def _validate_quoted_containers(config: dict[str, Any], issues: list[ConfigIssue]) -> None:
    """A container slot holding ONE quoted string (``enabled: '["a","b"]'``) is skipped by every
    isinstance-gated reader while ``config get`` echoes it back, so plugins silently unmount and
    exclusions silently lapse (#83308, #105706). Finding only — the file is never rewritten."""
    import shlex

    import hermes_yaml as yaml
    from hermes_cli.config import _SCALAR_AS_ONE_ITEM_LIST_KEYS, _looks_structured_value, cfg_get
    for key, kind in _container_slots().items():
        # ``parse_config_string_list`` readers accept the quoted form; nothing is ignored there.
        if key in _SCALAR_AS_ONE_ITEM_LIST_KEYS:
            continue
        value = cfg_get(config, *key.split("."))
        if not isinstance(value, str) or not _looks_structured_value(value):
            continue
        try:
            parsed = yaml.safe_load(value)
        except yaml.YAMLError:
            continue
        if isinstance(parsed, (list, dict)):
            _field_issue(issues, key, "warning", f"{key} is a quoted string — Hermes expects a YAML {kind}",
                         "Remove the quotes in config.yaml",
                         local_message=f"{key} is the quoted string {value!r} — Hermes expects a YAML {kind} here "
                                       "and every reader ignores the string",
                         local_hint=f"Run: hermes config set {key} {shlex.quote(value)}  (stores a real {kind}), "
                                    "or remove the quotes in config.yaml")
