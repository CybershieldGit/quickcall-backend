"""
Call Logger & Telemetry Service
Non-blocking background thread persistence for call events, transcripts, and leads.
"""
import uuid
import concurrent.futures
from datetime import datetime
from typing import Optional, Dict, Any, List
from sqlalchemy import text
from app.config import settings
from app.db.session import sync_engine

# Dedicated background thread pool for zero-latency non-blocking DB operations
_DB_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="voice_db_logger")


def submit_bg_db(func, *args, **kwargs):
    """Submits a DB operation to run asynchronously in background without blocking audio thread."""
    try:
        _DB_EXECUTOR.submit(func, *args, **kwargs)
    except Exception as e:
        print(f"[DB Executor Error] {e}")


def log_call_start(call_id: str, tenant_id: str, caller_number: str, agent_id: Optional[str] = None):
    def _do():
        try:
            with sync_engine.connect() as conn:
                # Ensure tenant exists to satisfy foreign key constraint
                b_name = "Cloud Intellect" if tenant_id == "cloudintellect" else (
                    "Phono Tel" if tenant_id == "phonotel" else f"Tenant ({tenant_id})"
                )
                conn.execute(
                    text("""
                        INSERT INTO tenants (tenant_id, business_name, status)
                        VALUES (:tid, :bname, 'active')
                        ON CONFLICT (tenant_id) DO NOTHING
                    """),
                    {"tid": tenant_id, "bname": b_name}
                )
                conn.execute(
                    text("""
                        INSERT INTO calls (call_id, tenant_id, agent_id, caller_number, start_time) 
                        VALUES (:cid, :tid, :aid, :caller, :now) 
                        ON CONFLICT (call_id) DO UPDATE SET 
                            agent_id = COALESCE(EXCLUDED.agent_id, calls.agent_id),
                            caller_number = CASE 
                                WHEN EXCLUDED.caller_number IS NOT NULL AND EXCLUDED.caller_number != 'unknown' AND EXCLUDED.caller_number != '' 
                                THEN EXCLUDED.caller_number 
                                ELSE COALESCE(calls.caller_number, EXCLUDED.caller_number) 
                            END,
                            tenant_id = COALESCE(calls.tenant_id, EXCLUDED.tenant_id)
                    """),
                    {"cid": call_id, "tid": tenant_id, "aid": agent_id, "caller": caller_number, "now": datetime.utcnow()}
                )
                conn.commit()
        except Exception as e:
            print(f"[Call Log Error] {e}")
    submit_bg_db(_do)


def log_raw_operational_cost(conn, call_id: str, dur_sec: float, outcome_tag: str):
    """Works out what the call cost us (Groq + Sarvam, see call_cost.py), prints it and keeps it in call_costs.
    Internal figures: never written to executive_notes or any other field clients can see."""
    try:
        from app.core.session_store import get_session
        from app.services.telemetry import call_cost
        sess = get_session(call_id) or {}
        rows = conn.execute(text("SELECT speaker, text FROM call_transcripts WHERE call_id = :cid"), {"cid": call_id}).fetchall()
        agent_chars = sum(len(t or "") for sp, t in rows if sp == "agent")
        caller = [t or "" for sp, t in rows if sp == "caller"]
        c = call_cost.compute(sess, dur_sec, agent_chars, sum(map(len, caller)), len(caller),
                              call_cost.voice_engine_for(sess), getattr(settings, "STT_ENGINE", "sarvam").lower())
        print(f"📊 [Call cost] {call_id} | {dur_sec:.0f}s | voice ₹{c['tts']:.2f} ({c['tts_billed_chars']:,} billed chars, "
              f"{c['voice_engine']}) + speech-to-text ₹{c['stt']:.2f} ({c['stt_seconds']:.0f}s) + Groq ₹{c['groq']:.2f} "
              f"({c['llm_tokens']:,} tokens) = ₹{c['total']:.2f} | ₹{c['per_min']:.2f}/min, {call_cost.verdict(c['per_min'])}")
        conn.execute(text("""
            INSERT INTO call_costs (call_id, tenant_id, duration_seconds, tts_cost, stt_cost, groq_cost, total_cost,
                                    tts_billed_chars, stt_seconds, llm_tokens, voice_engine, created_at)
            SELECT :cid, :tid, :d, :tts, :stt, :groq, :total, :ch, :ss, :tok, :eng, :now
            WHERE NOT EXISTS (SELECT 1 FROM call_costs WHERE call_id = :cid)
        """), {"cid": call_id, "tid": sess.get("tenant_id"), "d": dur_sec, "tts": c["tts"], "stt": c["stt"], "groq": c["groq"],
               "total": c["total"], "ch": c["tts_billed_chars"], "ss": c["stt_seconds"], "tok": c["llm_tokens"],
               "eng": c["voice_engine"], "now": datetime.utcnow()})
        conn.commit()
    except Exception as e:
        print(f"[Call cost] not recorded for {call_id}: {e}")


