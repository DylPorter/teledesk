"""End-to-end delivery checks for the morning + evening orchestrators.

Runs `main()` with every outbound edge stubbed — no network, no `claude -p`
subprocess, no writes outside tmp_path. The property under test is the one the
diet must not break: **cutting a Telegram push must not cut the daily-note
write.**
"""

from __future__ import annotations

import json
import sys

import pytest

from signal_brief.schema import Digest, DigestSection, Item
from signal_brief.threads import ReconcileResult, Thread


@pytest.fixture
def pushes(monkeypatch):
    """Capture every Telegram push instead of making one."""
    sent: list[list[str]] = []

    def _fake_push(messages):
        sent.append(list(messages))
        return {"sent": list(messages), "failed": []}

    from signal_brief.orchestrators import evening, morning
    monkeypatch.setattr(morning, "push_messages", _fake_push)
    monkeypatch.setattr(evening, "push_messages", _fake_push)
    monkeypatch.setattr(morning, "assert_required", lambda: None)
    monkeypatch.setattr(evening, "assert_required", lambda: None)
    return sent


@pytest.fixture
def notes(monkeypatch):
    """Capture daily-note section writes instead of touching the vault."""
    written: dict[str, str] = {}

    from signal_brief.orchestrators import evening, morning

    def _sig(date_str, md):
        written["signal"] = md
        return "fake/note.md"

    def _threads(date_str, md):
        written["threads"] = md
        return "fake/note.md"

    def _evening(date_str, md):
        written["evening"] = md
        return "fake/note.md"

    monkeypatch.setattr(morning, "upsert_signal_section", _sig)
    monkeypatch.setattr(morning, "upsert_threads_section", _threads)
    monkeypatch.setattr(morning, "save_threads", lambda *a, **k: None)
    monkeypatch.setattr(morning, "record_digest", lambda d: None)
    monkeypatch.setattr(evening, "upsert_signal_section_evening", _evening)
    return written


def _run(module, argv, monkeypatch):
    monkeypatch.setattr(sys, "argv", argv)
    return module.main()


# --------------------------------------------------------------------------
# Morning
# --------------------------------------------------------------------------

def _morning_digest() -> Digest:
    return Digest(
        date="2026-09-04",
        headline="Astra crosses the Critical line.",
        sections=[
            DigestSection(title="Today's Signal", body="*Claude Code v2.1.259* ships managedMcpServers."),
            DigestSection(title="Broad Tech/AI", body="Three providers went down at once. Polars 2.0 is out."),
            DigestSection(title="Happening This Week", body="KubeCon opens Monday."),
            DigestSection(title="Bubble Breaker", body="Aeon on 'too muchness'. Worth five minutes."),
            DigestSection(title="Quiet rest", body="Dezeen ran three pieces; MR flagged law-firm fee cuts."),
        ],
        rationale="ranked by project hooks",
        suppressed=[Item(title="Audacity 4.0", url="https://x/1", source="hn", source_kind="rss")],
    )


def _reconcile() -> ReconcileResult:
    return ReconcileResult(
        threads=[Thread(id="a", title="Northwind API test", status="open", detail="stale since 07-15")],
        questions=["Still live, or drop it?"],
        rationale="no evidence either way",
        llm_ran=True,
    )


@pytest.fixture
def morning_stubs(monkeypatch, tmp_path):
    from signal_brief.orchestrators import morning
    monkeypatch.setattr(morning, "filter_items", lambda items, today: _morning_digest())
    monkeypatch.setattr(morning, "reconcile_threads", lambda today: _reconcile())
    items_file = tmp_path / "items.json"
    items_file.write_text(json.dumps([]))
    return items_file


