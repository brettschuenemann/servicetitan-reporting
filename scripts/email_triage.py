"""Inbox triage — monitor the company mailbox, alert Brett with draft replies.

Runs hourly via GitHub Actions (.github/workflows/email_triage.yml).

Flow per run:
  1. IMAP-connect to the company mailbox (READ-ONLY — never marks anything
     read; the office team still works this inbox).
  2. Pull messages from the last TRIAGE_LOOKBACK_DAYS, skip ones already
     processed (dedupe on Message-ID against Neon `email_triage_log`).
  3. Skip our own automated mail pre-LLM (reports the app sends itself).
  4. Classify each new message with Claude: does it need the owner's
     attention, how urgent, and if a reply is warranted, draft it.
  5. If anything needs attention, email ONE digest to TRIAGE_EMAIL_TO with
     summaries + ready-to-send draft replies (mailto links prefill them).

This system only DRAFTS replies. It never sends anything to a customer.

Env:
  IMAP_USER / IMAP_PASSWORD   mailbox to monitor (app password). If unset,
                              the script exits 0 doing nothing, so the cron
                              stays green until the real inbox is wired up.
  IMAP_HOST                   default imap.gmail.com
  IMAP_FOLDER                 default INBOX
  TRIAGE_EMAIL_TO             digest recipient(s); default EMAIL_TO
  TRIAGE_LOOKBACK_DAYS        default 2
  TRIAGE_MAX_PER_RUN          default 40 (oldest beyond cap wait for next run)
  TRIAGE_MODEL                default claude-sonnet-5-5
  TRIAGE_DRY_RUN=1            print verdicts; no DB writes, no digest email
"""
from __future__ import annotations

import email
import imaplib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.database import get_connection  # noqa: E402
from lib.email_send import send_email  # noqa: E402

DRY_RUN = os.environ.get("TRIAGE_DRY_RUN", "0") == "1"
IMAP_HOST = os.environ.get("IMAP_HOST", "imap.gmail.com")
IMAP_FOLDER = os.environ.get("IMAP_FOLDER", "INBOX")
LOOKBACK_DAYS = int(os.environ.get("TRIAGE_LOOKBACK_DAYS", "2"))
MAX_PER_RUN = int(os.environ.get("TRIAGE_MAX_PER_RUN", "40"))
MODEL = os.environ.get("TRIAGE_MODEL", "claude-sonnet-5-5")
MAX_BODY_CHARS = 6000

DIGEST_PREFIX = "[Inbox Triage]"

SYSTEM_PROMPT = """You triage the company inbox for Pure Comfort (legally Pure Air \
Heating & Air Conditioning), a small HVAC + plumbing company in Glenview, IL \
(Chicago north suburbs). Owners: Brett and Jake. Technicians: Peter and Hunter \
(HVAC) and Jake (plumbing). The office admin is transitioning out, so the owner \
needs to see anything that previously went to her.

Decide whether this email needs the owner's attention within a day. Needs attention:
- customers: quotes, scheduling requests, questions, complaints, cancellations
- suppliers/vendors: parts, orders, pricing changes, invoices due, account issues
- money: bank, bookkeeping, QuickBooks, tax, insurance, payroll
- local government: permits, inspections, licensing
- reputation: new reviews (especially negative), BBB, Google Business
- operations: bounced email notices, security alerts on business accounts, \
anything from ServiceTitan that implies a broken integration
- legal, HR, or anything with a deadline

Does NOT need attention: newsletters, marketing blasts, cold B2B sales pitches \
(lead-gen services, SEO spam, software demos), social media notifications, \
webinar invites, routine automated receipts for expected charges.

If a reply is warranted, draft one Brett can send as-is: first person as Brett, \
warm, professional, concise (2-6 sentences). Never invent prices, dates, or \
availability — offer to confirm specifics ("I'll have our office confirm a \
time", "give us a call at the number on our website"). Sign it:
Brett
Pure Comfort

Respond with ONLY a JSON object, no other text:
{"category": "customer_request|complaint|scheduling|supplier_vendor|billing_finance|review_reputation|legal_insurance_permit|hr_employment|automated_notification|spam_marketing|other",
 "needs_attention": true/false,
 "urgency": "high|normal|low",
 "summary": "1-2 sentences: who, what, and why it matters",
 "suggested_action": "one short imperative sentence",
 "draft_reply": "the full reply text, or null if no reply is warranted"}"""


