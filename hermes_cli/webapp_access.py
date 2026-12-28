"""Remote access to the gateway-served Webapp, for Desktop's Web Access pane.

The gateway serves the Webapp (``gateway.webapp_listener``) from the ``webapp:`` block of its home's
``config.yaml``, read when it starts, so this writes that home's config and the caller restarts the
gateway. Sign-in is the user's Nous account (a self-hosted portal client registered with the right
callback); a gated bind without it would keep the Webapp off. Two shapes:

- ``lan``: ``webapp.host: 0.0.0.0``, opened at ``http://<this machine's LAN address>:<port>``; the
  wildcard bind engages the sign-in gate and the callback is rebuilt from each request. A
  ``webapp.host`` that already names one address of this machine is kept and opened instead.
- ``public``: an HTTPS URL the user already runs that forwards to ``127.0.0.1:<port>``.
  ``webapp.public_url`` engages the gate on the loopback bind and fixes the callback.

Of the config it writes only the ``webapp:`` block; ``dashboard.public_url`` belongs to the standalone
dashboard, which may sit behind its own tunnel or proxy. Nous sign-in uses a portal client of Web
Access's own, never the dashboard's ``HERMES_DASHBOARD_OAUTH_CLIENT_ID``, so registering the Webapp's
callback cannot change the redirect URI the dashboard's sign-in needs. Its id is kept in a user-only
file under the gateway home, which the gateway reads when it serves the Webapp; ``.env`` is untouched.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# Web Access's portal client: its id, the Portal it lives on and the callback last registered on it.
_REGISTRATION_PATH = Path("webapp") / "sign-in-registration.json"
AUTH_MODES = frozenset({"nous", "basic"})


def _is_desktop_managed() -> bool:
    return os.environ.get("HERMES_DESKTOP_MANAGED") == "1"


def basic_auth_status() -> dict[str, Any]:
    """Inspect whether username/password Basic Auth is configured for this home without exposing
    any password or hash. Validates stored scrypt hashes so malformed values fail closed."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.dashboard_password import validate_basic_auth_hash

    env_user = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_USERNAME", "").strip()
    env_hash = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH", "").strip()
    env_plain = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "").strip()

    cfg = load_config_readonly()
    dashboard_cfg = cfg.get("dashboard")
    section = dashboard_cfg.get("basic_auth") if isinstance(dashboard_cfg, dict) else {}
    section = section if isinstance(section, dict) else {}

    cfg_user = str(section.get("username") or "").strip()
    cfg_hash = str(section.get("password_hash") or "").strip()
    cfg_plain = str(section.get("password") or "").strip()

    username = env_user or cfg_user
    if env_user or env_hash or env_plain:
        source = "env"
    elif cfg_user or cfg_hash or cfg_plain:
        source = "config"
    else:
        source = "none"

    if not username:
        return {"configured": False, "username": "", "source": "none"}
    if env_plain:
        return {"configured": True, "username": username, "source": "env"}
    effective_hash = env_hash or cfg_hash
    if effective_hash:
        return {
            "configured": bool(validate_basic_auth_hash(effective_hash)),
            "username": username,
            "source": source,
        }
    if cfg_plain:
        return {"configured": True, "username": username, "source": "config"}
    return {"configured": False, "username": username, "source": source}


def basic_auth_configured() -> bool:
    """Whether a usable Basic Auth credential is configured for the gateway home in scope."""
    return bool(basic_auth_status().get("configured"))


_BASIC_AUTH_SECRET_ENV = "HERMES_DASHBOARD_BASIC_AUTH_SECRET"


def _check_basic_auth_override_refusals(
    username: Optional[str],
    *,
    include_secret: bool = False,
) -> None:
    """Fail closed if environment, checkout ``.env``, Windows case-variant ``.env``,
    or administrator-managed config pins would shadow ``dashboard.basic_auth`` on restart."""
    from hermes_cli import managed_scope
    from hermes_cli._startup_fast import project_root_str
    from hermes_cli.config import get_env_path, require_env_writable
    from hermes_cli.dashboard_password import (
        SHADOWING_ENV,
        _case_variant_refusal,
        _checkout_refusal,
        _inherited_shadows,
        _managed_config_refusal,
        _multiline_refusal,
        _shadow_refusal,
    )
    from hermes_cli.env_loader import environ_before_dotenv

    checked_names = SHADOWING_ENV + ((_BASIC_AUTH_SECRET_ENV,) if include_secret else ())
    project_env = Path(project_root_str()) / ".env"
    refusals = [
        _case_variant_refusal([get_env_path(), project_env], names=checked_names),
        _shadow_refusal(),
        _multiline_refusal(names=checked_names),
        _checkout_refusal(project_env, names=checked_names),
    ]
    if username is not None:
        refusals.append(_managed_config_refusal(username))
    else:
        pinned = managed_scope.managed_config_keys()
        managed_dir = managed_scope.get_managed_dir()
        if pinned and managed_dir is not None:
            for key in (
                "dashboard.basic_auth.password_hash",
                "dashboard.basic_auth.password",
                "dashboard.basic_auth.secret",
            ):
                if any(key == item or key.startswith(item + ".") for item in pinned):
                    refusals.append(
                        f"{key} is managed by your administrator ({managed_dir / 'config.yaml'})"
                    )
                    break
    if include_secret:
        try:
            require_env_writable(_BASIC_AUTH_SECRET_ENV, "remove")
        except ValueError as exc:
            refusals.append(f"{exc} It overrides config.yaml")
    for refusal in refusals:
        if refusal:
            raise WebappAccessError(refusal)

    inherited = list(_inherited_shadows())
    if include_secret and (environ_before_dotenv(_BASIC_AUTH_SECRET_ENV) or "").strip():
        inherited.append(_BASIC_AUTH_SECRET_ENV)
    if inherited:
        raise WebappAccessError(
            f"{', '.join(inherited)} is set in the process environment and overrides config.yaml. "
            "Unset it in the environment before changing or resetting the Webapp password."
        )


