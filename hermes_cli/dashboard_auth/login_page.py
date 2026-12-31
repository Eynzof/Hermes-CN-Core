"""Server-rendered Hermes CN sign-in pages, independent of the SPA and external assets.

Only credential forms need JavaScript. OAuth and native choices are regular
links and all pages can switch colour schemes without running a script.
"""
from __future__ import annotations

import html
from string import Template
from urllib.parse import quote, urlencode

from hermes_cli.dashboard_auth import _login_template as ui
from hermes_cli.dashboard_auth.base import DashboardAuthProvider
from hermes_cli.dashboard_auth.registry import list_interactive_providers, list_session_providers


def _page(title: str, content: str, *, prefix: str = "", controls: bool = False,
          script: str = "") -> str:
    """Insert rendered fragments once. CSS, scripts and escaped data are never re-templated."""
    mount = f' data-prefix="{html.escape(prefix, quote=True)}"' if prefix else ""
    return f"""\
<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title, quote=True)} — Hermes Agent 中文社区</title>
<style>
{ui.PAGE_CSS}
{ui.PROVIDER_CSS if controls else ui.NOTICE_CSS}
</style>
</head>
<body class="login-shell">
{ui.LANDING}
<div class="auth-pane">
  {ui.TOPBAR}
  <main{mount}>
    <div class="auth-panel">
      {content}
    </div>
  </main>
  <footer class="mobile-footer">Hermes Agent 中文社区维护 · 本地自托管工作台</footer>
</div>
{script}
</body>
</html>
"""


def _hint(message: str) -> str:
    return f"""\
<div class="security-hints">
  <div class="hint-row">{ui.INFO_ICON}<span>{html.escape(message, quote=True)}</span></div>
</div>"""


def _notice(title: str, subtitle_html: str, *, badge: str = "", detail: str = "",
            prefix: str = "") -> str:
    content = f"""\
<div class="notice-box">
  <div class="auth-header">
    {badge}
    <h1 class="auth-title">{html.escape(title, quote=True)}</h1>
    <p class="subtitle">{subtitle_html}</p>
  </div>
  {detail}
</div>"""
    return _page(title, content, prefix=prefix)


_EMPTY_HTML = "当前工作台未配置可用的登录方式。请在本机设置用户名和密码，或配置 OAuth 身份提供方。"


def _empty_page(prefix: str) -> str:
    return _notice(
        "暂时无法登录", _EMPTY_HTML, prefix=prefix,
        detail=_hint("如仅需本机访问，可将监听地址设为 127.0.0.1，通过 SSH 隧道或 Tailscale 连接。"),
    )


# Substitute escaped values only in this fragment, never in the surrounding page.
_TOKEN_MODE_HTML = Template("""\
<div class="code-panel">
  <div class="code-panel__label">支持的凭证传递方式</div>
  <div class="code-row">
    <span class="code-row__key">HTTP 接口请求头</span>
    <code>Authorization: Bearer &lt;token&gt;</code>
  </div>
  <div class="code-row">
    <span class="code-row__key">WebSocket 升级路径</span>
    <code>${prefix}/api/ws?token=&lt;token&gt;</code>
  </div>
</div>
<p class="notice-note">若使用 Hermes Agent 中文社区桌面端连接此远程网关，请在远程连接配置的「会话令牌」栏中填入部署凭证。</p>""")


def render_private_launch_html(surface: str = "webapp") -> str:
    """Loopback listeners require their own launch link, never browser login cookies."""
    if surface == "dashboard":
        return _notice(
            "请通过启动链接打开控制台",
            '在本机终端执行 <code class="inline-code">hermes dashboard</code>，使用生成的一次性链接打开控制台。',
            detail=_hint("本机控制台仅支持启动链接，不接受浏览器登录凭证。"),
        )
    return _notice(
        "请通过启动链接打开工作台",
        '在本机终端执行 <code class="inline-code">hermes webapp</code>，使用生成的专用链接打开工作台。',
        detail=_hint("当前仅允许本机通过启动链接访问。如需通过网络登录，请绑定非回环地址或设置 webapp.public_url。"),
    )