def self_senders() -> set[str]:
    """Addresses whose mail is our own automation — skip before the LLM."""
    out = set()
    for var in ("IMAP_USER", "SMTP_USER", "EMAIL_FROM"):
        v = (os.environ.get(var) or "").strip().lower()
        if v:
            out.add(v)
    out.add("onboarding@resend.dev")
    return out


def decode(value) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def body_text(msg: email.message.Message) -> str:
    """Prefer text/plain; fall back to de-tagged HTML."""
    plain, html = [], []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        ctype = part.get_content_type()
        if ctype not in ("text/plain", "text/html"):
            continue
        if part.get_content_disposition() == "attachment":
            continue
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace")
        except Exception:
            continue
        (plain if ctype == "text/plain" else html).append(text)
    if plain:
        text = "\n".join(plain)
    elif html:
        raw = "\n".join(html)
        raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
        raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", raw)
        text = re.sub(r"<[^>]+>", " ", raw)
        import html as html_mod

        text = html_mod.unescape(text)
    else:
        text = ""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_BODY_CHARS]


def classify(client, frm: str, subject: str, received: str, body: str) -> dict:
    user_msg = (
        f"From: {frm}\nSubject: {subject}\nReceived: {received}\n\n{body or '(empty body)'}"
    )
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_msg}],
    )
    raw = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        raise ValueError(f"no JSON in model reply: {raw[:200]}")
    out = json.loads(m.group(0))
    out.setdefault("needs_attention", False)
    out.setdefault("category", "other")
    out.setdefault("urgency", "normal")
    out.setdefault("summary", "")
    out.setdefault("suggested_action", "")
    out.setdefault("draft_reply", None)
    return out


def ensure_table(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS email_triage_log (
                message_id   TEXT PRIMARY KEY,
                received_at  TIMESTAMPTZ,
                from_addr    TEXT,
                subject      TEXT,
                category     TEXT,
                needs_attention BOOLEAN,
                urgency      TEXT,
                summary      TEXT,
                suggested_action TEXT,
                draft_reply  TEXT,
                alerted      BOOLEAN DEFAULT FALSE,
                processed_at TIMESTAMPTZ DEFAULT now()
            )
            """
        )
    conn.commit()


def already_processed(conn, message_ids: list[str]) -> set[str]:
    if not message_ids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT message_id FROM email_triage_log WHERE message_id = ANY(%s)",
            (message_ids,),
        )
        rows = cur.fetchall()
    return {r[0] if not isinstance(r, dict) else r["message_id"] for r in rows}


def log_row(conn, row: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO email_triage_log
              (message_id, received_at, from_addr, subject, category,
               needs_attention, urgency, summary, suggested_action,
               draft_reply, alerted)
            VALUES (%(message_id)s, %(received_at)s, %(from_addr)s, %(subject)s,
                    %(category)s, %(needs_attention)s, %(urgency)s, %(summary)s,
                    %(suggested_action)s, %(draft_reply)s, %(alerted)s)
            ON CONFLICT (message_id) DO NOTHING
            """,
            row,
        )
    conn.commit()


def mailto_link(to_addr: str, subject: str, draft: str) -> str:
    subj = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    return (
        f"mailto:{quote(to_addr)}?subject={quote(subj[:150])}&body={quote(draft[:1800])}"
    )


