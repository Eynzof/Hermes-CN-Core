"""Aggregate results.jsonl into the scorecard tables.

Usage:
    python3 report.py [results/results.jsonl ...]

Groups by (model, arm): ok-rate, token mean/median, tool calls, wall clock,
and token delta vs the ``base`` arm of the same model when present.
"""

import json
import os
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalize_verification(result: dict) -> dict:
    """Normalize a native grader receipt without modifying expectations or outcomes."""
    if not isinstance(result, dict):
        raise ValueError("Verification receipt must be a JSON object")
    checks = result.get("checks")
    if not isinstance(checks, list):
        raise ValueError("Verification receipt must contain a checks list")
    counts = result.get("counts") or {
        "passed": result.get("passed_checks", sum(1 for row in checks if isinstance(row, dict) and row.get("passed") is True)),
        "total": result.get("total_checks", len(checks)),
    }
    matched = result.get("matched", result.get("passed", result.get("passed_checks")))
    if matched is None:
        matched = bool(counts.get("total") and counts.get("passed") == counts.get("total"))
    return {**result, "matched": bool(matched), "counts": counts}


def import_native_verification(output_dir, result_json) -> dict:
    """Import an external grader's receipt into verification.json (never calls a model).

    Preserves prior handoff evidence for audit and writes native-verification.json
    alongside a compact verification.json pointer.
    """
    raw = json.loads(result_json) if isinstance(result_json, (str, bytes)) else result_json
    norm = normalize_verification(raw)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prior = {}
    prior_path = out_dir / "verification.json"
    if prior_path.is_file():
        try:
            loaded = json.loads(prior_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                prior = loaded
        except (OSError, ValueError):
            prior = {}
    _write_json_atomic(out_dir / "native-verification.json", norm)
    ver = {
        "mode": "native",
        "status": "passed" if norm["matched"] else "failed",
        "matched": norm["matched"],
        "counts": norm["counts"],
        "result_file": "native-verification.json",
        "imported_at": time.time(),
    }
    if isinstance(prior.get("evidence"), dict):
        ver["evidence"] = prior["evidence"]
    _write_json_atomic(prior_path, ver)
    return ver


def summarize_arms(rows: list[dict]) -> list[dict]:
    """Aggregate pass rate, model requests, tokens and wall time by (model, arm)."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows or []:
        if isinstance(r, dict):
            groups[(r.get("model", "?"), r.get("arm", "?"))].append(r)
    out = []
    for (model, arm), rs in sorted(groups.items()):
        n = len(rs)
        oks = sum(1 for r in rs if r.get("ok"))
        calls = [float(r.get("api_calls") or 0) for r in rs]
        toks = [float(r.get("total_tokens") or 0) for r in rs]
        walls = sorted(float(r.get("wall_s") or 0) for r in rs)
        p95 = walls[min(len(walls) - 1, max(0, round(0.95 * (len(walls) - 1))))] if walls else 0.0
        out.append({
            "model": model, "arm": arm, "n": n, "ok_count": oks,
            "pass_rate": (oks / n) if n else 0.0,
            "api_calls_mean": statistics.mean(calls) if calls else 0.0,
            "api_calls_median": statistics.median(calls) if calls else 0.0,
            "tokens_mean": statistics.mean(toks) if toks else 0.0,
            "tokens_median": statistics.median(toks) if toks else 0.0,
            "wall_s_mean": statistics.mean(walls) if walls else 0.0,
            "wall_s_median": statistics.median(walls) if walls else 0.0,
            "wall_s_p95": p95,
        })
    return out


def main(paths):
    rows = []
    for p in paths:
        for line in open(p, encoding="utf-8"):
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    if not rows:
        print("no rows")
        return

    cells = defaultdict(list)
    for r in rows:
        cells[(r.get("model", "?"), r.get("arm", "?"))].append(r)

    base_tok = {}
    for (model, arm), rs in cells.items():
        if arm == "base":
            oks = [r for r in rs if r.get("ok")]
            if oks:
                base_tok[model] = statistics.mean(r.get("total_tokens", 0) for r in oks)

    hdr = f"{'model':<34} {'arm':<16} {'ok':>7} {'tok_mean':>9} {'tok_med':>8} {'calls':>6} {'wall_s':>7} {'vs base':>8}"
    print(hdr)
    print("-" * len(hdr))
    for model, arm in sorted(cells):
        rs = cells[(model, arm)]
        oks = [r for r in rs if r.get("ok")]
        n_ok, n = len(oks), len(rs)
        toks = [r.get("total_tokens", 0) for r in oks]
        calls = [r.get("tool_calls", 0) for r in oks]
        walls = [r.get("wall_s", 0) for r in oks]
        tok_mean = statistics.mean(toks) if toks else 0
        delta = ""
        if arm != "base" and model in base_tok and tok_mean:
            delta = f"{(tok_mean - base_tok[model]) / base_tok[model] * 100:+.0f}%"
        print(
            f"{model:<34} {arm:<16} {n_ok:>3}/{n:<3} {tok_mean:>9.0f} "
            f"{statistics.median(toks) if toks else 0:>8.0f} "
            f"{statistics.mean(calls) if calls else 0:>6.1f} "
            f"{statistics.mean(walls) if walls else 0:>7.1f} {delta:>8}"
        )

    summary = summarize_arms(rows)
    if any(s["arm"] == "visual" for s in summary):
        print("\nvisual/classic comparison (summarize_arms):")
        for s in summary:
            print(f"  {s['model']}/{s['arm']}: ok {s['ok_count']}/{s['n']} "
                  f"api_med={s['api_calls_median']:.1f} tok_med={s['tokens_median']:.0f} "
                  f"wall_mean={s['wall_s_mean']:.1f}s p95={s['wall_s_p95']:.1f}s")

    errs = [r for r in rows if r.get("error")]
    if errs:
        print(f"\nerrors: {len(errs)}")
        for r in errs[:10]:
            print(
                f"  {r.get('model')}/{r.get('arm')}/{r.get('task')}/rep{r.get('rep')}: {r['error'][:120]}"
            )


if __name__ == "__main__":
    main(sys.argv[1:] or ["results/results.jsonl"])