def render_native_sign_in_done_html() -> str:
    """A repeated callback completes only the browser step, never the app's code exchange."""
    return _notice(
        "可以返回应用了",
        "浏览器侧的授权步骤已完成。你可以关闭当前标签页，切回 Hermes 应用继续使用。",
        badge="""<div class="notice-icon notice-icon--ok" aria-hidden="true">
          <svg viewBox="0 0 20 20" width="20" height="20" fill="none" stroke="currentColor"
               stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
            <path d="M4.5 10.5L8.25 14.25L15.5 6.25"/>
          </svg>
        </div>""",
        detail=_hint("本页面不保存登录凭证，桌面端将在后台独立完成一次性授权码交换。"),
    )


# The script reads all deployment and provider data from HTML attributes.
# Never embed request values in executable code.
_PASSWORD_FORM_SCRIPT = """\
<script>
(function () {
  const prefix = document.querySelector('main').getAttribute('data-prefix') || '';
  document.querySelector('.hint-row--http').hidden = location.protocol !== 'http:';
  document.querySelectorAll('form.provider-form').forEach(function (form) {
    const password = form.querySelector('input[name=password]');
    const toggle = form.querySelector('.pw-toggle');
    const err = form.querySelector('.form-error');
    const btn = form.querySelector('button[type=submit]');

    toggle.addEventListener('click', function () {
      const visible = password.type === 'password';
      password.type = visible ? 'text' : 'password';
      toggle.setAttribute('aria-pressed', String(visible));
      toggle.setAttribute('aria-label', visible ? '隐藏密码' : '显示密码');
    });

    function clearError() {
      err.hidden = true;
      err.textContent = '';
      password.removeAttribute('aria-invalid');
    }

    function showError(msg) {
      err.textContent = msg;
      err.hidden = false;
      btn.disabled = false;
    }

    form.addEventListener('input', clearError);
    form.addEventListener('submit', async function (ev) {
      ev.preventDefault();
      if (btn.disabled) return;
      clearError();
      btn.disabled = true;
      const body = {
        provider: form.getAttribute('data-provider'),
        username: form.querySelector('input[name=username]').value,
        password: password.value,
        next: form.querySelector('input[name=next]').value
      };
      try {
        const resp = await fetch(prefix + '/auth/password-login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
          credentials: 'same-origin'
        });
        if (resp.ok) {
          const data = await resp.json();
          window.location.assign((data && data.next) || (prefix + '/'));
        } else if (resp.status === 429) {
          showError('登录尝试过于频繁，请稍后再试。');
        } else if (resp.status === 401) {
          password.setAttribute('aria-invalid', 'true');
          showError('用户名或密码不正确，请核对后重试。');
        } else {
          showError('登录失败，请稍后重试。');
        }
      } catch {
        showError('网络连接异常，请检查网络后重试。');
      }
    });
  });
})();
</script>
"""


def _provider_name(provider: DashboardAuthProvider) -> str:
    # Localize the bundled labels without changing provider IDs or custom labels.
    label = {"Username & Password": "用户名和密码", "Nous Research": "Nous"}.get(
        provider.display_name, provider.display_name)
    return html.escape(label, quote=True)


def _render_password_form(provider: DashboardAuthProvider, next_path: str, *,
                          index: int, show_name: bool) -> str:
    """Index field IDs by form so labels and toggles work with multiple password providers."""
    title = f'<div class="form-title">{_provider_name(provider)}</div>' if show_name else ""
    return f"""\
<form class="provider-form" data-provider="{html.escape(provider.name, quote=True)}" method="post" autocomplete="on">
  {title}
  <input type="hidden" name="next" value="{html.escape(next_path, quote=True)}">
  <div class="field">
    <label class="field-label" for="username-{index}">用户名</label>
    <input class="field-input" id="username-{index}" type="text" name="username" autocomplete="username"
           autocapitalize="none" autocorrect="off" spellcheck="false" placeholder="请输入用户名" required>
  </div>
  <div class="field">
    <label class="field-label" for="password-{index}">密码</label>
    <div class="password-wrap">
      <input class="field-input field-input--password" id="password-{index}" type="password" name="password"
             autocomplete="current-password" placeholder="请输入密码" required>
      {ui.PASSWORD_TOGGLE}
    </div>
  </div>
  <div class="form-error" role="alert" hidden></div>
  <button class="provider-btn" type="submit">登录</button>
</form>"""


