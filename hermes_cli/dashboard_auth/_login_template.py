"""Inline CSS and static artwork for the server-rendered Hermes CN sign-in pages.

Keep the template in the Python package so frozen gateways need no asset
directory. Notice pages never include the credential controls or their CSS.
"""

_LIGHT_MODERN = """\
color-scheme: light;
  --h-bg-chrome: #f5f5f6;
  --h-bg-canvas: #ffffff;
  --h-bg-pane: #ffffff;
  --h-bg-soft: #f5f6f8;
  --h-bg-input: #ffffff;
  --h-bg-code: #f4f5f7;
  --h-fill-subtle: rgba(24, 24, 27, 0.04);
  --h-fill-selected: rgba(24, 24, 27, 0.075);
  --h-line: rgba(24, 24, 27, 0.1);
  --h-line-soft: rgba(24, 24, 27, 0.06);
  --h-line-strong: rgba(24, 24, 27, 0.18);
  --h-text: #18181b;
  --h-text-2: #3f3f46;
  --h-text-3: #575760;
  --h-text-4: #696973;
  --h-brand-mark: #111111;
  --h-accent: #18181b;
  --h-accent-hover: #27272a;
  --h-accent-contrast: #ffffff;
  --h-accent-border: #3f3f46;
  --h-ok: #147537;
  --h-ok-dot: #22c55e;
  --h-ok-soft: rgba(34, 197, 94, 0.1);
  --h-ok-border: rgba(34, 197, 94, 0.3);
  --h-warn: #a14d08;
  --h-warn-dot: #f59e0b;
  --h-err: #c52222;
  --h-err-soft: rgba(239, 68, 68, 0.08);
  --h-err-border: rgba(239, 68, 68, 0.3);
  --h-running-dot: #2563eb;
  --h-done-dot: #a1a1aa;
  --to-dark: inline-flex;
  --to-light: none;
"""

_DARK_MODERN = """\
color-scheme: dark;
  --h-bg-chrome: #0c0c0d;
  --h-bg-canvas: #111111;
  --h-bg-pane: #18181a;
  --h-bg-soft: #1d1d20;
  --h-bg-input: #1b1b1d;
  --h-bg-code: #161618;
  --h-fill-subtle: rgba(255, 255, 255, 0.05);
  --h-fill-selected: rgba(255, 255, 255, 0.09);
  --h-line: rgba(255, 255, 255, 0.095);
  --h-line-soft: rgba(255, 255, 255, 0.06);
  --h-line-strong: rgba(255, 255, 255, 0.18);
  --h-text: #f1f1ef;
  --h-text-2: #d4d4d0;
  --h-text-3: #a8a8a3;
  --h-text-4: #878782;
  --h-brand-mark: #ffffff;
  --h-accent: #f1f1ef;
  --h-accent-hover: #dcdcd8;
  --h-accent-contrast: #111111;
  --h-accent-border: #a1a1aa;
  --h-ok: #34d399;
  --h-ok-dot: #34d399;
  --h-ok-soft: rgba(52, 211, 153, 0.13);
  --h-ok-border: rgba(52, 211, 153, 0.36);
  --h-warn: #fbbf24;
  --h-warn-dot: #fbbf24;
  --h-err: #fd9292;
  --h-err-soft: rgba(248, 113, 113, 0.13);
  --h-err-border: rgba(248, 113, 113, 0.36);
  --h-running-dot: #60a5fa;
  --h-done-dot: #71717a;
  --to-dark: none;
  --to-light: inline-flex;
"""

# Checking the box reverses the OS preference in either direction. This
# also works on the native chooser and OAuth-only page with scripts disabled.
_THEME_CSS = f"""\
:root {{
  {_LIGHT_MODERN}}}
:root:has(#theme-toggle:checked) {{
  {_DARK_MODERN}}}
@media (prefers-color-scheme: dark) {{
  :root {{
  {_DARK_MODERN}  }}
  :root:has(#theme-toggle:checked) {{
  {_LIGHT_MODERN}  }}
}}
"""