def test_morning_pushes_five_bubbles_and_no_threads(monkeypatch, pushes, notes, morning_stubs):
    from signal_brief.orchestrators import morning
    rc = _run(morning, ["morning", "--items-from", str(morning_stubs)], monkeypatch)
    assert rc == 0
    assert len(pushes) == 1
    bubbles = pushes[0]
    assert len(bubbles) == 5
    joined = "\n".join(bubbles)
    assert "Open Threads" not in joined
    assert "Quick check-ins" not in joined
    assert "Northwind" not in joined
    assert "Happening This Week" not in joined
    assert "ranked by project hooks" not in joined
    assert "Audacity 4.0" not in joined


def test_morning_still_writes_both_daily_note_sections(monkeypatch, pushes, notes, morning_stubs):
    """With thread reconciliation switched ON, both sections land in the note.

    The flag defaults OFF (see tests/test_threads_flag.py); this test is about
    the note-vs-Telegram split, so it opts the feature back in explicitly
    rather than depending on a default.
    """
    from signal_brief import config
    monkeypatch.setenv(config.THREADS_ENABLED_ENV, "1")
    from signal_brief.orchestrators import morning
    _run(morning, ["morning", "--items-from", str(morning_stubs)], monkeypatch)

    signal = notes["signal"]
    assert "## 🌅 Morning Signal Brief" in signal
    assert "### Happening This Week" in signal          # note-only section kept
    assert "### Filter rationale" in signal             # telemetry kept
    assert "### Suppressed (deliberately dropped)" in signal
    assert "Audacity 4.0" in signal

    threads = notes["threads"]
    assert "## 🧵 Thread Reconciliation" in threads     # audit trail kept
    assert "Northwind API test" in threads
    assert "Quick check-ins" in threads
    assert "Still live, or drop it?" in threads


def test_morning_dry_run_pushes_nothing(monkeypatch, pushes, notes, morning_stubs, capsys):
    from signal_brief.orchestrators import morning
    rc = _run(morning, ["morning", "--dry-run", "--items-from", str(morning_stubs)], monkeypatch)
    assert rc == 0
    assert pushes == []
    assert notes == {}
    out = capsys.readouterr().out
    assert "would push 5 Telegram messages" in out


# --------------------------------------------------------------------------
# Evening
# --------------------------------------------------------------------------

def _vault_result(headline, sections):
    from signal_brief.vault_agent import VaultAgentResult
    return VaultAgentResult(
        headline=headline,
        sections=[DigestSection(title=t, body=b) for t, b in sections],
        rationale="created 2 notes, added 11 links",
    )


def test_evening_healthy_run_notifies_nothing(monkeypatch, pushes, notes):
    from signal_brief.orchestrators import evening
    monkeypatch.setattr(evening, "run_vault_agent", lambda p: _vault_result(
        "filed 3 inbox items, wired 11 links",
        [("Inbox processed", "3 items filed."),
         ("Links added", "11 wikilinks."),
         ("Git housekeeping", "committed and pushed."),
         ("Patterns / logs", "nothing new."),
         ("Tomorrow", "chase the open client thread.")],
    ))
    rc = _run(evening, ["evening"], monkeypatch)
    assert rc == 0
    assert pushes == []                       # <-- the whole point of the cut


def test_evening_still_writes_its_full_note_section(monkeypatch, pushes, notes):
    from signal_brief.orchestrators import evening
    monkeypatch.setattr(evening, "run_vault_agent", lambda p: _vault_result(
        "filed 3 inbox items, wired 11 links",
        [("Inbox processed", "3 items filed."), ("Links added", "11 wikilinks.")],
    ))
    _run(evening, ["evening"], monkeypatch)
    md = notes["evening"]
    assert "## 🌙 Evening Sweep" in md
    assert "🌙 Evening — filed 3 inbox items" in md
    assert "### Inbox processed" in md
    assert "### Links added" in md
    assert "created 2 notes, added 11 links" in md