def validate_basic_auth_input(username: str, password: str) -> tuple[str, str]:
    """Validate username and password before writing anything to disk."""
    from hermes_cli.dashboard_password import MAX_PASSWORD_BYTES

    cleaned_user = (username or "").strip()
    if not cleaned_user:
        raise WebappAccessError("Username cannot be empty.")
    if any(ch.isspace() for ch in cleaned_user):
        raise WebappAccessError("The username cannot contain spaces.")
    if not password:
        raise WebappAccessError("Password cannot be empty.")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise WebappAccessError(f"The password is longer than {MAX_PASSWORD_BYTES} bytes.")
    _check_basic_auth_override_refusals(cleaned_user, include_secret=False)
    return cleaned_user, password


def _clear_dotenv_basic_auth_shadows(*, include_secret: bool = False) -> list[str]:
    """Remove shadowing ``HERMES_DASHBOARD_BASIC_AUTH_*`` keys from this home's ``.env``,
    raising :class:`WebappAccessError` if any override could not be removed."""
    from hermes_cli.config import get_env_path
    from hermes_cli.dashboard_password import SHADOWING_ENV, _clear_dotenv_shadows

    target_names = SHADOWING_ENV + ((_BASIC_AUTH_SECRET_ENV,) if include_secret else ())
    removed, left = _clear_dotenv_shadows(names=target_names)
    if left:
        raise WebappAccessError(
            f"{', '.join(left)} could not be removed from {get_env_path()} and still overrides config.yaml. "
            "Remove it there by hand and try again."
        )
    for name in removed:
        os.environ.pop(name, None)
    return removed


def set_basic_auth_password(username: str, password: str) -> dict[str, Any]:
    """Store username + scrypt hash under ``dashboard.basic_auth`` (reusing ``store_basic_auth``),
    clearing any ``.env`` shadowing variables in this home. Never logs or returns the password."""
    from hermes_cli.dashboard_password import DashboardPasswordError, store_basic_auth

    cleaned_user, validated_password = validate_basic_auth_input(username, password)
    try:
        store_basic_auth(cleaned_user, validated_password)
    except DashboardPasswordError as exc:
        raise WebappAccessError(str(exc)) from exc
    _clear_dotenv_basic_auth_shadows(include_secret=False)
    return basic_auth_status()


def clear_basic_auth_password() -> dict[str, Any]:
    """Clear stored Basic Auth password hash and rotate the HMAC signing secret so all previously
    issued Basic Auth tokens and cookies are revoked. Fails closed if environment or unremovable
    ``.env`` overrides would keep an old password or signing secret active."""
    import secrets
    from hermes_cli.config import load_config, save_config

    _check_basic_auth_override_refusals(None, include_secret=True)
    _clear_dotenv_basic_auth_shadows(include_secret=True)

    cfg = load_config()
    dashboard_cfg = cfg.get("dashboard")
    rotated_secret = ""
    if isinstance(dashboard_cfg, dict) and isinstance(dashboard_cfg.get("basic_auth"), dict):
        basic = dict(dashboard_cfg["basic_auth"])
        basic["password_hash"] = ""
        basic["password"] = ""
        rotated_secret = secrets.token_urlsafe(32)
        basic["secret"] = rotated_secret
        dashboard_cfg = dict(dashboard_cfg)
        dashboard_cfg["basic_auth"] = basic
        cfg["dashboard"] = dashboard_cfg
        save_config(cfg)

    # Verify effective secret & auth credentials after disk cleanup so no checkout/env
    # override silently keeps an old signing key or password active on next start (#14).
    from hermes_cli._startup_fast import project_root_str
    from hermes_cli.dashboard_password import SHADOWING_ENV
    from hermes_cli.env_loader import resolve_home_dotenv, resolve_project_dotenv
    from hermes_constants import get_hermes_home

    home_path = get_hermes_home()
    all_keys = SHADOWING_ENV + (_BASIC_AUTH_SECRET_ENV,)
    effective_env = {
        **resolve_home_dotenv(home_path),
        **resolve_project_dotenv(Path(project_root_str()) / ".env", home_path),
    }
    remaining = [
        key for key in all_keys
        if (os.environ.get(key) or "").strip() or (effective_env.get(key) or "").strip()
    ]
    if remaining:
        raise WebappAccessError(
            f"{', '.join(remaining)} still overrides dashboard.basic_auth after reset. "
            "Remove it from the environment or checkout .env and retry."
        )
    return basic_auth_status()


def sign_out_all() -> dict[str, Any]:
    """Immediately revoke every browser session and close open browser WebSockets for the gateway
    home in scope via the private control socket.

    Only falls back to rotating the stored browser token on disk when the gateway is confirmed
    ``absent``; if a running or starting gateway refuses or cannot be reached over the control
    socket, raises :class:`WebappAccessError` instead of reporting a false sign-out.
    """
    import time
    from gateway.webapp_listener import BrowserCredentialError, browser_session_token
    from hermes_cli import webapp_launcher
    from hermes_cli.webapp_launcher import GatewayUnreachable, _control

    home = gateway_home()
    max_attempts = 10
    for attempt in range(max_attempts + 1):
        try:
            response = _control(home, "webapp-sign-out")
        except GatewayUnreachable:
            response = None
        if response is not None and response.get("ok") and isinstance(response.get("result"), dict):
            return dict(response["result"])
        state = webapp_launcher._gateway_state(home)
        if response is None and state == "absent":
            try:
                browser_session_token(home, rotate=True)
            except BrowserCredentialError as exc:
                raise WebappAccessError(f"Could not rotate stored Webapp credential: {exc}") from exc
            return {"signed_out": True, "serving": False, "sign_in_gate": False, "connections_closed": 0}
        if state != "starting":
            reason = (
                str(response.get("error") or "control socket refused webapp-sign-out")
                if response is not None
                else f"gateway control unreachable (state: {state})"
            )
            raise WebappAccessError(f"Could not sign out active browser sessions: {reason}")
        if attempt < max_attempts:
            time.sleep(0.2)
    raise WebappAccessError(
        "The gateway is still starting, so active browser sessions could not be signed out yet. Retry in a moment."
    )


class WebappAccessError(RuntimeError):
    """Remote access cannot be set up as asked; ``str(exc)`` is the user-facing reason."""