_LAYOUT_CSS = """\
:root {
  --h-radius-xs: 4px;
  --h-radius-sm: 6px;
  --h-radius-md: 8px;
  --h-radius-lg: 10px;
  --h-radius-pill: 9999px;
  --h-font-ui: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC",
    "Hiragino Sans GB", "HarmonyOS Sans SC", "Microsoft YaHei UI",
    "Noto Sans CJK SC", system-ui, sans-serif;
  --h-font-mono: "SF Mono", "JetBrains Mono", Menlo, Monaco, Consolas,
    "DejaVu Sans Mono", "PingFang SC", monospace;
  --h-duration-fast: 120ms;
  --h-ease-standard: cubic-bezier(0.2, 0, 0, 1);
}
*, *::before, *::after { box-sizing: border-box; box-shadow: none !important; }
html, body {
  margin: 0;
  padding: 0;
  min-height: 100%;
  background: var(--h-bg-canvas);
  color: var(--h-text);
  font-family: var(--h-font-ui);
  font-size: 14px;
  line-height: 1.5;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  font-variant-east-asian: normal;
  line-break: strict;
  text-size-adjust: 100%;
}
button, input, a { font-family: inherit; }
svg { display: block; flex-shrink: 0; }
[hidden] { display: none !important; }

.login-shell {
  min-height: 100vh;
  min-height: 100dvh;
  width: 100%;
  display: grid;
  grid-template-columns: minmax(0, 56fr) minmax(0, 44fr);
  background: var(--h-bg-canvas);
}
.landing-pane {
  background: var(--h-bg-chrome);
  border-right: 1px solid var(--h-line);
  padding: 32px 48px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  min-width: 0;
}
.landing-inner {
  width: 100%;
  max-width: 584px;
  margin: 0 auto;
  flex: 1 0 auto;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 24px;
}
.brand-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-height: 36px;
}
.brand-lockup {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  color: var(--h-text);
  text-decoration: none;
  min-width: 0;
}
.brand-mark { color: var(--h-brand-mark); background: transparent; border: 0; }
.brand-wording { display: flex; align-items: center; gap: 8px; min-width: 0; }
.brand-name {
  font-size: 14px;
  font-weight: 600;
  letter-spacing: -0.015em;
  line-height: 1.25;
  color: var(--h-text);
  white-space: nowrap;
}
.brand-edition {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border: 1px solid var(--h-line);
  border-radius: var(--h-radius-xs);
  background: var(--h-bg-pane);
  color: var(--h-text-3);
  font-size: 11px;
  font-weight: 500;
  line-height: 1;
  white-space: nowrap;
}
.host-pill {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 24px;
  padding: 0 8px;
  border: 1px solid var(--h-line);
  border-radius: var(--h-radius-sm);
  background: var(--h-bg-pane);
  color: var(--h-text-3);
  font-size: 11.5px;
  font-weight: 500;
  line-height: 1;
  white-space: nowrap;
}
.status-dot {
  width: 6px;
  height: 6px;
  border-radius: var(--h-radius-pill);
  background: var(--h-ok-dot);
  flex-shrink: 0;
}
.landing-body { display: flex; flex-direction: column; gap: 24px; margin: auto 0; }
.hero-copy { display: flex; flex-direction: column; gap: 12px; }
.hero-title {
  margin: 0;
  font-size: 28px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.025em;
  color: var(--h-text);
}
.hero-desc { margin: 0; font-size: 14px; line-height: 1.6; color: var(--h-text-2); max-width: 48ch; }
.mini-workbench {
  border: 1px solid var(--h-line);
  border-radius: var(--h-radius-lg);
  background: var(--h-bg-pane);
  overflow: hidden;
}
.mini-wb-bar {
  height: 36px;
  padding: 0 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  background: var(--h-bg-soft);
  border-bottom: 1px solid var(--h-line-soft);
}
.mini-wb-left { display: flex; align-items: center; gap: 8px; min-width: 0; }
.mini-dots { display: inline-flex; align-items: center; gap: 4px; }
.mini-dots span {
  width: 6px;
  height: 6px;
  border-radius: var(--h-radius-pill);
  background: var(--h-line-strong);
}
.mini-wb-crumb {
  font-size: 11.5px;
  font-weight: 500;
  color: var(--h-text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mini-wb-status {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: var(--h-text-3);
  white-space: nowrap;
}
.mini-wb-body { display: grid; grid-template-columns: 168px minmax(0, 1fr); min-height: 204px; }
.mini-wb-rail {
  background: var(--h-bg-chrome);
  border-right: 1px solid var(--h-line-soft);
  padding: 12px 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.mini-rail-label { padding: 0 8px 4px; font-size: 11px; font-weight: 500; color: var(--h-text-4); }
.mini-session {
  height: 28px;
  padding: 0 8px;
  border-radius: var(--h-radius-sm);
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--h-text-3);
  min-width: 0;
}
.mini-session--active { background: var(--h-fill-selected); color: var(--h-text); font-weight: 500; }
.mini-session__dot {
  width: 6px;
  height: 6px;
  border-radius: var(--h-radius-pill);
  background: var(--h-done-dot);
  flex-shrink: 0;
}
.mini-session__dot--running { background: var(--h-running-dot); }
.mini-session__dot--warn { background: var(--h-warn-dot); }
.mini-session__text { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mini-rail-foot {
  margin-top: auto;
  padding: 8px 8px 0;
  border-top: 1px solid var(--h-line-soft);
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: var(--h-text-4);
}
.mini-wb-chat {
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  background: var(--h-bg-pane);
  min-width: 0;
}
.mini-msg-user {
  align-self: flex-end;
  max-width: 88%;
  padding: 8px 12px;
  border-radius: var(--h-radius-md);
  background: var(--h-bg-soft);
  border: 1px solid var(--h-line-soft);
  font-size: 12px;
  line-height: 1.45;
  color: var(--h-text);
}
.mini-msg-agent { display: flex; flex-direction: column; gap: 8px; }
.mini-agent-head {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  font-weight: 500;
  color: var(--h-text-3);
}
.mini-agent-text { margin: 0; font-size: 12px; line-height: 1.5; color: var(--h-text-2); }
.mini-task-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 12px;
  border-radius: var(--h-radius-sm);
  background: var(--h-bg-soft);
  border: 1px solid var(--h-line-soft);
}
.mini-task-row {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 11.5px;
  line-height: 1.4;
  color: var(--h-text-2);
}
.mini-task-row__ok { color: var(--h-ok); }
.mini-task-row__warn { color: var(--h-warn); }
.mini-composer {
  margin-top: auto;
  height: 32px;
  padding: 0 4px 0 12px;
  border: 1px solid var(--h-line);
  border-radius: var(--h-radius-sm);
  background: var(--h-bg-input);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.mini-composer__placeholder { font-size: 11.5px; color: var(--h-text-4); }
.mini-composer__send {
  width: 24px;
  height: 24px;
  border-radius: var(--h-radius-xs);
  background: var(--h-accent);
  color: var(--h-accent-contrast);
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.feature-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
  padding-top: 20px;
  border-top: 1px solid var(--h-line-soft);
}
.feature-item { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.feature-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--h-text);
}
.feature-title svg { color: var(--h-text-3); }
.feature-desc { margin: 0; font-size: 12px; line-height: 1.5; color: var(--h-text-3); }
.landing-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  font-size: 12px;
  color: var(--h-text-4);
}
.landing-footer__site { font-family: var(--h-font-mono); font-size: 11.5px; color: var(--h-text-4); }

.auth-pane {
  background: var(--h-bg-canvas);
  display: flex;
  flex-direction: column;
  min-width: 0;
  position: relative;
}
.auth-topbar {
  height: 60px;
  padding: 0 32px;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 12px;
  flex-shrink: 0;
}
.mobile-brand { display: none; align-items: center; gap: 8px; min-width: 0; }
.theme-toggle {
  position: relative;
  height: 32px;
  padding: 0 12px;
  border: 1px solid var(--h-line);
  border-radius: var(--h-radius-sm);
  background: var(--h-bg-pane);
  color: var(--h-text-2);
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  cursor: pointer;
  white-space: nowrap;
  transition: background var(--h-duration-fast) var(--h-ease-standard),
              border-color var(--h-duration-fast) var(--h-ease-standard),
              color var(--h-duration-fast) var(--h-ease-standard);
}
.theme-toggle:hover {
  background: var(--h-fill-subtle);
  border-color: var(--h-line-strong);
  color: var(--h-text);
}
.theme-toggle:has(:focus-visible) { outline: 2px solid var(--h-accent); outline-offset: 2px; }
main {
  flex: 1 0 auto;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 16px 32px 48px;
  width: 100%;
}
.auth-panel {
  overflow-wrap: anywhere;
  width: 100%;
  max-width: 368px;
  display: flex;
  flex-direction: column;
}
.auth-header { display: flex; flex-direction: column; gap: 8px; margin-bottom: 24px; }
.auth-badge {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 24px;
  padding: 0 8px;
  border-radius: var(--h-radius-xs);
  background: var(--h-bg-soft);
  border: 1px solid var(--h-line);
  color: var(--h-text-3);
  font-size: 11.5px;
  font-weight: 500;
  line-height: 1;
  margin-bottom: 4px;
}
.auth-title {
  margin: 0;
  font-size: 22px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.02em;
  color: var(--h-text);
}
.subtitle { margin: 0; font-size: 13px; line-height: 1.55; color: var(--h-text-3); }
.mobile-brand .brand-mark { width: 24px; height: 24px; }
#theme-toggle {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  margin: 0;
  opacity: 0;
  cursor: pointer;
}
.to-dark, .to-light { align-items: center; gap: 8px; }
.to-dark { display: var(--to-dark); }
.to-light { display: var(--to-light); }

.security-hints {
  margin-top: 24px;
  padding: 12px;
  border-radius: var(--h-radius-md);
  background: var(--h-bg-soft);
  border: 1px solid var(--h-line-soft);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.hint-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--h-text-3);
}
.hint-row__icon {
  width: 14px;
  height: 18px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: var(--h-text-4);
}
.hint-row--http .hint-row__icon { color: var(--h-warn); }

.mobile-footer {
  display: none;
  padding: 16px 20px 24px;
  text-align: center;
  font-size: 11.5px;
  color: var(--h-text-4);
}
@media (max-width: 840px) {
  .login-shell { grid-template-columns: minmax(0, 1fr); }
  .landing-pane { display: none; }
  .auth-topbar {
    height: 56px;
    padding: 0 20px;
    justify-content: space-between;
    border-bottom: 1px solid var(--h-line-soft);
    background: var(--h-bg-chrome);
  }
  .mobile-brand { display: inline-flex; }
  main { justify-content: flex-start; padding: 24px 20px 20px; }
  .auth-panel { max-width: 100%; }
  .auth-header { margin-bottom: 20px; }
  .auth-title { font-size: 20px; }
  .security-hints { margin-top: 20px; }
  .mobile-footer { display: block; }
}
@media (max-width: 360px) {
  .mobile-brand .brand-edition { display: none; }
}
@media (min-width: 841px) and (max-width: 1040px) {
  .landing-pane { padding: 32px 24px; }
  .mini-wb-body { grid-template-columns: 136px minmax(0, 1fr); }
}
"""