def test_evening_alarm_still_notifies_once(monkeypatch, pushes, notes):
    from signal_brief.orchestrators import evening
    monkeypatch.setattr(evening, "run_vault_agent", lambda p: _vault_result(
        "⚠️ Vault agent failed",
        [("Error", "Vault agent exited 1.")],
    ))
    rc = _run(evening, ["evening"], monkeypatch)
    assert rc == 0
    assert len(pushes) == 1 and len(pushes[0]) == 1
    assert "⚠️" in pushes[0][0]
    assert "## 🌙 Evening Sweep" in notes["evening"]


def test_evening_dry_run_pushes_nothing_and_writes_nothing(monkeypatch, pushes, notes, capsys):
    from signal_brief.orchestrators import evening
    monkeypatch.setattr(evening, "run_vault_agent", lambda p: _vault_result(
        "⚠️ Vault agent failed", [("Error", "exited 1.")]))
    rc = _run(evening, ["evening", "--dry-run"], monkeypatch)
    assert rc == 0
    assert pushes == []
    assert notes == {}
    assert "would push 1 Telegram messages" in capsys.readouterr().out


# --------------------------------------------------------------------------
# Evening: the vault work itself, asserted on the prompt actually dispatched
# --------------------------------------------------------------------------

def test_evening_still_dispatches_the_full_vault_sweep(monkeypatch, pushes, notes):
    """Cutting the push must not quietly cut the work. Asserted on the prompt
    `run_vault_agent` is really called with, not on the file's source text."""
    seen: list[str] = []

    from signal_brief.orchestrators import evening

    def _capture(prompt):
        seen.append(prompt)
        return _vault_result("filed 2 items", [("Inbox processed", "2 filed.")])

    monkeypatch.setattr(evening, "run_vault_agent", _capture)
    _run(evening, ["evening"], monkeypatch)

    assert len(seen) == 1
    prompt = seen[0]
    for task in ("Process Inbox", "Orphan / under-linked sweep",
                 "Friction Log pattern review", "Research Log update",
                 "Teaching Queue", "Refresh gbrain"):
        assert task in prompt, f"evening no longer asks the agent to: {task}"


def test_evening_dry_run_tells_the_agent_not_to_write(monkeypatch, pushes, notes):
    seen: list[str] = []
    from signal_brief.orchestrators import evening
    monkeypatch.setattr(evening, "run_vault_agent",
                        lambda p: (seen.append(p), _vault_result("x", []))[1])
    _run(evening, ["evening", "--dry-run"], monkeypatch)
    assert "DO NOT MODIFY ANY VAULT STATE" in seen[0]


# --------------------------------------------------------------------------
# Weekly: out of scope for the diet — verified by what it pushes
# --------------------------------------------------------------------------

WEEKLY_SECTIONS = [
    ("Week frame", "Shipped the port. Closed two threads. Started the rewrite."),
    ("Patterns", "Three friction entries cluster on the same build step."),
    ("Active threads — kill/commit calls", "Two stalled items; kill both."),
    ("🔗 Link health", "412 notes scanned. 9 links auto-applied. 4 stub candidates."),
    ("Auto-applied", "Nine first-mention links inserted across six notes."),
    ("Stub candidates", "Four dangling entities ranked by frequency."),
]


