"""批单交接流程 HTTP 接口。

主前缀：``/api/endorsement-handoff``（同时以 ``/api/endorsement_handoff``
下划线前缀挂载，便于与模块命名习惯对齐）。

接口覆盖：运输段拆分、加保/撤保批单、批单交接回执签发与途中核对、
承运人到达扫描凭据上传与后续交接核对、运输段转运/到达续办、
承保范围裁决与“两段有效承保明细”查明报告。
"""
from __future__ import annotations

import functools
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from app.services.endorsement_handoff import (
    HandoffNotFound,
    HandoffRuleError,
    handoff_service,
)

handoff_router = APIRouter(tags=["批单交接流程"])


def handoff_endpoint(func):
    """把领域异常翻译成统一响应：不存在→404；业务规则冲突→200 + ok=False。"""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except HandoffNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except HandoffRuleError as exc:
            return {"ok": False, "message": str(exc), **(exc.detail or {})}

    return wrapper


# ── 工作流状态与情景 ─────────────────────────────────────────────────


@handoff_router.get("/state")
@handoff_endpoint
def workflow_state() -> dict[str, Any]:
    """完整工作流文档（运输段/批单/回执/扫描/事件）。"""
    return {"ok": True, "state": handoff_service.state()}


@handoff_router.get("/overview")
@handoff_endpoint
def workflow_overview() -> dict[str, Any]:
    doc = handoff_service.state()
    return {
        "ok": True,
        "counts": {
            "segments": len(doc["segments"]),
            "endorsements": len(doc["endorsements"]),
            "receipts": len(doc["receipts"]),
            "scans": len(doc["scans"]),
            "events": len(doc["events"]),
        },
        "pending_segments": sum(1 for s in doc["segments"] if s.get("coverage_state") == "承保待核"),
        "pending_scans": sum(1 for s in doc["scans"] if s.get("status") == "承保待核"),
        "issued_receipts": sum(1 for r in doc["receipts"] if r.get("status") in ("已签发", "已核对", "已交接")),
    }