PAGE_CSS = _THEME_CSS + _LAYOUT_CSS

NOTICE_CSS = """\
.notice-box { display: flex; flex-direction: column; gap: 16px; }
.notice-icon {
  width: 40px;
  height: 40px;
  border-radius: var(--h-radius-md);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--h-line);
  background: var(--h-bg-soft);
  color: var(--h-text-2);
  margin-bottom: 4px;
}
.notice-icon--ok {
  background: var(--h-ok-soft);
  border-color: var(--h-ok-border);
  color: var(--h-ok);
}
.code-panel {
  padding: 12px 16px;
  border-radius: var(--h-radius-md);
  background: var(--h-bg-code);
  border: 1px solid var(--h-line);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.code-panel__label { font-size: 11.5px; font-weight: 500; color: var(--h-text-3); }
.code-row { display: flex; flex-direction: column; gap: 4px; }
.code-row__key { font-size: 11.5px; color: var(--h-text-4); }
.code-row code {
  font-family: var(--h-font-mono);
  font-size: 12px;
  line-height: 1.5;
  color: var(--h-text);
  word-break: break-all;
}
.inline-code {
  font-family: var(--h-font-mono);
  font-size: 12px;
  padding: 0 4px;
  border-radius: var(--h-radius-xs);
  background: var(--h-bg-code);
  border: 1px solid var(--h-line-soft);
  color: var(--h-text);
}
.notice-note { margin: 0; font-size: 12.5px; line-height: 1.6; color: var(--h-text-3); }
.notice-box .auth-header { margin-bottom: 0; }
.notice-box .security-hints { margin-top: 4px; }
"""

