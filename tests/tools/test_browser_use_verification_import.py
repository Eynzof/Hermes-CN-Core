"""Independent native verification receipt import (no verification model)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_report_mod():
    root = Path(__file__).resolve().parents[2]
    path = root / "evals" / "browser_use" / "report.py"
    spec = importlib.util.spec_from_file_location("bu_eval_report_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_import_native_verification_passed_failed_and_counts(tmp_path):
    mod = _load_report_mod()
    (tmp_path / "verification.json").write_text(json.dumps({
        "mode": "browser_visual", "status": "pending",
        "evidence": {"before_url": "https://a/edit", "after_url": "https://a/view"},
    }), encoding="utf-8")

    out = mod.import_native_verification(tmp_path, {
        "checks": [{"name": "saved", "passed": True}, {"name": "field", "passed": True}],
        "passed_checks": 2, "total_checks": 2,
    })
    assert out["matched"] is True or out.get("status") == "passed"
    ver = json.loads((tmp_path / "verification.json").read_text(encoding="utf-8"))
    assert ver["mode"] == "native" and ver["status"] == "passed"
    assert ver.get("evidence", {}).get("after_url") == "https://a/view"
    assert (tmp_path / "native-verification.json").exists()

    # Failed by counts when no explicit matched/passed flag given: compute from checks.
    mod.import_native_verification(tmp_path, {
        "checks": [{"name": "saved", "passed": True}, {"name": "field", "passed": False}],
    })
    ver2 = json.loads((tmp_path / "verification.json").read_text(encoding="utf-8"))
    assert ver2["status"] == "failed"

    with pytest.raises(ValueError):
        mod.import_native_verification(tmp_path, {"status": "passed"})  # missing checks list

    mod.import_native_verification(tmp_path, json.dumps({
        "checks": [{"passed": True}], "passed": True,
    }))
    assert (tmp_path / "verification.json").exists()


def test_summarize_arms_reports_requests_tokens_and_success_rates():
    mod = _load_report_mod()
    rows = [
        {"model": "m", "arm": "pr", "ok": True, "api_calls": 10, "total_tokens": 1000, "wall_s": 20.0, "task": "t1"},
        {"model": "m", "arm": "pr", "ok": False, "api_calls": 14, "total_tokens": 2000, "wall_s": 30.0, "task": "t1"},
        {"model": "m", "arm": "visual", "ok": True, "api_calls": 6, "total_tokens": 700, "wall_s": 18.0, "task": "t1"},
        {"model": "m", "arm": "visual", "ok": True, "api_calls": 8, "total_tokens": 900, "wall_s": 22.0, "task": "t1"},
    ]
    summary = mod.summarize_arms(rows)
    by_arm = {s["arm"]: s for s in summary if s["model"] == "m"}
    assert by_arm["pr"]["n"] == 2 and by_arm["pr"]["ok_count"] == 1
    assert by_arm["visual"]["ok_count"] == 2
    assert by_arm["visual"]["api_calls_median"] < by_arm["pr"]["api_calls_median"]
    assert by_arm["visual"]["tokens_median"] < by_arm["pr"]["tokens_median"]
