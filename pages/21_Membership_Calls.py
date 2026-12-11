"""Membership calls — Stephanie's renewal + win-back workspace.

Three live queues built from the Dec 2026 membership analysis:

  1. Re-paper   — households we KEEP SERVICING after their membership
                  expired (tune-ups still happening, renewal never sold).
                  Easiest renewals in the company: we're already in the door.
  2. Win-back   — lapsed members with ZERO work since expiry, ranked by
                  what they spent in the 12 months before lapsing.
  3. Expiring   — active memberships ending in the next 60 days. Selling
                  these renewals NOW is what prevents next year's win-back
                  list.

Outcomes persist through the existing csr_customer_outcomes machinery
(kind="membership"), so Enrolled/Declined/VM cooldowns are shared with
the Call List page and the daily email pipeline.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import date
from html import escape

import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.auth import require_csr_password
from lib.csr_outcomes import (
    OUTCOME_CONFIG,
    load_todays_outcomes,
    record_outcome,
    undo_outcome,
)
from lib.database import db
from lib.style import apply_mobile_styles, empty_state
from scripts.send_csr_daily_email import fmt_money, fmt_phone, tel_href, to_central

st.set_page_config(page_title="Membership Calls · Pure Comfort",
                   layout="wide", page_icon="🔁")
apply_mobile_styles()
require_csr_password()

_MAINT_RE = r"clean|inspect|tune|maintenan|check"


# ---------- data loaders ----------

def _surname(name: str | None) -> str | None:
    if not name:
        return None
    name = name.strip()
    s = name.split(",")[0].strip() if "," in name else name.rsplit(" ", 1)[-1]
    s = s.lower()
    # Skip surnames too generic to match on (churches, LLCs, single letters)
    if len(s) < 4 or s in {"church", "inc.", "llc", "corp"}:
        return None
    return s


@st.cache_data(ttl=300, show_spinner="Loading membership queues…")
def load_queues() -> dict:
    """All three queues + KPIs in one cached load."""
    COHORT = """
        m_then AS (
          SELECT DISTINCT customer_id FROM memberships
          WHERE from_date <= CURRENT_DATE - INTERVAL '1 year'
            AND to_date   >= CURRENT_DATE - INTERVAL '1 year'
        ),
        m_now AS (
          SELECT DISTINCT customer_id FROM memberships
          WHERE from_date <= CURRENT_DATE AND to_date >= CURRENT_DATE
        ),
        lost AS (
          SELECT l.customer_id, MAX(m.to_date) expired_on
          FROM (SELECT customer_id FROM m_then
                EXCEPT SELECT customer_id FROM m_now) l
          JOIN memberships m ON m.customer_id = l.customer_id
          GROUP BY 1
        )
    """
    with db() as conn:
        cur = conn.cursor()

        # Lost cohort + their last membership fee
        cur.execute(f"""
            WITH {COHORT},
            last_mem AS (
              SELECT DISTINCT ON (m.customer_id) m.customer_id, m.billing_amount
              FROM memberships m JOIN lost ON lost.customer_id = m.customer_id
              ORDER BY m.customer_id, m.to_date DESC
            )
            SELECT lost.customer_id, lost.expired_on, lm.billing_amount fee
            FROM lost LEFT JOIN last_mem lm USING (customer_id)
        """)
        cohort = {r["customer_id"]: dict(r) for r in cur.fetchall()}
        ids = list(cohort.keys())
        if not ids:
            return {"repaper": [], "winback": [], "expiring": [],
                    "kpis": {}, "flags": {}}

        # Names (latest invoice name)
        cur.execute("""
            SELECT DISTINCT ON (customer_id) customer_id, customer_name
            FROM invoices
            WHERE customer_id = ANY(%s) AND customer_name IS NOT NULL
            ORDER BY customer_id, invoice_date DESC NULLS LAST
        """, (ids,))
        names = {r["customer_id"]: r["customer_name"] for r in cur.fetchall()}

        # Phones + emails
        cur.execute("""
            SELECT customer_id, STRING_AGG(DISTINCT normalized_phone, '|') ph
            FROM customer_phones WHERE customer_id = ANY(%s) GROUP BY 1
        """, (ids,))
        phones = {r["customer_id"]: r["ph"] for r in cur.fetchall()}
        cur.execute("""
            SELECT customer_id, phone, email
            FROM customer_contacts WHERE customer_id = ANY(%s)
        """, (ids,))
        contacts = {r["customer_id"]: dict(r) for r in cur.fetchall()}

        # Post-expiry invoices → the re-paper evidence
        cur.execute(f"""
            WITH {COHORT}
            SELECT v.customer_id, v.invoice_date, v.total,
                   LEFT(COALESCE(NULLIF(v.summary,''), j.summary, ''), 160) txt
            FROM lost
            JOIN invoices v ON v.customer_id = lost.customer_id
            LEFT JOIN jobs j ON j.id = v.job_id
            WHERE v.invoice_date > lost.expired_on
              AND v.invoice_date > CURRENT_DATE - INTERVAL '1 year'
              AND v.active IS NOT FALSE
            ORDER BY v.customer_id, v.invoice_date DESC
        """)
        post: dict[int, list[dict]] = {}
        for r in cur.fetchall():
            post.setdefault(r["customer_id"], []).append(dict(r))

        # Spend 12mo before expiry + last visit ever
        cur.execute(f"""
            WITH {COHORT}
            SELECT lost.customer_id,
                   SUM(CASE WHEN v.invoice_date BETWEEN
                            lost.expired_on - INTERVAL '12 months'
                            AND lost.expired_on
                       THEN v.total ELSE 0 END) spend12,
                   MAX(v.invoice_date) last_visit
            FROM lost LEFT JOIN invoices v
              ON v.customer_id = lost.customer_id
                 AND v.active IS NOT FALSE AND v.invoice_date > '2000-01-01'
            GROUP BY 1
        """)
        spend = {r["customer_id"]: dict(r) for r in cur.fetchall()}

        # Warm signal: inbound call in the last 90 days
        cur.execute("""
            SELECT DISTINCT ON (customer_id) customer_id,
                   received_on::date call_date, call_type
            FROM calls
            WHERE customer_id = ANY(%s) AND direction = 'Inbound'
              AND received_on >= CURRENT_DATE - INTERVAL '90 days'
            ORDER BY customer_id, received_on DESC
        """, (ids,))
        recent_call = {r["customer_id"]: dict(r) for r in cur.fetchall()}

        # Duplicate-record safety net 1: lost household sharing a phone
        # with a CURRENT member → probably renewed under a sibling record.
        cur.execute(f"""
            WITH {COHORT},
            now_phones AS (
              SELECT DISTINCT cp.normalized_phone ph, cp.customer_id
              FROM customer_phones cp JOIN m_now USING (customer_id)
            )
            SELECT DISTINCT lost.customer_id, np.customer_id sibling
            FROM lost
            JOIN customer_phones cp ON cp.customer_id = lost.customer_id
            JOIN now_phones np ON np.ph = cp.normalized_phone
                AND np.customer_id <> lost.customer_id
        """)
        flags: dict[int, str] = {}
        for r in cur.fetchall():
            flags[r["customer_id"]] = (
                "Shares a phone number with a customer record that has an "
                "active membership — verify in ServiceTitan before calling."
            )

        # Safety net 2: surname match against current members
        cur.execute("""
            SELECT DISTINCT ON (i.customer_id) i.customer_id, i.customer_name
            FROM invoices i
            JOIN (SELECT DISTINCT customer_id FROM memberships
                  WHERE from_date <= CURRENT_DATE
                    AND to_date >= CURRENT_DATE) mn
              ON mn.customer_id = i.customer_id
            WHERE i.customer_name IS NOT NULL
            ORDER BY i.customer_id, i.invoice_date DESC NULLS LAST
        """)
        now_by_surname: dict[str, str] = {}
        for r in cur.fetchall():
            s = _surname(r["customer_name"])
            if s:
                now_by_surname.setdefault(s, r["customer_name"])
        for cid in ids:
            if cid in flags:
                continue
            s = _surname(names.get(cid))
            if s and s in now_by_surname:
                flags[cid] = (
                    f"'{now_by_surname[s]}' has an active membership and may "
                    "be the same household — verify before calling."
                )

        # Queue 3: active coverage ending within 60 days
        cur.execute("""
            WITH latest AS (
              SELECT DISTINCT ON (customer_id) customer_id, to_date,
                     billing_amount
              FROM memberships
              ORDER BY customer_id, to_date DESC
            )
            SELECT l.customer_id, l.to_date expires, l.billing_amount fee,
                   (SELECT customer_name FROM invoices i
                    WHERE i.customer_id = l.customer_id
                      AND customer_name IS NOT NULL
                    ORDER BY invoice_date DESC NULLS LAST LIMIT 1) name,
                   (SELECT MAX(invoice_date) FROM invoices i
                    WHERE i.customer_id = l.customer_id
                      AND i.active IS NOT FALSE
                      AND i.invoice_date > '2000-01-01') last_visit
            FROM latest l
            WHERE l.to_date BETWEEN CURRENT_DATE
                  AND CURRENT_DATE + INTERVAL '60 days'
            ORDER BY l.to_date
        """)
        expiring_rows = [dict(r) for r in cur.fetchall()]
        exp_ids = [r["customer_id"] for r in expiring_rows]
        if exp_ids:
            cur.execute("""
                SELECT customer_id, STRING_AGG(DISTINCT normalized_phone, '|') ph
                FROM customer_phones WHERE customer_id = ANY(%s) GROUP BY 1
            """, (exp_ids,))
            exp_phones = {r["customer_id"]: r["ph"] for r in cur.fetchall()}
            cur.execute("""
                SELECT customer_id, phone, email
                FROM customer_contacts WHERE customer_id = ANY(%s)
            """, (exp_ids,))
            exp_contacts = {r["customer_id"]: dict(r) for r in cur.fetchall()}
        else:
            exp_phones, exp_contacts = {}, {}

        # KPIs
        cur.execute("""
            SELECT COUNT(DISTINCT customer_id) n FROM memberships
            WHERE from_date <= CURRENT_DATE AND to_date >= CURRENT_DATE
        """)
        kpi_active = cur.fetchone()["n"]
        cur.execute("""
            WITH exp AS (
              SELECT m.id, m.customer_id, m.to_date FROM memberships m
              WHERE m.to_date BETWEEN date_trunc('year', CURRENT_DATE)
                    AND CURRENT_DATE
            )
            SELECT COUNT(*) n,
                   COUNT(CASE WHEN EXISTS (
                     SELECT 1 FROM memberships m2
                     WHERE m2.customer_id = exp.customer_id
                       AND m2.from_date > exp.to_date - INTERVAL '30 days'
                       AND m2.from_date <= exp.to_date + INTERVAL '120 days'
                       AND m2.id <> exp.id) THEN 1 END) ren
            FROM exp
        """)
        r = cur.fetchone()
        kpi_renew = f"{100 * r['ren'] / r['n']:.0f}%" if r["n"] else "—"

    def phones_of(cid, src_ph, src_ct, maxn=2):
        raw = []
        if cid in src_ph:
            raw += src_ph[cid].split("|")
        c = src_ct.get(cid)
        if c and c.get("phone"):
            raw.append(c["phone"])
        seen, out = set(), []
        for p in raw:
            f = fmt_phone(p)
            if f and f not in seen:
                seen.add(f)
                out.append((f, p))
        return out[:maxn]

    maint_re = re.compile(_MAINT_RE, re.I)
    repaper, winback = [], []
    for cid in ids:
        c = cohort[cid]
        s = spend.get(cid, {})
        base = {
            "customer_id": cid,
            "name": names.get(cid, f"Customer {cid}"),
            "phones": phones_of(cid, phones, contacts),
            "email": (contacts.get(cid) or {}).get("email") or "",
            "expired": c["expired_on"],
            "fee": float(c.get("fee") or 0),
            "spend12": float(s.get("spend12") or 0),
            "last_visit": s.get("last_visit"),
            "flag": flags.get(cid),
            "call": recent_call.get(cid),
        }
        if cid in post:
            inv = post[cid]
            last = inv[0]
            txt = re.sub(r"<[^>]+>", " ", last["txt"] or "")
            base.update({
                "visit_n": len(inv),
                "last_work": re.sub(r"\s+", " ", txt).strip(),
                "last_amt": float(last["total"] or 0),
                "last_date": last["invoice_date"],
                "maint": any(maint_re.search(i["txt"] or "") for i in inv),
            })
            repaper.append(base)
        else:
            winback.append(base)

    repaper.sort(key=lambda r: r["last_date"], reverse=True)
    winback.sort(key=lambda r: r["spend12"], reverse=True)

    expiring = []
    for r in expiring_rows:
        expiring.append({
            "customer_id": r["customer_id"],
            "name": r["name"] or f"Customer {r['customer_id']}",
            "phones": phones_of(r["customer_id"], exp_phones, exp_contacts),
            "email": (exp_contacts.get(r["customer_id"]) or {}).get("email") or "",
            "expires": r["expires"],
            "fee": float(r["fee"] or 0),
            "last_visit": r["last_visit"],
            "flag": None,
            "call": None,
        })

    kpis = {
        "active": kpi_active,
        "lost_12mo": len(ids),
        "renew_rate": kpi_renew,
        "at_stake": sum(r["spend12"] for r in winback),
        "repaper_fees": sum(r["fee"] for r in repaper if r["fee"]),
    }
    return {"repaper": repaper, "winback": winback, "expiring": expiring,
            "kpis": kpis, "flags": flags}


@st.cache_data(ttl=120, show_spinner=False)
def load_handled() -> dict[int, dict]:
    """customer_id → latest ACTIVE membership outcome (not undone/expired)."""
    with db() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT DISTINCT ON (o.customer_id)
                   o.customer_id, o.outcome, o.recorded_at, o.expires_at
            FROM csr_customer_outcomes o
            WHERE o.kind = 'membership' AND o.customer_id IS NOT NULL
              AND o.outcome <> 'undone'
              AND NOT EXISTS (
                SELECT 1 FROM csr_customer_outcomes u
                WHERE u.dedup_key = o.dedup_key
                  AND u.recorded_at > o.recorded_at AND u.outcome = 'undone')
              AND (o.expires_at IS NULL OR o.expires_at > NOW())
            ORDER BY o.customer_id, o.recorded_at DESC
        """)
        return {int(r["customer_id"]): dict(r) for r in cur.fetchall()}