PROVIDER_CSS = """\
.provider-list { display: flex; flex-direction: column; gap: 12px; }
.provider-form { display: flex; flex-direction: column; gap: 16px; }
.form-title { font-size: 12px; font-weight: 500; color: var(--h-text-3); line-height: 1.3; }
.field { display: flex; flex-direction: column; gap: 8px; }
.field-label { font-size: 12.5px; font-weight: 500; line-height: 1.3; color: var(--h-text-2); }
.field-input {
  width: 100%;
  height: 40px;
  padding: 0 12px;
  border: 1px solid var(--h-line-strong);
  border-radius: var(--h-radius-sm);
  background: var(--h-bg-input);
  color: var(--h-text);
  font-size: 14px;
  line-height: 1.4;
  outline: none;
  transition: border-color var(--h-duration-fast) var(--h-ease-standard),
              background-color var(--h-duration-fast) var(--h-ease-standard);
}
.field-input::placeholder { color: var(--h-text-4); }
.field-input:hover:not(:disabled) { border-color: var(--h-accent-border); }
.field-input:focus,
.field-input:focus-visible { border-color: var(--h-accent); }
.field-input[aria-invalid="true"] { border-color: var(--h-err); }
.password-wrap { position: relative; display: flex; align-items: center; }
.field-input--password { padding-right: 44px; }
.pw-toggle {
  position: absolute;
  right: 4px;
  top: 50%;
  transform: translateY(-50%);
  width: 32px;
  height: 32px;
  padding: 0;
  border: 0;
  border-radius: var(--h-radius-xs);
  background: transparent;
  color: var(--h-text-3);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: background var(--h-duration-fast) var(--h-ease-standard),
              color var(--h-duration-fast) var(--h-ease-standard);
}
.pw-toggle:hover { background: var(--h-fill-subtle); color: var(--h-text); }
.pw-toggle:focus-visible { outline: 2px solid var(--h-accent); outline-offset: 0; }
.form-error {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--h-err-border);
  border-radius: var(--h-radius-sm);
  background: var(--h-err-soft);
  color: var(--h-err);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.45;
}
.form-error[hidden] { display: none; }
.form-error::before {
  content: "";
  width: 16px;
  height: 16px;
  flex: 0 0 16px;
  background-color: currentColor;
  --alert-icon: url("data:image/svg+xml,%3Csvg xmlns='http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg' viewBox='0 0 16 16' fill='none'%3E%3Ccircle cx='8' cy='8' r='6.25' stroke='black' stroke-width='1.5'/%3E%3Cpath d='M8 4.75V8.5' stroke='black' stroke-width='1.5' stroke-linecap='round'/%3E%3Ccircle cx='8' cy='11.25' r='0.85' fill='black'/%3E%3C/svg%3E") center / contain no-repeat;
  -webkit-mask: var(--alert-icon);
  mask: var(--alert-icon);
}
button.provider-btn,
a.provider-btn {
  appearance: none;
  width: 100%;
  min-height: 40px;
  padding: 8px 16px;
  border-radius: var(--h-radius-sm);
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.4;
  text-align: center;
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  cursor: pointer;
  transition: background-color var(--h-duration-fast) var(--h-ease-standard),
              border-color var(--h-duration-fast) var(--h-ease-standard),
              color var(--h-duration-fast) var(--h-ease-standard),
              transform var(--h-duration-fast) var(--h-ease-standard),
              opacity var(--h-duration-fast) var(--h-ease-standard);
}
button.provider-btn {
  background: var(--h-accent);
  color: var(--h-accent-contrast);
  border: 1px solid var(--h-accent);
  margin-top: 4px;
}
button.provider-btn:hover:not(:disabled) {
  background: var(--h-accent-hover);
  border-color: var(--h-accent-hover);
}
button.provider-btn:active:not(:disabled) { transform: scale(0.99); }
button.provider-btn:disabled { opacity: 0.55; cursor: not-allowed; }
a.provider-btn {
  background: var(--h-bg-pane);
  color: var(--h-text);
  border: 1px solid var(--h-line-strong);
}
a.provider-btn:hover { background: var(--h-fill-subtle); border-color: var(--h-accent-border); }
a.provider-btn:active { transform: scale(0.99); }
.provider-list[data-mode="oauth-only"] a.provider-btn:first-child {
  background: var(--h-accent);
  color: var(--h-accent-contrast);
  border-color: var(--h-accent);
}
.provider-list[data-mode="oauth-only"] a.provider-btn:first-child:hover {
  background: var(--h-accent-hover);
  border-color: var(--h-accent-hover);
}
button.provider-btn:focus-visible,
a.provider-btn:focus-visible { outline: 2px solid var(--h-accent); outline-offset: 2px; }
.auth-divider {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 8px;
  color: var(--h-text-4);
  font-size: 12px;
  line-height: 1;
}
.auth-divider::before,
.auth-divider::after { content: ""; flex: 1; height: 1px; background: var(--h-line-soft); }
.pw-toggle[aria-pressed="false"] .eye-off,
.pw-toggle[aria-pressed="true"] .eye-open { display: none; }
@media (max-width: 840px) {
  .field-input { height: 44px; font-size: 16px; }
  .provider-form:has(.form-error:not([hidden])) { gap: 12px; }
  button.provider-btn, a.provider-btn { min-height: 44px; font-size: 14px; }
}
"""

