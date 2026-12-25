"""Compact browser perception and live AX/DOM locator helpers for ``browser_exec``.

Loaded by file path inside the browser-harness process via ``tools/browser_use_shot.py::install``
so it has zero Hermes imports (stdlib only) and pre-imports cleanly alongside the harness's own
helpers without shifting line numbers in model scripts:

* ``inspect_compact(max_elements=150, scope_selector=None, print_result=True)`` — walks
  ``Accessibility.getFullAXTree`` and emits one actionable line per element (``e1 button "Save"``)
  with attribute annotations (``href``, ``value``, ``disabled``, ``checked``, ``expanded``), an
  in-run ref map (``e1..eN -> backendNodeId``), and an explicit truncation count.
  ``query_element(ref)`` returns the full element record on demand.
* Live locators: ``by_role(role, name=None, exact=False)``, ``by_label(text)``, ``by_text(text)``
  returning a locator supporting ``click()``, ``fill(value)``, ``input_value()``,
  ``wait_for(state="visible", timeout=10)``, and ``count()``. Every operation re-resolves the live
  AX tree with bounded auto-wait polling so stale refs after navigation do not misfire.

Closed shadow DOM and cross-origin iframes may not resolve through the AX/DOM helpers; locator
failures raise ``RuntimeError`` rather than clicking an unrelated element.
"""
from __future__ import annotations

import contextlib
import time
from typing import Any, Callable

_ACTIONABLE_ROLES = frozenset({
    "button",
    "link",
    "textbox",
    "checkbox",
    "combobox",
    "radio",
    "tab",
    "menuitem",
    "option",
    "searchbox",
    "switch",
    "slider",
})
_CONTROL_ROLES = frozenset({
    "textbox",
    "searchbox",
    "combobox",
    "checkbox",
    "radio",
    "slider",
    "switch",
})
_CDP_ERRORS = (RuntimeError, OSError, KeyError, TypeError, ValueError, AttributeError)
_DEFAULT_POLL_INTERVAL_S = 0.15


def _ax_value(obj: Any) -> str:
    if isinstance(obj, dict):
        value = obj.get("value")
        return "" if value is None else str(value)
    return "" if obj is None else str(obj)


def _extract_actions(node: dict[str, Any]) -> list[str]:
    actions: list[str] = []
    raw_actions = node.get("actions")
    if isinstance(raw_actions, list):
        actions = [str(a) for a in raw_actions if str(a)]
    props = node.get("properties")
    if not isinstance(props, list):
        return actions
    for prop in props:
        if not isinstance(prop, dict) or str(prop.get("name") or "") != "actions":
            continue
        pval = prop.get("value")
        if isinstance(pval, dict):
            pval = pval.get("value")
        if isinstance(pval, list):
            actions = [str(a) for a in pval if str(a)]
    return actions


def _parse_ax_node(node: Any) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    backend = node.get("backendDOMNodeId")
    if backend is None:
        backend = node.get("backendNodeId")
    return {
        "role": _ax_value(node.get("role")).lower(),
        "name": _ax_value(node.get("name")),
        "ignored": bool(node.get("ignored")),
        "backend": backend,
        "actions": _extract_actions(node),
    }


def _format_annotations(attrs: dict[str, str]) -> str:
    parts: list[str] = []
    for key in ("href", "value"):
        if key in attrs and attrs[key] != "":
            parts.append(f"[{key}={attrs[key]}]")
    for key in ("disabled", "checked"):
        if key in attrs and str(attrs[key]).lower() not in ("false", "0"):
            parts.append(f"[{key}]")
    if "expanded" in attrs:
        parts.append(f"[expanded={str(attrs['expanded']).lower()}]")
    return " ".join(parts)


def _box_from_model(model: Any) -> tuple[float, float, float, float] | None:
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
    with contextlib.suppress(TypeError, ValueError):
        width = float(model.get("width", 0))
        height = float(model.get("height", 0))
        if width > 0 and height > 0:
            return (float(model.get("x", 0)), float(model.get("y", 0)), width, height)
    return None


