"""
Executive Analytics & Call Quality Monitoring API
Computes core KPIs: Containment Rate, Lead Capture Rate, AHT, Sentiment Breakdown, and Cost.
Runs asynchronously via AsyncSession to prevent blocking FastAPI event loop.
"""
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from collections import Counter
from typing import Dict, Any, Optional
from app.db.session import READ_ONLY_OPTIONS, get_db
from app.core.auth import get_optional_tenant_auth, resolve_tenant_scope, tenant_alias_ids
from app.config import settings

router = APIRouter(prefix="/api/analytics", tags=["Executive Analytics"])


@router.get("/overview")
async def get_analytics_overview(
    tenant_id: Optional[str] = Query(None, description="Filter metrics by tenant ID"),
    auth: Optional[Dict[str, Any]] = Depends(get_optional_tenant_auth),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Returns aggregated executive metrics for the dashboard asynchronously,
    strictly scoped by tenant when tenant_id is provided.
    """
    empty_response = {
        "status": "success",
        "metrics": {
            "total_calls": 0,
            "transferred_calls": 0,
            "containment_rate": 100.0,
            "total_leads": 0,
            "lead_capture_rate": 0.0,
            "total_airtime_seconds": 0,
            "total_airtime_formatted": "0m 0s",
            "average_handling_time_seconds": 0,
            "estimated_cost_inr": 0.0,
            "sentiment_breakdown": {},
            "outcome_breakdown": {}
        }
    }

    # Strict multi-tenant isolation:
    # 1. Anonymous callers cannot view platform-wide or tenant metrics
    if not auth:
        return empty_response

    # 2. Tenants are pinned to their workspace; resellers must name one of their tenants;
    #    only SuperAdmins may view platform-wide metrics (no tenant_id).
    requested = tenant_id.strip() if tenant_id and tenant_id.strip() else None
    if auth.get("is_admin") and not requested:
        scoped_tid = None
    else:
        scoped_tid = resolve_tenant_scope(auth, requested)

    try:
        where_clause = ""
        params = {}
        if scoped_tid:
            alias_ids = tenant_alias_ids(scoped_tid)
            placeholders = ", ".join(f":tid{i}" for i in range(len(alias_ids)))
            where_clause = f"WHERE tenant_id IN ({placeholders})"
            params = {f"tid{i}": t for i, t in enumerate(alias_ids)}

        # Everything comes from one grouped scan (was four queries, each a round trip to the remote database)
        await db.connection(execution_options=READ_ONLY_OPTIONS)
        rows = (await db.execute(text(f"""
            SELECT COALESCE(outcome_tag, 'in_progress') AS outcome, caller_sentiment AS sentiment,
                   COUNT(*) AS n,
                   COUNT(CASE WHEN transferred = true THEN 1 END) AS transferred,
                   SUM(dur) AS dur_sum, COUNT(dur) AS dur_n,
                   (SELECT COUNT(*) FROM leads {where_clause}) AS leads
            FROM (
                SELECT outcome_tag, caller_sentiment, transferred,
                       CASE
                           WHEN duration > 0 THEN duration
                           WHEN end_time IS NOT NULL AND start_time IS NOT NULL
                               THEN EXTRACT(EPOCH FROM (end_time - start_time))
                       END AS dur
                FROM calls {where_clause}
            ) c
            GROUP BY 1, 2
        """), params)).mappings().all()

        total_calls = sum(r["n"] for r in rows)
        transferred_calls = sum(r["transferred"] for r in rows)
        total_duration_sec = sum((float(r["dur_sum"] or 0) for r in rows), 0.0)
        timed_calls = sum(r["dur_n"] for r in rows)
        avg_duration_sec = total_duration_sec / timed_calls if timed_calls else 0.0
        if rows:
            leads_count = rows[0]["leads"] or 0
        else:  # no calls yet: leads can still exist (added by hand or from the website)
            leads_count = (await db.execute(text(f"SELECT COUNT(*) FROM leads {where_clause}"), params)).scalar() or 0

        if total_calls > 0:
            containment_rate = round(((total_calls - transferred_calls) / total_calls) * 100, 1)
            lead_capture_rate = min(100.0, round((leads_count / total_calls) * 100, 1))
        else:
            containment_rate = 100.0
            lead_capture_rate = 0.0

        outcomes, sentiments = Counter(), Counter()
        for r in rows:
            outcomes[r["outcome"]] += r["n"]
            if r["sentiment"]:
                sentiments[r["sentiment"]] += r["n"]
        outcome_breakdown, sentiment_breakdown = dict(outcomes.most_common()), dict(sentiments.most_common())

        total_mins = int(total_duration_sec // 60)
        total_secs = int(total_duration_sec % 60)
        formatted_airtime = f"{total_mins}m {total_secs}s" if total_mins < 60 else f"{total_mins // 60}h {total_mins % 60}m"

        base_cost = getattr(settings, "PLATFORM_BASE_COST_PER_MIN", 2.00)
        est_cost_inr = round((total_duration_sec / 60.0) * base_cost, 2)

        return {
            "status": "success",
            "metrics": {
                "total_calls": total_calls,
                "transferred_calls": transferred_calls,
                "containment_rate": containment_rate,
                "total_leads": leads_count,
                "lead_capture_rate": lead_capture_rate,
                "total_airtime_seconds": round(total_duration_sec, 1),
                "total_airtime_formatted": formatted_airtime,
                "average_handling_time_seconds": round(avg_duration_sec, 1),
                "estimated_cost_inr": est_cost_inr,
                "sentiment_breakdown": sentiment_breakdown,
                "outcome_breakdown": outcome_breakdown
            }
        }
    except Exception as e:
        return {
            "status": "error",
            "message": "Failed to compute analytics.",
            "metrics": {
                "total_calls": 0,
                "transferred_calls": 0,
                "containment_rate": 100.0,
                "total_leads": 0,
                "lead_capture_rate": 0.0,
                "total_airtime_seconds": 0,
                "total_airtime_formatted": "0m 0s",
                "average_handling_time_seconds": 0,
                "estimated_cost_inr": 0.0,
                "sentiment_breakdown": {},
                "outcome_breakdown": {}
            }
        }