def _provider_link(provider: DashboardAuthProvider, href: str) -> str:
    """The exact anchor shape is also consumed by the native sign-in flow tests."""
    safe_href = html.escape(href, quote=True)
    icon = ui.GITHUB_ICON if provider.name == "github" else ui.KEY_ICON
    label = _provider_name(provider)
    action = "单点登录" if provider.name == "oidc" else "账号登录"
    if getattr(provider, "supports_password", False):
        action = "登录"
    return f'<a class="provider-btn" href="{safe_href}">{icon}<span>使用 {label} {action}</span></a>'


def _choices(links: list[str], prefix: str, *, native: bool = False) -> str:
    hint = ("授权完成后，请返回 Hermes 应用继续使用。" if native
            else "授权完成后将自动跳回当前工作台页面，无需额外脚本。")
    return _page("选择登录方式", f"""\
<div class="auth-header">
  <h1 class="auth-title">选择登录方式</h1>
  <p class="subtitle">选择本机已配置的身份提供方以继续访问工作台。</p>
</div>
<div class="provider-list" data-mode="oauth-only">
  {''.join(links)}
</div>
{_hint(hint)}""", prefix=prefix, controls=True)


def render_login_html(*, next_path: str = "", prefix: str = "") -> str:
    """Render GET /login. The route validates next_path and the proxy mount."""
    providers = list_session_providers()
    if not providers:
        return _empty_page(prefix)
    interactive = list_interactive_providers()
    if not interactive:
        names = "、".join(html.escape(p.display_name, quote=True) for p in providers)
        return _notice(
            "请使用访问令牌接入",
            f'当前部署仅启用了预置凭证，未开启浏览器交互式登录。当前提供方：<span class="inline-code">{names}</span>',
            badge=ui.TOKEN_BADGE,
            detail=_TOKEN_MODE_HTML.substitute(prefix=html.escape(prefix, quote=True)),
            prefix=prefix,
        )

    passwords = []
    links = []
    next_qs = f"&next={quote(next_path, safe='')}" if next_path else ""
    for provider in interactive:
        if getattr(provider, "supports_password", False):
            passwords.append(provider)
        else:
            name = quote(provider.name, safe="")
            links.append(_provider_link(provider, f"{prefix}/auth/login?provider={name}{next_qs}"))
    if not passwords:
        return _choices(links, prefix)

    forms = [_render_password_form(p, next_path, index=i, show_name=len(passwords) > 1)
             for i, p in enumerate(passwords)]
    subtitle = "输入本机配置的访问账号与密码以继续。"
    if links:
        subtitle = "使用本机账号或外部身份提供方登录工作台。"
        forms.append('<div class="auth-divider"><span>或使用外部账号登录</span></div>')
    return _page("登录工作台", f"""\
<div class="auth-header">
  <h1 class="auth-title">登录工作台</h1>
  <p class="subtitle">{subtitle}</p>
</div>
<div class="provider-list">
  {''.join(forms + links)}
</div>
{ui.PASSWORD_HINTS}""", prefix=prefix, controls=True, script=_PASSWORD_FORM_SCRIPT)


def render_native_provider_choice_html(
        *, providers, authorize_path: str, code_challenge: str,
        code_challenge_method: str, redirect_uri: str, state: str,
        prefix: str = "") -> str:
    """Re-enter the caller's already prefixed authorize route with the same PKCE inputs."""
    common = {"code_challenge": code_challenge, "code_challenge_method": code_challenge_method,
              "redirect_uri": redirect_uri, "state": state}
    links = []
    for provider in providers:
        query = urlencode({**common, "provider": provider.name})
        links.append(_provider_link(provider, f"{authorize_path}?{query}"))
    return _choices(links, prefix, native=True) if links else _empty_page(prefix)