def test_weekly_keeps_every_section_and_its_full_text(monkeypatch, pushes, tmp_path):
    from signal_brief.orchestrators import weekly

    monkeypatch.setattr(weekly, "assert_required", lambda: None)
    monkeypatch.setattr(weekly, "REVIEWS_DIR", tmp_path / "Reviews")
    monkeypatch.setattr(weekly, "apply_home_refresh",
                        lambda *a, **k: {"home_updated": False, "done_swept": 0})
    # weekly calls the agent twice (review, then link-health) and concatenates.
    calls: list[str] = []

    def _agent(prompt):
        calls.append(prompt)
        return _vault_result("the week in review",
                             WEEKLY_SECTIONS if len(calls) == 1 else [])

    monkeypatch.setattr(weekly, "run_vault_agent", _agent)

    sent: list[list[str]] = []
    monkeypatch.setattr(weekly, "push_messages",
                        lambda m: (sent.append(list(m)), {"sent": list(m), "failed": []})[1])

    rc = _run(weekly, ["weekly"], monkeypatch)
    assert rc == 0
    bubbles = sent[0]
    # headline + every section + the appended bloat audit: the daily keep-list
    # must not touch this product
    assert len(calls) == 2
    assert len(bubbles) == 1 + len(WEEKLY_SECTIONS) + 1
    joined = "\n".join(bubbles)
    for _title, body in WEEKLY_SECTIONS:
        assert body in joined, f"weekly body truncated: {body!r}"
    # Not bulletized. Checked on the agent's own bubbles: the appended vault
    # bloat bubble is a bullet list BY DESIGN (deterministic render, not the
    # diet's bulletizer), so including it would prove nothing about the diet.
    assert "•" not in "\n".join(bubbles[:-1])


def test_weekly_appends_the_deterministic_bloat_audit(monkeypatch, pushes, tmp_path):
    """The bloat numbers come from pure Python, not from the model.

    Three landing spots, all asserted here: the Telegram bubble (appended
    unconditionally, so it survives even a flaky agent), the long-form
    `rationale` (the audit-trail text), and the review PROMPT — the block is
    handed to the agent already computed, which is what puts it in the
    `Reviews/YYYY-WXX.md` note it writes.
    """
    from signal_brief import config
    from signal_brief.orchestrators import weekly
    from signal_brief.vault_bloat import MEMORY_BUDGET_BYTES, OVERSIZED_THRESHOLD_BYTES

    index = config.MEMORY_DIR / "MEMORY.md"
    index.write_bytes(b"# index\n" + b"a" * (MEMORY_BUDGET_BYTES + 500))
    fat = config.VAULT_ROOT / "Resources/Learning/Research Log.md"
    fat.parent.mkdir(parents=True, exist_ok=True)
    fat.write_bytes(b"a" * (OVERSIZED_THRESHOLD_BYTES + 7))

    calls: list[str] = []

    def _agent(prompt):
        calls.append(prompt)
        return _vault_result("the week in review",
                             WEEKLY_SECTIONS if len(calls) == 1 else [])

    monkeypatch.setattr(weekly, "assert_required", lambda: None)
    monkeypatch.setattr(weekly, "run_vault_agent", _agent)
    monkeypatch.setattr(weekly, "push_messages",
                        lambda m: (pushes.append(list(m)), {"sent": list(m), "failed": []})[1])

    digests = []
    real_render = weekly.render_for_telegram
    monkeypatch.setattr(
        weekly, "render_for_telegram",
        lambda d, **k: (digests.append(d), real_render(d, **k))[1],
    )

    assert _run(weekly, ["weekly"], monkeypatch) == 0

    bubble = pushes[0][-1]                     # appended last, always present
    assert "bloat audit" in bubble.lower()
    assert "Research Log.md" in bubble
    assert "report-only" in bubble.lower()     # never claims a fix it can't make

    rationale = digests[0].rationale
    assert "Vault bloat audit" in rationale
    assert "Research Log.md" in rationale

    prompt = calls[0]
    assert "Vault bloat audit" in prompt       # computed block handed to the agent
    assert "Research Log.md" in prompt
    assert "do not re-scan" in prompt.lower()  # no duplicate, no second opinion
    assert "## 🧽 Vault bloat audit" in prompt  # the computed block, verbatim
    assert "Copy that block into the Review note" in prompt
    # the link-health agent must not get it twice over
    assert "Vault bloat audit" not in calls[1]


# --------------------------------------------------------------------------
# Agent-identity trip-wire: left out of the diet, verified by behaviour
# --------------------------------------------------------------------------