def lan_address() -> Optional[str]:
    """This machine's primary LAN IPv4 address, or None. Connecting a UDP socket only asks the kernel
    which interface routes to a non-local address; no packet is sent."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            address = probe.getsockname()[0]
    except OSError:
        return None
    return None if address.startswith("127.") or address == "0.0.0.0" else address


def _public_url(raw: Optional[str]) -> str:
    """``https://host[:port][/prefix]`` without a trailing slash, or WebappAccessError: a
    ``webapp.public_url`` the gateway reads (``gateway.webapp_listener._public_url``) that is also an
    https address other devices reach."""
    from gateway.webapp_listener import _public_url as read_public_url

    value = (raw or "").strip()
    url = read_public_url(value)
    if url is None and any(c in value for c in "?#@"):
        raise WebappAccessError("The public URL cannot carry credentials, a query or a fragment.")
    parsed = urlsplit(url or "")
    if url is None or parsed.scheme != "https" or parsed.hostname in _LOOPBACK_HOSTS:
        raise WebappAccessError("The public URL must be an https:// address other devices use.")
    return url


def gateway_home() -> Path:
    """The home whose gateway serves the current one; its config holds the Webapp's settings."""
    from hermes_cli.webapp_launcher import _gateway_home
    from hermes_constants import get_hermes_home

    return _gateway_home(get_hermes_home())


def nous_signed_in() -> bool:
    """Whether this home holds a Nous account to register sign-in under (a free-tier guest has none).
    Refresh-free: it reads the auth store and never spends a refresh token."""
    from hermes_cli.auth_nous import get_nous_auth_status_local

    status = get_nous_auth_status_local()
    return bool(status.get("logged_in") and not status.get("free_tier"))


def _registration(home: Path) -> dict:
    """*home*'s registration record, or ``{}`` when there is none or it cannot be read."""
    from utils import read_json_or_empty
    return read_json_or_empty(Path(home) / _REGISTRATION_PATH)


def sign_in_client(home) -> Optional[tuple[str, str]]:
    """``(client_id, portal)`` of the portal client Web Access registered for *home*'s Webapp, or None.
    A record from an earlier build of Web Access names the dashboard's client, which it registered on
    then: that is not Web Access's own, so the Webapp keeps the configured client until the next Start
    registers one."""
    return _registration_client(_registration(home))


def _registration_client(record: dict) -> Optional[tuple[str, str]]:
    client_id, portal = record.get("client_id"), record.get("portal")
    if record.get("own_client") is not True or not isinstance(portal, str) or not portal:
        return None
    return (client_id, portal) if isinstance(client_id, str) and client_id.startswith("agent:") else None


def _registered_callback(record: dict) -> Optional[tuple[Optional[str], Optional[int]]]:
    """``(hostname, port)`` of the ``http://…/auth/callback`` Web Access last registered Nous sign-in
    at for the Webapp on the LAN, or None."""
    try:
        parts = urlsplit(record["callback"])
        recorded_port = parts.port
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if (parts.scheme, parts.path, parts.query, parts.fragment) != ("http", "/auth/callback", "", ""):
        return None
    return None if parts.username is not None else (parts.hostname, recorded_port)


def registered_lan_origin(home: Path, port: int) -> Optional[str]:
    """``http://<LAN address>:<port>`` when Web Access last registered Nous sign-in for *home*'s
    Webapp on the LAN at that address and *port*, and the address is still this machine's; else None.
    Sign-in returns only to the callback the Portal has, so ``hermes webapp`` opens this address."""
    callback = _registered_callback(_registration(home))
    if callback is None or callback[1] != port or callback[0] != lan_address():
        return None
    return f"http://{callback[0]}:{port}"


def sign_in_address(home: Path, bound_host: str, port: int, public_url: str) -> tuple[Optional[str], Optional[str]]:
    """``(address, note)``: where a browser signs in to the gated Webapp bound to *bound_host*:*port*
    (None for its loopback address), and what to tell the user when Nous sign-in cannot finish there.

    *public_url* wins. A Webapp bound to one specific address opens that address, the only one it
    listens on besides loopback; a Web Access registration for another address cannot bring sign-in
    back there, so the note says so instead of opening that address. Every other bind keeps the
    registered LAN address, as before."""
    from gateway.webapp_listener import _public_url as read_public_url, bind_origin

    own = bind_origin(bound_host, port)
    if public_url or own is None:
        return public_url or registered_lan_origin(home, port), None
    record = _registration(home)
    saved = read_public_url(record.get("callback")) or ""
    if _registration_client(record) and saved.lower().startswith("https://") and saved.endswith("/auth/callback"):
        return own, ("The saved Web Access registration for Nous sign-in names the previous HTTPS URL, not this IP. "
                     "Use a password provider, or restore webapp.public_url and its proxy and restart the gateway.")
    callback = _registered_callback(record)
    if callback is None:
        return own, None
    # An http:// callback with no port is on port 80; only this comparison reads it so.
    registered_host, registered_port = callback[0], 80 if callback[1] is None else callback[1]
    if (registered_host, registered_port) == (bound_host, port):
        return own, None
    registered = (bind_origin(registered_host or "", registered_port)
                  or f"http://{registered_host}:{registered_port}")
    changed = " and ".join(key for key, same in (("webapp.host", registered_host == bound_host),
                                                  ("webapp.port", registered_port == port)) if not same)
    return own, (f"Nous sign-in that Settings → Web Access registered returns to {registered}, but the Webapp "
                 f"now listens on {own}, so Nous sign-in cannot finish there. Sign in with a password provider, "
                 f"or set {changed} back to that address and restart the gateway.")


