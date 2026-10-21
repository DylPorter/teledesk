"""Vault bloat audit — deterministic, REPORT-ONLY scanner (no LLM).

Three things the Sunday weekly review must state without asking a model:

  1. `.claude-memory/MEMORY.md` size vs the 24.4 KB index budget
  2. markdown files over 400 KB (excluding `Resources/Attachments/` and `.git/`)
  3. the 5 longest MEMORY.md index lines over 200 chars

The load-bearing guarantees tested here: the scan never WRITES (the fix needs
human judgment per line, so the audit must not "help" by truncating anything),
the two excluded roots stay excluded, and the renders say what the numbers are
rather than what a trim would look like.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from signal_brief.vault_bloat import (
    INDEX_LINE_LIMIT_CHARS,
    MEMORY_BUDGET_BYTES,
    OVERSIZED_THRESHOLD_BYTES,
    TOP_LONG_LINES,
    BloatReport,
    find_long_index_lines,
    find_oversized_markdown,
    render_bloat_for_audit,
    render_bloat_for_telegram,
    scan_vault_bloat,
)

# ---------------------------------------------------------------------------
# Fixture vault
# ---------------------------------------------------------------------------

#: Six index lines over the 200-char rule, with distinct, known lengths, so
#: "top 5 by length" is provably a ranking and not an accident of file order.
#: Written longest-first on purpose: the ranking must re-sort them.
_LONG_LINE_CHARS = [302, 601, 244, 500, 201, 400]

_SHORT_LINES = [
    "# Memory Index",
    "",
    "Lean index, one line per pointer.",
    "- [Profile](user_profile.md) · [Career](user_career.md)",
    "## User / identity",
]


def _index_line(chars: int) -> str:
    """A MEMORY.md-style index line of exactly `chars` characters."""
    return "- 🔥 [Title](some_memory_file.md) — " + "x" * (chars - len("- 🔥 [Title](some_memory_file.md) — "))


@pytest.fixture
def vault(tmp_path) -> Path:
    """A small fake vault with one offender per rule."""
    memory = tmp_path / ".claude-memory"
    memory.mkdir(parents=True)
    body = _SHORT_LINES + [_index_line(n) for n in _LONG_LINE_CHARS]
    (memory / "MEMORY.md").write_text("\n".join(body) + "\n", encoding="utf-8")

    big = OVERSIZED_THRESHOLD_BYTES + 1024
    (tmp_path / "Resources").mkdir()
    learning = tmp_path / "Resources" / "Learning"
    learning.mkdir()
    (learning / "Research Log.md").write_bytes(b"# log\n" + b"a" * big)
    (tmp_path / "Projects").mkdir()
    (tmp_path / "Projects" / "Huge Note.md").write_bytes(b"# huge\n" + b"a" * (big * 2))

    # Excluded roots — both hold files bigger than the ones that must be found,
    # so a leak would be visible as a wrong *set*, not just a wrong count.
    attachments = tmp_path / "Resources" / "Attachments"
    attachments.mkdir()
    (attachments / "monster.md").write_bytes(b"a" * (big * 10))
    gitdir = tmp_path / ".git"
    gitdir.mkdir()
    (gitdir / "huge.md").write_bytes(b"a" * (big * 10))

    # Wrong extension / under threshold must not be reported either.
    (tmp_path / "notes.txt").write_bytes(b"a" * big * 2)
    (tmp_path / "Projects" / "Fine.md").write_bytes(b"small\n")
    return tmp_path


# ---------------------------------------------------------------------------
# 2. oversized markdown files
# ---------------------------------------------------------------------------

def test_finds_oversized_markdown_sorted_by_size_excluding_attachments_and_git(vault):
    found = find_oversized_markdown(vault)
    paths = [f.path for f in found]
    assert paths == ["Projects/Huge Note.md", "Resources/Learning/Research Log.md"]
    assert "Resources/Attachments/monster.md" not in paths
    assert ".git/huge.md" not in paths
    assert not any(p.endswith(".txt") for p in paths)
    assert "Projects/Fine.md" not in paths


def test_oversized_threshold_is_strict(vault):
    exact = vault / "Projects" / "exactly-400.md"
    exact.write_bytes(b"a" * OVERSIZED_THRESHOLD_BYTES)
    assert exact.stat().st_size == OVERSIZED_THRESHOLD_BYTES
    paths = [f.path for f in find_oversized_markdown(vault)]
    assert "Projects/exactly-400.md" not in paths


def test_oversized_size_kb_is_reported():
    f = _mk_oversized(511_940)
    assert f.size_kb == round(511_940 / 1024, 1)
    assert f.size_bytes == 511_940


def _mk_oversized(nbytes: int):
    from signal_brief.vault_bloat import OversizedFile
    return OversizedFile(path="Resources/Learning/Research Log.md", size_bytes=nbytes)


# ---------------------------------------------------------------------------
# 3. over-long MEMORY.md index lines
# ---------------------------------------------------------------------------

def test_long_lines_only_those_over_200_chars(vault):
    text = (vault / ".claude-memory" / "MEMORY.md").read_text(encoding="utf-8")
    over = find_long_index_lines(text)
    assert [ln.chars for ln in over] == sorted(_LONG_LINE_CHARS, reverse=True)
    assert all(ln.chars > INDEX_LINE_LIMIT_CHARS for ln in over)
    # the 201-char line is included (strictly over), the prose lines are not
    assert len(over) == len(_LONG_LINE_CHARS)


def test_long_lines_carry_line_numbers_of_the_real_file(vault):
    text = (vault / ".claude-memory" / "MEMORY.md").read_text(encoding="utf-8")
    lines = text.splitlines()
    for ln in find_long_index_lines(text):
        assert lines[ln.lineno - 1] == ln.text
        assert ln.lineno >= 1


# ---------------------------------------------------------------------------
# scan_vault_bloat — the whole report, in one call
# ---------------------------------------------------------------------------

def test_scan_reports_budget_bytes_and_top_five_lines(vault):
    report = scan_vault_bloat(vault_root=vault, memory_index=vault / ".claude-memory" / "MEMORY.md")
    assert report.memory_bytes == (vault / ".claude-memory" / "MEMORY.md").stat().st_size
    assert report.memory_budget_bytes == MEMORY_BUDGET_BYTES
    assert report.over_budget is False          # fixture index is ~3 KB
    assert len(report.long_lines) == TOP_LONG_LINES
    assert [ln.chars for ln in report.long_lines] == sorted(_LONG_LINE_CHARS, reverse=True)[:5]
    assert report.long_line_total == len(_LONG_LINE_CHARS)   # 6 over, 5 listed
    assert report.oversized_files[0].path == "Projects/Huge Note.md"
    assert not report.errors


def test_scan_flags_an_index_over_budget(tmp_path):
    memory = tmp_path / ".claude-memory"
    memory.mkdir()
    index = memory / "MEMORY.md"
    index.write_bytes(b"# index\n" + b"a" * (MEMORY_BUDGET_BYTES + 100))
    report = scan_vault_bloat(vault_root=tmp_path, memory_index=index)
    assert report.over_budget is True
    assert report.over_by_bytes == index.stat().st_size - MEMORY_BUDGET_BYTES
    assert "⚠️" in render_bloat_for_telegram(report)


def test_scan_under_budget_says_so_without_an_alarm_glyph(tmp_path):
    memory = tmp_path / ".claude-memory"
    memory.mkdir()
    index = memory / "MEMORY.md"
    index.write_text("- short line\n", encoding="utf-8")
    report = scan_vault_bloat(vault_root=tmp_path, memory_index=index)
    assert report.over_budget is False
    assert "⚠️" not in render_bloat_for_telegram(report)


def test_scan_degrades_cleanly_when_the_vault_is_missing(tmp_path):
    """A missing vault or index is a report line, not a crashed weekly run."""
    report = scan_vault_bloat(
        vault_root=tmp_path / "nope",
        memory_index=tmp_path / ".claude-memory" / "MEMORY.md",
    )
    assert isinstance(report, BloatReport)
    assert report.memory_bytes is None
    assert report.oversized_files == []
    assert report.long_lines == []
    assert report.errors
    assert "skipped" in render_bloat_for_telegram(report).lower()


def test_scan_reads_config_at_call_time(monkeypatch, vault):
    """The weekly job calls this with no args — defaults must come from the
    config MODULE (live), not names bound at import (frozen)."""
    from signal_brief import config

    monkeypatch.setattr(config, "VAULT_ROOT", vault)
    monkeypatch.setattr(config, "MEMORY_INDEX", vault / ".claude-memory" / "MEMORY.md")
    report = scan_vault_bloat()
    assert [f.path for f in report.oversized_files] == [
        "Projects/Huge Note.md",
        "Resources/Learning/Research Log.md",
    ]
    assert report.memory_bytes is not None


def test_overridden_thresholds_are_reported_not_the_defaults(vault):
    """The bubble/audit text must state the limits that actually produced the
    numbers — a report that overrides to 100 KB and still says "400 KB" lies."""
    report = scan_vault_bloat(
        vault_root=vault,
        memory_index=vault / ".claude-memory" / "MEMORY.md",
        threshold_bytes=100 * 1024,
        limit_chars=100,
        top_lines=2,
        budget_bytes=1024,
    )
    assert len(report.oversized_files) == 2          # the two real notes only
    body = render_bloat_for_telegram(report)
    assert "2 files over 100KB" in body
    assert "2 of 6 index lines over 100 chars" in body
    assert "24.4KB" not in body                     # the overridden budget is stated
    md = render_bloat_for_audit(report)
    assert "Markdown files over 100 KB" in md
    assert "top 2 of 6 over 100 chars" in md


# ---------------------------------------------------------------------------
# REPORT-ONLY — the scan must not touch a single byte of the vault
# ---------------------------------------------------------------------------

def test_scan_is_read_only(vault):
    def snapshot():
        return {
            str(p.relative_to(vault)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in vault.rglob("*")
            if p.is_file()
        }

    before = snapshot()
    report = scan_vault_bloat(
        vault_root=vault, memory_index=vault / ".claude-memory" / "MEMORY.md"
    )
    render_bloat_for_telegram(report)
    render_bloat_for_audit(report)
    assert snapshot() == before


def test_module_never_opens_anything_for_writing():
    """Static backstop for the report-only rule: no write mode anywhere."""
    import inspect

    from signal_brief import vault_bloat

    src = inspect.getsource(vault_bloat)
    for forbidden in ("open(", "write_text", "write_bytes", "unlink", "rmtree", "truncate"):
        assert forbidden not in src, f"vault_bloat must not {forbidden}"
    assert "os.walk" in src or "iterdir" in src


# ---------------------------------------------------------------------------
# Renders — Telegram bubble + audit-trail markdown
# ---------------------------------------------------------------------------

def test_telegram_render_names_all_three_findings(vault):
    report = scan_vault_bloat(vault_root=vault, memory_index=vault / ".claude-memory" / "MEMORY.md")
    body = render_bloat_for_telegram(report)
    kb = round(report.memory_bytes / 1024, 1)
    assert f"{kb}KB" in body
    assert "24.4KB" in body
    assert "Resources/Learning/Research Log.md" in body
    assert "2 files over 400KB" in body
    assert f"{report.oversized_files[1].size_kb}KB" in body
    assert "5 of 6 index lines over 200 chars" in body
    assert "L" in body                     # line numbers surfaced
    assert "Attachments" not in body       # excluded root never leaks in
    assert "report-only" in body.lower()


def test_telegram_render_caps_a_long_file_list(vault):
    for i in range(6):
        (vault / "Projects" / f"fat{i}.md").write_bytes(
            b"a" * (OVERSIZED_THRESHOLD_BYTES + 10 + i)
        )
    report = scan_vault_bloat(vault_root=vault, memory_index=vault / ".claude-memory" / "MEMORY.md")
    assert len(report.oversized_files) == 8
    body = render_bloat_for_telegram(report)
    listed = [ln for ln in body.splitlines() if ln.strip().endswith(".md`") or ".md`" in ln]
    assert len(listed) == 5                       # bubble is capped
    assert "and 3 more" in body
    # the audit trail keeps the full list even though the bubble doesn't
    assert "fat0.md" in render_bloat_for_audit(report)


def test_telegram_render_clean_vault_is_not_empty_or_vague(vault):
    for f in list((vault / "Projects").glob("*.md")) + list(
        (vault / "Resources" / "Learning").glob("*.md")
    ):
        f.unlink()
    report = scan_vault_bloat(vault_root=vault, memory_index=vault / ".claude-memory" / "MEMORY.md")
    body = render_bloat_for_telegram(report)
    assert "0 files over 400KB" in body
    assert "under budget" in body.lower()


def test_audit_render_is_markdown_with_all_three_sections(vault):
    report = scan_vault_bloat(vault_root=vault, memory_index=vault / ".claude-memory" / "MEMORY.md")
    md = render_bloat_for_audit(report)
    assert md.startswith("## ")
    for heading in (
        "### MEMORY.md index budget",
        "### Markdown files over 400 KB",
        "### Longest MEMORY.md index lines",
    ):
        assert heading in md
    assert "Resources/Learning/Research Log.md" in md
    assert "24.4 KB" in md
    assert "report-only" in md.lower()
    # the excluded roots are named in the heading so a reader knows what's out
    assert "Resources/Attachments" in md and ".git" in md
    # the top-5 lines are quoted so the sweeper can act without re-reading
    for ln in report.long_lines:
        assert f"L{ln.lineno}" in md


def test_audit_render_reports_no_oversized_files(tmp_path):
    memory = tmp_path / ".claude-memory"
    memory.mkdir()
    (memory / "MEMORY.md").write_text("- fine\n", encoding="utf-8")
    report = scan_vault_bloat(vault_root=tmp_path, memory_index=memory / "MEMORY.md")
    md = render_bloat_for_audit(report)
    assert "None over 400 KB" in md
    assert "no index line over 200 chars" in md
