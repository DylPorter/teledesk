"""HKU mail EOD sweep.

HKU Connect (u3656716/tdporter@connect.hku.hk, Microsoft 365) auto-forwards to
this Gmail (enabled 2026-12-01, route A of [[HKU Mail Automation]]). A Gmail
filter already files every forwarded copy under label `HKU` and keeps student
churn out of the inbox. This sweep is the second, cheap layer:

  stage 0 (free)   keyword gate — regex over From/Subject/snippet only.
                   A day of 20 non-matching emails costs ZERO model tokens;
                   they stay filed under HKU, unprocessed.
  stage 1 (batch)  gate survivors go to ONE `claude -p` call (model `sonnet`
                   alias = qwen3.8-flash via the local router, effort medium)
                   which returns per-email verdicts.
  stage 2          action/headsup -> label HKU-Action + back into INBOX.
                   digest       -> Telegram bubbles (only when something
                                   needs him; quiet days push nothing).
                   audit        -> `## 📥 HKU Mail Sweep` daily-note section.

Hard rules (vault): read-side only. NEVER send, reply, delete, or mark-read.
Gmail here is a mirror; replies go from OWA as tdporter@connect.hku.hk.

Usage:
    .venv/bin/python -m signal_brief.orchestrators.hku_mail [--dry-run] [--max N]
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from signal_brief.config import (
    CACHE_DIR,
    CLAUDE_BIN,
    LOG_DIR,
    SIGNAL_BRIEF_EFFORT,
    SIGNAL_BRIEF_MODEL,
    VAULT_ROOT,
    assert_required,
)
from signal_brief.daily_note import daily_note_path

# Delivery = Hermes WhatsApp bridge (crewbot/Telegram retired 2026-12-01).
# Bridge config is read live from ~/.hermes/config.yaml every run so port or
# chat rotations are picked up without a code change.

log = logging.getLogger("hku_mail")

STATE_PATH = CACHE_DIR / "hku_mail.json"
QUERY = "to:connect.hku.hk -from:me newer_than:8d"
LABEL_ALL = "HKU"          # applied by the Gmail filter to every forwarded copy
LABEL_ACTION = "HKU-Action"
LABEL_ADMIN = "HKU-Admin"
MAX_LLM_ITEMS = 60          # bomb-day cap: leftovers stay under the watermark

MARKER = "## 📥 HKU Mail Sweep"
END = "<!-- hkumail:end -->"

# ---------------------------------------------------------------------------
# stage 0 — deterministic gate. Deliberately over-inclusive on admin/money
# terms; cheap false positives get pruned by the LLM, false negatives are the
# expensive failure (this is why he missed the feedefer deadline).
# ---------------------------------------------------------------------------

GATE_PATTERNS: dict[str, re.Pattern] = {
    "money": re.compile(
        r"cedars|feedefer|cedarsufa|financial aid|\bufa\b|scholarship|bursar|"
        r"invoice|\bfee\b|fees|payment|overdue|surcharge|refund|\n?loan|nlsft|tsfs",
        re.I),
    "academic": re.compile(
        r"\bexam|grade|transcript|thesis|\bfyp\b|capstone|appeal|misconduct|"
        r"advisor|ccst\d|comp\d{4}|imse|mard-pon|tutorial|\bquiz\b|midterm|"
        r"continuous assessment|peer note|project submission|late submission",
        re.I),
    "deadline": re.compile(
        r"deadline|due\b|\bdue |expir|by \d{1,2} (jan|feb|mar|apr|may|jun|jul|"
        r"aug|sep|oct|nov|dec)|action required|final notice|last reminder|"
        r"must (be |submit|respond|complete)|no later than",
        re.I),
    "accounts": re.compile(
        r"password|\bmfa\b|\bduo\b|suspended|\bhold\b|verify|verification|"
        r"registration|add/drop|class list|visa|immig|extension of stay|"
        r"security alert|sign[- ]?in",
        re.I),
    "career": re.compile(
        r"internship|job offer|interview|recruit|full[- ]time|part[- ]time|"
        r"employer|graduate scheme|scholarship program",
        re.I),
    "people": re.compile(
        r"fryer|thumula|destiny brown|\bcedums\b|\bsuvo\b|\brecap\b|"
        r"student.?health|housing|\bricci\b",
        re.I),
}

# Staff/admin senders (hku.hk proper, incl. subdomains) skip the gate entirely.
STAFF_DOMAIN = re.compile(r"@([\w.-]+\.)?hku\.hk$", re.I)
STUDENT_DOMAIN = re.compile(r"@connect\.hku\.hk$", re.I)

# Known daily/periodic BLAST senders: never reach the LLM, never reach the
# inbox, never reach the phone — they are the exact "same email 30 days a
# month" pattern Dylan asked not to pay for. Verified senders 2026-12-02.
BLAST_SENDERS = re.compile(
    r"(bulkemail@info\.hku\.hk|careers@cedars\.hku\.hk)", re.I)


def is_blast(msg: dict) -> bool:
    return bool(BLAST_SENDERS.search(msg["from"]))


def gws(args: list[str]) -> dict:
    """Run gws CLI, strip the keyring banner, parse JSON."""
    bin_ = shutil.which("gws")
    if not bin_:
        raise RuntimeError("gws CLI not on PATH")
    proc = subprocess.run([bin_, *args], capture_output=True, text=True,
                          timeout=90, check=False)
    out = proc.stdout
    i = out.find("{")
    if i < 0:
        raise RuntimeError(f"gws {args[:3]}: no JSON in output: {out[:200]} {proc.stderr[:200]}")
    return json.loads(out[i:])


def list_ids() -> list[str]:
    d = gws(["gmail", "users", "messages", "list",
             "--params", json.dumps({"userId": "me", "q": QUERY, "maxResults": 200})])
    return [m["id"] for m in d.get("messages", [])]


def get_meta(msg_id: str) -> dict:
    d = gws(["gmail", "users", "messages", "get", "--params", json.dumps({
        "userId": "me", "id": msg_id, "format": "metadata",
        "metadataHeaders": ["From", "To", "Subject", "Date"]})])
    hdrs = {h["name"]: h["value"] for h in d.get("payload", {}).get("headers", [])}
    return {
        "id": msg_id,
        "from": hdrs.get("From", ""),
        "subject": hdrs.get("Subject", ""),
        "snippet": d.get("snippet", "")[:400],
        "internalDate": int(d.get("internalDate", 0)),
        "unread": "UNREAD" in d.get("labelIds", []),
        "labels": d.get("labelIds", []),
    }


def label_ids() -> dict[str, str]:
    d = gws(["gmail", "users", "labels", "list", "--params", '{"userId":"me"}'])
    return {l["name"]: l["id"] for l in d["labels"]}


def modify(msg_id: str, add: list[str], remove: list[str] | None = None) -> None:
    params = {"userId": "me", "id": msg_id}
    body: dict = {"addLabelIds": add}
    if remove:
        body["removeLabelIds"] = remove
    gws(["gmail", "users", "messages", "modify", "--params", json.dumps(params),
         "--json", json.dumps(body)])


# ---------------------------------------------------------------------------
# stage 0/1
# ---------------------------------------------------------------------------

def gate(msg: dict) -> list[str]:
    """Return reasons; empty list = churn, skipped free of charge."""
    if is_blast(msg):
        return []                     # known blast: free-silent, no tokens ever
    hay = f"{msg['from']}\n{msg['subject']}\n{msg['snippet']}"
    reasons = [name for name, rx in GATE_PATTERNS.items() if rx.search(hay)]
    sender = re.search(r"<?([\w.+-]+@[\w.-]+)>?\s*$", msg["from"])
    if sender and STAFF_DOMAIN.search(sender.group(1)) and not STUDENT_DOMAIN.search(sender.group(1)):
        reasons.append("staff-sender")
    return reasons


def sender_email(msg: dict) -> str:
    m = re.search(r"<?([\w.+-]+@[\w.-]+)>?\s*$", msg["from"])
    return m.group(1) if m else msg["from"]


def file_msg(msg: dict, lids: dict, dry: bool, gate_passed: bool = False) -> None:
    """Script-side filing (mirrors the intended Gmail filters; runs every pass
    until gmail.settings.basic is re-granted for live filters)."""
    s = sender_email(msg)
    if is_blast(msg) or STUDENT_DOMAIN.search(s) or "CATEGORY_PROMOTIONS" in msg.get("labels", []):
        add, remove = ["HKU"], ["INBOX"]           # blasts, churn & Gmail-flagged promos: out of inbox
    elif STAFF_DOMAIN.search(s):
        add, remove = ["HKU", "HKU-Admin"], []     # university staff stays visible
    elif not gate_passed:
        add, remove = ["HKU"], ["INBOX"]           # external but no keyword = marketing; hidden
    else:
        add, remove = ["HKU"], []                  # external that passed the gate (recruiter replies): visible
    real_add = [lids[n] for n in add if n in lids]
    if not dry and real_add:
        try:
            modify(msg["id"], real_add, remove or None)
        except Exception as e:  # noqa: BLE001
            log.warning("filing failed for %s: %s", msg["id"], e)


CLASSIFY_PROMPT = """You are the EOD triage pass over Dylan Porter's HKU university email \
(forwarded copies). Dylan: HKU Year 3 CS (BEng), employers Collective Global / SourcingGPT / \
VETsage / BSD Education. Live money threads as of 2026-12: UFA rejected 01 Dec (appeal options), \
NLSFT receipt owed, Ricci hall composition fee overdue past 30 Sep (feedefer thread), tuition paid. \
IELTS booked Sun 06 Dec. He ignores the HKU inbox; ONLY what you mark action/headsup reaches him.