def _register_nous_sign_in(
    callback_url: str,
    *,
    target_home: Optional[Path] = None,
    name: Optional[str] = None,
    portal_override: Optional[str] = None,
) -> dict[str, Any]:
    """Register Web Access's own portal client with *callback_url*, or update it in place, as
    ``hermes dashboard register --redirect-uri`` does for the dashboard's. It never sends the
    dashboard's client id and writes nothing to ``.env``: the Portal may replace a client's redirect
    URI on every registration. The same callback for the same client and Portal is never posted
    twice (unless *name* is explicitly given to rename it), so a start with nothing changed asks
    the Portal nothing."""
    from agent.secret_scope import get_secret
    from hermes_cli.auth import AuthError, resolve_nous_access_token
    from hermes_cli.dashboard_register import (
        _generate_dashboard_name,
        _register_self_hosted_client,
        _resolve_portal_base_url,
    )
    from hermes_constants import get_hermes_home
    from utils import atomic_write_text

    home = Path(target_home) if target_home is not None else get_hermes_home()
    portal_arg = (
        portal_override.strip()
        if isinstance(portal_override, str) and portal_override.strip()
        else get_secret("HERMES_DASHBOARD_PORTAL_URL")
    )
    portal = _resolve_portal_base_url(portal_arg)
    own = sign_in_client(home)
    existing = own[0] if own and own[1] == portal else None
    path = home / _REGISTRATION_PATH
    explicit_name = name.strip() if isinstance(name, str) and name.strip() else None
    if existing and _registration(home).get("callback") == callback_url and not explicit_name:
        return {
            "client_id": existing,
            "portal": portal,
            "callback": callback_url,
            "name": "",
            "updated": True,
            "unchanged": True,
            "path": path,
        }
    try:
        access_token = resolve_nous_access_token()
    except AuthError as exc:
        if getattr(exc, "relogin_required", False):
            raise WebappAccessError(
                "You're not logged into Nous Portal.\n"
                "  Run `hermes setup` (or `hermes auth add nous`) first, then retry."
            ) from exc
        raise WebappAccessError(f"Could not resolve a Nous Portal access token: {exc}") from exc
    except Exception as exc:
        raise WebappAccessError(f"Could not resolve a Nous Portal access token: {exc}") from exc
    effective_name = explicit_name or (None if existing else f"webapp_{_generate_dashboard_name()}")
    try:
        result = _register_self_hosted_client(
            access_token=access_token,
            portal_base_url=portal,
            name=effective_name,
            custom_redirect_uri=callback_url,
            existing_client_id=existing,
        )
    except Exception as exc:
        raise WebappAccessError(f"Couldn't register Nous sign-in: {exc}") from exc
    client_id = str(result["client_id"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"own_client": True, "portal": portal, "client_id": client_id, "callback": callback_url}
    atomic_write_text(path, json.dumps(record) + "\n", mode=0o600)
    return {
        "client_id": client_id,
        "portal": portal,
        "callback": callback_url,
        "name": str(result.get("name") or effective_name or ""),
        "updated": bool(existing and client_id == existing),
        "unchanged": False,
        "path": path,
    }


def plan(
    mode: str,
    public_url: Optional[str] = None,
    *,
    auth_mode: str = "nous",
    preferred_port: Optional[int] = None,
    pending_basic_auth: bool = False,
) -> tuple[str, Optional[int], str, str]:
    """Check that *mode* can be served and signed in to; returns ``(host, port, public_url, callback)``:
    the bind host, the port to write (None to keep the config's, :func:`_port_to_serve`) and the URL to
    pin for :func:`serve`, and the sign-in callback for :func:`register`. Changes nothing but the port
    claim of a standalone profile or Desktop-managed default home that has none (:func:`_port_to_serve`),
    so Start runs it, in the config write scope, before any slow or lasting step. A refusal before that
    claim writes nothing."""
    if auth_mode not in AUTH_MODES:
        raise WebappAccessError(f"Unknown auth mode {auth_mode!r}.")
    if auth_mode == "nous":
        if not nous_signed_in():
            raise WebappAccessError("Sign in to your Nous account under Providers first.")
    elif not (pending_basic_auth or basic_auth_configured()):
        raise WebappAccessError("Set a username and password before enabling remote Web Access.")
    if mode == "lan":
        host = _lan_host(gateway_home())
        address = _shown_address(host)
        if address is None:
            raise WebappAccessError("This machine has no network address other devices can reach.")
        pinned = ""
        serving, port = _port_to_serve(gateway_home(), host, preferred_port=preferred_port)
        url = f"http://{address}:{serving}"
    elif mode == "public":
        host, url = "127.0.0.1", _public_url(public_url)
        pinned = url
        port = _port_to_serve(gateway_home(), host, preferred_port=preferred_port)[1]
    else:
        raise WebappAccessError(f"Unknown access mode {mode!r}.")
    if auth_mode == "nous" and not nous_signed_in():
        raise WebappAccessError("Sign in to your Nous account under Providers first.")
    return host, port, pinned, f"{url}/auth/callback"


def _lan_host(home: Path) -> str:
    """The host LAN Start binds for *home*'s gateway: the one address of this machine its
    ``webapp.host`` names (on or off), so a user who chose one interface never ends up listening on
    every one, else the wildcard."""
    from gateway.webapp_listener import _specific_address, webapp_settings

    host = webapp_settings(home).host
    return host if _specific_address(host) else "0.0.0.0"


def _shown_address(host: str) -> Optional[str]:
    """The address, in URL form, other devices open for the Webapp bound to *host*: a specific
    address itself, else this machine's LAN address."""
    from gateway.webapp_listener import _specific_address
    from hermes_cli.url_utils import format_url_host

    return format_url_host(host) if _specific_address(host) else lan_address()


#: How many ports above the default Start tries for a standalone profile's Webapp.
_PORT_SEARCH = 100
#: Under the Hermes root every profile shares: one standalone profile's gateway at a time chooses and
#: saves its Webapp port, so a Start in another gateway's process sees that claim before it chooses.
_PORT_CLAIM_LOCK = Path("webapp") / "port-claim.lock"
_PORT_CLAIM_HOLDER = threading.local()
_PORT_CLAIM_TIMEOUT_SECONDS = 10.0


def _currently_serving_port(home: Path) -> Optional[int]:
    """Port *home*'s live gateway already serves its Webapp on, or None."""
    gw = _gateway_state(home)
    if gw.get("state") != "serving" or not gw.get("url"):
        return None
    try:
        return urlsplit(gw["url"]).port
    except ValueError:
        return None


def _port_to_serve(
    home: Path,
    host: str,
    *,
    preferred_port: Optional[int] = None,
) -> tuple[int, Optional[int]]:
    """``(port, port to write)`` for the Webapp of *home*'s gateway, bound on *host*.

    A ``webapp.port`` in *home*'s config is the user's, and so is the default profile's gateway, which
    serves the documented address (9120 unless set): both keep it, and Start writes no port. A standalone
    profile's gateway (or a Desktop-managed default home under ``HERMES_DESKTOP_MANAGED=1`` so it never
    collides with global CLI's default 9120) with no ``webapp.port`` gets the first port above 9120 that
    no other Hermes home on this machine claims and nothing listens on now (for a specific address, on
    loopback too), and Start writes it to ``webapp.port``.

    When *preferred_port* is explicitly requested by the caller, it is validated and checked for bind
    conflicts (allowing re-use when this gateway itself already serves that exact port).
    """
    from gateway.webapp_listener import DEFAULT_PORT, configured_port, loopback_companion, webapp_settings
    from hermes_cli.auth import _file_lock
    from hermes_constants import named_profile_home

    hosts = [host, *filter(None, [loopback_companion(host)])]
    # On macOS/BSD, binding wildcard 0.0.0.0/:: with SO_REUSEADDR succeeds even when
    # another listener already owns 127.0.0.1/::1 on the same port. Probe loopback too
    # so Web Access never collides with an existing loopback service.
    if host == "0.0.0.0" and "127.0.0.1" not in hosts:
        hosts.append("127.0.0.1")
    elif host == "::" and "::1" not in hosts:
        hosts.append("::1")
    if preferred_port is not None:
        validated = configured_port(preferred_port)
        if validated is None:
            raise WebappAccessError("Port must be a number between 1 and 65535.")
        own_serving = _currently_serving_port(home)
        if validated != own_serving and not all(_port_free(each, validated) for each in hosts):
            raise WebappAccessError(
                f"Port {validated} is already in use on this machine. Choose another port and try again."
            )
        return validated, validated

    profile = named_profile_home(home)
    own_port = _own_port(home)
    desktop_managed_auto = own_port is None and profile is None and _is_desktop_managed()
    if own_port is not None or (profile is None and not desktop_managed_auto):
        return webapp_settings(home).port, None
    lock = (profile.parent.parent if profile is not None else Path(home)) / _PORT_CLAIM_LOCK
    _create_user_only(lock)
    try:
        with _file_lock(lock, _PORT_CLAIM_HOLDER, _PORT_CLAIM_TIMEOUT_SECONDS,
                        "Timed out waiting for another Hermes profile to choose its Webapp port"):
            claimed = _claimed_ports(home)
            for port in range(DEFAULT_PORT + 1, DEFAULT_PORT + 1 + _PORT_SEARCH):
                if port not in claimed and all(_port_free(each, port) for each in hosts):
                    _save_port(port)
                    return port, port
    except TimeoutError as exc:
        raise WebappAccessError(f"{exc}. Start again in a moment.") from exc
    raise WebappAccessError(f"No free port for the Webapp from {DEFAULT_PORT + 1} to {DEFAULT_PORT + _PORT_SEARCH}. "
                            f"Set webapp.port in {home / 'config.yaml'} to a free port, then start again.")


def _create_user_only(lock: Path) -> None:
    """Create *lock* (0600) and its folder (0700) before :func:`_file_lock` opens it, which would create
    both with the umask's mode: the folder also holds the Webapp's credentials. A folder other users can
    reach is closed to them again, as the credential writers do (POSIX)."""
    from gateway.webapp_listener import _close_to_other_users

    lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _close_to_other_users(lock.parent)
    os.close(os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600))


