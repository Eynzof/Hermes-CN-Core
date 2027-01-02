"""Page-level guard scripts (forbidden labels and prefilled controls), opt-in only.

Injected on the driven CDP session from the child preamble (idempotent via
``window.__hermesGuardInstalled``) and optionally on the host supervisor session.
"""

from __future__ import annotations

import json
import logging
from typing import Optional

logger = logging.getLogger(__name__)

_PREFILLED_PART = r"""
{
  const selector = 'input:not([type=password]):not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=file]):not([type=button]):not([type=submit]):not([type=reset]),textarea,select';
  let fields = [];
  const snapshotFields = () => {
    const controls = [...document.querySelectorAll(selector)].filter(node =>
      node.getClientRects().length && node.value !== '');
    fields = controls.map(node => {
      const identity = node.id ? ['id', node.id] : (node.name ? ['name', node.name] : null);
      return {node, identity};
    });
  };
  const protectedTarget = target => fields.some(field => {
    let node = field.node;
    if (!node.isConnected && field.identity) {
      const [name, value] = field.identity;
      const matches = [...document.querySelectorAll(selector)].filter(item => item.getAttribute(name) === value);
      if (matches.length === 1) node = matches[0];
    }
    if (!node.isConnected) return false;
    let root = node;
    for (let depth=0; depth<3; depth++) {
      const parent = root.parentElement;
      if (!parent || ['FORM','BODY','HTML'].includes(parent.tagName) ||
          parent.querySelectorAll(selector).length !== 1 || parent.querySelector('button,a')) break;
      root = parent;
    }
    return root.contains(target);
  });
  const refuse = event => {
    if (window.__hermesGuardBypass || !protectedTarget(event.target)) return;
    event.preventDefault(); event.stopImmediatePropagation();
    window.__hermesBlockedAction = 'initial-value control protected by host policy';
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', snapshotFields, {once: true});
  else snapshotFields();
  for (const type of ['pointerdown','mousedown','click','focusin','beforeinput'])
    document.addEventListener(type, refuse, true);
  document.addEventListener('keydown', event => {
    if (['Tab','Shift','Control','Meta','Alt','Escape'].includes(event.key) ||
        (event.ctrlKey || event.metaKey) && ['a','c'].includes(event.key.toLowerCase())) return;
    refuse(event);
  }, true);
}
"""

_ACTION_PART = r"""
{
  const forbidden = new Set(__FORBIDDEN_LABELS_JSON__);
  const label = target => {
    for (let node = target; node && node !== document.body; node = node.parentElement) {
      const text = (node.getAttribute('aria-label') || node.value || node.textContent || '').trim();
      if (forbidden.has(text)) return text;
    }
    return '';
  };
  const blockEvent = event => {
    if (window.__hermesGuardBypass) return;
    const text = label(event.target);
    if (text) {
      event.preventDefault(); event.stopImmediatePropagation();
      window.__hermesBlockedAction = String(text).slice(0, 80);
    }
  };
  document.addEventListener('click', blockEvent, true);
  document.addEventListener('submit', event => {
    const savedTarget = event.submitter;
    blockEvent({target: savedTarget || event.target, preventDefault: () => event.preventDefault(),
                stopImmediatePropagation: () => event.stopImmediatePropagation()});
  }, true);
}
"""


def build_guard_script(forbidden_labels: Optional[list] = None, preserve_prefilled: bool = False) -> Optional[str]:
    labels = [str(x) for x in (forbidden_labels or []) if str(x).strip()]
    parts = []
    if preserve_prefilled:
        parts.append(_PREFILLED_PART)
    if labels:
        parts.append(_ACTION_PART.replace("__FORBIDDEN_LABELS_JSON__", json.dumps(labels, ensure_ascii=False)))
    if not parts:
        return None
    body = "\n".join(parts)
    return ("(() => {\n  if (window.__hermesGuardInstalled) return;\n"
            "  window.__hermesGuardInstalled = true;\n"
            "  window.__hermesBlockedAction = window.__hermesBlockedAction || '';\n"
            f"{body}\n}})()")


def guard_config_from_workflow(wf_cfg: dict) -> dict:
    g = wf_cfg.get("guard") if isinstance(wf_cfg.get("guard"), dict) else {}
    labels = list(g.get("forbidden_labels") or [])
    prefilled = bool(g.get("preserve_prefilled"))
    return {
        "forbidden_labels": labels,
        "preserve_prefilled": prefilled,
        "script": build_guard_script(labels, prefilled),
    }


def wrap_guard_bypass_expr(expr: str) -> str:
    """Run a vault fill IIFE with window.__hermesGuardBypass set only inside try/finally."""
    return (
        "(() => { const __had = '__hermesGuardBypass' in window; const __prev = window.__hermesGuardBypass; "
        "window.__hermesGuardBypass = true; try { return (" + expr + "); } "
        "finally { if (__had) { window.__hermesGuardBypass = __prev; } else { delete window.__hermesGuardBypass; } } })()"
    )


def inject_guard_supervisor(task_id: Optional[str], script: str) -> bool:
    """Best-effort host supervisor session injection; preamble also injects on its session."""
    try:
        from tools import browser_supervisor as bsup
        sup = bsup.SUPERVISOR_REGISTRY.get(task_id or "default")
        if sup is None:
            return False
        sup._workflow_guard_script = script or None  # picked up by FrameTrackingMixin on new sessions
        if not script:
            return False
        cap = bsup.SUPERVISOR_REGISTRY.capture(task_id or "default")
        cap.call("Page.addScriptToEvaluateOnNewDocument",
                 {"source": script, "runImmediately": True},
                 session_id=cap.page_session_id, timeout=5.0)
        return True
    except Exception as exc:  # health: allow BLE001 -- preamble fallback still injects guard on child CDP session
        logger.debug("supervisor guard injection unavailable (preamble fallback used): %s", exc, exc_info=True)
        return False