# ---------- action callbacks ----------

def _queue_toast(message: str, icon: str = "✅") -> None:
    st.session_state["pending_toast"] = (message, icon)


def _on_outcome(customer_id: int, outcome: str, label: str):
    try:
        with db() as conn:
            record_outcome(conn, "membership", customer_id, None, outcome)
        load_handled.clear()
        _queue_toast(f"Recorded: {label}")
    except Exception as exc:  # pragma: no cover
        st.session_state["action_error"] = str(exc)


def _on_undo(outcome_id: int):
    try:
        with db() as conn:
            undo_outcome(conn, outcome_id)
        load_handled.clear()
        _queue_toast("Outcome undone", "↩️")
    except Exception as exc:  # pragma: no cover
        st.session_state["action_error"] = str(exc)


# ---------- page chrome ----------

if "pending_toast" in st.session_state:
    _msg, _icon = st.session_state.pop("pending_toast")
    st.toast(_msg, icon=_icon)
if st.session_state.get("action_error"):
    st.error(f"Action failed: {st.session_state['action_error']}")
    del st.session_state["action_error"]

data = load_queues()
handled = load_handled()
k = data["kpis"]

st.title("🔁 Membership calls")
st.caption(
    "Renewals and win-backs, freshest first. Outcomes sync with the Call "
    "List page — one click per call."
)

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Active members", k.get("active", 0))
c2.metric("Lapsed (12 mo)", k.get("lost_12mo", 0))
c3.metric("Renewal rate YTD", k.get("renew_rate", "—"))
c4.metric("$ at stake (win-back)", fmt_money(k.get("at_stake", 0)))
c5.metric("Re-paper fees waiting", fmt_money(k.get("repaper_fees", 0)))