def _save_port(port: int) -> None:
    """Claim *port* as the ``webapp.port`` of the home in scope, changing nothing else."""
    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    webapp = cfg.get("webapp")
    cfg["webapp"] = {**(webapp if isinstance(webapp, dict) else {}), "port": port}
    save_config(cfg)


def _own_port(home: Path) -> Optional[object]:
    """The ``webapp.port`` *home*'s gateway is configured with, valid or not (the gateway reports an
    invalid one by name), or None when neither *home*'s ``config.yaml`` nor the managed scope sets one.
    The effective user config, as the gateway loads it (a managed port wins, and ``save_config`` never
    writes over it), but without the defaults: they name a port for everyone."""
    from hermes_cli.config_effective import load_user_config_effective

    try:
        document = load_user_config_effective(Path(home) / "config.yaml")
    except OSError:  # the gateway reports an unreadable config itself
        return None
    block = document.get("webapp")
    return block.get("port") if isinstance(block, dict) else None


def _claimed_port(home: Path) -> Optional[int]:
    """The port *home* claims, expanding ``${VAR}`` / ``${env:VAR}`` against *home*'s own ``.env``
    scope without mutating ``os.environ``."""
    from agent.secret_scope import reset_multiplex_context, set_multiplex_context
    from gateway.webapp_listener import configured_port
    from hermes_cli.env_loader import _DOTENV_LOCK, _dotenv_lookup_env, resolve_home_dotenv
    from hermes_cli.profiles_run_elsewhere import home_runs_elsewhere
    from hermes_scope import BoundSecrets, push_state

    with _DOTENV_LOCK:
        env = _dotenv_lookup_env(None)
    if home_runs_elsewhere(home):
        from hermes_cli.managed_scope import load_managed_env
        env.update(load_managed_env())
    else:
        env.update(resolve_home_dotenv(home, lookup_env=env))
    mux_token = set_multiplex_context(True)
    try:
        with push_state(secrets=BoundSecrets(env, str(home))):
            return configured_port(_own_port(home))
    finally:
        reset_multiplex_context(mux_token)


def _claimed_ports(home: Path) -> set[int]:
    """The Webapp ports the other Hermes homes beside *home* claim: the default profile's (9120 unless
    set) and every other profile's own ``webapp.port``, whether or not its gateway runs now. Only that
    setting is read from their configs."""
    from gateway.webapp_listener import DEFAULT_PORT
    from hermes_constants import named_profile_home

    profile = named_profile_home(home)
    if profile is None:
        return set()
    root = profile.parent.parent
    claimed = {_claimed_port(root) or DEFAULT_PORT}
    for other in profile.parent.iterdir() if profile.parent.is_dir() else ():
        port = _claimed_port(other) if other != profile and other.is_dir() else None
        if port is not None:
            claimed.add(port)
    return claimed