class _CompactContext:
    """Holds per-run ref tables and CDP callbacks for one browser-harness script execution."""

    def __init__(
        self,
        cdp_fn: Callable[..., Any],
        click_at_xy_fn: Callable[[float, float], Any] | None = None,
        *,
        poll_interval: float = _DEFAULT_POLL_INTERVAL_S,
        sleep_fn: Callable[[float], Any] | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self.cdp = cdp_fn
        self.click_at_xy = click_at_xy_fn
        self.poll_interval = float(poll_interval)
        self.sleep = sleep_fn or time.sleep
        self.clock = clock_fn or time.monotonic
        self.refs: dict[str, Any] = {}
        self.records: dict[str, dict[str, Any]] = {}

    def ax_nodes(self) -> list[Any]:
        try:
            tree = self.cdp("Accessibility.getFullAXTree")
        except _CDP_ERRORS:
            return []
        if isinstance(tree, dict):
            nodes = tree.get("nodes")
            return nodes if isinstance(nodes, list) else []
        return []

    def attrs(self, backend: Any) -> dict[str, str]:
        try:
            res = self.cdp("DOM.getAttributes", backendNodeId=backend)
        except _CDP_ERRORS:
            return {}
        raw = res.get("attributes") if isinstance(res, dict) else None
        if not isinstance(raw, (list, tuple)):
            return {}
        return {str(raw[i]): str(raw[i + 1]) for i in range(0, len(raw) - 1, 2)}

    def _describe_backend(self, node_id: Any) -> Any:
        try:
            info = self.cdp("DOM.describeNode", nodeId=node_id)
        except _CDP_ERRORS:
            return None
        node = info.get("node") if isinstance(info, dict) else None
        return node.get("backendNodeId") if isinstance(node, dict) else None

    def scope_backends(self, selector: str) -> set[Any]:
        try:
            doc = self.cdp("DOM.getDocument")
            if not isinstance(doc, dict):
                return set()
            root = doc.get("root") if isinstance(doc.get("root"), dict) else doc
            root_id = root.get("nodeId") if isinstance(root, dict) else None
            if root_id is None:
                return set()
            found = self.cdp("DOM.querySelector", nodeId=root_id, selector=selector)
            node_id = found.get("nodeId") if isinstance(found, dict) else None
            if not node_id:
                return set()
        except _CDP_ERRORS:
            return set()

        ids: set[Any] = set()
        if (root_backend := self._describe_backend(node_id)) is not None:
            ids.add(root_backend)
        try:
            all_res = self.cdp("DOM.querySelectorAll", nodeId=node_id, selector="*")
            node_ids = all_res.get("nodeIds") if isinstance(all_res, dict) else None
        except _CDP_ERRORS:
            node_ids = None
        for nid in node_ids or ():
            if (backend := self._describe_backend(nid)) is not None:
                ids.add(backend)
        return ids

    def box(self, backend: Any) -> tuple[float, float, float, float] | None:
        try:
            res = self.cdp("DOM.getBoxModel", backendNodeId=backend)
        except _CDP_ERRORS:
            return None
        return _box_from_model(res.get("model") if isinstance(res, dict) else None)

    def dispatch_click(self, x: float, y: float) -> None:
        if callable(self.click_at_xy):
            with contextlib.suppress(*_CDP_ERRORS):
                self.click_at_xy(x, y)
                return
        try:
            self.cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
            self.cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
        except _CDP_ERRORS as exc:
            raise RuntimeError(f"click dispatch failed: {exc}") from exc

    def dispatch_key(self, key: str, code: str, vk: int, modifiers: int = 0) -> None:
        with contextlib.suppress(*_CDP_ERRORS):
            self.cdp(
                "Input.dispatchKeyEvent",
                type="keyDown",
                modifiers=modifiers,
                key=key,
                code=code,
                windowsVirtualKeyCode=vk,
            )
            self.cdp(
                "Input.dispatchKeyEvent",
                type="keyUp",
                modifiers=modifiers,
                key=key,
                code=code,
                windowsVirtualKeyCode=vk,
            )

    def inspect_compact(
        self,
        max_elements: int = 150,
        scope_selector: str | None = None,
        print_result: bool = True,
    ) -> str | None:
        """Print one actionable line per element (e1..eN) with a ref map and truncation count."""
        try:
            limit = max(1, int(max_elements))
        except (TypeError, ValueError):
            limit = 150
        self.refs = {}
        self.records = {}

        scope_ids: set[Any] | None = None
        if scope_selector:
            scope_ids = self.scope_backends(scope_selector)
            if not scope_ids:
                note = f"(scope selector {scope_selector!r} did not match any element)"
                if print_result:
                    print(note)
                return note if print_result else None

        lines: list[str] = []
        omitted = 0
        shown = 0
        last_ref = "e1"
        for node in self.ax_nodes():
            info = _parse_ax_node(node)
            if info is None or info["ignored"] or info["backend"] is None:
                continue
            if info["role"] not in _ACTIONABLE_ROLES and not info["actions"]:
                continue
            if scope_ids is not None and info["backend"] not in scope_ids:
                continue
            if shown >= limit:
                omitted += 1
                continue
            attrs = self.attrs(info["backend"])
            shown += 1
            ref = f"e{shown}"
            last_ref = ref
            line = f'{ref} {info["role"] or "generic"} "{info["name"]}"'
            if ann := _format_annotations(attrs):
                line = f"{line} {ann}"
            lines.append(line)
            self.refs[ref] = info["backend"]
            self.records[ref] = {
                "ref": ref,
                "role": info["role"],
                "name": info["name"],
                "backendNodeId": info["backend"],
                "attributes": attrs,
                "actions": info["actions"],
                "line": line,
            }

        if omitted:
            lines.append(f'... ({omitted} more elements truncated; pass scope_selector=... or query_element("{last_ref}"))')
        text = "\n".join(lines)
        if print_result and text:
            print(text)
        return text if print_result else None

    def query_element(self, ref: str) -> dict[str, Any]:
        """Return the full captured record for a ref printed by ``inspect_compact``."""
        rec = self.records.get(str(ref))
        if rec is None:
            raise RuntimeError(f"unknown compact ref {ref!r}; call inspect_compact() first")
        return dict(rec)


class _LiveLocator:
    """Live AX/DOM locator that re-resolves nodes on every operation with bounded auto-wait."""

    def __init__(
        self,
        ctx: _CompactContext,
        kind: str,
        target: str,
        *,
        exact: bool = False,
        name: str | None = None,
    ) -> None:
        self._ctx = ctx
        self.kind = kind
        self.target = target
        self.exact = bool(exact)
        self.name = name

    def _matches(self, info: dict[str, Any]) -> bool:
        role = info["role"]
        name = info["name"]
        if self.kind == "role":
            if role != str(self.target).lower():
                return False
            if self.name is None:
                return True
            want = str(self.name)
            return name == want if self.exact else want.lower() in name.lower()
        needle = str(self.target).lower()
        if self.kind == "label":
            return (role in _CONTROL_ROLES or role == "label") and needle in name.lower()
        if self.kind == "text":
            return needle in name.lower()
        return False

    def _resolve_nodes(self) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        for node in self._ctx.ax_nodes():
            info = _parse_ax_node(node)
            if info is not None and not info["ignored"] and info["backend"] is not None and self._matches(info):
                matched.append(info)
        return matched

    def _state_ok(self, state: str) -> bool:
        nodes = self._resolve_nodes()
        if state == "attached":
            return bool(nodes)
        if state == "hidden":
            return all(self._ctx.box(info["backend"]) is None for info in nodes)
        return any(
            (box := self._ctx.box(info["backend"])) is not None and box[2] > 0 and box[3] > 0
            for info in nodes
        )

    def wait_for(self, state: str = "visible", timeout: float = 10) -> bool:
        deadline = self._ctx.clock() + float(timeout)
        while True:
            if self._state_ok(state):
                return True
            if self._ctx.clock() >= deadline:
                raise RuntimeError(f"locator {self.kind}({self.target!r}) timed out waiting for {state}")
            self._ctx.sleep(self._ctx.poll_interval)

    def _first_backend(self) -> Any:
        nodes = self._resolve_nodes()
        if not nodes:
            raise RuntimeError(f"locator {self.kind}({self.target!r}) matched no element")
        return nodes[0]["backend"]

    def click(self, timeout: float = 10) -> bool:
        self.wait_for("visible", timeout=timeout)
        backend = self._first_backend()
        with contextlib.suppress(*_CDP_ERRORS):
            self._ctx.cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=backend)
        box = self._ctx.box(backend)
        if box is None:
            raise RuntimeError(f"locator {self.kind}({self.target!r}) has no clickable box")
        self._ctx.dispatch_click(box[0] + box[2] / 2.0, box[1] + box[3] / 2.0)
        return True

    def fill(self, value: Any, timeout: float = 10) -> bool:
        self.wait_for("visible", timeout=timeout)
        backend = self._first_backend()
        with contextlib.suppress(*_CDP_ERRORS):
            self._ctx.cdp("DOM.scrollIntoViewIfNeeded", backendNodeId=backend)
        try:
            self._ctx.cdp("DOM.focus", backendNodeId=backend)
        except _CDP_ERRORS:
            box = self._ctx.box(backend)
            if box is not None:
                self._ctx.dispatch_click(box[0] + box[2] / 2.0, box[1] + box[3] / 2.0)
        self._ctx.dispatch_key("a", "KeyA", 65, modifiers=2)
        self._ctx.dispatch_key("Backspace", "Backspace", 8)
        try:
            self._ctx.cdp("Input.insertText", text=str(value))
        except _CDP_ERRORS as exc:
            raise RuntimeError(f"fill failed: {exc}") from exc
        return True

    def input_value(self) -> str:
        backend = self._first_backend()
        attrs = self._ctx.attrs(backend)
        if "value" in attrs:
            return attrs["value"]
        with contextlib.suppress(*_CDP_ERRORS):
            resolved = self._ctx.cdp("DOM.resolveNode", backendNodeId=backend)
            obj = resolved.get("object", {}).get("objectId") if isinstance(resolved, dict) else None
            if obj:
                res = self._ctx.cdp(
                    "Runtime.callFunctionOn",
                    objectId=obj,
                    functionDeclaration="function(){return this.value == null ? '' : String(this.value);}",
                    returnByValue=True,
                )
                value = res.get("result", {}).get("value") if isinstance(res, dict) else None
                return "" if value is None else str(value)
        return ""

    def count(self) -> int:
        return len(self._resolve_nodes())


