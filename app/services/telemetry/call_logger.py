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
    """
    Computes and logs the exact provider-level raw operational cost of the call in real time.
    Tracks:
    - Carrier Airtime: ₹0.00/min (RP Digital unlimited free inbound/outbound airtime plan)
    - TTS Characters used & Cost:
        * Edge-TTS: ₹0.00 (100% Free)
        * Sarvam AI bulbul:v3: ₹30 per 10k chars (₹0.0030/char)
        * Deepgram Aura: $0.030 per 1k chars (~₹0.0026/char)
    - STT Audio Seconds & Cost:
        * Sarvam AI saaras:v3: ₹30/hr = ₹0.50/min audio (₹0.00833/sec)
        * Deepgram Nova-2: $0.0043/min ≈ ₹0.37/min audio (₹0.0062/sec)
    - LLM Token Usage & Cost (Groq Llama-3.3-70b / Qwen):
        * $0.59/1M prompt tokens (₹0.000051/token), $0.79/1M completion (₹0.000068/token)
    """
    try:
        from app.core.session_store import get_session
        sess = get_session(call_id) or {}
        
        # 1. Fetch transcripts to compute ground-truth speech statistics
        transcripts = conn.execute(
            text("SELECT speaker, text FROM call_transcripts WHERE call_id = :cid ORDER BY turn_index"),
            {"cid": call_id}
        ).fetchall()

        agent_texts = [t[1] for t in transcripts if t[0] == 'agent']
        caller_texts = [t[1] for t in transcripts if t[0] == 'caller']

        # Character count: take session tracked count if available, else sum from transcripts
        db_tts_chars = sum(len(t) for t in agent_texts)
        session_tts_chars = int(sess.get("tts_characters") or 0)
        session_billable_chars = int(sess.get("tts_billable_characters") or 0)
        session_cached_chars = int(sess.get("tts_cached_characters") or 0)

        tts_chars = max(db_tts_chars, session_tts_chars)
        # Use billable characters for billing calculations (RAM cache hits are ₹0.00)
        if session_cached_chars > 0:
            billable_tts_chars = max(0, tts_chars - session_cached_chars)
        elif session_billable_chars > 0:
            billable_tts_chars = session_billable_chars
        else:
            billable_tts_chars = tts_chars

        caller_chars = sum(len(t) for t in caller_texts)
        agent_words = sum(len(t.split()) for t in agent_texts)
        caller_words = sum(len(t.split()) for t in caller_texts)

        # 2. TTS Operational Cost (Dynamically based on active TTS engine)
        tts_engine = getattr(settings, "TTS_ENGINE", "sarvam").lower()
        if tts_engine in ("edge-tts", "edgetts", "microsoft"):
            tts_cost = 0.0
            tts_desc = "Microsoft Edge-TTS Neural (Free ₹0.00)"
        elif tts_engine == "deepgram":
            tts_cost = billable_tts_chars * 0.0026
            tts_desc = "Deepgram Aura ($0.030/1k chars)"
        else:
            # Sarvam AI bulbul:v3 list price: ₹30 per 10,000 characters (₹0.0030/char) on billable characters
            tts_cost = billable_tts_chars * 0.0030
            tts_desc = "Sarvam AI bulbul:v3 (₹30/10k chars)"

        # 3. STT Operational Cost (Dynamically based on active STT engine)
        stt_engine = getattr(settings, "STT_ENGINE", "sarvam").lower()
        session_stt_sec = float(sess.get("stt_audio_seconds") or 0.0)
        if session_stt_sec > 0:
            stt_seconds = session_stt_sec
        else:
            stt_seconds = min(dur_sec * 0.5, max(len(caller_texts) * 3.5, caller_words * 0.45))
        
        if stt_engine == "deepgram":
            stt_cost = (stt_seconds / 60.0) * 0.372
            stt_desc = "Deepgram Nova-2 ($0.0043/min)"
        else:
            # Sarvam AI saaras:v3 rate: ₹30/hour of audio = ₹0.50/min audio
            stt_cost = (stt_seconds / 60.0) * 0.50
            stt_desc = "Sarvam AI saaras:v3 (₹30/hr = ₹0.50/min)"

        # 4. LLM Operational Cost (Groq Llama-3.3-70b: $0.59/1M prompt, $0.79/1M completion @ 86.5 INR/USD)
        in_tokens = int(len(caller_texts) * 450 + sum(len(t.split()) for t in caller_texts) * 1.3)
        out_tokens = int(agent_words * 1.3)
        llm_cost = (in_tokens * 0.000051) + (out_tokens * 0.000068)

        # 5. Carrier Airtime Wholesale Cost
        # RP Digital SIP: flat fee with unlimited free airtime
        # Exotel: ₹0.00 if BYOC (direct client account), ₹0.50/min if master pool
        if str(call_id).startswith("sip_"):
            trunk_cost = 0.0
            trunk_desc = "RP Digital SIP (Unlimited Free Airtime - ₹0.00/min)"
        else:
            # Exotel telephony
            t_mode = sess.get("telephony_mode", "master_pool")
            if t_mode == "byoc":
                trunk_cost = 0.0
                trunk_desc = "Exotel BYOC (Direct Tenant Billing - ₹0.00/min)"
            else:
                trunk_cost = (dur_sec / 60.0) * 0.50
                trunk_desc = "Exotel Master Pool Carrier (₹0.50/min)"

        total_op_cost = tts_cost + stt_cost + llm_cost + trunk_cost
        dur_mins = round(dur_sec / 60.0, 2)
        cost_per_min = round(total_op_cost / (dur_sec / 60.0), 2) if dur_sec > 0 else total_op_cost

        if cost_per_min < 1.20:
            budget_status = f"🟢 ULTRA-ECONOMICAL (₹{cost_per_min:.2f} / min < ₹1.20)"
        elif cost_per_min <= 1.70:
            budget_status = f"✅ TARGET QUALITY SWEET SPOT (₹{cost_per_min:.2f} / min, balanced cost & counselor depth)"
        elif cost_per_min <= 1.80:
            budget_status = f"🟡 APPROACHING TARGET CEILING (₹{cost_per_min:.2f} / min <= ₹1.80)"
        elif cost_per_min <= 2.00:
            budget_status = f"⚠️ BUFFER ZONE (₹{cost_per_min:.2f} / min, within ₹0.20 safety buffer)"
        else:
            budget_status = f"❌ EXCEEDED (₹{cost_per_min:.2f} / min > ₹2.00 cap)"

        audit_log = f"""
================================================================================
📊 [CALL OPERATIONAL USAGE & RAW COST AUDIT]
   Call ID: {call_id}
   Duration: {dur_sec:.1f}s ({dur_mins:.2f} mins) | Outcome: {outcome_tag}
   -----------------------------------------------------------------------------
   🔤 Character Usage (TTS):       {tts_chars:,} characters ({billable_tts_chars:,} billable / {session_cached_chars:,} RAM cached, {agent_words} words across {len(agent_texts)} turns)
   🎙️ Caller Audio (STT):          {stt_seconds:.1f}s audio ({caller_chars:,} chars across {len(caller_texts)} turns)
   🤖 Groq LLM Token Usage:        {in_tokens + out_tokens:,} tokens ({in_tokens} prompt / {out_tokens} completion)
   -----------------------------------------------------------------------------
   💵 Pure Operational Cost Breakdown (Actual Provider Rates - 0% Markup):
      • TTS ({tts_desc}):               ₹{tts_cost:.4f}
      • STT ({stt_desc}):               ₹{stt_cost:.4f}  ({stt_seconds:.1f}s audio)
      • LLM (Groq Llama/Qwen):          ₹{llm_cost:.4f}  ({in_tokens + out_tokens:,} tokens)
      • Carrier Airtime ({trunk_desc}): ₹{trunk_cost:.4f}
   -----------------------------------------------------------------------------
   💰 TOTAL PURE OPERATIONAL COST:      ₹{total_op_cost:.4f} (approx ₹{total_op_cost:.2f})
   ⏱️ COST PER MINUTE RUN-RATE:         ₹{cost_per_min:.2f} / min | {budget_status}
================================================================================
"""
        print(audit_log)

        # Persist cost summary into executive_notes
        conn.execute(
            text("""
                UPDATE calls 
                SET executive_notes = COALESCE(executive_notes, '') || :audit
                WHERE call_id = :cid
            """),
            {"audit": f"\n[Cost Audit] TTS Chars: {tts_chars:,} | Pure Op Cost: ₹{total_op_cost:.4f}", "cid": call_id}
        )
        conn.commit()
    except Exception as e:
        print(f"[Operational Cost Audit Error] {e}")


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