with st.expander("📋 What to say — the five benefits that close", expanded=False):
    st.markdown(
        "- **Safety** — the tune-up is how a cracked heat exchanger gets "
        "caught in October instead of your CO detector catching it in "
        "January. (We found one at a member's home this fall.)\n"
        "- **Priority** — members get the first truck in a cold snap, when "
        "everyone is calling at once.\n"
        "- **Warranty** — manufacturers can deny claims without documented "
        "annual maintenance. The plan keeps a 10-year warranty enforceable.\n"
        "- **The math** — two included visits nearly cover the fee by "
        "themselves vs. our standard trip charge, plus the filter and "
        "humidifier pad are brought and installed.\n"
        "- **Zero effort** — we call *you* every fall and spring to schedule."
    )

search = st.text_input("🔍 Search name or phone", value="",
                       placeholder="e.g. Pritchett or 847…")
show_handled = st.toggle("Show already-handled households", value=False)


def _matches(row: dict) -> bool:
    q = search.strip().lower()
    if not q:
        return True
    hay = row["name"].lower() + " " + " ".join(p for p, _ in row["phones"])
    return q in hay


def render_card(row: dict, queue: str):
    cid = row["customer_id"]
    done = handled.get(cid)
    if done and not show_handled:
        return 0
    if not _matches(row):
        return 0

    phone_html = " · ".join(
        f"<a href='{escape(tel_href(raw))}' style='color:#0066EE;"
        f"text-decoration:none;font-weight:600'>{escape(disp)}</a>"
        for disp, raw in row["phones"]
    ) or "<span style='color:#999'>no phone on file</span>"
    email_html = (
        f" · <a href='mailto:{escape(row['email'])}' "
        f"style='color:#666;text-decoration:none'>{escape(row['email'])}</a>"
        if row.get("email") else ""
    )

    if queue == "repaper":
        work = escape((row.get("last_work") or "—")[:90])
        primary = (
            f"Membership expired <b>{row['expired']:%b %d, %Y}</b> — but we "
            f"were there <b>{row['last_date']:%b %d}</b>: <i>{work}</i> "
            f"({fmt_money(row['last_amt'])})"
        )
        secondary = (
            f"{row['visit_n']} visit(s) since expiry"
            + (" · tune-up style ✓" if row.get("maint") else "")
            + (f" · was paying {fmt_money(row['fee'])}/yr" if row["fee"] else "")
        )
    elif queue == "winback":
        lv = f"{row['last_visit']:%b %d, %Y}" if row["last_visit"] else "—"
        primary = (
            f"Expired <b>{row['expired']:%b %d, %Y}</b> · spent "
            f"<b>{fmt_money(row['spend12'])}</b> in the 12 months before "
            f"lapsing · last visit {lv}"
        )
        warm = ""
        if row.get("call"):
            warm = (
                f"☎ called us {row['call']['call_date']:%b %d}"
                + (" — <b>never reached!</b>"
                   if row["call"].get("call_type") in ("Abandoned", "Unbooked")
                   else "")
            )
        secondary = warm or ("was paying " + fmt_money(row["fee"]) + "/yr"
                             if row["fee"] else "")
    else:  # expiring
        days = (row["expires"] - date.today()).days
        lv = f"{row['last_visit']:%b %d, %Y}" if row["last_visit"] else "—"
        primary = (
            f"Coverage ends <b>{row['expires']:%b %d}</b> "
            f"(<b>{days} days</b>) · {fmt_money(row['fee'])}/yr · "
            f"last visit {lv}"
        )
        secondary = "Renew before it lapses — this is next year's win-back list otherwise."

    with st.container(border=True):
        html = (
            f"<div style='font-size:16px;font-weight:600;color:#111'>"
            f"{escape(row['name'])}</div>"
            f"<div style='font-size:14px;margin:2px 0 4px'>{phone_html}"
            f"{email_html}</div>"
            f"<div style='font-size:13px;color:#333'>{primary}</div>"
            f"<div style='font-size:12px;color:#777;margin-top:2px'>"
            f"{secondary}</div>"
        )
        if row.get("flag"):
            html += (
                f"<div style='margin-top:6px;padding:6px 10px;"
                f"background:#FEF3C7;border-left:3px solid #F59E0B;"
                f"border-radius:4px;font-size:12px;color:#92400E'>"
                f"⚠ {escape(row['flag'])}</div>"
            )
        if done:
            cfg = OUTCOME_CONFIG["membership"].get(done["outcome"], {})
            html += (
                f"<div style='margin-top:6px;font-size:12px;color:#065F46'>"
                f"✅ {escape(cfg.get('label', done['outcome']))} on "
                f"{done['recorded_at']:%b %d}</div>"
            )
        st.markdown(html, unsafe_allow_html=True)

        if not done:
            cfg = OUTCOME_CONFIG["membership"]
            cols = st.columns(len(cfg))
            for i, (key, info) in enumerate(cfg.items()):
                cols[i].button(
                    info["label"],
                    key=f"mc_{queue}_{cid}_{key}",
                    on_click=_on_outcome,
                    args=(cid, key, info["label"]),
                    use_container_width=True,
                    help=("Permanent" if info["expires_days"] is None
                          else f"Hides for {info['expires_days']} days"),
                )
    return 1