def _port_free(host: str, port: int) -> bool:
    """Whether a listener could bind *host*:*port* now, as the gateway's does."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if os.name != "nt":  # as the gateway's listener; on Windows the option would share a bound port
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def build_bundle() -> None:
    """Build the Webapp bundle the gateway serves, with the function ``hermes webapp`` uses (it
    reuses a current bundle), so Start never turns on a Webapp with nothing to serve."""
    from hermes_cli.config import get_project_root
    from hermes_cli.webapp import WebappBuildError, prepare_webapp_renderer

    try:
        prepare_webapp_renderer(get_project_root())
    except WebappBuildError as exc:
        raise WebappAccessError(
            f"{str(exc).rstrip('.')}. Run hermes webapp --build-only to see the full output, then start again.") from exc


def register(callback_url: str, *, auth_mode: str = "nous") -> None:
    """Register Nous sign-in for *callback_url* on Web Access's own portal client, unless it already
    carries that callback on this Portal, so the callback follows a changed LAN address or URL.
    In ``basic`` auth mode no Portal call is made. Writes no config: it waits on the portal, so
    callers do it before taking the config lock."""
    if auth_mode == "basic":
        return
    _register_nous_sign_in(callback_url)


def serve(host: str, public_url: str, port: Optional[int] = None) -> None:
    """Serve the Webapp on *host* (and *port* when :func:`plan` chose one) from the gateway's next
    start. Call :func:`register` first."""
    _write_config(enabled=True, host=host, public_url=public_url, port=port)


def turn_off() -> None:
    """Stop serving the Webapp from the gateway's next start."""
    _write_config(enabled=False)


def _write_config(*, enabled: bool, host: str = "", public_url: str = "", port: Optional[int] = None) -> None:
    """The ``webapp:`` block, and nothing outside it. Starting pins ``webapp.public_url`` for the
    own-URL mode and drops it for LAN, where the callback follows each request; stopping changes
    only ``enabled``, so the next start offers the same address. ``webapp.port`` is the user's; only a
    standalone profile that has none gets the free one :func:`plan` chose, once."""
    from hermes_cli.config import load_config, save_config

    cfg = load_config()
    raw_webapp = cfg.get("webapp")
    webapp: dict[str, Any] = raw_webapp if isinstance(raw_webapp, dict) else {}
    webapp.update(enabled=enabled, **({"host": host} if enabled else {}), **({"port": port} if port else {}))
    if enabled and public_url:
        webapp["public_url"] = public_url
    elif enabled:
        webapp.pop("public_url", None)
    cfg["webapp"] = webapp
    save_config(cfg)


def _gateway_state(home: Path) -> dict:
    """What *home*'s gateway serves now (``serving``, ``starting``, ``off``, ``unavailable`` with a
    ``reason``, ``stopped`` only when confirmed absent, or ``unknown`` when control is unreachable
    while a gateway may still be live). It reads the config at start, so it can lag until a
    restart; a gateway older than the Webapp serves none (``off``, with the restart as the reason)."""
    from hermes_cli import webapp_launcher
    from hermes_cli.webapp_launcher import OLDER_GATEWAY, GatewayUnreachable, _control, older_gateway

    try:
        response = _control(home, "webapp-status")
    except GatewayUnreachable:
        endpoint_state = webapp_launcher._gateway_state(home)
        if endpoint_state == "absent":
            return {"state": "stopped", "url": None, "reason": None}
        return {
            "state": "unknown",
            "url": None,
            "reason": f"gateway control unreachable (state: {endpoint_state})",
        }
    if older_gateway(response):
        return {"state": "off", "url": None, "reason": OLDER_GATEWAY}
    if not response.get("ok"):
        return {"state": "unavailable", "url": None, "reason": str(response.get("error") or "")}
    result = dict(response["result"])
    if result.get("state") == "serving" and "auth_required" not in result:
        try:
            auth_response = _control(home, "webapp-auth-status")
        except GatewayUnreachable:
            auth_response = {}
        auth_payload = auth_response.get("result") if isinstance(auth_response, dict) and auth_response.get("ok") else None
        if (
            isinstance(auth_payload, dict)
            and isinstance(auth_payload.get("auth_required"), bool)
            and isinstance(auth_payload.get("auth_providers"), list)
        ):
            result["auth_required"] = auth_payload["auth_required"]
            result["auth_providers"] = list(auth_payload["auth_providers"])
            if isinstance(auth_payload.get("public_url"), str):
                result["public_url"] = auth_payload["public_url"]
            result["auth_verified"] = True
        else:
            result["auth_verified"] = False
    return result


def _mode(settings) -> Optional[str]:
    """Who the configured Webapp serves: ``public`` (its own URL pins the callback and Host),
    ``lan`` (a wildcard bind, or one specific address of this machine), ``local`` (a loopback bind, as
    ``hermes webapp`` sets it up), or None when it is off."""
    from gateway.webapp_listener import _is_wildcard, _specific_address

    if not settings.enabled:
        return None
    if settings.public_url:
        return "public"
    return "lan" if _is_wildcard(settings.host) or _specific_address(settings.host) else "local"


def access_status() -> dict:
    """Everything the Web Access pane shows, read for the gateway home in scope. The ``webapp:``
    block is read once, by the gateway's own reader, so the pane shows the address and port the
    gateway will serve, and no public URL it would refuse."""
    from gateway.webapp_listener import webapp_settings

    home = gateway_home()
    settings = webapp_settings(home)
    basic = basic_auth_status()
    return {
        "enabled": settings.enabled,
        "mode": _mode(settings),
        "port": settings.port,
        "gateway": _gateway_state(home),
        "lan_address": _shown_address(settings.host),
        "public_url": settings.public_url,
        "nous_signed_in": nous_signed_in(),
        "basic_auth_configured": basic["configured"],
        "basic_auth_username": basic["username"],
        "managed_by_desktop": _is_desktop_managed(),
    }


def gateway_instance() -> Optional[tuple]:
    """The gateway process answering for the home in scope, ``(pid, start_time)``, or None when none
    answers. The Webapp address a gateway reports names only its port, so this is what tells the
    gateway a restart put in place from the one it replaced."""
    from hermes_cli.webapp_launcher import GatewayUnreachable, _control

    try:
        response = _control(gateway_home(), "identify")
    except GatewayUnreachable:
        return None
    result = response.get("result") if response.get("ok") else None
    return (result.get("pid"), result.get("start_time")) if isinstance(result, dict) else None


