"""Results of `fereld verify-ai --publish`, shown on the dashboard.

Reports hold case names and fixed diagnoses. They never hold questions, answers or sources, and unknown fields are dropped.
"""
import json
import time
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from ..auth import require_role
from ..db_backend import db_transaction

router = APIRouter(prefix="/v1/ai-checks", tags=["ai-checks"])
KEEP_PER_ORG = 200


class Diagnosis(BaseModel):
    stage: str = Field(max_length=100)
    reason: str = Field(max_length=300)
    remediation: str = Field("", max_length=500)


class CheckedCase(BaseModel):
    id: str = Field(max_length=200)
    name: str = Field(max_length=200)
    identity: str = Field("default", max_length=200)
    passed: bool
    latency_ms: float = Field(0, ge=0, allow_inf_nan=False)
    diagnosis: Optional[Diagnosis] = None
    warnings: List[str] = Field(default_factory=list, max_length=10)


class CheckReport(BaseModel):
    suite: str = Field(min_length=1, max_length=200)
    release: Optional[str] = Field(None, max_length=200)
    passed: bool
    incomplete: bool = False
    total: int = Field(ge=0, le=1000)
    passed_count: int = Field(ge=0, le=1000)
    repeat: int = Field(1, ge=1, le=100)
    p95_latency_ms: float = Field(0, ge=0, allow_inf_nan=False)
    regressions: int = Field(0, ge=0, le=1000)
    cases: List[CheckedCase] = Field(max_length=1000)


def _save(org_id: str, report: CheckReport) -> str:
    run_id = uuid.uuid4().hex
    with db_transaction(immediate=True) as (_, cur):
        cur.execute(
            "INSERT INTO ai_check_runs (run_id, org_id, suite, passed, report_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, org_id, report.suite, int(report.passed), report.model_dump_json(), time.time()),
        )
        cur.execute(
            "DELETE FROM ai_check_runs WHERE org_id = ? AND run_id NOT IN "
            "(SELECT run_id FROM ai_check_runs WHERE org_id = ? ORDER BY created_at DESC, run_id LIMIT ?)",
            (org_id, org_id, KEEP_PER_ORG),
        )
    return run_id


def _list(org_id: str, limit: int) -> list:
    with db_transaction() as (_, cur):
        cur.execute(
            "SELECT run_id, report_json, created_at FROM ai_check_runs WHERE org_id = ? ORDER BY created_at DESC, run_id LIMIT ?",
            (org_id, limit),
        )
        return [{"run_id": r["run_id"], "created_at": r["created_at"], **json.loads(r["report_json"])} for r in cur.fetchall()]


@router.post("")
async def publish_check(report: CheckReport, auth: dict = Depends(require_role("member"))):
    return {"run_id": await run_in_threadpool(_save, auth.get("org_id", "default-org"), report)}


@router.get("")
async def list_checks(limit: int = Query(50, ge=1, le=KEEP_PER_ORG), auth: dict = Depends(require_role("read_only"))):
    return {"runs": await run_in_threadpool(_list, auth.get("org_id", "default-org"), limit)}
