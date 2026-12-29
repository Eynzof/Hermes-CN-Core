"""Compact browser perception helpers for ``browser_exec`` (MiniMax-Code M5, analyze.md §M5.1).

``COMPACT_HELPERS_PREAMBLE`` is a pure-Python source string prepended to the model's
browser_exec script right after ``_OWN_TAB_PREAMBLE``.  It defines two zero-dependency helper
families over the harness's pre-imported ``cdp(...)``:

* ``inspect_compact(max_elements=150, scope_selector=None, print_result=True)`` — walks
  ``Accessibility.getFullAXTree`` and prints one line per actionable element (``e1 button "Save"``)
  with attribute annotations (href, value, disabled, checked, expanded), a stable in-run ref map
  (``e1..eN -> backendNodeId``) and an explicit truncation count.  ``query_element(ref)`` is the
  targeted escape hatch.
* Playwright-style live locators: ``by_role(role, name=None, exact=False)``, ``by_label(text)``,
  ``by_text(text)`` returning a locator with ``click()``, ``fill(value)``, ``input_value()``,
  ``wait_for(state="visible", timeout=10)`` and ``count()``.  Each call re-resolves the live AX
  tree with bounded polling (auto-wait) so stale snapshot refs after navigation do not misfire.

Limitation (documented in the preamble too): closed shadow DOM and cross-origin iframes may not
resolve through the AX tree / DOM helpers; locator failures raise a clear ``RuntimeError``
rather than clicking the wrong element.
"""
from __future__ import annotations

