"""Auto-dispatch: assign technicians to unassigned booked appointments.

With no human dispatcher on staff, Voice Agent / booking-engine jobs land
on the Dispatch Board's Unassigned row and would sit there. This script
assigns them:

  1. Pull appointments in the next AUTO_DISPATCH_HORIZON_DAYS (default 14)
     that are Scheduled and have no technician assigned.
  2. Map the job's business unit to its bench:
       HVAC Service / HVAC-Maintenance  -> Peter, Hunter
       Plumbing Service / Plumbing-Maintenance / Plumbing Install -> Jake
     (HVAC Install & HVAC Sales are NOT auto-assigned — those are
     owner-scheduled; they get flagged in the alert email instead.)
  3. A tech is eligible when a shift covers the appointment's scheduled
     block and no other appointment of theirs overlaps it.
  4. Pick the winner: lightest same-day load (bucketed to whole hours),
     then closest to their other jobs that day (haversine on the
     location coordinates ServiceTitan stores; zip-prefix tiers when
     coordinates are missing). Assign via the dispatch API; log every
     decision to auto_dispatch_log in Neon.
  5. If nobody is free (or the BU has no bench), leave it unassigned and
     email EMAIL_TO so a human can resolve it.

Env:
  ST_APP_KEY / ST_TENANT_ID / ST_CLIENT_ID / ST_CLIENT_SECRET / ST_ENVIRONMENT
  DATABASE_URL                 — Neon, for the decision log
  EMAIL_TO (+ Resend/SMTP vars) — alert recipient, optional
  AUTO_DISPATCH_DRY_RUN=1      — log + print decisions, write nothing to ST
  AUTO_DISPATCH_HORIZON_DAYS   — default 14

Technician-shift times note: the dispatch API stores and returns true UTC
instants (a shift submitted as 14:00 naive renders 8:00 AM on the board in
winter). Appointment times are also UTC, so all overlap math here stays
in UTC and never converts.
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

from lib.servicetitan import ServiceTitanClient  # noqa: E402

DRY_RUN = os.environ.get("AUTO_DISPATCH_DRY_RUN", "0") == "1"
HORIZON_DAYS = int(os.environ.get("AUTO_DISPATCH_HORIZON_DAYS", "14"))

# Bench: business unit -> ordered list of (technician_id, name).
PETER = (81912272, "Peter")
HUNTER = (127551579, "Hunter")
JAKE = (127551835, "Jake")
BENCH = {
    1823: [PETER, HUNTER],        # HVAC Service
    81913555: [PETER, HUNTER],    # HVAC-Maintenance
    1827: [JAKE],                 # Plumbing Service
    81913551: [JAKE],             # Plumbing-Maintenance
    1825: [JAKE],                 # Plumbing Install
}
# BUs we deliberately leave to a human (install/sales scheduling).
MANUAL_BUS = {1819, 1821, 1817}

ACTIVE_APPT_STATUSES = {"Scheduled"}
BUSY_APPT_STATUSES = {"Scheduled", "Dispatched", "Enroute", "Working", "InProgress", "Hold"}
DEFAULT_BLOCK_HOURS = 2  # fallback duration for zero-length appointments
NEUTRAL_KM = 25.0  # proximity when a tech has no same-day jobs / no location data


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = map(radians, (a[0], a[1], b[0], b[1]))
    return 12742.0 * asin(sqrt(
        sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    ))


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def block(appt: dict) -> tuple[datetime, datetime] | None:
    """Scheduled time block an appointment occupies, padding zero-length
    schedules (booking-engine jobs) out to the arrival window / 2h."""
    start = parse_ts(appt.get("start"))
    end = parse_ts(appt.get("end"))
    if start is None:
        return None
    if end is None or end <= start:
        win_end = parse_ts(appt.get("arrivalWindowEnd"))
        end = win_end if win_end and win_end > start else start + timedelta(hours=DEFAULT_BLOCK_HOURS)
    return start, end


def overlaps(a: tuple[datetime, datetime], b: tuple[datetime, datetime]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def chunked(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def main() -> int:
    client = ServiceTitanClient(
        app_key=os.environ["ST_APP_KEY"],
        tenant_id=os.environ["ST_TENANT_ID"],
        client_id=os.environ["ST_CLIENT_ID"],
        client_secret=os.environ["ST_CLIENT_SECRET"],
        environment=os.environ.get("ST_ENVIRONMENT", "production"),
    )
    t = os.environ["ST_TENANT_ID"]
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=HORIZON_DAYS)

    # --- 1) all appointments in horizon ---------------------------------
    appts: list[dict] = []
    page = 1
    while True:
        resp = client._request(
            f"/jpm/v2/tenant/{t}/appointments",
            {
                "startsOnOrAfter": now.isoformat(),
                "startsBefore": horizon.isoformat(),
                "pageSize": 200,
                "page": page,
            },
        )
        appts.extend(resp.get("data", []))
        if not resp.get("hasMore"):
            break
        page += 1

    appts = [a for a in appts if a.get("status") in BUSY_APPT_STATUSES]
    if not appts:
        print("no appointments in horizon; nothing to do")
        return 0

    # --- 2) assignments for every appointment in horizon ----------------
    assigned_techs: dict[int, list[int]] = defaultdict(list)
    for chunk in chunked([a["id"] for a in appts], 50):
        resp = client._request(
            f"/dispatch/v2/tenant/{t}/appointment-assignments",
            {"appointmentIds": ",".join(str(i) for i in chunk), "pageSize": 500},
        )
        for x in resp.get("data", []):
            assigned_techs[x.get("appointmentId")].append(x.get("technicianId"))

    # --- 3) busy map + candidates ---------------------------------------
    busy: dict[int, list[tuple[datetime, datetime]]] = defaultdict(list)
    for a in appts:
        blk = block(a)
        if blk is None:
            continue
        for tid in assigned_techs.get(a["id"], []):
            busy[tid].append(blk)

    candidates = [a for a in appts
                  if a.get("status") in ACTIVE_APPT_STATUSES
                  and not assigned_techs.get(a["id"])]
    if not candidates:
        print(f"{len(appts)} appointments in horizon, none unassigned; done")
        return 0

    # jobs for the whole horizon (candidates need the business unit;
    # assigned jobs feed the proximity tie-break)
    jobs: dict[int, dict] = {}
    job_ids = sorted({a.get("jobId") for a in appts if a.get("jobId")})
    for chunk in chunked(job_ids, 50):
        resp = client._request(
            f"/jpm/v2/tenant/{t}/jobs",
            {"ids": ",".join(str(i) for i in chunk), "pageSize": 100},
        )
        for j in resp.get("data", []):
            jobs[j["id"]] = j

    # locations -> (lat, lon, zip) for every job in horizon
    loc_ids = sorted({j.get("locationId") for j in jobs.values() if j.get("locationId")})
    loc_data: dict[int, tuple] = {}
    for chunk in chunked(loc_ids, 50):
        resp = client._request(
            f"/crm/v2/tenant/{t}/locations",
            {"ids": ",".join(str(i) for i in chunk), "pageSize": 100},
        )
        for loc in resp.get("data", []):
            addr = loc.get("address") or {}
            loc_data[loc["id"]] = (addr.get("latitude"), addr.get("longitude"), addr.get("zip"))

    def job_point(job_id) -> tuple | None:
        j = jobs.get(job_id)
        return loc_data.get(j.get("locationId")) if j else None

    # which jobs each bench tech already has, per local day
    tech_day_jobs: dict[int, dict] = defaultdict(lambda: defaultdict(list))
    for a in appts:
        blk = block(a)
        if blk is None or not a.get("jobId"):
            continue
        for tid in assigned_techs.get(a["id"], []):
            tech_day_jobs[tid][blk[0].date()].append(a["jobId"])

    def proximity_km(cand_job_id, tid, day) -> float:
        """Distance from the candidate job to the nearest of the tech's
        same-day jobs. Haversine when both sides have coordinates,
        zip-prefix tiers otherwise, NEUTRAL_KM when there's nothing
        to compare."""
        cand = job_point(cand_job_id)
        if not cand:
            return NEUTRAL_KM
        best = NEUTRAL_KM
        for jid in tech_day_jobs.get(tid, {}).get(day, []):
            p = job_point(jid)
            if not p:
                continue
            if None not in (cand[0], cand[1], p[0], p[1]):
                d = haversine_km((cand[0], cand[1]), (p[0], p[1]))
            elif cand[2] and p[2]:
                d = 0.0 if cand[2] == p[2] else (8.0 if cand[2][:3] == p[2][:3] else NEUTRAL_KM)
            else:
                continue
            best = min(best, d)
        return best

    # --- 4) shifts for bench techs --------------------------------------
    bench_ids = {tid for bench in BENCH.values() for tid, _ in bench}
    shifts: dict[int, list[tuple[datetime, datetime]]] = defaultdict(list)
    resp = client._request(
        f"/dispatch/v2/tenant/{t}/technician-shifts",
        {
            "startsOnOrAfter": now.date().isoformat(),
            "endsOnOrBefore": (horizon + timedelta(days=1)).date().isoformat(),
            "pageSize": 1000,
        },
    )
    for s in resp.get("data", []):
        if s.get("active", True) and s.get("technicianId") in bench_ids and s.get("shiftType", "Normal") == "Normal":
            st, en = parse_ts(s.get("start")), parse_ts(s.get("end"))
            if st and en:
                shifts[s["technicianId"]].append((st, en))

    # --- 5) decide + assign ----------------------------------------------
    decisions: list[dict] = []
    problems: list[str] = []
    tok = client._get_token()
    hdrs = {
        "Authorization": f"Bearer {tok}",
        "ST-App-Key": os.environ["ST_APP_KEY"],
        "Content-Type": "application/json",
    }

    for a in sorted(candidates, key=lambda x: x.get("start") or ""):
        blk = block(a)
        job = jobs.get(a.get("jobId"), {})
        bu = job.get("businessUnitId")
        label = f"appt {a['id']} job {a.get('jobId')} bu {bu} start {a.get('start')}"
        if blk is None:
            problems.append(f"{label}: no start time — skipped")
            continue
        if bu in MANUAL_BUS or bu not in BENCH:
            problems.append(f"{label}: BU not auto-dispatched — needs a human")
            decisions.append(dict(appt=a, job=job, decision="manual_bu", tech=None))
            continue

        day = blk[0].date()
        eligible = []
        for order, (tid, name) in enumerate(BENCH[bu]):
            covered = any(s[0] <= blk[0] and blk[1] <= s[1] for s in shifts.get(tid, []))
            if not covered:
                continue
            if any(overlaps(blk, b) for b in busy.get(tid, [])):
                continue
            load_hours = round(sum(
                (b[1] - b[0]).total_seconds()
                for b in busy.get(tid, [])
                if b[0].date() == day
            ) / 3600)
            prox = proximity_km(a.get("jobId"), tid, day)
            eligible.append((load_hours, prox, order, tid, name))

        if not eligible:
            problems.append(f"{label}: no bench tech free — left unassigned")
            decisions.append(dict(appt=a, job=job, decision="no_tech_free", tech=None))
            continue

        eligible.sort()
        _, prox, _, tid, name = eligible[0]
        why = f"load {eligible[0][0]}h, {prox:.0f}km from their day" if len(eligible) > 1 else "only tech free"

        if DRY_RUN:
            print(f"DRY RUN: would assign {name} ({why}) -> {label}")
            decisions.append(dict(appt=a, job=job, decision="dry_run_assign", tech=(tid, name)))
        else:
            r = requests.post(
                f"https://api.servicetitan.io/dispatch/v2/tenant/{t}"
                "/appointment-assignments/assign-technicians",
                headers=hdrs,
                json={"jobAppointmentId": a["id"], "technicianIds": [tid]},
                timeout=30,
            )
            if r.status_code in (200, 204):
                print(f"assigned {name} ({why}) -> {label}")
                decisions.append(dict(appt=a, job=job, decision="assigned", tech=(tid, name)))
                # count it for subsequent candidates in this run
                busy[tid].append(blk)
                if a.get("jobId"):
                    tech_day_jobs[tid][day].append(a["jobId"])
            else:
                problems.append(f"{label}: assign API {r.status_code}: {r.text[:200]}")
                decisions.append(dict(appt=a, job=job, decision="assign_failed", tech=(tid, name)))

    # --- 6) log to Neon ---------------------------------------------------
    if decisions and os.environ.get("DATABASE_URL"):
        try:
            from lib.database import get_connection
            conn = get_connection()
            with conn, conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS auto_dispatch_log (
                        id bigserial PRIMARY KEY,
                        run_at timestamptz NOT NULL DEFAULT now(),
                        appointment_id bigint,
                        job_id bigint,
                        business_unit_id bigint,
                        scheduled_start timestamptz,
                        decision text,
                        technician_id bigint,
                        technician_name text,
                        dry_run boolean
                    )
                    """
                )
                for d in decisions:
                    a, job = d["appt"], d["job"]
                    tech = d["tech"] or (None, None)
                    cur.execute(
                        """
                        INSERT INTO auto_dispatch_log
                            (appointment_id, job_id, business_unit_id, scheduled_start,
                             decision, technician_id, technician_name, dry_run)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (a["id"], a.get("jobId"), job.get("businessUnitId"),
                         a.get("start"), d["decision"], tech[0], tech[1], DRY_RUN),
                    )
            conn.close()
        except Exception as exc:  # logging must never break dispatching
            print(f"warning: could not write auto_dispatch_log: {exc}")

    # --- 7) alert on anything a human must handle ------------------------
    if problems and os.environ.get("EMAIL_TO") and not DRY_RUN:
        try:
            from lib.email_send import send_email
            send_email(
                to=[e.strip() for e in os.environ["EMAIL_TO"].split(",") if e.strip()],
                subject=f"Auto-dispatch needs attention — {len(problems)} item(s)",
                text="These booked appointments could not be auto-assigned:\n\n"
                + "\n".join(problems)
                + "\n\nAssign them on the Dispatch Board (Unassigned row).",
            )
            print(f"alert email sent ({len(problems)} problems)")
        except Exception as exc:
            print(f"warning: alert email failed: {exc}")
    for p in problems:
        print("PROBLEM:", p)

    print(f"done: {len(candidates)} unassigned candidate(s), "
          f"{sum(1 for d in decisions if d['decision'] in ('assigned', 'dry_run_assign'))} assigned"
          f"{' (dry run)' if DRY_RUN else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