@handoff_router.post("/reset")
@handoff_endpoint
def reset_workflow(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """重置工作流；seed=canonical 载入标准冲突情景，seed=empty 清空。"""
    return handoff_service.reset(str(body.get("seed") or "canonical"))


@handoff_router.post("/scenario/canonical")
@handoff_endpoint
def load_canonical_scenario() -> dict[str, Any]:
    """重建“青铜鼎两车两段 + 加保/撤保并发 + 后车改批与到达扫描同时”标准情景。"""
    return handoff_service.load_canonical()


@handoff_router.get("/scenario/canonical")
@handoff_endpoint
def get_canonical_scenario() -> dict[str, Any]:
    """读取标准情景的查明报告（不修改数据）。"""
    return handoff_service.investigate("ARTI-0001")


@handoff_router.get("/investigate")
@handoff_endpoint
def investigate(artifact_code: str | None = Query(default=None)) -> dict[str, Any]:
    """查明：竞赛当时承运人能否续办 + 各运输段唯一有效承保明细。"""
    return handoff_service.investigate(artifact_code)


@handoff_router.get("/artifact/{artifact_code}/coverage")
@handoff_endpoint
def artifact_coverage(artifact_code: str) -> dict[str, Any]:
    """按藏品返回全部运输段及其有效承保明细与接续分类。"""
    return {"ok": True, **handoff_service.artifact_coverage(artifact_code)}


# ── 运输段 ───────────────────────────────────────────────────────────


@handoff_router.get("/segments")
@handoff_endpoint
def list_segments(artifact_code: str | None = Query(default=None),
                  status: str | None = Query(default=None)) -> dict[str, Any]:
    items = handoff_service.list_segments(artifact_code=artifact_code, status=status)
    doc = handoff_service.state()
    return {"ok": True, "items": [handoff_service.segment_view(s, doc) for s in items],
            "total": len(items)}


@handoff_router.post("/split")
@handoff_endpoint
def split_transport(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """把同一运输任务拆成两段（同一件器物改走中转车辆，两车依次收件）。"""
    return handoff_service.create_split(body)


@handoff_router.post("/segments")
@handoff_endpoint
def create_segment(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return handoff_service.create_segment(body)


@handoff_router.get("/segments/{ref}")
@handoff_endpoint
def get_segment(ref: str) -> dict[str, Any]:
    return {"ok": True, "segment": handoff_service.get_segment(ref)}


@handoff_router.post("/segments/{ref}/continue")
@handoff_endpoint
def continue_segment(ref: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """运输记录办理转运交接/到达确认：读取批单交接回执，分流可接续与承保待核段。"""
    return handoff_service.continue_segment(ref, body)


# ── 批单请求（加保 / 撤保 / 批改）────────────────────────────────────


@handoff_router.get("/endorsements")
@handoff_endpoint
def list_endorsements(artifact_code: str | None = Query(default=None),
                      status: str | None = Query(default=None)) -> dict[str, Any]:
    items = handoff_service.list_endorsements(artifact_code=artifact_code, status=status)
    return {"ok": True, "items": items, "total": len(items)}


@handoff_router.post("/endorsements")
@handoff_endpoint
def create_endorsement(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """受理加保/撤保/批改请求（初始状态：处理中）。"""
    return handoff_service.create_endorsement(body)


@handoff_router.get("/endorsements/{ref}")
@handoff_endpoint
def get_endorsement(ref: str) -> dict[str, Any]:
    return {"ok": True, "endorsement": handoff_service.get_endorsement(ref)}


@handoff_router.post("/endorsements/{ref}/issue")
@handoff_endpoint
def issue_endorsement(ref: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """保险人员签发批单交接回执（运输途中可凭回执编号核对）。"""
    return handoff_service.issue_endorsement(ref, body)


# ── 批单交接回执 ────────────────────────────────────────────────────


@handoff_router.get("/receipts")
@handoff_endpoint
def list_receipts(artifact_code: str | None = Query(default=None)) -> dict[str, Any]:
    items = handoff_service.list_receipts(artifact_code=artifact_code)
    return {"ok": True, "items": items, "total": len(items)}


@handoff_router.post("/receipts/issue")
@handoff_endpoint
def issue_receipt_direct(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """一步登记批单并签发交接回执（保险人员现场办理）。"""
    return handoff_service.issue_receipt_direct(body)


@handoff_router.get("/receipts/{ref}")
@handoff_endpoint
def get_receipt(ref: str) -> dict[str, Any]:
    receipt = handoff_service.get_receipt(ref)
    return {"ok": True, "receipt": receipt, "verification": handoff_service.verify_receipt(receipt)}


@handoff_router.post("/receipts/{ref}/ack")
@handoff_endpoint
def ack_receipt(ref: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """承运人在运输途中核对并签收批单交接回执。"""
    return handoff_service.ack_receipt(ref, body)


@handoff_router.get("/verify/{code}")
@handoff_endpoint
def verify_code(code: str) -> dict[str, Any]:
    """按回执编号/批单号/扫描号/段号核对，供承运人手机端途中查验。"""
    return handoff_service.verify_code(code)


# ── 到达扫描凭据 ─────────────────────────────────────────────────────


@handoff_router.get("/scans")
@handoff_endpoint
def list_scans(segment_id: str | None = Query(default=None)) -> dict[str, Any]:
    items = handoff_service.list_scans(segment_ref=segment_id)
    return {"ok": True, "items": items, "total": len(items)}


@handoff_router.post("/scans")
@handoff_endpoint
def upload_scan(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """承运人手机上传到达扫描回执；无法确定适用批单时原样保留并置承保待核。"""
    return handoff_service.upload_scan(body)


@handoff_router.get("/scans/{ref}")
@handoff_endpoint
def get_scan(ref: str) -> dict[str, Any]:
    return {"ok": True, "scan": handoff_service.get_scan(ref)}


@handoff_router.post("/scans/{ref}/reconcile")
@handoff_endpoint
def reconcile_scan(ref: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """批单交接完成后，用已签发回执对保留的扫描凭据做后续交接核对。"""
    return handoff_service.reconcile_scan(ref, body)
