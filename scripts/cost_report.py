"""
Average operating cost per minute (Groq + Sarvam) over real calls, against the target. Read-only.
    venv/bin/python scripts/cost_report.py [days]      default: last 7 days
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from sqlalchemy import text  # noqa: E402

from app.db.session import sync_engine  # noqa: E402
from app.services.telemetry.call_cost import BAND, TARGET, verdict  # noqa: E402

SUMS = ("count(*), coalesce(sum(duration_seconds),0)/60.0, coalesce(sum(tts_cost),0), coalesce(sum(stt_cost),0), "
        "coalesce(sum(groq_cost),0), coalesce(sum(total_cost),0), coalesce(sum(tts_billed_chars),0)")


def line(label, r):
    n, mins, tts, stt, groq, total, chars = r
    per = total / mins
    print(f"{label:<26}{n:>6}{mins:>9.1f}{tts / mins:>9.2f}{stt / mins:>8.2f}{groq / mins:>8.2f}{per:>9.2f}{chars / mins:>11.0f}   {verdict(per)}")


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    p = {"since": datetime.utcnow() - timedelta(days=days)}
    with sync_engine.connect() as c:
        total = c.execute(text(f"SELECT {SUMS} FROM call_costs WHERE created_at >= :since"), p).fetchone()
        if not total[0] or not total[1]:
            print(f"No calls with a recorded cost in the last {days} days. Costs are recorded from the first call after the update.")
            return
        print(f"Last {days} days. Target average Rs {TARGET:.2f}/min (+/- {BAND:.2f})\n")
        print(f"{'':<26}{'calls':>6}{'minutes':>9}{'voice':>9}{'speech':>8}{'groq':>8}{'Rs/min':>9}{'chars/min':>11}")
        line("ALL CALLS", total)
        for r in c.execute(text(f"SELECT tenant_id, voice_engine, {SUMS} FROM call_costs WHERE created_at >= :since "
                                "GROUP BY tenant_id, voice_engine ORDER BY sum(total_cost) DESC"), p).fetchall():
            if r[3]:
                line(f"{(r[0] or '?')[:18]} ({r[1]})"[:25], r[2:])


if __name__ == "__main__":
    main()