def render_queue(rows: list[dict], queue: str, opener: str, cap: int = 40):
    st.info(f"**Opener:** {opener}", icon="💬")
    hidden = sum(1 for r in rows if handled.get(r["customer_id"]))
    if hidden and not show_handled:
        st.caption(f"{hidden} household(s) hidden — already handled "
                   "(toggle above to show).")
    shown = 0
    show_all = st.session_state.get(f"showall_{queue}", False)
    for r in rows:
        if shown >= cap and not show_all:
            remaining = len(rows) - shown - hidden
            if remaining > 0:
                st.checkbox(f"Show all ({remaining} more)",
                            key=f"showall_{queue}")
            break
        shown += render_card(r, queue)
    if shown == 0:
        empty_state("Nothing in this queue right now — nice work.", "🎉")


tab1, tab2, tab3, tab4 = st.tabs([
    f"🔧 Re-paper ({len(data['repaper'])})",
    f"🌙 Win-back ({len(data['winback'])})",
    f"⏳ Expiring soon ({len(data['expiring'])})",
    "✅ Done today",
])

with tab1:
    st.caption(
        "We're still doing member-style work at these homes, but no active "
        "membership exists. Confirm in ServiceTitan that no renewal was "
        "entered, then call — freshest visits first."
    )
    render_queue(
        data["repaper"], "repaper",
        "“Hi, it's Stephanie from Pure Comfort — our tech was just out "
        "for your tune-up and I noticed your comfort plan lapsed in our "
        "system. I can reinstate it today so you keep your priority service "
        "and tune-up schedule — takes two minutes.”",
    )