@pytest.fixture
def watch_stubs(monkeypatch):
    from signal_brief.orchestrators import agent_watch
    sent: list[list[str]] = []
    monkeypatch.setattr(agent_watch, "_load_config", lambda: {
        "feeds": [{"name": "example-blog", "url": "https://example.test/feed"}],
        "core": ["web bot auth"],
        "escalation": ["by default"],
    })
    monkeypatch.setattr(agent_watch, "_load_seen", lambda: set())
    monkeypatch.setattr(agent_watch, "_save_seen", lambda seen: None)
    monkeypatch.setattr(agent_watch, "_send_email", lambda hits: None)
    monkeypatch.setattr(agent_watch, "push_messages",
                        lambda m: (sent.append(list(m)), {"sent": list(m), "failed": []})[1])
    return agent_watch, sent


def _watch_items(monkeypatch, agent_watch, *titles):
    monkeypatch.setattr(agent_watch, "_fetch", lambda feed: [
        {"source": "example-blog", "title": t, "summary": t, "url": f"https://example.test/{i}"}
        for i, t in enumerate(titles)
    ])


def test_trip_wire_still_pushes_on_a_hit(monkeypatch, watch_stubs):
    agent_watch, sent = watch_stubs
    _watch_items(monkeypatch, agent_watch, "Example Corp enables Web Bot Auth by default")
    assert _run(agent_watch, ["agent_watch"], monkeypatch) == 0
    assert len(sent) == 1
    assert any("TRIP-WIRE" in m for m in sent[0])


def test_trip_wire_is_silent_on_a_quiet_run(monkeypatch, watch_stubs):
    agent_watch, sent = watch_stubs
    _watch_items(monkeypatch, agent_watch, "Unrelated release notes")
    assert _run(agent_watch, ["agent_watch"], monkeypatch) == 0
    assert sent == []


def test_trip_wire_dry_run_pushes_nothing(monkeypatch, watch_stubs):
    agent_watch, sent = watch_stubs
    _watch_items(monkeypatch, agent_watch, "Example Corp enables Web Bot Auth by default")
    assert _run(agent_watch, ["agent_watch", "--dry-run"], monkeypatch) == 0
    assert sent == []


# --------------------------------------------------------------------------- #
# agent_watch email leg — no hardcoded recipient
#
# `EMAIL_TO` used to default to a real personal address checked into a public
# repo. Removing the default creates a second hazard — an unset variable
# silently sending to nobody — so the absence has to be LOUD, not quiet.
# --------------------------------------------------------------------------- #

def test_agent_watch_ships_no_hardcoded_recipient():
    """Nobody's address is baked into the module."""
    import inspect

    from signal_brief.orchestrators import agent_watch

    src = inspect.getsource(agent_watch)
    assert "@gmail.com" not in src
    assert 'os.environ.get("AGENT_WATCH_EMAIL_TO")' in src


def test_agent_watch_email_is_off_and_loud_when_unset(monkeypatch, caplog):
    import logging

    from signal_brief.orchestrators import agent_watch

    monkeypatch.setattr(agent_watch, "EMAIL_TO", "")

    def _never_run(*a, **k):
        raise AssertionError("gws was invoked with no recipient configured")

    monkeypatch.setattr(agent_watch.subprocess, "run", _never_run)

    hits = [("TIER1", {"title": "t", "source": "s", "url": "https://example.com/1"})]
    with caplog.at_level(logging.ERROR):
        agent_watch._send_email(hits)

    assert "AGENT_WATCH_EMAIL_TO" in caplog.text


def test_agent_watch_email_still_sends_when_configured(monkeypatch):
    from signal_brief.orchestrators import agent_watch

    monkeypatch.setattr(agent_watch, "EMAIL_TO", "ops@example.test")
    calls = []
    monkeypatch.setattr(
        agent_watch.subprocess, "run",
        lambda *a, **k: calls.append(a) or type("P", (), {"returncode": 0})(),
    )

    hits = [("TIER1", {"title": "t", "source": "s", "url": "https://example.com/1"})]
    agent_watch._send_email(hits)
    assert len(calls) == 1