def is_billable_call(call_id: str) -> bool:
    """Web-simulator test sessions (sim_*) are logged like calls but never charged to the wallet."""
    return not str(call_id or "").startswith("sim_")


def log_call_end(call_id: str, outcome_tag: str, transferred: bool):
    def _do():
        now = datetime.utcnow()
        claimed = False
        try:
            with sync_engine.connect() as conn:
                # 1. Fetch start_time to compute duration accurately across both SQLite and PostgreSQL
                start_row = conn.execute(text("SELECT start_time FROM calls WHERE call_id = :cid"), {"cid": call_id}).fetchone()
                dur_sec = 0.0
                if start_row and start_row[0]:
                    start_val = start_row[0]
                    if isinstance(start_val, str):
                        try:
                            start_val = datetime.fromisoformat(start_val.replace('Z', '+00:00')).replace(tzinfo=None)
                        except Exception:
                            start_val = now
                    dur_sec = max(0.0, (now - start_val).total_seconds())

                # Atomic claim: several paths (stream close, Exotel status webhook, agent farewell) end the
                # same call concurrently on different threads; only the one that sets end_time settles billing.
                claim = conn.execute(
                    text("""
                        UPDATE calls
                        SET end_time = :now,
                            duration = :dur,
                            outcome_tag = :tag,
                            transferred = :tr
                        WHERE call_id = :cid AND end_time IS NULL
                    """),
                    {"now": now, "dur": dur_sec, "tag": outcome_tag, "tr": transferred, "cid": call_id}
                )
                # Not committed yet: the claim and the wallet charge commit together below, so a failure in
                # between rolls both back instead of leaving an ended-but-never-billed call.

                if claim.rowcount == 0:
                    conn.rollback()
                    if transferred:
                        conn.execute(
                            text("UPDATE calls SET transferred = :tr, outcome_tag = :tag WHERE call_id = :cid"),
                            {"tr": True, "tag": outcome_tag, "cid": call_id}
                        )
                        conn.commit()
                    print(f"💰 [Billing Settle] Call {call_id} already ended/settled. Skipping duplicate wallet deduction.")
                    return

                # 2. Settle Call Billing & Margins (Idempotent: settle only once per call)
                existing_tx = conn.execute(
                    text("SELECT transaction_id FROM billing_transactions WHERE call_id = :cid LIMIT 1"),
                    {"cid": call_id}
                ).fetchone()

                if not is_billable_call(call_id):
                    print(f"💰 [Billing Settle] {call_id} is a simulator test session. Not charged.")
                elif existing_tx:
                    print(f"💰 [Billing Settle] Call {call_id} already settled ({existing_tx[0]}). Skipping duplicate wallet deduction.")
                else:
                    call_info = conn.execute(
                        text("""
                            SELECT c.duration, c.tenant_id, t.reseller_id, t.rate_per_min, r.wholesale_rate_per_min
                            FROM calls c
                            JOIN tenants t ON t.tenant_id = c.tenant_id
                            LEFT JOIN resellers r ON r.reseller_id = t.reseller_id
                            WHERE c.call_id = :cid
                        """),
                        {"cid": call_id}
                    ).fetchone()

                    if call_info:
                        dur_sec = float(call_info[0] or 0.0)
                        tenant_id = call_info[1]
                        reseller_id = call_info[2]
                        rate_per_min = float(call_info[3] or 5.00)
                        wholesale_rate = float(call_info[4] or 3.00)
                        base_cost_rate = float(getattr(settings, "PLATFORM_BASE_COST_PER_MIN", 2.00))

                        # Credits (1 credit = ₹1), charged per second at the client's rate; calls <= 5 s are free
                        from app.services.tenant.credits import charge_for_call, record as record_credits
                        client_charge = charge_for_call(dur_sec, rate_per_min)
                        billable_mins = round(dur_sec / 60.0, 4) if client_charge > 0 else 0.0

                        if client_charge > 0:

                            if reseller_id:
                                reseller_cost = round(billable_mins * wholesale_rate, 2)
                                reseller_profit = round(max(0.0, client_charge - reseller_cost), 2)
                                owner_profit = round(max(0.0, reseller_cost - (billable_mins * base_cost_rate)), 2)

                                # Deduct from client wallet (allow negative to track unpaid debt)
                                conn.execute(
                                    text("UPDATE tenants SET wallet_balance = (wallet_balance - :chg) WHERE tenant_id = :tid"),
                                    {"chg": client_charge, "tid": tenant_id}
                                )
                                # Deduct wholesale cost from reseller wallet
                                conn.execute(
                                    text("UPDATE resellers SET wallet_balance = (wallet_balance - :cst) WHERE reseller_id = :rid"),
                                    {"cst": reseller_cost, "rid": reseller_id}
                                )
                            else:
                                # Direct business (no reseller)
                                reseller_cost = 0.0
                                reseller_profit = 0.0
                                owner_profit = round(max(0.0, client_charge - (billable_mins * base_cost_rate)), 2)

                                # Deduct from client wallet (allow negative to track unpaid debt)
                                conn.execute(
                                    text("UPDATE tenants SET wallet_balance = (wallet_balance - :chg) WHERE tenant_id = :tid"),
                                    {"chg": client_charge, "tid": tenant_id}
                                )

                            # Credit history row for the client (balance may dip below zero on a running call)
                            mm, ss = divmod(int(round(dur_sec)), 60)
                            record_credits(conn, tenant_id, "call", -client_charge, call_id=call_id, actor="system",
                                           note=f"Call {mm}m {ss:02d}s at {rate_per_min:g} credits/min")

                            # Insert billing transaction record
                            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
                            conn.execute(text("""
                                INSERT INTO billing_transactions (
                                    transaction_id, call_id, tenant_id, reseller_id, duration_seconds, 
                                    billable_minutes, rate_per_min, wholesale_rate_per_min, client_charged, 
                                    reseller_cost, reseller_profit, owner_net_profit, notes, timestamp
                                ) VALUES (
                                    :tx, :cid, :tid, :rid, :dur, :bm, :rpm, :wrpm, :cc, :rc, :rp, :op, 'Call Airtime Settle', :now
                                )
                            """), {
                                "tx": tx_id, "cid": call_id, "tid": tenant_id, "rid": reseller_id,
                                "dur": dur_sec, "bm": billable_mins, "rpm": rate_per_min, "wrpm": wholesale_rate,
                                "cc": client_charge, "rc": reseller_cost, "rp": reseller_profit, "op": owner_profit,
                                "now": now
                            })
                            print(f"💰 [Billing Settle] Call {call_id}: {dur_sec}s ({billable_mins}m) -> Client: ₹{client_charge} | Reseller Profit: ₹{reseller_profit} | Owner Net Profit: ₹{owner_profit}")

                conn.commit()  # end_time claim + wallet charge + billing row, atomically
                claimed = True

                # 3. Log Pure Provider-Level Operational Cost & Character Usage Audit
                if is_billable_call(call_id):
                    log_raw_operational_cost(conn, call_id, dur_sec, outcome_tag)
        except Exception as e:
            print(f"[Call End DB/Billing Error] {e}")
        if not claimed:
            return
        try:
            # Exactly one summary per call: only the log_call_end that wins the end_time claim gets here.
            # Uses the in-memory conversation (DB transcript writes may still be queued) and the call's real tenant.
            from app.services.telemetry.summarizer import schedule_executive_summary
            from app.core.session_store import get_session
            sess = get_session(call_id) or {}
            schedule_executive_summary(call_id, outcome=outcome_tag, tenant_id=sess.get("tenant_id"), history=sess.get("history"))
        except Exception as e:
            print(f"[Auto-Summary Error on Call End] {e}")
    submit_bg_db(_do)