with tab2:
    st.caption(
        "No work since their membership ended. Highest prior spend first — "
        "the ☎ rows called US recently and are the warmest."
    )
    render_queue(
        data["winback"], "winback",
        "“Hi, it's Stephanie from Pure Comfort — calling to get your "
        "furnace tune-up scheduled before deep winter. Your plan lapsed "
        "and we don't want you going into January unchecked.”",
    )

with tab3:
    st.caption(
        "Active memberships ending within 60 days. Selling the renewal now "
        "is what stops the base from shrinking."
    )
    render_queue(
        data["expiring"], "expiring",
        "“Hi, it's Stephanie from Pure Comfort — your comfort plan "
        "wraps up on [date] and I'd hate for you to lose your priority "
        "spot going into the cold months. Want me to renew it at the same "
        "rate?”",
    )

with tab4:
    with db() as conn:
        today_rows = [o for o in load_todays_outcomes(conn)
                      if o["kind"] == "membership"]
    if not today_rows:
        empty_state("No membership outcomes recorded yet today.", "📞")
    else:
        enrolled = sum(1 for o in today_rows if o["outcome"] == "enrolled")
        n = len(today_rows)
        st.markdown(f"**{n} call{'s' if n != 1 else ''} logged · "
                    f"{enrolled} renewed/enrolled** 🎉")
        for o in today_rows:
            cfg = OUTCOME_CONFIG["membership"].get(o["outcome"], {})
            cols = st.columns([5, 1])
            cols[0].markdown(
                f"**{escape(o['customer'])}** — "
                f"{cfg.get('label', o['outcome'])} at "
                f"{to_central(o['recorded_at']):%-I:%M %p}"
            )
            cols[1].button("Undo", key=f"undo_{o['id']}",
                           on_click=_on_undo, args=(o["id"],),
                           use_container_width=True)

st.divider()
if st.button("🔄 Refresh data"):
    load_queues.clear()
    load_handled.clear()
    st.rerun()