COMPACT_HELPERS_PREAMBLE = r'''
# hermes: compact browser perception helpers (inspect_compact + live locators)
_HERMES_COMPACT_REFS = {}
_HERMES_COMPACT_RECORDS = {}
_HC_ACTIONABLE_ROLES = frozenset({
    "button", "link", "textbox", "checkbox", "combobox", "radio", "tab",
    "menuitem", "option", "searchbox", "switch", "slider",
})
_HC_CONTROL_ROLES = frozenset({
    "textbox", "searchbox", "combobox", "checkbox", "radio", "slider", "switch",
})


def _hc_ax_nodes():
    try:
        tree = cdp("Accessibility.getFullAXTree")
    except Exception:
        return []
    if isinstance(tree, dict):
        nodes = tree.get("nodes")
        return nodes if isinstance(nodes, list) else []
    return []


def _hc_val(obj):
    if isinstance(obj, dict):
        value = obj.get("value")
        return "" if value is None else str(value)
    return "" if obj is None else str(obj)


def _hc_node_info(node):
    if not isinstance(node, dict):
        return None
    role = _hc_val(node.get("role")).lower()
    name = _hc_val(node.get("name"))
    ignored = bool(node.get("ignored"))
    backend = node.get("backendDOMNodeId")
    if backend is None:
        backend = node.get("backendNodeId")
    actions = []
    raw_actions = node.get("actions")
    if isinstance(raw_actions, list):
        actions = [str(a) for a in raw_actions if str(a)]
    props = node.get("properties")
    if isinstance(props, list):
        for prop in props:
            if not isinstance(prop, dict) or str(prop.get("name") or "") != "actions":
                continue
            pval = prop.get("value")
            if isinstance(pval, dict):
                pval = pval.get("value")
            if isinstance(pval, list):
                actions = [str(a) for a in pval if str(a)]
    return {"role": role, "name": name, "ignored": ignored, "backend": backend, "actions": actions}


def _hc_attrs(backend):
    try:
        res = cdp("DOM.getAttributes", backendNodeId=backend)
    except Exception:
        return {}
    raw = res.get("attributes") if isinstance(res, dict) else None
    if not isinstance(raw, (list, tuple)):
        return {}
    attrs = {}
    for i in range(0, len(raw) - 1, 2):
        attrs[str(raw[i])] = str(raw[i + 1])
    return attrs


def _hc_annotations(attrs):
    parts = []
    for key in ("href", "value"):
        if key in attrs and attrs[key] != "":
            parts.append("[%s=%s]" % (key, attrs[key]))
    for key in ("disabled", "checked"):
        if key in attrs and str(attrs[key]).lower() not in ("false", "0"):
            parts.append("[%s]" % key)
    if "expanded" in attrs:
        parts.append("[expanded=%s]" % str(attrs["expanded"]).lower())
    return " ".join(parts)


def _hc_scope_backends(selector):
    try:
        doc = cdp("DOM.getDocument")
        if not isinstance(doc, dict):
            return set()
        root = doc.get("root") if isinstance(doc.get("root"), dict) else doc
        root_id = root.get("nodeId") if isinstance(root, dict) else None
        if root_id is None:
            return set()
        found = cdp("DOM.querySelector", nodeId=root_id, selector=selector)
        node_id = found.get("nodeId") if isinstance(found, dict) else None
        if not node_id:
            return set()
        ids = set()
        try:
            info = cdp("DOM.describeNode", nodeId=node_id)
            node = info.get("node") if isinstance(info, dict) else {}
            backend = node.get("backendNodeId") if isinstance(node, dict) else None
            if backend is not None:
                ids.add(backend)
        except Exception:
            pass
        try:
            allres = cdp("DOM.querySelectorAll", nodeId=node_id, selector="*")
            node_ids = allres.get("nodeIds") if isinstance(allres, dict) else None
            for nid in node_ids or []:
                try:
                    info = cdp("DOM.describeNode", nodeId=nid)
                    node = info.get("node") if isinstance(info, dict) else {}
                    backend = node.get("backendNodeId") if isinstance(node, dict) else None
                    if backend is not None:
                        ids.add(backend)
                except Exception:
                    pass
        except Exception:
            pass
        return ids
    except Exception:
        return set()


def inspect_compact(max_elements=150, scope_selector=None, print_result=True):
    """Print one actionable line per element (e1..eN) with a stable ref map and truncation count."""
    global _HERMES_COMPACT_REFS, _HERMES_COMPACT_RECORDS
    try:
        limit = max(1, int(max_elements))
    except Exception:
        limit = 150
    _HERMES_COMPACT_REFS = {}
    _HERMES_COMPACT_RECORDS = {}
    scope_ids = None
    if scope_selector:
        scope_ids = _hc_scope_backends(scope_selector)
        if not scope_ids:
            note = "(scope selector %r did not match any element)" % (scope_selector,)
            if print_result:
                print(note)
            return note if print_result else None
    lines = []
    omitted = 0
    shown = 0
    last_ref = "e1"
    for node in _hc_ax_nodes():
        info = _hc_node_info(node)
        if info is None or info["ignored"] or info["backend"] is None:
            continue
        role = info["role"]
        name = info["name"]
        actionable = role in _HC_ACTIONABLE_ROLES or bool(info["actions"])
        if not actionable:
            continue
        if scope_ids is not None and info["backend"] not in scope_ids:
            continue
        if shown >= limit:
            omitted += 1
            continue
        attrs = _hc_attrs(info["backend"])
        shown += 1
        ref = "e%d" % shown
        last_ref = ref
        line = '%s %s "%s"' % (ref, role or "generic", name)
        ann = _hc_annotations(attrs)
        if ann:
            line = line + " " + ann
        lines.append(line)
        record = {
            "ref": ref, "role": role, "name": name, "backendNodeId": info["backend"],
            "attributes": attrs, "actions": info["actions"], "line": line,
        }
        _HERMES_COMPACT_REFS[ref] = info["backend"]
        _HERMES_COMPACT_RECORDS[ref] = record
    if omitted:
        lines.append(
            '... (%d more elements truncated; pass scope_selector=... or query_element("%s"))'
            % (omitted, last_ref)
        )
    text = "\n".join(lines)
    if print_result and text:
        print(text)
    return text if print_result else None


def query_element(ref):
    """Full record for a ref printed by inspect_compact (targeted query escape hatch)."""
    rec = _HERMES_COMPACT_RECORDS.get(str(ref))
    if rec is None:
        raise RuntimeError("unknown compact ref %r; call inspect_compact() first" % (ref,))
    return dict(rec)


def _hc_box(backend):
    try:
        res = cdp("DOM.getBoxModel", backendNodeId=backend)
    except Exception:
        return None
    model = res.get("model") if isinstance(res, dict) else None
    if not isinstance(model, dict):
        return None
    content = model.get("content")
    if isinstance(content, (list, tuple)) and len(content) >= 8:
        xs = [float(content[0]), float(content[2]), float(content[4]), float(content[6])]
        ys = [float(content[1]), float(content[3]), float(content[5]), float(content[7])]
        width = max(xs) - min(xs)
        height = max(ys) - min(ys)
        if width > 0 and height > 0:
            return (min(xs), min(ys), width, height)
    try:
        width = float(model.get("width", 0))
        height = float(model.get("height", 0))
        if width > 0 and height > 0:
            return (float(model.get("x", 0)), float(model.get("y", 0)), width, height)
    except Exception:
        pass
    return None


def _hc_click(x, y):
    helper = globals().get("click_at_xy")
    if callable(helper):
        try:
            helper(x, y)
            return
        except Exception:
            pass
    try:
        cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
    except Exception as exc:
        raise RuntimeError("click dispatch failed: %s" % exc)


def _hc_key(key, code, vk, modifiers=0):
    try:
        cdp("Input.dispatchKeyEvent", type="keyDown", modifiers=modifiers, key=key, code=code,
            windowsVirtualKeyCode=vk)
        cdp("Input.dispatchKeyEvent", type="keyUp", modifiers=modifiers, key=key, code=code,
            windowsVirtualKeyCode=vk)
    except Exception:
        pass


class _HcLocator(object):
    def __init__(self, kind, target, exact=False, name=None):
        self.kind = kind
        self.target = target
        self.exact = bool(exact)
        self.name = name

    def _matches(self, info):
        role = info["role"]
        name = info["name"]
        if self.kind == "role":
            if role != str(self.target).lower():
                return False
            if self.name is None:
                return True
            want = str(self.name)
            return name == want if self.exact else want.lower() in name.lower()
        text = str(self.target).lower()
        if self.kind == "label":
            if role in _HC_CONTROL_ROLES and text in name.lower():
                return True
            return role == "label" and text in name.lower()
        if self.kind == "text":
            return text in name.lower()
        return False

    def _resolve_nodes(self):
        out = []
        for node in _hc_ax_nodes():
            info = _hc_node_info(node)
            if info is None or info["ignored"] or info["backend"] is None:
                continue
            if self._matches(info):
                out.append(info)
        return out

    def _state_ok(self, state):
        nodes = self._resolve_nodes()
        if state == "attached":
            return bool(nodes)
        if state == "hidden":
            for info in nodes:
                if _hc_box(info["backend"]) is not None:
                    return False
            return True
        for info in nodes:
            box = _hc_box(info["backend"])
            if box is not None and box[2] > 0 and box[3] > 0:
                return True
        return False

    def wait_for(self, state="visible", timeout=10):
        import time as _hc_time
        deadline = _hc_time.time() + float(timeout)
        while True:
            if self._state_ok(state):
                return True
            if _hc_time.time() >= deadline:
                raise RuntimeError(
                    "locator %s(%r) timed out waiting for %s" % (self.kind, self.target, state))
            _hc_time.sleep(0.15)

    def click(self, timeout=10):
        self.wait_for("visible", timeout=timeout)
        nodes = self._resolve_nodes()
        if not nodes:
            raise RuntimeError("locator %s(%r) matched no element" % (self.kind, self.target))
        backend = nodes[0]["backend"]
        try:
            cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=backend)
        except Exception:
            pass
        box = _hc_box(backend)
        if box is None:
            raise RuntimeError("locator %s(%r) has no clickable box" % (self.kind, self.target))
        _hc_click(box[0] + box[2] / 2.0, box[1] + box[3] / 2.0)
        return True

    def fill(self, value, timeout=10):
        self.wait_for("visible", timeout=timeout)
        nodes = self._resolve_nodes()
        if not nodes:
            raise RuntimeError("locator %s(%r) matched no element" % (self.kind, self.target))
        backend = nodes[0]["backend"]
        try:
            cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=backend)
        except Exception:
            pass
        try:
            cdp("DOM.focus", backendNodeId=backend)
        except Exception:
            box = _hc_box(backend)
            if box is not None:
                _hc_click(box[0] + box[2] / 2.0, box[1] + box[3] / 2.0)
        _hc_key("a", "KeyA", 65, modifiers=2)
        _hc_key("Backspace", "Backspace", 8)
        try:
            cdp("Input.insertText", text=str(value))
        except Exception as exc:
            raise RuntimeError("fill failed: %s" % exc)
        return True

    def input_value(self):
        nodes = self._resolve_nodes()
        if not nodes:
            raise RuntimeError("locator %s(%r) matched no element" % (self.kind, self.target))
        backend = nodes[0]["backend"]
        attrs = _hc_attrs(backend)
        if "value" in attrs:
            return attrs["value"]
        try:
            resolved = cdp("DOM.resolveNode", backendNodeId=backend)
            obj = resolved.get("object", {}).get("objectId") if isinstance(resolved, dict) else None
            if obj:
                res = cdp("Runtime.callFunctionOn", objectId=obj,
                          functionDeclaration="function(){return this.value == null ? '' : String(this.value);}",
                          returnByValue=True)
                value = res.get("result", {}).get("value") if isinstance(res, dict) else None
                return "" if value is None else str(value)
        except Exception:
            pass
        return ""

    def count(self):
        return len(self._resolve_nodes())


def by_role(role, name=None, exact=False):
    return _HcLocator("role", role, exact=exact, name=name)


def by_label(text):
    return _HcLocator("label", text)


def by_text(text):
    return _HcLocator("text", text)
'''