def make_compact_helpers(
    cdp_fn: Callable[..., Any],
    click_at_xy_fn: Callable[[float, float], Any] | None = None,
    *,
    poll_interval: float = _DEFAULT_POLL_INTERVAL_S,
    sleep_fn: Callable[[float], Any] | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Build the compact perception and live-locator helpers bound to ``cdp_fn``."""
    ctx = _CompactContext(
        cdp_fn,
        click_at_xy_fn,
        poll_interval=poll_interval,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )
    return {
        "inspect_compact": ctx.inspect_compact,
        "query_element": ctx.query_element,
        "by_role": lambda role, name=None, exact=False: _LiveLocator(ctx, "role", role, exact=exact, name=name),
        "by_label": lambda text: _LiveLocator(ctx, "label", text),
        "by_text": lambda text: _LiveLocator(ctx, "text", text),
    }


def install(helpers: Any) -> None:
    """Attach compact perception and locator helpers onto ``browser_harness.helpers`` without
    overwriting user-defined helpers from workspace ``agent_helpers.py``."""
    if not callable(getattr(helpers, "cdp", None)):
        return

    def _live_cdp(method: str, *args: Any, **kwargs: Any) -> Any:
        return helpers.cdp(method, *args, **kwargs)

    def _live_click(x: float, y: float) -> Any:
        click_fn = getattr(helpers, "click_at_xy", None)
        if not callable(click_fn):
            raise RuntimeError("click_at_xy unavailable")
        return click_fn(x, y)

    built = make_compact_helpers(_live_cdp, _live_click)
    for name, fn in built.items():
        if not hasattr(helpers, name):
            setattr(helpers, name, fn)