_BRAND_MARK = """\
<svg class="brand-mark" viewBox="0 0 600 600" width="28" height="28" fill="none" aria-hidden="true">
  <g transform="translate(48 118.56) scale(0.84)" fill="none" stroke="currentColor" stroke-linecap="butt" stroke-linejoin="round">
    <g stroke-width="4">
      <polyline points="24,408 288,56 576,408"/>
      <polyline points="24,408 276,88 576,408"/>
      <polyline points="24,408 264,120 576,408"/>
      <polyline points="24,408 252,152 576,408"/>
      <polyline points="24,408 240,184 576,408"/>
      <polyline points="24,408 228,216 576,408"/>
      <polyline points="24,408 216,248 576,408"/>
      <polyline points="24,408 204,280 576,408"/>
      <polyline points="24,408 192,312 576,408"/>
      <polyline points="24,408 180,344 576,408"/>
      <polyline points="24,408 168,376 576,408"/>
    </g>
    <line x1="300" y1="24" x2="156" y2="408" stroke-width="4"/>
    <polygon points="24,408 300,24 576,408" stroke-width="6"/>
  </g>
</svg>
"""

LANDING = f"""\
<aside class="landing-pane" aria-label="Hermes Agent 中文社区网页工作台简介">
  <div class="landing-inner">

    <header class="brand-header">
      <div class="brand-lockup">
        {_BRAND_MARK}
        <span class="brand-wording">
          <span class="brand-name">Hermes Agent</span>
          <span class="brand-edition">中文社区版</span>
        </span>
      </div>
      <div class="host-pill">
        <span class="status-dot" aria-hidden="true"></span>
        <span>本地自托管 · 网页工作台</span>
      </div>
    </header>

    <div class="landing-body">
      <div class="hero-copy">
        <h2 class="hero-title">在任意浏览器，<br>直连本机 Hermes 工作台</h2>
        <p class="hero-desc">通过手机或局域网电脑直接访问本机内核，<br>随时续聊、查看后台任务并处理待确认请求。</p>
      </div>

      <div class="mini-workbench" aria-hidden="true">
        <div class="mini-wb-bar">
          <div class="mini-wb-left">
            <span class="mini-dots"><span></span><span></span><span></span></span>
            <span class="mini-wb-crumb">默认档案 / 网页工作台</span>
          </div>
          <span class="mini-wb-status">
            <span class="status-dot"></span>
            <span>本机内核在线</span>
          </span>
        </div>
        <div class="mini-wb-body">
          <div class="mini-wb-rail">
            <div class="mini-rail-label">最近会话</div>
            <div class="mini-session mini-session--active">
              <span class="mini-session__dot mini-session__dot--running"></span>
              <span class="mini-session__text">项目周报汇总</span>
            </div>
            <div class="mini-session">
              <span class="mini-session__dot mini-session__dot--warn"></span>
              <span class="mini-session__text">配置变更确认</span>
            </div>
            <div class="mini-session">
              <span class="mini-session__dot"></span>
              <span class="mini-session__text">文档结构梳理</span>
            </div>
            <div class="mini-rail-foot">
              <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
                <rect x="2.5" y="3" width="11" height="10" rx="2"/>
                <path d="M6 3v10"/>
              </svg>
              <span>多档案共用本机状态</span>
            </div>
          </div>
          <div class="mini-wb-chat">
            <div class="mini-msg-user">整理今天的改动摘要，并列出需要我确认的事项。</div>
            <div class="mini-msg-agent">
              <div class="mini-agent-head">
                <svg class="brand-mark" viewBox="0 0 600 600" width="14" height="14" fill="none">
                  <g transform="translate(48 118.56) scale(0.84)" fill="none" stroke="currentColor" stroke-linecap="butt" stroke-linejoin="round">
                    <line x1="300" y1="24" x2="156" y2="408" stroke-width="14"/>
                    <polygon points="24,408 300,24 576,408" stroke-width="18"/>
                  </g>
                </svg>
                <span>Hermes</span>
              </div>
              <p class="mini-agent-text">已完成本机记录整理，以下两项等待你确认：</p>
              <div class="mini-task-list">
                <div class="mini-task-row">
                  <svg class="mini-task-row__ok" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M3.5 8.5L6.5 11.5L12.5 4.5"/>
                  </svg>
                  <span>工作区会话历史已与桌面端同步</span>
                </div>
                <div class="mini-task-row">
                  <svg class="mini-task-row__warn" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="8" cy="8" r="5.5"/>
                    <path d="M8 5.25V8.25"/>
                    <circle cx="8" cy="10.75" r="0.6" fill="currentColor" stroke="none"/>
                  </svg>
                  <span>待确认：更新局域网远程访问配置</span>
                </div>
              </div>
            </div>
            <div class="mini-composer">
              <span class="mini-composer__placeholder">输入消息或使用 / 指令…</span>
              <span class="mini-composer__send">
                <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M8 12V4"/>
                  <path d="M4.5 7.5L8 4l3.5 3.5"/>
                </svg>
              </span>
            </div>
          </div>
        </div>
      </div>

      <div class="feature-grid">
        <div class="feature-item">
          <div class="feature-title">
            <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M2.5 5.5L8 2.5l5.5 3L8 8.5l-5.5-3Z"/>
              <path d="M2.5 8.5L8 11.5l5.5-3"/>
              <path d="M2.5 11.5L8 14.5l5.5-3"/>
            </svg>
            <span>多档案会话同步</span>
          </div>
          <p class="feature-desc">与桌面端共用本机档案与历史，<br>切换设备即可继续对话。</p>
        </div>
        <div class="feature-item">
          <div class="feature-title">
            <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M8 2L3 4.2v3.6c0 3.1 2.1 5.6 5 6.4 2.9-.8 5-3.3 5-6.4V4.2L8 2Z"/>
              <path d="M5.75 8.25L7.25 9.75L10.5 6.5"/>
            </svg>
            <span>本机数据不出境</span>
          </div>
          <p class="feature-desc">会话、记忆与凭证均留在本机，<br>不经任何第三方中转。</p>
        </div>
        <div class="feature-item">
          <div class="feature-title">
            <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <circle cx="8" cy="8" r="5.75"/>
              <path d="M2.5 8h11"/>
              <path d="M8 2.25c1.7 1.6 2.5 3.6 2.5 5.75S9.7 12.15 8 13.75C6.3 12.15 5.5 10.15 5.5 8S6.3 3.85 8 2.25Z"/>
            </svg>
            <span>兼容自有反代</span>
          </div>
          <p class="feature-desc">支持局域网直连、Tailscale，<br>兼容自定义 HTTPS 代理。</p>
        </div>
      </div>
    </div>

    <footer class="landing-footer">
      <span>Hermes Agent 中文社区维护</span>
      <span class="landing-footer__site">hermesagent.org.cn</span>
    </footer>

  </div>
</aside>
"""