def serves_config(status: dict, *, expected_auth_mode: Optional[str] = None) -> bool:
    """Whether the gateway in *status* (:func:`access_status`) serves the Webapp its config turns
    on, on the configured port, matching the configured mode/bind_host/public_url, and enforcing
    sign-in + expected provider (failing closed whenever live auth verification failed or omitted
    required auth metadata)."""
    gateway = status["gateway"]
    if not status["enabled"] or gateway.get("state") != "serving" or not gateway.get("url"):
        return False
    try:
        parts = urlsplit(gateway["url"])
        live_port = parts.port or (443 if parts.scheme == "https" else 80 if parts.scheme == "http" else None)
        if live_port != status["port"]:
            return False
    except ValueError:  # an address with no readable port is not one this config names
        return False
    mode = status.get("mode")
    if mode in ("lan", "public"):
        bind_host = gateway.get("bind_host")
        if isinstance(bind_host, str) and bind_host.strip():
            is_loopback = _is_loopback_host(bind_host)
            if mode == "lan" and is_loopback:
                return False
            if mode == "public" and not is_loopback:
                return False
        live_public = gateway.get("public_url")
        if isinstance(live_public, str):
            desired_public = (status.get("public_url") or "").rstrip("/")
            if mode == "public" and live_public.rstrip("/") != desired_public:
                return False
            if mode == "lan" and live_public.strip():
                return False
        if gateway.get("auth_verified") is False:
            return False
        if expected_auth_mode is not None:
            if gateway.get("auth_required") is not True:
                return False
            providers = gateway.get("auth_providers")
            if not isinstance(providers, list) or expected_auth_mode not in providers:
                return False
        elif "auth_verified" in gateway or "auth_required" in gateway:
            if gateway.get("auth_required") is not True:
                return False
    return True


def _is_loopback_host(host: str) -> bool:
    from gateway.webapp_listener import _is_loopback

    cleaned = (host or "").rstrip(".").lower()
    return cleaned in _LOOPBACK_HOSTS or cleaned.endswith(".localhost") or _is_loopback(cleaned)


def _validate_cli_public_url(raw: Optional[str]) -> str:
    """Validate ``--public-url`` for ``hermes webapp register``: ``http(s)://...``, no credentials,
    query or fragment, and a non-loopback host."""
    from gateway.webapp_listener import _public_url as read_public_url

    value = (raw or "").strip()
    url = read_public_url(value)
    if url is None and any(c in value for c in "?#@"):
        raise WebappAccessError("--public-url cannot carry credentials, a query or a fragment.")
    if not url:
        raise WebappAccessError(
            "--public-url must be an http:// or https:// address (e.g. https://hermes.example.com)."
        )
    if _is_loopback_host(urlsplit(url).hostname or ""):
        raise WebappAccessError("--public-url must be a non-loopback address other devices can reach.")
    return url


def _validate_redirect_uri(raw: Optional[str]) -> str:
    """Validate ``--redirect-uri`` for ``hermes webapp register`` without importing plugin modules."""
    from gateway.webapp_listener import _public_url as read_public_url

    value = (raw or "").strip()
    if any(c in value for c in "?#@"):
        raise WebappAccessError("--redirect-uri cannot carry credentials, a query or a fragment.")
    cleaned = read_public_url(value)
    if not cleaned:
        raise WebappAccessError(
            "--redirect-uri must be an http:// or https:// URL ending in /auth/callback."
        )
    parts = urlsplit(cleaned)
    if not parts.path or not parts.path.endswith("/auth/callback"):
        raise WebappAccessError("--redirect-uri path must end with '/auth/callback'.")
    return cleaned


def _raw_webapp_has_key(target: Path, key: str) -> bool:
    from hermes_cli.config import read_user_config_raw
    from hermes_yaml import YAMLError

    try:
        raw = read_user_config_raw(target / "config.yaml")
    except (OSError, RuntimeError, ValueError, YAMLError):
        return False
    block = raw.get("webapp")
    return isinstance(block, dict) and key in block


def _plan_cli_register(target: Path, args) -> tuple[str, dict[str, Any], list[str]]:
    """Compute ``(callback_url, config_updates, config_clears)`` for ``hermes webapp register``."""
    from gateway.webapp_listener import _specific_address, bind_origin, webapp_settings

    settings = webapp_settings(target)
    updates: dict[str, Any] = {}
    clears: list[str] = []

    if getattr(args, "lan", False):
        host = _lan_host(target)
        address = _shown_address(host)
        if address is None:
            raise WebappAccessError(
                "This machine has no LAN address other devices can reach. "
                "Pass --public-url URL or --redirect-uri URI instead."
            )
        if not settings.enabled:
            updates["webapp.enabled"] = True
        if settings.host != host:
            updates["webapp.host"] = host
        if settings.public_url or _raw_webapp_has_key(target, "public_url"):
            clears.append("webapp.public_url")
        return f"http://{address}:{settings.port}/auth/callback", updates, clears

    public_url_arg = getattr(args, "public_url", None)
    if public_url_arg is not None:
        url = _validate_cli_public_url(public_url_arg)
        if not settings.enabled:
            updates["webapp.enabled"] = True
        if settings.public_url != url:
            updates["webapp.public_url"] = url
        return f"{url}/auth/callback", updates, clears

    redirect_uri_arg = getattr(args, "redirect_uri", None)
    if redirect_uri_arg is not None:
        callback = _validate_redirect_uri(redirect_uri_arg)
        parts = urlsplit(callback)
        base_url = callback[:-len("/auth/callback")]
        if parts.scheme == "https" and not _is_loopback_host(parts.hostname or ""):
            if settings.public_url != base_url:
                updates["webapp.public_url"] = base_url
        effective_public_url = updates.get("webapp.public_url", settings.public_url)
        if effective_public_url and f"{effective_public_url}/auth/callback" != callback:
            raise WebappAccessError(
                f"webapp.public_url is set to {effective_public_url}, so the gateway would send "
                f"{effective_public_url}/auth/callback instead of {callback}. "
                "Use --lan to switch to LAN mode, --public-url to change webapp.public_url, "
                "or remove webapp.public_url from config.yaml first."
            )
        return callback, updates, clears

    if settings.public_url:
        return f"{settings.public_url}/auth/callback", updates, clears
    if _specific_address(settings.host):
        return f"{bind_origin(settings.host, settings.port)}/auth/callback", updates, clears
    lan_ip = lan_address()
    if not lan_ip:
        raise WebappAccessError(
            "Could not detect a LAN address for this machine. "
            "Pass --public-url URL or --redirect-uri URI instead."
        )
    return f"http://{lan_ip}:{settings.port}/auth/callback", updates, clears


