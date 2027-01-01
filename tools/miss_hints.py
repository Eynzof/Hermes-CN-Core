"""Miss-hint ranking helpers for ``fuzzy_match.find_closest_lines``.

Three complementary signals, strongest first:
1. Multi-line offset voting over whitespace/typography-normalized non-blank,
   non-punctuation-only lines (at least half of wanted lines must agree on the
   same line offset; generic anchors like ``try:`` no longer dominate).
2. Bigram Dice similarity (>= 0.6, length ratio 0.4..2.5) for short 1–3-line
   typos when voting has no quorum (capped scan for predictable cost).
3. The caller's legacy SequenceMatcher anchor fallback.

Pure stdlib string/list logic — no file I/O.
"""

from __future__ import annotations

_TYPO_TABLE = str.maketrans({
    "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'",
    "\u2014": "-", "\u2013": "-", "\u2212": "-", "\u00a0": " ", "\u3000": " ",
})
_MAX_INDEX_LINES = 60_000
_MAX_POSTINGS_PER_LINE = 500
_MAX_DICE_SCAN_LINES = 20_000
_WINDOW_CAP = 12
_LINE_CHAR_CAP = 200


def normalize_match_line(line: str) -> str:
    """Whitespace-collapsed, 1:1 typographic-normalized line for voting/Dice comparison."""
    return " ".join(line.translate(_TYPO_TABLE).split())


def _is_signal(norm: str) -> bool:
    return bool(norm) and any(ch.isalnum() for ch in norm)


def _signal_indices(lines: list[str]) -> list[int]:
    return [i for i, l in enumerate(lines) if _is_signal(normalize_match_line(l))]


def _content_line_index(content_lines: list[str]) -> dict[str, list[int]]:
    index: dict[str, list[int]] = {}
    for i, line in enumerate(content_lines[:_MAX_INDEX_LINES]):
        norm = normalize_match_line(line)
        if not _is_signal(norm):
            continue
        bucket = index.setdefault(norm, [])
        if len(bucket) < _MAX_POSTINGS_PER_LINE:
            bucket.append(i)
    return index


def _vote_offsets(old_lines: list[str], content_lines: list[str], wanted: list[int]) -> list[int]:
    index = _content_line_index(content_lines)
    votes: dict[int, int] = {}
    for idx in wanted:
        for i in index.get(normalize_match_line(old_lines[idx]), ()):
            off = i - idx
            if off >= 0:
                votes[off] = votes.get(off, 0) + 1
    quorum = [(off, v) for off, v in votes.items() if v * 2 >= len(wanted)]
    quorum.sort(key=lambda item: (-item[1], item[0]))
    return [off for off, _v in quorum]


def _first_diff_center(old_lines: list[str], content_lines: list[str], off: int) -> int:
    for j in range(len(old_lines)):
        pos = off + j
        if pos >= len(content_lines):
            return max(0, len(content_lines) - 1)
        if normalize_match_line(old_lines[j]) != normalize_match_line(content_lines[pos]):
            return pos
    return min(len(content_lines) - 1, off)


def _centered_window(center: int, total: int, size: int = _WINDOW_CAP) -> tuple[int, int]:
    start = max(0, min(center - size // 2, total - size))
    return start, min(total, start + size)


def multi_line_windows(old_lines: list[str], content_lines: list[str], max_results: int = 3) -> list[tuple[int, int]]:
    """Up to *max_results* non-overlapping 12-line windows at quorum-agreed offsets."""
    wanted = _signal_indices(old_lines)
    if not wanted or not content_lines or max_results <= 0:
        return []
    windows: list[tuple[int, int]] = []
    picked_offs: list[int] = []
    span = max(1, len(old_lines))
    for off in _vote_offsets(old_lines, content_lines, wanted):
        if any(abs(off - prev) < span for prev in picked_offs):
            continue
        picked_offs.append(off)
        win = _centered_window(_first_diff_center(old_lines, content_lines, off), len(content_lines))
        if win not in windows:
            windows.append(win)
        if len(windows) >= max_results:
            break
    return windows


def _bigrams(text: str) -> set[str]:
    s = text.strip()
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _best_dice_for_line(norm_line: str, probe_sets: list[tuple[set[str], int]]) -> float:
    line_len = len(norm_line)
    if not line_len:
        return 0.0
    best = 0.0
    for bg, plen in probe_sets:
        ratio = line_len / plen
        if ratio < 0.4 or ratio > 2.5:
            continue
        lb = _bigrams(norm_line)
        denom = len(bg) + len(lb)
        if denom:
            best = max(best, 2.0 * len(bg & lb) / denom)
    return best


def dice_bigram_windows(old_lines: list[str], content_lines: list[str],
                        max_results: int = 3, context_lines: int = 2) -> list[tuple[int, int]]:
    """Bigram-Dice candidates for short (1–3 line) typos when voting found no quorum."""
    if max_results <= 0 or not content_lines:
        return []
    probes = [normalize_match_line(l) for l in old_lines if normalize_match_line(l)][:3]
    if not probes:
        return []
    probe_sets = [(_bigrams(p), len(p)) for p in probes if p]
    scored: list[tuple[float, int]] = []
    for i, line in enumerate(content_lines[:_MAX_DICE_SCAN_LINES]):
        score = _best_dice_for_line(normalize_match_line(line), probe_sets)
        if score >= 0.6:
            scored.append((score, i))
    scored.sort(key=lambda item: (-item[0], item[1]))
    windows: list[tuple[int, int]] = []
    for _score, line_idx in scored:
        start = max(0, line_idx - context_lines)
        end = min(len(content_lines), line_idx + max(1, len(old_lines)) + context_lines)
        win = (start, end)
        if win not in windows:
            windows.append(win)
        if len(windows) >= max_results:
            break
    return windows


def format_windows(content_lines: list[str], windows: list[tuple[int, int]]) -> str:
    """Render `(start, end)` windows with read_file-style `N| ` gutters and 200-char line caps."""
    parts = []
    for start, end in windows:
        if end <= start:
            continue
        parts.append("\n".join(
            f"{start + j + 1:4d}| {content_lines[start + j][:_LINE_CHAR_CAP]}"
            for j in range(end - start)))
    return "\n---\n".join(parts)


def whitespace_difference_note(old_lines: list[str], content_lines: list[str],
                               windows: list[tuple[int, int]]) -> str:
    """Visualize a whitespace-only line difference inside *windows* (→ tab, · space)."""
    candidates = [i for start, end in windows for i in range(max(0, start), min(len(content_lines), end))]
    for old_line in old_lines:
        stripped = old_line.strip()
        if not stripped:
            continue
        match_idx = next((i for i in candidates if content_lines[i].strip() == stripped and content_lines[i] != old_line), None)
        if match_idx is not None:
            best_line = content_lines[match_idx]
            return (
                "\n\nWhitespace difference detected (→ = tab, · = space):\n"
                f"  file has: {_visualize_ws(best_line)}\n"
                f"  you sent: {_visualize_ws(old_line)}\n"
                "Use the exact whitespace shown in 'file has'."
            )
    return ""


def _visualize_ws(line: str) -> str:
    stripped = line.lstrip(" \t")
    prefix = line[:len(line) - len(stripped)]
    return prefix.replace("\t", "→").replace(" ", "·") + stripped