URGENCY_COLOR = {"high": "#c0392b", "normal": "#2c6e49", "low": "#888888"}


def build_digest(items: list[dict]) -> tuple[str, str, str]:
    """Returns (subject, text, html)."""
    n = len(items)
    high = sum(1 for i in items if i["urgency"] == "high")
    day = datetime.now().strftime("%A %b %-d")
    subject = f"{DIGEST_PREFIX} {n} email{'s' if n != 1 else ''} need attention"
    if high:
        subject += f" ({high} urgent)"
    subject += f" — {day}"

    text_parts, html_parts = [], []
    html_parts.append(
        "<div style='font-family:-apple-system,Segoe UI,Arial,sans-serif;"
        "max-width:680px'>"
        f"<h2 style='margin:0 0 4px'>Inbox triage — {day}</h2>"
        f"<p style='margin:0 0 16px;color:#555'>{n} message"
        f"{'s' if n != 1 else ''} need attention. Drafts below are ready to "
        "send — nothing goes out unless you send it.</p>"
    )
    order = {"high": 0, "normal": 1, "low": 2}
    for it in sorted(items, key=lambda x: order.get(x["urgency"], 1)):
        color = URGENCY_COLOR.get(it["urgency"], "#2c6e49")
        text_parts.append(
            f"[{it['urgency'].upper()}] {it['from_addr']} — {it['subject']}\n"
            f"  {it['summary']}\n  Action: {it['suggested_action']}\n"
            + (f"  --- draft ---\n{it['draft_reply']}\n" if it["draft_reply"] else "")
        )
        draft_html = ""
        if it["draft_reply"]:
            draft_body = (
                it["draft_reply"].replace("&", "&amp;").replace("<", "&lt;")
            ).replace("\n", "<br>")
            link = mailto_link(it["from_addr"], it["subject"], it["draft_reply"])
            draft_html = (
                f"<div style='border-left:3px solid {color};padding:8px 12px;"
                "margin:8px 0;background:#f7f7f5;font-size:14px'>"
                f"{draft_body}</div>"
                f"<a href='{link}' style='font-size:13px'>Open this reply in "
                "your mail app</a>"
            )
        subj_esc = it["subject"].replace("&", "&amp;").replace("<", "&lt;")
        summ_esc = it["summary"].replace("&", "&amp;").replace("<", "&lt;")
        act_esc = it["suggested_action"].replace("&", "&amp;").replace("<", "&lt;")
        html_parts.append(
            "<div style='border:1px solid #e0e0e0;border-radius:8px;"
            "padding:14px 16px;margin-bottom:14px'>"
            f"<div style='font-size:12px;font-weight:700;color:{color};"
            f"text-transform:uppercase'>{it['urgency']} · "
            f"{it['category'].replace('_', ' ')}</div>"
            f"<div style='font-weight:600;margin:4px 0'>{subj_esc}</div>"
            f"<div style='font-size:13px;color:#555'>from {it['from_addr']} · "
            f"{it['received_disp']}</div>"
            f"<p style='font-size:14px;margin:8px 0 4px'>{summ_esc}</p>"
            f"<p style='font-size:13px;color:#2c6e49;margin:0 0 4px'>"
            f"→ {act_esc}</p>"
            f"{draft_html}</div>"
        )
    html_parts.append("</div>")
    return subject, "\n\n".join(text_parts), "".join(html_parts)