TOPBAR = f"""\
<div class="auth-topbar">
  <div class="mobile-brand">
    {_BRAND_MARK}
    <span class="brand-name">Hermes Agent</span>
    <span class="brand-edition">网页工作台</span>
  </div>
  <label class="theme-toggle">
    <input id="theme-toggle" type="checkbox" aria-label="切换浅色或深色外观" autocomplete="off">
    <span class="to-dark">
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M13.2 9.9A5.4 5.4 0 0 1 6.1 2.8a5.5 5.5 0 1 0 7.1 7.1Z"/>
      </svg>
      深色
    </span>
    <span class="to-light">
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <circle cx="8" cy="8" r="3"/>
        <path d="M8 1.75v1.5M8 12.75v1.5M1.75 8h1.5M12.75 8h1.5M3.58 3.58l1.06 1.06M11.36 11.36l1.06 1.06M12.42 3.58l-1.06 1.06M4.64 11.36l-1.06 1.06"/>
      </svg>
      浅色
    </span>
  </label>
</div>
"""

PASSWORD_HINTS = """\
<div class="security-hints">
  <div class="hint-row hint-row--http" hidden>
    <span class="hint-row__icon" aria-hidden="true">
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
        <path d="M8 2.25L2.75 4.4v3.4c0 3 2.1 5.35 5.25 6.2 3.15-.85 5.25-3.2 5.25-6.2V4.4L8 2.25Z"/>
        <path d="M8 5.75v2.75"/>
        <circle cx="8" cy="10.75" r="0.6" fill="currentColor" stroke="none"/>
      </svg>
    </span>
    <span>当前为局域网 HTTP 连接，仅建议在可信网络中使用。</span>
  </div>
  <div class="hint-row">
    <span class="hint-row__icon" aria-hidden="true">
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
        <rect x="3.25" y="7" width="9.5" height="6.5" rx="1.5"/>
        <path d="M5.5 7V5.25a2.5 2.5 0 0 1 5 0V7"/>
      </svg>
    </span>
    <span>忘记密码可在桌面端「设置 → 远程网页访问」中重置。</span>
  </div>
</div>
"""