def log_transcript(call_id: str, tenant_id: str, turn_index: int, speaker: str, text_content: str):
    def _do():
        try:
            transcript_id = uuid.uuid4().hex
            with sync_engine.connect() as conn:
                conn.execute(
                    text("INSERT INTO calls (call_id, tenant_id, start_time) VALUES (:cid, :tid, :now) ON CONFLICT (call_id) DO NOTHING"),
                    {"cid": call_id, "tid": tenant_id, "now": datetime.utcnow()}
                )
                conn.execute(
                    text("INSERT INTO call_transcripts (transcript_id, call_id, tenant_id, turn_index, speaker, text) VALUES (:tid_pk, :cid, :tid, :ti, :sp, :txt)"),
                    {"tid_pk": transcript_id, "cid": call_id, "tid": tenant_id, "ti": turn_index, "sp": speaker, "txt": text_content}
                )
                conn.commit()
        except Exception as e:
            print(f"[Transcript Log Error] {e}")
    submit_bg_db(_do)


def log_lead(tenant_id: str, call_id: str, name: str, phone: str, reason: str):
    def _do():
        try:
            lead_id = uuid.uuid4().hex
            with sync_engine.connect() as conn:
                conn.execute(
                    text("INSERT INTO leads (lead_id, tenant_id, call_id, name, phone, reason) VALUES (:lid, :tid, :cid, :name, :phone, :reason)"),
                    {"lid": lead_id, "tid": tenant_id, "cid": call_id, "name": name, "phone": phone, "reason": reason}
                )
                conn.commit()
        except Exception as e:
            print(f"[Lead Log Error] {e}")
    submit_bg_db(_do)