def main() -> int:
    user = os.environ.get("IMAP_USER", "").strip()
    password = os.environ.get("IMAP_PASSWORD", "").strip()
    if not user or not password:
        print("IMAP_USER / IMAP_PASSWORD not configured — nothing to monitor yet.")
        return 0

    import anthropic

    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    skip_from = self_senders()

    M = imaplib.IMAP4_SSL(IMAP_HOST)
    M.login(user, password)
    typ, _ = M.select(IMAP_FOLDER, readonly=True)
    if typ != "OK":
        print(f"could not select {IMAP_FOLDER!r}")
        return 1

    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime(
        "%d-%b-%Y"
    )
    typ, data = M.uid("search", None, "SINCE", since)
    uids = data[0].split()
    print(f"{len(uids)} messages in {IMAP_FOLDER} since {since}")

    # Fetch headers first so we can dedupe cheaply before pulling bodies.
    metas = []
    for uid in uids:
        typ, md = M.uid(
            "fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])"
        )
        if typ != "OK" or not md or md[0] is None:
            continue
        hdr = email.message_from_bytes(md[0][1])
        mid = (hdr.get("Message-ID") or f"<no-id-{uid.decode()}@local>").strip()
        metas.append((uid, mid, hdr))

    conn = None
    processed: set[str] = set()
    if not DRY_RUN:
        conn = get_connection()
        ensure_table(conn)
        processed = already_processed(conn, [m[1] for m in metas])

    new = [m for m in metas if m[1] not in processed]
    print(f"{len(new)} not yet processed (cap {MAX_PER_RUN})")
    new = new[-MAX_PER_RUN:]

    attention: list[dict] = []
    for uid, mid, hdr in new:
        frm_disp = decode(hdr.get("From", ""))
        frm_addr = parseaddr(frm_disp)[1].lower()
        subject = decode(hdr.get("Subject", "")) or "(no subject)"
        try:
            received_at = parsedate_to_datetime(hdr.get("Date"))
        except Exception:
            received_at = None
        received_disp = (
            received_at.astimezone().strftime("%b %-d %-I:%M %p")
            if received_at
            else ""
        )

        row = {
            "message_id": mid,
            "received_at": received_at,
            "from_addr": frm_addr or frm_disp[:120],
            "subject": subject[:300],
            "category": None,
            "needs_attention": False,
            "urgency": None,
            "summary": None,
            "suggested_action": None,
            "draft_reply": None,
            "alerted": False,
        }

        if frm_addr in skip_from or subject.startswith(DIGEST_PREFIX):
            row["category"] = "self"
            print(f"  self   : {subject[:60]}")
        else:
            typ, md = M.uid("fetch", uid, "(BODY.PEEK[])")
            msg = email.message_from_bytes(md[0][1])
            body = body_text(msg)
            try:
                verdict = classify(client, frm_disp, subject, received_disp, body)
            except Exception as e:  # classification failure → surface, don't drop
                verdict = {
                    "category": "other",
                    "needs_attention": True,
                    "urgency": "normal",
                    "summary": f"(auto-classification failed: {e}) Review manually.",
                    "suggested_action": "Open and read this email.",
                    "draft_reply": None,
                }
            row.update(
                category=verdict["category"],
                needs_attention=bool(verdict["needs_attention"]),
                urgency=verdict["urgency"],
                summary=(verdict["summary"] or "")[:1000],
                suggested_action=(verdict["suggested_action"] or "")[:500],
                draft_reply=verdict["draft_reply"],
            )
            flag = "ATTN" if row["needs_attention"] else "noise"
            print(f"  {flag:<7}: [{row['category']}] {subject[:60]}")
            if row["needs_attention"]:
                row["alerted"] = True
                attention.append({**row, "received_disp": received_disp})

        if conn is not None:
            log_row(conn, row)

    if attention:
        subject, text, html = build_digest(attention)
        if DRY_RUN:
            print(f"\nDRY RUN — would send digest: {subject}\n")
            print(text[:3000])
        else:
            to = os.environ.get("TRIAGE_EMAIL_TO") or os.environ.get("EMAIL_TO", "")
            send_email(to=to, subject=subject, text=text, html=html)
            print(f"\ndigest sent to {to}: {subject}")
    else:
        print("\nnothing needs attention — no digest sent")

    if conn is not None:
        conn.close()
    M.logout()
    return 0


if __name__ == "__main__":
    sys.exit(main())
