"""Deterministic vault bloat audit — measured in Python, REPORT-ONLY.

The vault grows fat in two specific, documented ways:

  1. `.claude-memory/MEMORY.md` — the memory index has a hard budget of
     ~24.4 KB total (past it the harness loads only part of the file, so the
     index silently disagrees with the memory files it points at).
  2. Individual markdown notes over ~400 KB, plus index lines over
     ~200 characters (the rule is one short line per pointer, detail moved into
     the topic file).

This module MEASURES those three facts. It deliberately does not fix them:
deciding what to cut from an index line, or whether a 500 KB Research Log should
be split or archived, needs human/agent judgment per line. A scanner that
quietly shortened the index would destroy exactly the context the rule is trying
to protect. So nothing here edits a vault file — it tells the weekly sweep (and
Dylan) *where* the bloat is.

Wired into the Sunday weekly review (`orchestrators/weekly.py`), which:
  - hands the computed block to the review agent as already-done context, so it
    reaches the `Reviews/YYYY-WXX.md` audit-trail note verbatim,
  - appends a Telegram bubble unconditionally (the numbers never depend on the
    model, per the repo's "enforced in pure code, not trusted to the LLM" rule),
  - merges the full block into the digest `rationale` (the long-form trace).

Pure stdlib: `os.walk` + `os.stat` + `pathlib`, no LLM, no third-party deps.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

# --- Budgets (the documented rules, encoded once) -------------------------- #

#: MEMORY.md total size budget, in KB and bytes. 24.4 KB is the point past
#: which the harness loads only part of the index rather than all of it.
MEMORY_BUDGET_KB = 24.4
MEMORY_BUDGET_BYTES = int(MEMORY_BUDGET_KB * 1024)

#: A single vault note this big is a bloat candidate.
OVERSIZED_NOTE_KB = 400
OVERSIZED_THRESHOLD_BYTES = OVERSIZED_NOTE_KB * 1024

#: One index line should be a pointer, not a paragraph.
INDEX_LINE_LIMIT_CHARS = 200

#: How many of the over-long lines to name in the report.
TOP_LONG_LINES = 5

#: How many oversized files the Telegram bubble lists before collapsing to a
#: count. The audit-trail markdown always keeps the full list.
TELEGRAM_FILE_LIST_CAP = 5

#: Roots never scanned for oversized notes — binary/attachment clutter and the
#: git object store are not note bloat.
EXCLUDE_DIR_NAMES = frozenset({".git"})
EXCLUDE_DIR_CHAINS = (("Resources", "Attachments"),)

_MD_SUFFIXES = frozenset({".md"})


# --- Data ----------------------------------------------------------------- #

@dataclass(frozen=True)
class OversizedFile:
    """One markdown note over the size threshold, path vault-relative."""

    path: str
    size_bytes: int

    @property
    def size_kb(self) -> float:
        return round(self.size_bytes / 1024, 1)


@dataclass(frozen=True)
class LongLine:
    """One MEMORY.md index line over the character limit."""

    lineno: int  # 1-based
    chars: int
    text: str


@dataclass
class BloatReport:
    """Everything the weekly audit states. Absent data is an error note, never
    a guessed zero."""

    memory_index_path: str = ""
    memory_bytes: int | None = None
    memory_budget_bytes: int = MEMORY_BUDGET_BYTES
    oversized_threshold_bytes: int = OVERSIZED_THRESHOLD_BYTES
    index_line_limit_chars: int = INDEX_LINE_LIMIT_CHARS
    top_lines: int = TOP_LONG_LINES
    oversized_files: list[OversizedFile] = field(default_factory=list)
    long_lines: list[LongLine] = field(default_factory=list)  # top N, longest first
    long_line_total: int = 0  # how many are over the limit in total
    errors: list[str] = field(default_factory=list)

    @property
    def over_budget(self) -> bool:
        return (
            self.memory_bytes is not None
            and self.memory_bytes > self.memory_budget_bytes
        )

    @property
    def over_by_bytes(self) -> int:
        if self.memory_bytes is None:
            return 0
        return max(0, self.memory_bytes - self.memory_budget_bytes)


# --- Scans (read-only) ---------------------------------------------------- #

def _excluded_chain(parts: tuple[str, ...]) -> bool:
    """True when `parts` (a relative dir path) runs through an excluded chain."""
    for chain in EXCLUDE_DIR_CHAINS:
        n = len(chain)
        if len(parts) >= n and any(parts[i:i + n] == chain for i in range(len(parts) - n + 1)):
            return True
    return False


def _prune(dirnames: list[str], rel: Path) -> list[str]:
    """Directory names to descend into, with the excluded roots removed.

    `rel` is the current directory relative to the vault root (`Path('.')`, so
    `.parts == ()`, at the root itself) — the child tuple is therefore the full
    vault-relative path of the candidate directory.
    """
    keep: list[str] = []
    for d in dirnames:
        child = rel.parts + (d,)
        if any(p in EXCLUDE_DIR_NAMES for p in child):
            continue
        if _excluded_chain(child):
            continue
        keep.append(d)
    return keep


def find_oversized_markdown(
    vault_root: Path | str,
    *,
    threshold_bytes: int = OVERSIZED_THRESHOLD_BYTES,
) -> list[OversizedFile]:
    """Every `.md` under `vault_root` STRICTLY over `threshold_bytes`.

    Skips `EXCLUDE_DIR_NAMES` / `EXCLUDE_DIR_CHAINS` (`.git`,
    `Resources/Attachments`). Sorted biggest-first, path as a tie-break, so the
    report is byte-stable run to run. Returns [] for a missing root — the caller
    turns that into an error line, not a crash.
    """
    root = Path(vault_root)
    if not root.is_dir():
        return []

    found: list[OversizedFile] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        rel = Path(dirpath).relative_to(root)
        dirnames[:] = _prune(dirnames, rel)
        for name in filenames:
            if Path(name).suffix.lower() not in _MD_SUFFIXES:
                continue
            full = Path(dirpath) / name
            try:
                st = os.stat(full)  # follows the entry, never mutates it
            except OSError as e:  # raced with a sync, unreadable, dead symlink
                log.info("bloat scan: could not stat %s (%s)", full, e)
                continue
            if st.st_size > threshold_bytes:
                found.append(
                    OversizedFile(path=(rel / name).as_posix(), size_bytes=st.st_size)
                )

    found.sort(key=lambda f: (-f.size_bytes, f.path))
    return found


def find_long_index_lines(
    index_text: str,
    *,
    limit_chars: int = INDEX_LINE_LIMIT_CHARS,
) -> list[LongLine]:
    """Every line of the memory index over `limit_chars`, longest first.

    Blank lines are ignored; ties in length fall back to file order so the
    ranking is deterministic.
    """
    over: list[LongLine] = []
    for lineno, line in enumerate(index_text.splitlines(), start=1):
        if not line.strip():
            continue
        if len(line) > limit_chars:
            over.append(LongLine(lineno=lineno, chars=len(line), text=line))
    over.sort(key=lambda ln: (-ln.chars, ln.lineno))
    return over


def scan_vault_bloat(
    vault_root: Path | str | None = None,
    memory_index: Path | str | None = None,
    *,
    budget_bytes: int = MEMORY_BUDGET_BYTES,
    threshold_bytes: int = OVERSIZED_THRESHOLD_BYTES,
    limit_chars: int = INDEX_LINE_LIMIT_CHARS,
    top_lines: int = TOP_LONG_LINES,
) -> BloatReport:
    """Run all three checks. Read-only, and it never raises.

    Paths default to `config.VAULT_ROOT` / `config.MEMORY_INDEX`, read off the
    config MODULE at call time (not bound at import) so an env override — or a
    test sandbox — actually changes what the next scan sees.
    """
    from signal_brief import config  # local import: no cycle with config.py

    root = Path(vault_root) if vault_root is not None else config.VAULT_ROOT
    index = Path(memory_index) if memory_index is not None else config.MEMORY_INDEX

    report = BloatReport(
        memory_index_path=str(index) if index is not None else "",
        memory_budget_bytes=budget_bytes,
        oversized_threshold_bytes=threshold_bytes,
        index_line_limit_chars=limit_chars,
        top_lines=top_lines,
    )

    # 1 + 3: the memory index — size vs budget, and its longest lines.
    if index is None:
        report.errors.append("memory index path not configured — budget scan skipped")
    elif not index.is_file():
        report.errors.append(f"memory index not found: {index}")
    else:
        try:
            report.memory_bytes = os.stat(index).st_size
            text = index.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            report.errors.append(f"memory index unreadable: {e}")
            text = ""
        over = find_long_index_lines(text, limit_chars=limit_chars)
        report.long_line_total = len(over)
        report.long_lines = over[:top_lines]

    # 2: oversized notes across the vault.
    if root is None:
        report.errors.append("VAULT_ROOT not configured — note-size scan skipped")
    elif not Path(root).is_dir():
        report.errors.append(f"vault root not found: {root} — note-size scan skipped")
    else:
        report.oversized_files = find_oversized_markdown(
            root, threshold_bytes=threshold_bytes
        )

    log.info(
        "vault bloat: index %s bytes (budget %d), %d note(s) over %d KB, "
        "%d index line(s) over %d chars",
        report.memory_bytes, budget_bytes,
        len(report.oversized_files), threshold_bytes // 1024,
        report.long_line_total, limit_chars,
    )
    return report


# --- Renders -------------------------------------------------------------- #

def _kb(nbytes: int) -> str:
    return f"{nbytes / 1024:.1f}"


def _budget_phrase(report: BloatReport) -> str:
    """One line on the index vs its budget; carries the ⚠️ only when it is
    genuinely over — a marker that fires every week is a marker nobody reads."""
    budget = _kb(report.memory_budget_bytes)
    if report.memory_bytes is None:
        return f"MEMORY.md index budget — not read (budget {budget} KB)"
    size = _kb(report.memory_bytes)
    if report.over_budget:
        return (
            f"MEMORY.md {size}KB / {budget}KB budget — "
            f"⚠️ over by {_kb(report.over_by_bytes)}KB"
        )
    room = report.memory_budget_bytes - report.memory_bytes
    return f"MEMORY.md {size}KB / {budget}KB budget — under budget by {_kb(room)}KB"


def _files_phrase(report: BloatReport, *, cap: int | None = None) -> list[str]:
    n = len(report.oversized_files)
    threshold = report.oversized_threshold_bytes // 1024
    head = f"{n} file{'s' if n != 1 else ''} over {threshold}KB"
    if not n:
        return [head]
    lines = [f"{head}:"]
    shown = report.oversized_files if cap is None else report.oversized_files[:cap]
    for f in shown:
        lines.append(f"`{f.path}` — {f.size_kb}KB")
    if cap is not None and n > cap:
        lines.append(f"… and {n - cap} more")
    return lines


def _lines_phrase(report: BloatReport) -> str:
    limit = report.index_line_limit_chars
    if report.long_line_total == 0:
        return f"no index line over {limit} chars"
    listed = len(report.long_lines)
    refs = ", ".join(f"L{ln.lineno} {ln.chars}" for ln in report.long_lines)
    return (
        f"{listed} of {report.long_line_total} index lines over "
        f"{limit} chars — longest first: {refs}"
    )


def render_bloat_for_telegram(report: BloatReport) -> str:
    """The weekly bubble. Short, and never mentions a fix it cannot make."""
    if report.memory_bytes is None and not report.oversized_files and report.errors:
        return (
            "• Vault bloat audit skipped: " + "; ".join(report.errors)
        )

    bullets = [_budget_phrase(report), *_files_phrase(report, cap=TELEGRAM_FILE_LIST_CAP)]
    bubble = [f"• {b}" for b in bullets]
    bubble.append(f"• {_lines_phrase(report)}")
    if report.errors:
        bubble.append("• Partial: " + "; ".join(report.errors))
    bubble.append("• Report-only — nothing was trimmed, shortened or deleted.")
    return "\n".join(bubble)


def render_bloat_for_audit(report: BloatReport) -> str:
    """The audit-trail markdown. Full file list, quoted lines, all three rules.

    This is the text that goes into the `Reviews/YYYY-WXX.md` note and the
    digest rationale — grep-able record, not a skim.
    """
    threshold = report.oversized_threshold_bytes // 1024
    limit = report.index_line_limit_chars
    lines: list[str] = ["## 🧽 Vault bloat audit", ""]
    lines.append(
        "_Report-only. Nothing here was shortened, split or deleted — what to "
        f"cut from an index line, or whether a {threshold} KB note needs archiving, "
        "is a per-line human call. The scan is deterministic Python: same vault, "
        "same numbers._"
    )
    lines.append("")

    lines.append("### MEMORY.md index budget")
    lines.append("")
    if report.memory_bytes is None:
        where = report.memory_index_path or "no index path configured"
        lines.append(f"- Not read — no usable index at `{where}`")
    else:
        state = (
            f"⚠️ **over by {_kb(report.over_by_bytes)} KB**"
            if report.over_budget
            else f"under budget by {_kb(report.memory_budget_bytes - report.memory_bytes)} KB"
        )
        lines.append(
            f"- `{report.memory_index_path}` — **{_kb(report.memory_bytes)} KB** "
            f"/ budget {_kb(report.memory_budget_bytes)} KB — {state}"
        )
    lines.append("")

    lines.append(
        f"### Markdown files over {threshold} KB "
        f"(excluding `Resources/Attachments/` and `.git/`)"
    )
    lines.append("")
    if report.oversized_files:
        for f in report.oversized_files:
            lines.append(f"- `{f.path}` — {f.size_kb} KB")
    else:
        lines.append(f"- None over {threshold} KB.")
    lines.append("")

    lines.append(
        f"### Longest MEMORY.md index lines (top {report.top_lines} of "
        f"{report.long_line_total} over {limit} chars)"
    )
    lines.append("")
    if report.long_lines:
        for ln in report.long_lines:
            quoted = ln.text[:120].replace("`", "'")
            lines.append(f"- L{ln.lineno} — {ln.chars} chars — `{quoted}…`")
    else:
        lines.append(f"- None — no index line over {limit} chars.")
    lines.append("")

    if report.errors:
        lines.append("### Skipped / degraded")
        lines.append("")
        for e in report.errors:
            lines.append(f"- {e}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