INFO_ICON = """\
<span class="hint-row__icon" aria-hidden="true">
  <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">
    <circle cx="8" cy="8" r="5.75"/>
    <path d="M8 7v3.25"/>
    <circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none"/>
  </svg>
</span>
"""

TOKEN_BADGE = """\
<span class="auth-badge">
  <svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor"
       stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <circle cx="5.75" cy="8" r="2.75"/>
    <path d="M8.5 8h5.25M11.5 8v2.25"/>
  </svg>
  <span>仅令牌鉴权模式</span>
</span>
"""

KEY_ICON = """\
<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
  <circle cx="5.75" cy="8" r="2.75"/>
  <path d="M8.5 8h5.25M11.5 8v2.25M13.5 8v1.5"/>
</svg>
"""

GITHUB_ICON = """\
<svg viewBox="0 0 16 16" width="15" height="15" fill="currentColor" aria-hidden="true">
  <path fill-rule="evenodd" d="M8 1.5a6.5 6.5 0 0 0-2.05 12.67c.32.06.44-.14.44-.31v-1.1c-1.8.39-2.18-.87-2.18-.87-.3-.75-.72-.95-.72-.95-.59-.4.04-.4.04-.4.65.05.99.67.99.67.58 1 1.52.71 1.89.54.06-.42.23-.71.41-.87-1.44-.16-2.95-.72-2.95-3.2 0-.71.25-1.29.67-1.74-.07-.16-.29-.82.06-1.72 0 0 .55-.17 1.79.67a6.2 6.2 0 0 1 3.26 0c1.24-.84 1.79-.67 1.79-.67.35.9.13 1.56.06 1.72.42.45.67 1.03.67 1.74 0 2.49-1.52 3.04-2.96 3.2.23.2.44.6.44 1.21v1.8c0 .17.12.37.45.31A6.5 6.5 0 0 0 8 1.5Z"/>
</svg>
"""

PASSWORD_TOGGLE = """\
<button type="button" class="pw-toggle" aria-label="显示密码" aria-pressed="false">
  <svg class="eye-open" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M1.75 8S4.1 3.75 8 3.75 14.25 8 14.25 8 11.9 12.25 8 12.25 1.75 8 1.75 8Z"/>
    <circle cx="8" cy="8" r="2"/>
  </svg>
  <svg class="eye-off" viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M6.6 3.95A6.2 6.2 0 0 1 8 3.75c3.9 0 6.25 4.25 6.25 4.25a11.2 11.2 0 0 1-1.95 2.45"/>
    <path d="M9.4 12.05A6.2 6.2 0 0 1 8 12.25C4.1 12.25 1.75 8 1.75 8a11.3 11.3 0 0 1 2.7-2.95"/>
    <path d="M6.6 6.6a2 2 0 0 0 2.8 2.8"/>
    <path d="M2.25 2.25l11.5 11.5"/>
  </svg>
</button>
"""