Below are JSONL email headers/snippets that matched a keyword gate. For EACH, verdict:
- "action": he must reply/pay/submit/register, or a dated university obligation is approaching.
- "headsup": deadline or decision embedded but no reply needed today (exam timetable, grade posted, policy change affecting him).
- "fyi": mildly relevant, no date attached.
- "noise": keyword matched by accident (bulk mail, student chatter, forwarded memes, OOO receipts).

Be strict: a genuine university obligation to HIM (fees, registration, exams, visas, housing, \
disciplinary) is at least headsup; anything mass-mailed is noise unless it carries a deadline \
that touches him specifically. Extract `deadline` (YYYY-MM-DD) only if stated in the email; never invent.

Output ONLY this JSON object, nothing else:
{{"verdicts": [{{"id": "...", "verdict": "action|headsup|fyi|noise", "why": "<=110 chars", "deadline": null}}], \
"note": "<=140 chars, overall one-liner or empty"}}

EMAILS:
{items}
"""


def _router_request(body: dict, *, timeout: float = 120.0, retries: int = 2) -> str:
    """POST to the local qwen-router directly (Anthropic-compatible).

    Deliberately bypasses the `claude` CLI: no MCP-zoo cold start, no client-
    side model-catalog check (the CLI's own validation was one failure mode),
    and 401s surface as clean errors naming the upstream key problem.
    """
    import os
    import urllib.error
    import urllib.request

    url = os.environ.get("QR_PROXY_URL", "http://127.0.0.1:8788/v1/messages")
    key = os.environ.get("QR_PROXY_KEY", "qwen-router-local")
    data = json.dumps(body).encode()
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                payload = json.loads(r.read().decode())
            texts = [b.get("text", "") for b in payload.get("content", [])
                     if b.get("type") == "text"]
            out = "\n".join(texts).strip()
            if out:
                return out
            last_err = RuntimeError(f"empty content: {json.dumps(payload)[:200]}")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError,
                json.JSONDecodeError) as e:
            detail = ""
            if isinstance(e, urllib.error.HTTPError):
                try:
                    detail = e.read().decode()[:200]
                except Exception:  # noqa: BLE001
                    pass
            last_err = RuntimeError(f"router HTTP error: {e} {detail}")
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(str(last_err))


def classify(items: list[dict]) -> dict:
    """Returns the parsed model JSON: {"verdicts": [...], "note": str}."""
    payload = "\n".join(json.dumps({k: it[k] for k in
                                   ("id", "from", "subject", "snippet")}, ensure_ascii=False)
                        for it in items)
    prompt = CLASSIFY_PROMPT.format(items=payload)
    txt = _router_request({
        "model": "qwen3.8-flash",
        "max_tokens": 4000,
        # medium thinking, same posture as the CLI's --effort medium lane calls;
        # budget tunable if the upstream wants it moved.
        "thinking": {"type": "enabled", "budget_tokens": 3000},
        "messages": [{"role": "user", "content": prompt}],
    })
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        raise RuntimeError(f"no JSON in model output: {txt[:300]}")
    return json.loads(m.group(0))


# ---------------------------------------------------------------------------
# output lanes
# ---------------------------------------------------------------------------

def _bridge_info() -> tuple[str, str]:
    """Return (send_url, chat_id) from the live Hermes config."""
    import os
    cfg = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")) / "config.yaml"
    data = yaml.safe_load(cfg.read_text())
    port, chat = None, None

    def walk(node):
        nonlocal port, chat
        if isinstance(node, dict):
            hc = node.get("home_channel")
            if isinstance(hc, dict) and hc.get("platform") == "whatsapp":
                chat = hc.get("chat_id")
            ex = node.get("extra")
            if isinstance(ex, dict) and ex.get("bridge_port"):
                port = port or ex.get("bridge_port")
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(data)
    port = port or 3001
    if not chat:
        raise RuntimeError("no whatsapp home_channel.chat_id in hermes config")
    return f"http://127.0.0.1:{port}/send", chat


def to_plain(md: str) -> str:
    """Bubble markdown -> WhatsApp text (keeps *bold* and _italic_, which
    WhatsApp renders natively; drops code ticks, wikilinks, md links)."""
    txt = re.sub(r"\[\[([^\]|]+)(\|[^\]]+)?\]\]", r"\1", md)      # wikilinks
    txt = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 — \2", txt)      # md links
    txt = re.sub(r"`([^`]*)`", r"\1", txt)                         # inline code
    txt = re.sub(r"^#{1,4}\s*", "", txt, flags=re.M)               # headers
    return txt


def deliver(bubbles: list[str]) -> bool:
    """POST bubbles to the WhatsApp bridge /send, one retry each; False if
    anything failed (the daily note already holds the full record —
    delivery is fail-soft by design)."""
    import urllib.error
    import urllib.request
    url, chat = _bridge_info()
    ok = True
    for i, b in enumerate(bubbles):
        body = json.dumps({"chatId": chat, "message": to_plain(b)}).encode()
        sent = False
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, data=body,
                                             headers={"content-type": "application/json"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    resp = json.loads(r.read().decode())
                if resp.get("success"):
                    sent = True
                    log.info("whatsapp bubble %d ok (msgId %s)",
                             i + 1, str(resp.get("messageId"))[:20])
                    break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                log.warning("whatsapp send attempt %d: %s", attempt + 1, e)
            time.sleep(2)
        if not sent:
            ok = False
        time.sleep(1.5)  # raw endpoint has no chunk-rate guard; be polite
    return ok


def render_telegram(actions: list[dict], day_total: int, llm_note: str) -> list[str]:
    n_act = sum(1 for a in actions if a["verdict"] == "action")
    bubble = [f"📥 HKU mail — {day_total} new, {n_act} need you"
              if n_act else f"📥 HKU mail — {day_total} new ({len(actions)} worth knowing)"]
    lines = []
    for a in sorted(actions, key=lambda x: x["verdict"] != "action"):
        dl = f" ⏰{a['deadline']}" if a.get("deadline") else ""
        icon = "🔴" if a["verdict"] == "action" else "🟡"
        subj = a["subject"][:60] or "(no subject)"
        lines.append(f"{icon} {subj}{dl} — {a.get('why','')[:90]}")
    for chunk_i in range(0, len(lines), 5):
        bubble.append("\n".join(lines[chunk_i:chunk_i + 5]))
    bubble.append("Reply from HKU Outlook (webmail.hku.hk) — not Gmail.\n"
                  "Everything else stays filed under label HKU."
                  + (f"\n{llm_note}" if llm_note else ""))
    return bubble


def render_daily_note(processed: list[dict], skipped: list[dict], actions: list[dict],
                      llm_note: str, failed: list[str]) -> str:
    parts = [MARKER, "",
             f"- Window: {len(processed)} gate-passed / {len(skipped)} churn "
             f"({len(processed) + len(skipped)} fetched, watermark incremental)", ""]
    if llm_note:
        parts.append(f"  _{llm_note}_")
    if actions:
        parts.append("- **Needs attention:**")
        for a in actions:
            dl = f" (deadline {a['deadline']})" if a.get("deadline") else ""
            parts.append(f"  - [{'action' if a['verdict']=='action' else 'headsup'}] "
                         f"`{a['subject'][:80]}` — {a.get('why','')}{dl}")
    churn_senders = {}
    for s in skipped:
        churn_senders[s["from"].split("<")[-1].rstrip(">")] = \
            churn_senders.get(s["from"].split("<")[-1].rstrip(">"), 0) + 1
    if churn_senders:
        top = sorted(churn_senders.items(), key=lambda kv: -kv[1])[:5]
        parts.append(f"- Churn senders: " + ", ".join(f"{k}×{v}" for k, v in top))
    if failed:
        parts.append(f"- ⚠️ LLM left {len(failed)} unclassified (kept under HKU, re-run tomorrow)")
    parts += ["", "  Reply path: OWA as `tdporter@connect.hku.hk` — Gmail copy is read-only.", END]
    return "\n".join(parts) + "\n"


def upsert_section(date_str: str, section_md: str) -> Path:
    path = daily_note_path(date_str)
    bounded = f"{section_md}\n\n{END}" if END not in section_md else section_md
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {date_str}\n\n{bounded}")
        return path
    content = path.read_text()
    start = content.find(MARKER)
    end_marker = content.find(END, start) if start >= 0 else -1
    if start >= 0 and end_marker >= 0:
        end = end_marker + len(END)
        path.write_text(content[:start] + bounded + content[end:].lstrip("\n"))
    else:
        sep = "" if content.endswith("\n\n") else ("\n" if content.endswith("\n") else "\n\n")
        path.write_text(content + sep + bounded)
    return path


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    # First run: everything already in Gmail is either the pre-existing state
    # he already knows about or pre-forwarding noise -> start at *now* so the
    # first live pass only sees genuinely new arrivals. (Use --process-backlog
    # to sweep older mail once.)
    return {"watermark": time.time(), "done_ids": []}


def save_state(state: dict, new_ids: list[str]) -> None:
    state["done_ids"] = list(dict.fromkeys(state.get("done_ids", []) + new_ids))[-3000:]
    STATE_PATH.write_text(json.dumps(state, indent=1))


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="HKU forwarded-mail EOD sweep")
    ap.add_argument("--dry-run", action="store_true",
                    help="No pushes, no label changes, no state write.")
    ap.add_argument("--process-backlog", action="store_true",
                    help="First run: also classify mail older than the fresh watermark.")
    ap.add_argument("--max", type=int, default=MAX_LLM_ITEMS,
                    help="Cap of gate-passed items sent to the LLM this run.")
    args = ap.parse_args()

    today = date.today().isoformat()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(LOG_DIR / f"{today}-hku.log"),
                  logging.StreamHandler(sys.stderr)], force=True)
    assert_required()

    state = load_state()
    if args.process_backlog:
        state["watermark"] = 0.0

    log.info("=== hku mail sweep %s (dry_run=%s) ===", today, args.dry_run)
    ids = list_ids()
    done = set(state.get("done_ids", []))
    watermark = state.get("watermark", 0)

    processed, skipped, failed_ids = [], [], []
    lids = label_ids()
    for mid in ids:
        if mid in done:
            continue
        try:
            meta = get_meta(mid)
        except Exception as e:  # noqa: BLE001 — one bad message must not kill the run
            log.warning("meta fetch failed for %s: %s", mid, e)
            continue
        # internalDate is ms; watermark seconds
        if meta["internalDate"] / 1000.0 <= watermark:
            continue
        reasons = gate(meta)
        file_msg(meta, lids, args.dry_run, gate_passed=bool(reasons))  # label everything filed
        if not reasons:
            skipped.append(meta)
            continue
        meta["gate"] = reasons
        processed.append(meta)
        time.sleep(0.12)  # stay polite to the quota

    log.info("fetched=%d gate-passed=%d churn=%d", len(ids), len(processed), len(skipped))

    batch = processed[:args.max]
    leftovers = [p["id"] for p in processed[args.max:]]

    verdicts: dict[str, dict] = {}
    llm_note = ""
    if batch:
        try:
            res = classify(batch)
            verdicts = {v["id"]: v for v in res.get("verdicts", []) if v.get("id")}
            llm_note = (res.get("note") or "").strip()
        except Exception as e:  # noqa: BLE001
            log.error("classify failed: %s — items stay for tomorrow", e)
            leftovers += [b["id"] for b in batch]
            batch = []

    actions: list[dict] = []
    lids = label_ids()
    if batch:
        by_id = {b["id"]: b for b in batch}
        for mid, v in verdicts.items():
            if mid not in by_id:
                continue
            merged = {**by_id[mid], **v}
            if v.get("verdict") in ("action", "headsup"):
                actions.append(merged)
                if not args.dry_run:
                    add = [LABEL_ACTION] if LABEL_ACTION in lids else []
                    modify(mid, add + ["INBOX"])
            elif v.get("verdict") == "noise":
                skipped.append(by_id[mid])
            time.sleep(0.12)

    # Bubbles only when there is something to say.
    messages = render_telegram(actions, len(processed) + len(skipped), llm_note) if actions else []
    note_md = render_daily_note(processed, skipped, actions, llm_note,
                                [m for m in leftovers if m])

    if args.dry_run:
        print(json.dumps({
            "gate_passed": [{k: m[k] for k in ("id", "from", "subject", "gate")} for m in batch],
            "verdicts": verdicts, "churn_sample": [m["subject"][:60] for m in skipped[:8]],
            "telegram_bubbles": messages, "daily_note": note_md,
        }, indent=1, ensure_ascii=False))
        log.info("dry-run: nothing pushed, no labels, no state write")
        return 0

    path = upsert_section(today, note_md)
    log.info("daily note: %s", path)
    if messages:
        if not deliver(messages):
            log.error("whatsapp delivery incomplete — daily note holds the full record")

    newly_done = [m["id"] for m in processed if m["id"] not in set(leftovers)]
    save_state({**state, "watermark": time.time()}, newly_done)
    log.info("=== hku mail sweep done (actions=%d, filed=%d, leftovers=%d) ===",
             len(actions), len(skipped), len(leftovers))
    return 0


if __name__ == "__main__":
    sys.exit(main())