def _validate_cli_config_plan(target: Path, updates: dict[str, Any], clears: list[str]) -> Optional[str]:
    """Pre-flight config checks before contacting Nous Portal so a managed pin or invalid config
    refuses cleanly without creating/mutating a Portal client."""
    import copy

    from gateway.webapp_listener import _config_document, webapp_settings
    from hermes_cli.config import require_writable_config
    from hermes_cli.webapp_launcher import _managed_refusal
    from hermes_yaml import YAMLError

    touched = {**updates, **{key: None for key in clears}}
    if not touched:
        return None
    if (managed := _managed_refusal(touched)) is not None:
        return managed
    path = target / "config.yaml"
    try:
        require_writable_config(path)
        document = copy.deepcopy(_config_document(target))
    except (OSError, RuntimeError, ValueError, YAMLError) as exc:
        return f"Could not update Webapp settings in {path}: {exc}"
    document = document if isinstance(document, dict) else {}
    raw_block = document.get("webapp")
    if raw_block is not None and not isinstance(raw_block, dict):
        return f"webapp in {path} must be a mapping."
    block = dict(raw_block) if isinstance(raw_block, dict) else {}
    for key, value in updates.items():
        block[key.split(".", 1)[1]] = value
    for key in clears:
        block.pop(key.split(".", 1)[1], None)
    document["webapp"] = block
    if (planned := webapp_settings(target, document=document)).reason:
        return f"The Webapp config is invalid: {planned.reason}."
    return None


def _save_cli_webapp_config(target: Path, updates: dict[str, Any], clears: list[str]) -> list[str]:
    """Apply *updates* and *clears* under ``webapp:`` in *target*'s ``config.yaml`` while preserving
    comments and formatting."""
    from hermes_cli.config import atomic_config_replace, atomic_config_write, read_user_config_raw
    from hermes_cli.config_backend import refusing_locked_omissions
    from hermes_yaml import YAMLError

    if not updates and not clears:
        return []
    path = target / "config.yaml"
    try:
        document = read_user_config_raw(path)
        raw_block = document.get("webapp")
        block = dict(raw_block) if isinstance(raw_block, dict) else {}
        for key, value in updates.items():
            block[key.split(".", 1)[1]] = value
        cleared_any = False
        for key in clears:
            field = key.split(".", 1)[1]
            if field in block:
                del block[field]
                cleared_any = True
        document["webapp"] = block
        writer = atomic_config_replace if cleared_any else atomic_config_write
        with refusing_locked_omissions("webapp"):
            writer(path, document)
    except (OSError, RuntimeError, ValueError, YAMLError) as exc:
        raise WebappAccessError(f"Could not save Webapp settings in {path}: {exc}") from exc

    notes: list[str] = []
    if updates.get("webapp.enabled"):
        notes.append(f"Turned the Webapp on in {path} (webapp.enabled: true).")
    for key in ("webapp.host", "webapp.public_url"):
        if key in updates:
            notes.append(f"Set {key}: {updates[key]} in {path}.")
    if cleared_any:
        notes.append(f"Cleared webapp.public_url in {path}.")
    return notes


def _print_cli_register_summary(target: Path, registration: dict[str, Any], saved_notes: list[str]) -> None:
    from gateway.webapp_listener import webapp_settings
    from hermes_cli.webapp_launcher import _plain_http_note, _restart_hint

    verb = "Updated" if registration.get("updated") else "Registered"
    label = f' "{registration["name"]}"' if registration.get("name") else ""
    print(f"✓ {verb} Webapp OAuth client{label}")
    print(f"  Client ID:    {registration['client_id']}")
    print(f"  Callback URL: {registration['callback']}")
    print(f"  Saved to:     {registration['path']}")
    for note in saved_notes:
        print(f"  {note}")
    if http_note := _plain_http_note(registration["callback"]):
        print(f"\n  ⚠ {http_note}")
    settings = webapp_settings(target)
    restart_cmd = _restart_hint(target)
    print("\n  Next steps:")
    if settings.enabled and (settings.public_url or settings.host not in _LOOPBACK_HOSTS):
        print(f"    • If the gateway is already running, restart it to load the registration: {restart_cmd}")
        print("    • Or start/open the Webapp with: hermes webapp")
    else:
        print("    • Expose the Webapp on your network with: hermes webapp --host 0.0.0.0")
        print(f"    • If the gateway is already running, restart it to load the registration: {restart_cmd}")
    print(f"\n  Manage or revoke this client at {registration['portal']}/local-dashboards")


def _target_home_scope(target: Path):
    """Run Portal registration in *target*'s profile scope (home + secrets) when a named profile
    targets another gateway home (e.g. a multiplexed profile targeting the default gateway)."""
    from contextlib import nullcontext

    from agent.runtime_scope import bind_profile_scope
    from hermes_constants import get_hermes_home

    if Path(target).resolve() == get_hermes_home().resolve():
        return nullcontext()
    return bind_profile_scope(target)


def cmd_webapp_register(args) -> int:
    """``hermes webapp register``: register the gateway Webapp with Nous Portal."""
    import sys

    from hermes_cli.config import is_managed
    from hermes_cli.webapp_launcher import _deleted_profile_refusal, _gateway_home
    from hermes_constants import get_hermes_home

    if is_managed():
        print("✗ `hermes webapp register` is not available in a managed/hosted install.\n"
              "  The Webapp OAuth client is provisioned by the hosting platform.")
        return 1
    home = get_hermes_home()
    if (refusal := _deleted_profile_refusal(home)) is not None:
        print(f"Error: {refusal}", file=sys.stderr)
        return 1
    target = _gateway_home(home)
    try:
        callback_url, updates, clears = _plan_cli_register(target, args)
    except WebappAccessError as exc:
        print(f"✗ {exc}")
        return 1
    if (plan_error := _validate_cli_config_plan(target, updates, clears)) is not None:
        print(f"✗ {plan_error}")
        return 1
    try:
        with _target_home_scope(target):
            registration = _register_nous_sign_in(
                callback_url,
                target_home=target,
                name=getattr(args, "name", None),
                portal_override=getattr(args, "portal_url", None),
            )
        saved_notes = _save_cli_webapp_config(target, updates, clears)
    except WebappAccessError as exc:
        print(f"✗ {exc}")
        return 1
    _print_cli_register_summary(target, registration, saved_notes)
    return 0
