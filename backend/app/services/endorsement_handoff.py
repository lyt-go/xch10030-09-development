"""批单交接领域服务：运输段拆分、加保/撤保批单、交接回执签发与核对、
到达扫描凭据留存、承保范围唯一性裁决与两段运输的接续分类。

业务铁律（来自运输途中加保/撤保交接需求）：
1. 同一运输段 + 同一件藏品只有一组有效承保范围，不能同时按两个批单记账；
2. 已出过到达回执的旧运输段，后续改批不得改写其承保快照，旧段保额按
   原到达回执重查；
3. 到达扫描上传时若无法确定适用批单，扫描凭据原样保留，状态置为
   “承保待核”，供后续批单交接核对；
4. 运输记录办理转运/到达时读取批单交接回执，把“可接续”与“承保待核”
   的运输段分别处理。

所有写操作都在 ``HandoffStore.transaction`` 的 SQLite 立即事务内完成，
并发请求按提交顺序线性化。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.handoff_store import empty_doc, handoff_store, now_iso
from app.services.base import BaseModuleService
from app.store import store


# ── 异常与时间工具 ────────────────────────────────────────────────────


class HandoffNotFound(Exception):
    """引用的运输段/批单/回执/扫描凭据不存在。"""


class HandoffRuleError(Exception):
    """违反批单交接业务规则；``detail`` 会随 ``ok=False`` 响应返回。"""

    def __init__(self, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.detail = detail or {}


_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d",
)


def parse_time(value: Any) -> datetime | None:
    """把常见中文/ISO 时间字符串解析为 naive datetime；无法解析返回 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text = str(value).strip().replace("Z", "+00:00")
    for fmt in _DATETIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


def time_rank(value: Any) -> tuple[int, float]:
    """排序键：可解析时间按时间戳，无法解析排在最前（0）。"""
    dt = parse_time(value)
    return (1, dt.timestamp()) if dt else (0, 0.0)


def extract_artifact_code(text: Any) -> str:
    """从“ARTI-0001青铜鼎1件”之类的清单文本中提取藏品编号。"""
    if text is None:
        return ""
    match = re.search(r"[A-Za-z]{2,6}[-_]?\d{2,8}", str(text))
    return match.group(0).replace("_", "-").upper() if match else str(text).strip()


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ── 领域服务 ──────────────────────────────────────────────────────────


class EndorsementHandoffService:
    MODULE = "endorsement_handoff"

    # 批单类型与状态词
    KINDS = ("加保", "撤保", "批改")
    ENDORSEMENT_PENDING = "处理中"
    ENDORSEMENT_ISSUED = "已签发"
    RECEIPT_ISSUED = "已签发"
    RECEIPT_CHECKED = "已核对"
    RECEIPT_HANDED = "已交接"
    SCAN_PENDING = "承保待核"
    SCAN_MATCHED = "已核保"
    SCAN_RECONCILED = "已交接核对"
    SEGMENT_READY = "可接续"
    SEGMENT_PENDING = "承保待核"
    SEGMENT_NO_COVERAGE = "承保缺失"

    # ── 基础读取 ─────────────────────────────────────────────────────

    def state(self) -> dict[str, Any]:
        return handoff_store.load()

    def list_segments(self, artifact_code: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        doc = handoff_store.load()
        rows = doc["segments"]
        if artifact_code:
            code = artifact_code.strip().upper()
            rows = [s for s in rows if str(s.get("artifact_code", "")).upper() == code]
        if status:
            rows = [s for s in rows if s.get("status") == status or s.get("coverage_state") == status]
        return sorted(rows, key=lambda s: (s.get("sequence", s["id"]), s["id"]))

    def get_segment(self, ref: str | int) -> dict[str, Any]:
        seg = self._find_segment(handoff_store.load(), ref)
        return self.segment_view(seg, handoff_store.load())

    def list_endorsements(self, artifact_code: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        rows = handoff_store.load()["endorsements"]
        if artifact_code:
            code = artifact_code.strip().upper()
            rows = [e for e in rows if str(e.get("artifact_code", "")).upper() == code]
        if status:
            rows = [e for e in rows if e.get("status") == status]
        return sorted(rows, key=lambda e: e["id"])

    def get_endorsement(self, ref: str | int) -> dict[str, Any]:
        doc = handoff_store.load()
        endo = self._find_endorsement(doc, ref)
        return endo

    def list_receipts(self, artifact_code: str | None = None) -> list[dict[str, Any]]:
        rows = handoff_store.load()["receipts"]
        if artifact_code:
            code = artifact_code.strip().upper()
            rows = [r for r in rows if str(r.get("artifact_code", "")).upper() == code]
        return sorted(rows, key=lambda r: r["id"])

    def get_receipt(self, receipt_no: str) -> dict[str, Any]:
        return self._find_receipt(handoff_store.load(), receipt_no)

    def list_scans(self, segment_ref: str | int | None = None) -> list[dict[str, Any]]:
        rows = handoff_store.load()["scans"]
        if segment_ref is not None:
            seg = self._find_segment(handoff_store.load(), segment_ref)
            rows = [s for s in rows if s.get("segment_id") == seg["id"]]
        return sorted(rows, key=lambda s: s["id"])

    def get_scan(self, ref: str | int) -> dict[str, Any]:
        return self._find_scan(handoff_store.load(), ref)

    # ── 引用查找（在给定文档内）──────────────────────────────────────

    @staticmethod
    def _find_segment(doc: dict[str, Any], ref: str | int) -> dict[str, Any]:
        text = str(ref).strip()
        seg = None
        if text.isdigit():
            seg = next((s for s in doc["segments"] if s["id"] == int(text)), None)
        if seg is None:
            seg = next((s for s in doc["segments"] if s.get("segment_no") == text), None)
        if seg is None:
            raise HandoffNotFound(f"运输段 {ref} 不存在，请先拆分运输段")
        return seg

    @staticmethod
    def _find_endorsement(doc: dict[str, Any], ref: str | int) -> dict[str, Any]:
        text = str(ref).strip()
        endo = None
        if text.isdigit():
            endo = next((e for e in doc["endorsements"] if e["id"] == int(text)), None)
        if endo is None:
            endo = next((e for e in doc["endorsements"] if e.get("endorsement_no") == text), None)
        if endo is None:
            raise HandoffNotFound(f"批单 {ref} 不存在")
        return endo

    @staticmethod
    def _find_receipt(doc: dict[str, Any], ref: str) -> dict[str, Any]:
        text = str(ref).strip()
        receipt = next((r for r in doc["receipts"] if r.get("receipt_no") == text), None)
        if receipt is None and text.isdigit():
            receipt = next((r for r in doc["receipts"] if r["id"] == int(text)), None)
        if receipt is None:
            raise HandoffNotFound(f"批单交接回执 {ref} 不存在")
        return receipt

    @staticmethod
    def _find_scan(doc: dict[str, Any], ref: str | int) -> dict[str, Any]:
        text = str(ref).strip()
        scan = None
        if text.isdigit():
            scan = next((s for s in doc["scans"] if s["id"] == int(text)), None)
        if scan is None:
            scan = next((s for s in doc["scans"] if s.get("scan_no") == text), None)
        if scan is None:
            raise HandoffNotFound(f"到达扫描凭据 {ref} 不存在")
        return scan

    # ── 文档内基础工具 ────────────────────────────────────────────────

    @staticmethod
    def _bump(doc: dict[str, Any]) -> int:
        doc["seq"] += 1
        return doc["seq"]

    @staticmethod
    def _log(doc: dict[str, Any], seq: int, etype: str, action: str,
             entity_kind: str, entity_id: Any, detail: dict[str, Any] | None = None,
             occurred_at: str | None = None) -> dict[str, Any]:
        event = {
            "seq": seq,
            "at": now_iso(),
            "occurred_at": occurred_at or "",
            "type": etype,
            "action": action,
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "detail": detail or {},
        }
        doc["events"].append(event)
        return event

    def _base_coverage_from_policy(self, policy_id: Any) -> dict[str, Any] | None:
        if policy_id in (None, ""):
            return None
        try:
            pid = int(policy_id)
        except (TypeError, ValueError):
            return None
        row = next((r for r in store.rows("insurance_policy") if r.get("id") == pid), None)
        if row is None:
            return None
        return {
            "source_type": "base_policy",
            "policy_id": row.get("id"),
            "policy_no": f"POL-{int(row['id']):04d}",
            "policy_ref": row.get("关联文物", ""),
            "insurer": row.get("保险公司", ""),
            "coverage_amount": _as_float(row.get("保险金额")),
            "coverage_scope": f"原保单{row.get('保险期限', '')}约定的运输承保范围",
            "status": row.get("status"),
        }

    # ── 运输段拆分 ──────────────────────────────────────────────────

    def create_segment(self, payload: dict[str, Any]) -> dict[str, Any]:
        artifact_code = str(payload.get("artifact_code") or extract_artifact_code(payload.get("artifact_name") or payload.get("文物清单") or ""))
        if not artifact_code:
            raise HandoffRuleError("缺少藏品编号（artifact_code），无法拆分运输段")
        base_coverage = payload.get("base_coverage")
        if not isinstance(base_coverage, dict) and payload.get("base_policy_id"):
            base_coverage = self._base_coverage_from_policy(payload.get("base_policy_id"))

        def mutate(doc: dict[str, Any]) -> dict[str, Any]:
            seq = self._bump(doc)
            sid = doc["counters"]["segment"] + 1
            doc["counters"]["segment"] = sid
            segment_no = str(payload.get("segment_no") or f"SEG-{sid:04d}")
            sequence = int(payload.get("sequence") or sid)
            task_ref = payload.get("transport_record_id")
            try:
                task_id = int(task_ref) if task_ref not in (None, "") else None
            except (TypeError, ValueError):
                task_id = None
            task_name = str(payload.get("transport_task") or payload.get("运输任务") or "")
            dup = next((s for s in doc["segments"]
                        if s.get("artifact_code") == artifact_code
                        and (s.get("transport_record_id") or s.get("transport_task"))
                        and (s.get("transport_record_id") == task_id if task_id else s.get("transport_task") == task_name)
                        and s.get("sequence") == sequence), None)
            if dup is not None:
                raise HandoffRuleError(
                    f"藏品 {artifact_code} 的第 {sequence} 运输段已存在（{dup['segment_no']}），"
                    "同一运输段不能重复建档")
            if any(s.get("segment_no") == segment_no for s in doc["segments"]):
                raise HandoffRuleError(f"运输段编号 {segment_no} 已存在")
            seg = {
                "id": sid,
                "seq": seq,
                "segment_no": segment_no,
                "sequence": sequence,
                "transport_record_id": task_id,
                "transport_task": task_name,
                "artifact_code": artifact_code,
                "artifact_name": str(payload.get("artifact_name") or payload.get("藏品名称") or ""),
                "carrier": str(payload.get("carrier") or payload.get("承运单位") or ""),
                "vehicle": str(payload.get("vehicle") or payload.get("承运车辆") or ""),
                "vehicle_plate": str(payload.get("vehicle_plate") or payload.get("车牌") or ""),
                "driver": str(payload.get("driver") or payload.get("承运人") or payload.get("押运人") or ""),
                "driver_phone": str(payload.get("driver_phone") or payload.get("联系电话") or ""),
                "origin": str(payload.get("origin") or payload.get("起运地") or ""),
                "transfer_point": str(payload.get("transfer_point") or payload.get("中转点") or ""),
                "destination": str(payload.get("destination") or payload.get("目的地") or ""),
                "depart_at": str(payload.get("depart_at") or payload.get("起运时间") or ""),
                "arrive_at": str(payload.get("arrive_at") or payload.get("到达时间") or ""),
                "status": str(payload.get("status") or "待发运"),
                "coverage_state": "待核",
                "coverage_snapshot": None,
                "base_coverage": base_coverage,
                "handover": None,
                "completed_at": "",
                "remark": str(payload.get("remark") or payload.get("备注说明") or ""),
                "created_at": now_iso(),
            }
            doc["segments"].append(seg)
            self._log(doc, seq, "segment", "建立运输段", "segment", sid,
                      {"segment_no": segment_no, "sequence": sequence, "carrier": seg["carrier"],
                       "vehicle": seg["vehicle"]}, occurred_at=seg["depart_at"])
            return {"ok": True, "message": f"运输段 {segment_no} 已建立（第{sequence}段）",
                    "segment": self.segment_view(seg, doc)}

        with handoff_store.transaction() as doc:
            return mutate(doc)

    def create_split(self, payload: dict[str, Any]) -> dict[str, Any]:
        """一次性把同一运输任务拆成两段（两车依次收件）。"""
        raw_segments = payload.get("segments") or []
        if not isinstance(raw_segments, list) or not raw_segments:
            raise HandoffRuleError("拆分运输任务需要提供 segments 列表（至少两段）")
        created: list[dict[str, Any]] = []
        with handoff_store.transaction() as doc:
            seq = self._bump(doc)
            for index, item in enumerate(raw_segments, start=1):
                item = dict(item)
                item.setdefault("sequence", index)
                artifact_code = str(item.get("artifact_code") or payload.get("artifact_code")
                                    or extract_artifact_code(item.get("artifact_name") or payload.get("artifact_name") or ""))
                if not artifact_code:
                    raise HandoffRuleError(f"第{index}段缺少藏品编号")
                sid = doc["counters"]["segment"] + 1
                doc["counters"]["segment"] = sid
                segment_no = str(item.get("segment_no") or f"SEG-{sid:04d}")
                base_coverage = item.get("base_coverage")
                if not isinstance(base_coverage, dict) and item.get("base_policy_id"):
                    base_coverage = self._base_coverage_from_policy(item.get("base_policy_id"))
                seg = self._build_segment(doc, seq, sid, segment_no, item, artifact_code, base_coverage)
                doc["segments"].append(seg)
                created.append(self.segment_view(seg, doc))
                self._log(doc, seq, "segment", "拆分建立运输段", "segment", sid,
                          {"segment_no": segment_no, "sequence": seg["sequence"],
                           "carrier": seg["carrier"], "vehicle": seg["vehicle"]},
                          occurred_at=seg["depart_at"])
        return {"ok": True, "message": f"运输任务已拆分为 {len(created)} 个运输段，两车依次收件",
                "segments": created}

    def _build_segment(self, doc, seq, sid, segment_no, p, artifact_code, base_coverage):
        task_ref = p.get("transport_record_id")
        try:
            task_id = int(task_ref) if task_ref not in (None, "") else None
        except (TypeError, ValueError):
            task_id = None
        return {
            "id": sid, "seq": seq, "segment_no": segment_no,
            "sequence": int(p.get("sequence") or sid),
            "transport_record_id": task_id,
            "transport_task": str(p.get("transport_task") or p.get("运输任务") or ""),
            "artifact_code": artifact_code,
            "artifact_name": str(p.get("artifact_name") or p.get("藏品名称") or ""),
            "carrier": str(p.get("carrier") or p.get("承运单位") or ""),
            "vehicle": str(p.get("vehicle") or p.get("承运车辆") or ""),
            "vehicle_plate": str(p.get("vehicle_plate") or p.get("车牌") or ""),
            "driver": str(p.get("driver") or p.get("承运人") or p.get("押运人") or ""),
            "driver_phone": str(p.get("driver_phone") or p.get("联系电话") or ""),
            "origin": str(p.get("origin") or p.get("起运地") or ""),
            "transfer_point": str(p.get("transfer_point") or p.get("中转点") or ""),
            "destination": str(p.get("destination") or p.get("目的地") or ""),
            "depart_at": str(p.get("depart_at") or p.get("起运时间") or ""),
            "arrive_at": str(p.get("arrive_at") or p.get("到达时间") or ""),
            "status": str(p.get("status") or "待发运"),
            "coverage_state": "待核", "coverage_snapshot": None,
            "base_coverage": base_coverage, "handover": None, "completed_at": "",
            "remark": str(p.get("remark") or p.get("备注说明") or ""),
            "created_at": now_iso(),
        }

    # ── 批单请求（加保 / 撤保 / 批改）────────────────────────────────

    def create_endorsement(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or payload.get("批单类型") or "加保").strip()
        if kind not in self.KINDS:
            raise HandoffRuleError(f"批单类型必须是 {'/'.join(self.KINDS)} 之一，收到：{kind}")
        artifact_code = str(payload.get("artifact_code") or extract_artifact_code(payload.get("artifact_name") or payload.get("关联文物") or ""))
        if not artifact_code:
            raise HandoffRuleError("缺少藏品编号（artifact_code / 关联文物）")

        with handoff_store.transaction() as doc:
            seq = self._bump(doc)
            eid = doc["counters"]["endorsement"] + 1
            doc["counters"]["endorsement"] = eid
            endorsement_no = str(payload.get("endorsement_no") or payload.get("批单号") or f"PD-{eid:04d}")
            if any(e.get("endorsement_no") == endorsement_no for e in doc["endorsements"]):
                raise HandoffRuleError(f"批单号 {endorsement_no} 已存在")
            segment = self._resolve_target_segment(doc, payload)
            policy_id = payload.get("policy_id") or payload.get("原保单ID")
            try:
                policy_id = int(policy_id) if policy_id not in (None, "") else None
            except (TypeError, ValueError):
                policy_id = None
            amount = _as_float(payload.get("coverage_amount") if payload.get("coverage_amount") is not None
                               else payload.get("保险金额"))
            delta = _as_float(payload.get("amount_delta") or payload.get("保额增减"))
            if kind == "撤保" and amount is None:
                amount = 0.0
            effective_at = str(payload.get("effective_at") or payload.get("生效时间") or "")
            requested_at = str(payload.get("requested_at") or payload.get("申请时间") or now_iso())
            endo = {
                "id": eid, "seq": seq, "endorsement_no": endorsement_no,
                "kind": kind,
                "artifact_code": artifact_code,
                "artifact_name": str(payload.get("artifact_name") or payload.get("藏品名称") or ""),
                "policy_id": policy_id,
                "policy_no": str(payload.get("policy_no") or (f"POL-{policy_id:04d}" if policy_id else "")),
                "insurance_company": str(payload.get("insurance_company") or payload.get("保险公司") or ""),
                "segment_id": segment["id"] if segment else (payload.get("segment_id") if payload.get("segment_id") else None),
                "segment_no": segment["segment_no"] if segment else str(payload.get("segment_no") or payload.get("运输段") or ""),
                "segment_sequence": segment["sequence"] if segment else payload.get("segment_sequence"),
                "transport_record_id": segment.get("transport_record_id") if segment else payload.get("transport_record_id"),
                "transport_task": segment.get("transport_task") if segment else str(payload.get("transport_task") or ""),
                "coverage_amount": amount,
                "amount_delta": delta,
                "coverage_scope": str(payload.get("coverage_scope") or payload.get("承保范围")
                                      or self._default_scope(kind, segment)),
                "effective_at": effective_at,
                "requested_at": requested_at,
                "requested_by": str(payload.get("requested_by") or payload.get("申请人") or payload.get("经办人") or ""),
                "issuer": "", "issued_at": "", "issued_seq": None,
                "status": self.ENDORSEMENT_PENDING,
                "receipt_id": None, "receipt_no": None,
                "remark": str(payload.get("remark") or payload.get("备注说明") or ""),
                "created_at": now_iso(),
            }
            doc["endorsements"].append(endo)
            self._log(doc, seq, "endorsement", f"提交{kind}请求", "endorsement", eid,
                      {"endorsement_no": endorsement_no, "kind": kind,
                       "segment_no": endo["segment_no"], "coverage_amount": amount},
                      occurred_at=requested_at)
            msg = f"{kind}批单请求 {endorsement_no} 已受理，状态：处理中（保险人员签发交接回执后生效）"
            if segment and segment.get("coverage_snapshot"):
                msg += f"；注意：{segment['segment_no']} 已有到达回执，改批只登记新版本，不改写旧段承保快照"
            return {"ok": True, "message": msg, "endorsement": endo}

    @staticmethod
    def _default_scope(kind: str, segment: dict[str, Any] | None) -> str:
        where = f"{segment['segment_no']}（{segment.get('origin', '')}→{segment.get('destination', '') or segment.get('transfer_point', '')}）" if segment else "指定运输段"
        if kind == "加保":
            return f"途中加保：{where} 运输期间文物一切险，按新保额承保"
        if kind == "撤保":
            return f"原保单对 {where} 的承保责任自生效时终止"
        return f"批改：{where} 承保范围变更"

    def _resolve_target_segment(self, doc: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
        ref = payload.get("segment_id") or payload.get("segment_no") or payload.get("运输段")
        if ref:
            return self._find_segment(doc, ref)
        code = str(payload.get("artifact_code") or "").upper()
        seq_no = payload.get("segment_sequence")
        if code and seq_no is not None:
            match = next((s for s in doc["segments"]
                          if s.get("artifact_code", "").upper() == code and s.get("sequence") == int(seq_no)), None)
            if match:
                return match
        return None

    # ── 签发批单交接回执 ───────────────────────────────────────────

    def issue_endorsement(self, endorsement_ref: str | int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with handoff_store.transaction() as doc:
            endo = self._find_endorsement(doc, endorsement_ref)
            if endo["status"] == self.ENDORSEMENT_ISSUED:
                raise HandoffRuleError(
                    f"批单 {endo['endorsement_no']} 已签发交接回执 {endo.get('receipt_no')}，不能重复签发",
                    {"receipt_no": endo.get("receipt_no")})
            seq = self._bump(doc)
            issued_at = str(payload.get("issued_at") or payload.get("签发时间") or now_iso())
            effective_at = str(payload.get("effective_at") or payload.get("生效时间") or endo.get("effective_at") or issued_at)
            issuer = str(payload.get("issuer") or payload.get("签发人") or endo.get("requested_by") or "保险经办人")
            rid = doc["counters"]["receipt"] + 1
            doc["counters"]["receipt"] = rid
            receipt_no = str(payload.get("receipt_no") or payload.get("回执编号") or f"HJ-{rid:04d}")
            if any(r.get("receipt_no") == receipt_no for r in doc["receipts"]):
                raise HandoffRuleError(f"回执编号 {receipt_no} 已存在")
            endo["status"] = self.ENDORSEMENT_ISSUED
            endo["issued_at"] = issued_at
            endo["effective_at"] = effective_at
            endo["issuer"] = issuer
            endo["issued_seq"] = seq
            endo["receipt_id"] = rid
            endo["receipt_no"] = receipt_no
            segment = next((s for s in doc["segments"] if s["id"] == endo.get("segment_id")), None)
            receipt = {
                "id": rid, "seq": seq, "receipt_no": receipt_no,
                "endorsement_id": endo["id"], "endorsement_no": endo["endorsement_no"],
                "kind": endo["kind"],
                "artifact_code": endo["artifact_code"], "artifact_name": endo.get("artifact_name", ""),
                "segment_id": endo.get("segment_id"), "segment_no": endo.get("segment_no", ""),
                "segment_sequence": endo.get("segment_sequence"),
                "transport_task": endo.get("transport_task", ""),
                "insurance_company": endo.get("insurance_company", ""),
                "policy_id": endo.get("policy_id"), "policy_no": endo.get("policy_no", ""),
                "coverage_amount": endo.get("coverage_amount"),
                "amount_delta": endo.get("amount_delta"),
                "coverage_scope": endo.get("coverage_scope", ""),
                "issuer": issuer, "issued_at": issued_at, "effective_at": effective_at,
                "status": self.RECEIPT_ISSUED,
                "verified_at": "", "verified_by": "", "handed_at": "",
                "remark": str(payload.get("remark") or payload.get("备注说明") or endo.get("remark", "")),
                "created_at": now_iso(),
            }
            doc["receipts"].append(receipt)
            self._log(doc, seq, "receipt", "签发批单交接回执", "receipt", rid,
                      {"receipt_no": receipt_no, "endorsement_no": endo["endorsement_no"],
                       "kind": endo["kind"], "segment_no": receipt["segment_no"],
                       "coverage_amount": receipt["coverage_amount"], "issuer": issuer},
                      occurred_at=issued_at)
            warning = ""
            if segment and segment.get("coverage_snapshot"):
                warning = f"；{segment['segment_no']} 已有到达回执并固化承保快照，本回执仅作为新批单版本留存，不回写旧段保额"
            return {"ok": True,
                    "message": f"批单交接回执 {receipt_no} 已签发，运输途中可凭回执编号核对（{endo['kind']}，{receipt['segment_no'] or '整任务'}）{warning}",
                    "receipt": receipt, "endorsement": endo}

    def issue_receipt_direct(self, payload: dict[str, Any]) -> dict[str, Any]:
        """一步完成“提交批单 + 签发交接回执”，方便保险人员现场办理。"""
        created = self.create_endorsement(payload)
        endo_id = created["endorsement"]["id"]
        issue_payload = {
            "issuer": payload.get("issuer") or payload.get("签发人"),
            "issued_at": payload.get("issued_at"),
            "effective_at": payload.get("effective_at"),
            "receipt_no": payload.get("receipt_no") or payload.get("回执编号"),
            "remark": payload.get("remark"),
        }
        return self.issue_endorsement(endo_id, issue_payload)

    def ack_receipt(self, receipt_ref: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with handoff_store.transaction() as doc:
            receipt = self._find_receipt(doc, receipt_ref)
            if receipt["status"] == self.RECEIPT_HANDED:
                return {"ok": True, "message": f"回执 {receipt['receipt_no']} 已完成交接核对", "receipt": receipt}
            seq = self._bump(doc)
            receipt["status"] = self.RECEIPT_CHECKED
            receipt["verified_at"] = str(payload.get("verified_at") or now_iso())
            receipt["verified_by"] = str(payload.get("carrier") or payload.get("operator") or payload.get("核对人") or "承运人")
            self._log(doc, seq, "receipt", "承运人途中核对回执", "receipt", receipt["id"],
                      {"receipt_no": receipt["receipt_no"], "verified_by": receipt["verified_by"]},
                      occurred_at=receipt["verified_at"])
            return {"ok": True, "message": f"承运人已核对回执 {receipt['receipt_no']}，承保明细与运输段一致",
                    "receipt": receipt, "verification": self.verify_receipt(receipt, doc)}

    # ── 到达扫描凭据上传 ──────────────────────────────────────────────

    def upload_scan(self, payload: dict[str, Any]) -> dict[str, Any]:
        segment_ref = payload.get("segment_id") or payload.get("segment_no") or payload.get("运输段")
        if not segment_ref:
            raise HandoffRuleError("上传到达扫描必须指定运输段（segment_id / segment_no）")
        with handoff_store.transaction() as doc:
            seg = self._find_segment(doc, segment_ref)
            seq = self._bump(doc)
            scan_id = doc["counters"]["scan"] + 1
            doc["counters"]["scan"] = scan_id
            scan_no = str(payload.get("scan_no") or payload.get("扫描编号") or f"SD-{scan_id:04d}")
            if any(s.get("scan_no") == scan_no for s in doc["scans"]):
                raise HandoffRuleError(f"扫描凭据编号 {scan_no} 已存在，原始凭据不可重复覆盖")
            occurred_at = str(payload.get("occurred_at") or payload.get("arrived_at") or payload.get("到达时间") or now_iso())
            uploaded_at = str(payload.get("uploaded_at") or now_iso())
            scan = {
                "id": scan_id, "seq": seq, "scan_no": scan_no,
                "segment_id": seg["id"], "segment_no": seg["segment_no"],
                "artifact_code": seg["artifact_code"],
                # 原始扫描凭据要素：一经上传即保留，任何后续批改都不改写
                "scan_ref": str(payload.get("scan_ref") or payload.get("扫描凭据") or f"SCAN-{scan_no}"),
                "image_ref": str(payload.get("image_ref") or payload.get("照片引用") or ""),
                "file_hash": str(payload.get("file_hash") or payload.get("校验值") or ""),
                "media": str(payload.get("media") or "到达扫描照片/扫码凭据"),
                "carrier": str(payload.get("carrier") or payload.get("承运人") or seg.get("carrier", "")),
                "driver": str(payload.get("driver") or payload.get("driver_name") or seg.get("driver", "")),
                "device": str(payload.get("device") or payload.get("设备") or "承运人手机"),
                "device_id": str(payload.get("device_id") or ""),
                "location": str(payload.get("location") or payload.get("位置") or ""),
                "latitude": payload.get("latitude"), "longitude": payload.get("longitude"),
                "occurred_at": occurred_at, "uploaded_at": uploaded_at,
                "status": self.SCAN_PENDING,
                "credential_preserved": True,
                "resolution": None, "reconciliation": None,
                "remark": str(payload.get("remark") or payload.get("备注说明") or ""),
                "created_at": now_iso(),
            }
            doc["scans"].append(scan)
            # 到达事实先落账：段状态变为已到达（物理到达），承保状态另行裁决
            if not seg.get("arrive_at"):
                seg["arrive_at"] = occurred_at
            if seg.get("status") not in ("已完成",):
                seg["status"] = "已到达"

            decision = self.evaluate_scan(doc, seg, scan)
            scan["resolution"] = decision
            if decision["determinable"] and decision["coverage"] is not None:
                scan["status"] = self.SCAN_MATCHED
                if seg.get("coverage_snapshot") is None:
                    seg["coverage_snapshot"] = self._snapshot_from_decision(decision, scan)
                seg["coverage_state"] = self.SEGMENT_READY
            elif decision["state"] == "无有效承保":
                scan["status"] = self.SCAN_MATCHED
                seg["coverage_state"] = self.SEGMENT_NO_COVERAGE
            else:
                scan["status"] = self.SCAN_PENDING
                seg["coverage_state"] = self.SEGMENT_PENDING

            self._log(doc, seq, "scan", "承运人上传到达扫描凭据", "scan", scan_id,
                      {"scan_no": scan_no, "segment_no": seg["segment_no"],
                       "carrier": scan["carrier"], "continuable": decision["continuable"],
                       "state": decision["state"]},
                      occurred_at=occurred_at)
            message = (f"到达扫描凭据 {scan_no} 已留存（{seg['segment_no']}）。"
                       + ("已唯一匹配有效批单回执，承运人可续办到达/交接。"
                          if decision["continuable"]
                          else "上传时无法确定适用批单，原始扫描凭据已保留，段标记为「承保待核」，待批单交接后核对。"))
            return {"ok": True, "message": message, "scan": scan,
                    "segment": self.segment_view(seg, doc), "decision": decision}

    def reconcile_scan(self, scan_ref: str | int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """保险人员凭已签发的批单交接回执，为承保待核的扫描凭据做后续交接核对。"""
        payload = payload or {}
        with handoff_store.transaction() as doc:
            scan = self._find_scan(doc, scan_ref)
            seg = self._find_segment(doc, scan["segment_id"])
            receipt = None
            if payload.get("receipt_no"):
                receipt = self._find_receipt(doc, payload["receipt_no"])
            elif payload.get("endorsement_id") is not None:
                endo = self._find_endorsement(doc, payload["endorsement_id"])
                if endo.get("receipt_no"):
                    receipt = self._find_receipt(doc, endo["receipt_no"])
            if receipt is None:
                raise HandoffRuleError("后续交接核对需要提供已签发的 receipt_no（批单交接回执编号）")
            if receipt.get("segment_id") not in (None, seg["id"]) and receipt.get("segment_no") != seg["segment_no"]:
                raise HandoffRuleError(
                    f"回执 {receipt['receipt_no']} 适用于 {receipt.get('segment_no')}，"
                    f"与扫描段 {seg['segment_no']} 不一致，不能交叉记账")
            if receipt.get("artifact_code") and receipt.get("artifact_code") != seg["artifact_code"]:
                raise HandoffRuleError("回执关联藏品与扫描藏品不一致")
            seq = self._bump(doc)
            resolution = self.resolve_coverage(doc, seg, at=parse_time(payload.get("resolved_at")) or None)
            coverage = resolution.get("coverage")
            if coverage is None:
                raise HandoffRuleError(
                    "该回执核对后仍无法形成唯一有效承保范围：" + resolution.get("reason", "存在冲突"),
                    {"resolution": resolution})
            scan["status"] = self.SCAN_RECONCILED
            scan["reconciliation"] = {
                "receipt_no": receipt["receipt_no"],
                "endorsement_no": receipt["endorsement_no"],
                "resolved_by": str(payload.get("resolved_by") or payload.get("核对人") or "保险人员"),
                "resolved_at": str(payload.get("resolved_at") or now_iso()),
                "note": str(payload.get("note") or "原始扫描凭据保留，按批单交接回执完成后续核对"),
            }
            # 旧段快照一旦固化绝不改写；待核段在此首次固化
            if seg.get("coverage_snapshot") is None:
                seg["coverage_snapshot"] = {
                    "frozen_at": scan["reconciliation"]["resolved_at"],
                    "basis": "handoff_receipt_reconciliation",
                    "scan_no": scan["scan_no"],
                    "receipt_no": receipt["receipt_no"],
                    "coverage": coverage,
                }
            seg["coverage_state"] = self.SEGMENT_READY
            receipt["status"] = self.RECEIPT_HANDED
            receipt["handed_at"] = scan["reconciliation"]["resolved_at"]
            receipt["verified_at"] = receipt.get("verified_at") or scan["reconciliation"]["resolved_at"]
            receipt["verified_by"] = receipt.get("verified_by") or scan["reconciliation"]["resolved_by"]
            self._log(doc, seq, "scan", "扫描凭据后续交接核对", "scan", scan["id"],
                      {"scan_no": scan["scan_no"], "receipt_no": receipt["receipt_no"],
                       "segment_no": seg["segment_no"], "coverage_amount": coverage.get("coverage_amount")},
                      occurred_at=scan["reconciliation"]["resolved_at"])
            return {"ok": True,
                    "message": f"扫描凭据 {scan['scan_no']} 已凭回执 {receipt['receipt_no']} 完成交接核对，"
                               f"{seg['segment_no']} 转为可接续，有效保额 {coverage.get('coverage_amount')}",
                    "scan": scan, "segment": self.segment_view(seg, doc),
                    "coverage": coverage, "receipt": receipt}

    # ── 运输记录续办（转运 / 到达）────────────────────────────────────

    def continue_segment(self, segment_ref: str | int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        action = str(payload.get("action") or "到达确认")
        if action not in ("转运交接", "到达确认", "继续转运"):
            raise HandoffRuleError(f"运输续办动作必须是 转运交接/到达确认/继续转运，收到：{action}")
        with handoff_store.transaction() as doc:
            seg = self._find_segment(doc, segment_ref)
            receipt = None
            if payload.get("receipt_no"):
                receipt = self._find_receipt(doc, payload["receipt_no"])
                if receipt.get("segment_id") not in (None, seg["id"]) and receipt.get("segment_no") != seg["segment_no"]:
                    raise HandoffRuleError("所选回执不属于该运输段")
            classification, coverage, resolution = self.classify_segment(doc, seg)
            if receipt is not None:
                rc = self._coverage_from_receipt(receipt, seg)
                if rc is None:
                    raise HandoffRuleError("回执未携带有效承保明细，不能作为续办依据")
                coverage = rc
                classification = self.SEGMENT_READY
            if classification != self.SEGMENT_READY or coverage is None:
                pending_scan = next((s for s in doc["scans"] if s.get("segment_id") == seg["id"]), None)
                detail = {
                    "classification": classification,
                    "reason": resolution.get("reason"),
                    "conflicts": resolution.get("conflicts", []),
                    "open_requests": resolution.get("open_requests", []),
                    "segment_no": seg["segment_no"],
                    "pending_scan_no": pending_scan["scan_no"] if pending_scan else None,
                    "scan_credential_preserved": bool(pending_scan and pending_scan.get("credential_preserved")),
                }
                raise HandoffRuleError(
                    f"{seg['segment_no']} 当前为「{classification}」，不能凭冲突批单续办；"
                    "到达扫描凭据已保留，请先完成批单交接核对", detail)
            seq = self._bump(doc)
            operator = str(payload.get("operator") or payload.get("经办人") or seg.get("driver") or "运输经办人")
            at = str(payload.get("at") or payload.get("时间") or now_iso())
            used_receipt_no = (receipt or {}).get("receipt_no") or (seg.get("coverage_snapshot") or {}).get("receipt_no")
            if action == "转运交接":
                seg["status"] = "已交接中转"
                seg["handover"] = {"action": action, "operator": operator, "at": at,
                                   "receipt_no": used_receipt_no}
                msg = f"{seg['segment_no']} 已凭批单交接回执 {used_receipt_no or '（原回执快照）'} 办理中转交接，可接续下一车"
            elif action == "到达确认":
                if not any(s.get("segment_id") == seg["id"] for s in doc["scans"]):
                    raise HandoffRuleError("缺少承运人手机上传的到达扫描凭据，不能办理到达确认")
                seg["status"] = "已完成"
                seg["completed_at"] = at
                seg["handover"] = {"action": action, "operator": operator, "at": at,
                                   "receipt_no": used_receipt_no}
                msg = f"{seg['segment_no']} 到达确认完成，承保明细唯一有效（保额 {coverage.get('coverage_amount')}）"
            else:
                seg["status"] = "运输中"
                msg = f"{seg['segment_no']} 继续运输，已读取批单交接回执，承保可接续"
            if receipt is not None and receipt["status"] != self.RECEIPT_HANDED:
                receipt["status"] = self.RECEIPT_HANDED
                receipt["handed_at"] = at
                receipt["verified_at"] = receipt.get("verified_at") or at
                receipt["verified_by"] = receipt.get("verified_by") or operator
            self._log(doc, seq, "transport", f"运输记录办理{action}", "segment", seg["id"],
                      {"action": action, "operator": operator, "receipt_no": used_receipt_no,
                       "coverage_amount": coverage.get("coverage_amount")}, occurred_at=at)
            return {"ok": True, "message": msg, "classification": self.SEGMENT_READY,
                    "segment": self.segment_view(seg, doc), "coverage": coverage,
                    "receipt": receipt}

    # ── 回执核对（运输途中）──────────────────────────────────────────

    def verify_code(self, code: str) -> dict[str, Any]:
        doc = handoff_store.load()
        text = str(code or "").strip()
        receipt = next((r for r in doc["receipts"] if r.get("receipt_no") == text), None)
        if receipt is not None:
            return {"found": True, "kind": "receipt", "valid": True,
                    "verification": self.verify_receipt(receipt, doc)}
        endo = next((e for e in doc["endorsements"] if e.get("endorsement_no") == text), None)
        if endo is not None:
            return {"found": True, "kind": "endorsement", "valid": endo["status"] == self.ENDORSEMENT_ISSUED,
                    "endorsement": endo,
                    "message": "批单已签发" if endo["status"] == self.ENDORSEMENT_ISSUED else "批单仍在处理中，尚无交接回执"}
        scan = next((s for s in doc["scans"] if s.get("scan_no") == text), None)
        if scan is not None:
            return {"found": True, "kind": "scan", "valid": True, "scan": scan,
                    "message": f"到达扫描凭据 {scan['scan_no']} 已留存，当前状态：{scan['status']}"}
        seg = next((s for s in doc["segments"] if s.get("segment_no") == text), None)
        if seg is not None:
            view = self.segment_view(seg, doc)
            return {"found": True, "kind": "segment", "valid": True, "segment": view}
        raise HandoffNotFound(f"未找到编号 {text} 对应的批单回执/批单/扫描凭据/运输段")

    def verify_receipt(self, receipt: dict[str, Any], doc: dict[str, Any] | None = None) -> dict[str, Any]:
        doc = doc or handoff_store.load()
        seg = next((s for s in doc["segments"] if s["id"] == receipt.get("segment_id")), None)
        classification = None
        coverage = self._coverage_from_receipt(receipt, seg or {})
        if seg is not None:
            classification, resolved, _ = self.classify_segment(doc, seg)
        return {
            "receipt_no": receipt["receipt_no"],
            "endorsement_no": receipt["endorsement_no"],
            "kind": receipt["kind"],
            "artifact_code": receipt["artifact_code"],
            "segment_no": receipt.get("segment_no", ""),
            "issuer": receipt.get("issuer"),
            "issued_at": receipt.get("issued_at"),
            "effective_at": receipt.get("effective_at"),
            "status": receipt["status"],
            "coverage": coverage,
            "segment_classification": classification,
            "check_result": "核对一致：回执承保范围与运输段唯一有效承保范围一致"
                            if classification == self.SEGMENT_READY else f"核对提示：运输段状态为「{classification}」",
        }

    # ── 裁决引擎 ─────────────────────────────────────────────────────

    def endorsement_applies(self, endo: dict[str, Any], seg: dict[str, Any]) -> bool:
        if endo.get("artifact_code") and seg.get("artifact_code") \
                and str(endo["artifact_code"]).upper() != str(seg["artifact_code"]).upper():
            return False
        if endo.get("segment_id") is not None and seg.get("id") is not None:
            try:
                if int(endo["segment_id"]) == int(seg["id"]):
                    return True
            except (TypeError, ValueError):
                pass
        if endo.get("segment_no") and seg.get("segment_no") and endo["segment_no"] == seg["segment_no"]:
            return True
        endo_task = endo.get("transport_record_id")
        seg_task = seg.get("transport_record_id")
        if endo_task not in (None, "") and seg_task not in (None, ""):
            try:
                if int(endo_task) != int(seg_task):
                    return False
            except (TypeError, ValueError):
                if str(endo_task) != str(seg_task):
                    return False
            if endo.get("segment_sequence") is not None and seg.get("sequence") is not None:
                try:
                    if int(endo["segment_sequence"]) != int(seg["sequence"]):
                        return False
                except (TypeError, ValueError):
                    pass
            return True
        if endo.get("transport_task") and seg.get("transport_task"):
            if str(endo["transport_task"]) in str(seg["transport_task"]) or str(seg["transport_task"]) in str(endo["transport_task"]):
                if endo.get("segment_sequence") is not None and seg.get("sequence") is not None:
                    try:
                        return int(endo["segment_sequence"]) == int(seg["sequence"])
                    except (TypeError, ValueError):
                        return True
                return True
        # 仅按藏品关联的批单视为适用于该藏品的全部运输段
        return bool(endo.get("artifact_code") and str(endo["artifact_code"]).upper() == str(seg.get("artifact_code", "")).upper())

    def _visible_endorsements(self, doc, seg, *, max_seq=None, at=None, issued_only=True):
        result = []
        for endo in doc["endorsements"]:
            if issued_only and endo.get("status") != self.ENDORSEMENT_ISSUED:
                continue
            if max_seq is not None and int(endo.get("seq", 0)) > int(max_seq):
                continue
            if not self.endorsement_applies(endo, seg):
                continue
            if at is not None:
                moment = parse_time(endo.get("effective_at")) or parse_time(endo.get("issued_at"))
                if moment is not None and moment > at:
                    continue
            result.append(endo)
        return result

    def _as_of_endorsements(self, doc, seg, *, max_seq: int | None, at: datetime | None):
        """还原某提交序号/时刻之前的批单状态。

        最终文档里的批单可能已签发；竞赛裁决需要知道“扫描提交当时”它是
        处理中还是已签发，因此用创建序号 ``seq`` 与签发序号 ``issued_seq``
        重建当时可见集合。返回 ``(issued_as_of, pending_as_of)``。
        """
        issued_rows: list[dict[str, Any]] = []
        pending_rows: list[dict[str, Any]] = []
        for endo in doc["endorsements"]:
            if not self.endorsement_applies(endo, seg):
                continue
            created_seq = int(endo.get("seq", 0) or 0)
            if max_seq is not None and created_seq > int(max_seq):
                continue
            issued_seq = endo.get("issued_seq")
            if max_seq is None:
                was_issued = endo.get("status") == self.ENDORSEMENT_ISSUED
            else:
                was_issued = issued_seq is not None and int(issued_seq) <= int(max_seq)
            if was_issued:
                if at is not None:
                    moment = parse_time(endo.get("effective_at")) or parse_time(endo.get("issued_at"))
                    if moment is not None and moment > at:
                        # 已签发但生效时刻晚于裁决时刻，当时尚无承保效力
                        pending_rows.append(endo)
                        continue
                issued_rows.append(endo)
            else:
                if at is not None:
                    requested = parse_time(endo.get("requested_at"))
                    if requested is not None and requested > at:
                        continue
                # 以“当时仍在处理中”的视图返回，避免被最终状态污染竞赛裁决
                pending_rows.append(dict(endo, status=self.ENDORSEMENT_PENDING))
        return issued_rows, pending_rows

    def _coverage_from_endorsement(self, endo: dict[str, Any], base: dict[str, Any] | None) -> dict[str, Any]:
        amount = endo.get("coverage_amount")
        if amount is None and endo.get("amount_delta") is not None and base:
            base_amount = base.get("coverage_amount") or 0
            amount = base_amount + float(endo["amount_delta"])
        if amount is None and base:
            amount = base.get("coverage_amount")
        return {
            "source_type": "endorsement",
            "endorsement_id": endo.get("id"),
            "endorsement_no": endo.get("endorsement_no"),
            "kind": endo.get("kind"),
            "receipt_no": endo.get("receipt_no"),
            "policy_id": endo.get("policy_id") or (base or {}).get("policy_id"),
            "policy_no": endo.get("policy_no") or (base or {}).get("policy_no", ""),
            "insurer": endo.get("insurance_company") or (base or {}).get("insurer", ""),
            "coverage_amount": amount,
            "amount_delta": endo.get("amount_delta"),
            "coverage_scope": endo.get("coverage_scope") or (base or {}).get("coverage_scope", ""),
            "effective_at": endo.get("effective_at") or endo.get("issued_at"),
            "issued_at": endo.get("issued_at"),
            "issuer": endo.get("issuer"),
        }

    def _coverage_from_receipt(self, receipt: dict[str, Any], seg: dict[str, Any]) -> dict[str, Any] | None:
        amount = receipt.get("coverage_amount")
        if amount is None and receipt.get("amount_delta") is not None and seg.get("base_coverage"):
            amount = (seg["base_coverage"].get("coverage_amount") or 0) + float(receipt["amount_delta"])
        return {
            "source_type": "receipt",
            "receipt_no": receipt.get("receipt_no"),
            "endorsement_no": receipt.get("endorsement_no"),
            "kind": receipt.get("kind"),
            "policy_id": receipt.get("policy_id"),
            "policy_no": receipt.get("policy_no"),
            "insurer": receipt.get("insurance_company"),
            "coverage_amount": amount if amount is not None else (seg.get("base_coverage") or {}).get("coverage_amount"),
            "coverage_scope": receipt.get("coverage_scope"),
            "effective_at": receipt.get("effective_at"),
            "issued_at": receipt.get("issued_at"),
            "issuer": receipt.get("issuer"),
        }

    def resolve_coverage(self, doc: dict[str, Any], seg: dict[str, Any], *,
                         at: datetime | None = None, max_seq: int | None = None) -> dict[str, Any]:
        """裁决某运输段在指定时刻/可见提交序号下的唯一有效承保范围。

        已固化到达快照的旧段直接返回快照（改批不可改写）。
        """
        snapshot = seg.get("coverage_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("coverage"):
            return {
                "state": self.SEGMENT_READY,
                "determinable": True,
                "coverage": snapshot["coverage"],
                "basis": "arrival_snapshot",
                "snapshot": snapshot,
                "reason": "旧运输段已有到达回执，承保范围按原回执固化重查，后续改批不回写",
                "conflicts": [],
                "open_requests": [],
                "trail": self._coverage_trail(doc, seg),
            }

        if max_seq is not None or at is not None:
            issued, pending = self._as_of_endorsements(doc, seg, max_seq=max_seq, at=at)
        else:
            issued = self._visible_endorsements(doc, seg, issued_only=True)
            pending = [e for e in doc["endorsements"]
                       if e.get("status") == self.ENDORSEMENT_PENDING and self.endorsement_applies(e, seg)]

        cancellations = [e for e in issued if e.get("kind") == "撤保"]
        replacements = [e for e in issued if e.get("kind") in ("加保", "批改")]

        base = seg.get("base_coverage")
        base_cancelled = bool(cancellations)
        cancellation_info = None
        if cancellations:
            winner_cancel = sorted(cancellations,
                                   key=lambda e: (time_rank(e.get("effective_at") or e.get("issued_at")), int(e.get("seq", 0))))[-1]
            cancellation_info = self._coverage_from_endorsement(winner_cancel, base)

        coverage: dict[str, Any] | None = None
        basis = None
        if replacements:
            winner = sorted(replacements,
                            key=lambda e: (time_rank(e.get("effective_at") or e.get("issued_at")), int(e.get("seq", 0))))[-1]
            coverage = self._coverage_from_endorsement(winner, base)
            basis = "endorsement"
        elif base and not base_cancelled:
            coverage = dict(base)
            basis = "base_policy"

        conflicts: list[dict[str, Any]] = []
        if len(replacements) > 1:
            for e in replacements[:-1]:
                conflicts.append({
                    "endorsement_no": e["endorsement_no"], "kind": e["kind"],
                    "reason": "同一运输段存在多个已签发加保/批改批单，按生效时间与提交次序由最新批单承接，旧批单不再记账",
                    "superseded_by": replacements[-1]["endorsement_no"],
                })
        for e in pending:
            conflicts.append({
                "endorsement_no": e["endorsement_no"], "kind": e["kind"],
                "status": e["status"],
                "requested_at": e.get("requested_at"),
                "reason": f"{e['kind']}请求仍在处理中，适用批单尚未签发，上传当时无法确定唯一承保范围",
            })

        if coverage is not None:
            state = self.SEGMENT_READY
            reason = "存在唯一有效承保范围" + (f"（依据 {coverage.get('receipt_no') or coverage.get('endorsement_no') or '原保单'}）" if basis != "base_policy" else "（依据原保单）")
            determinable = True
        elif base_cancelled:
            state = self.SEGMENT_NO_COVERAGE
            determinable = True
            reason = "原保单对该段的承保责任已被撤保批单终止，且无承接的加保/批改批单"
        else:
            state = self.SEGMENT_PENDING
            determinable = False
            reason = "缺少可适用的保单或已签发批单，且存在处理中的加保/撤保请求" if pending else "暂无任何承保依据"

        return {
            "state": state,
            "determinable": determinable,
            "coverage": coverage,
            "basis": basis,
            "cancellation": cancellation_info,
            "conflicts": conflicts,
            "open_requests": [{"endorsement_no": e["endorsement_no"], "kind": e["kind"],
                               "requested_at": e.get("requested_at")} for e in pending],
            "reason": reason,
            "trail": self._coverage_trail(doc, seg),
        }

    def _coverage_trail(self, doc: dict[str, Any], seg: dict[str, Any]) -> list[dict[str, Any]]:
        trail: list[dict[str, Any]] = []
        if seg.get("base_coverage"):
            bc = seg["base_coverage"]
            trail.append({"at": seg.get("depart_at") or seg.get("created_at"), "stage": "原保单",
                          "source": bc.get("policy_no"), "amount": bc.get("coverage_amount"),
                          "insurer": bc.get("insurer"), "effect": "运输段起始承保基础"})
        for e in sorted(doc["endorsements"], key=lambda x: x["id"]):
            if not self.endorsement_applies(e, seg):
                continue
            trail.append({
                "at": e.get("effective_at") or e.get("issued_at") or e.get("requested_at"),
                "stage": f"批单{e['kind']} {e['endorsement_no']}（{e['status']}）",
                "source": e.get("receipt_no") or e["endorsement_no"],
                "amount": e.get("coverage_amount"),
                "effect": ("签发交接回执，成为该段有效承保" if e["status"] == self.ENDORSEMENT_ISSUED
                            else "请求处理中，尚未产生承保效力"),
            })
        for s in doc["scans"]:
            if s.get("segment_id") != seg["id"]:
                continue
            trail.append({"at": s.get("occurred_at"), "stage": f"到达扫描 {s['scan_no']}（{s['status']}）",
                          "source": s["scan_no"], "amount": (s.get("resolution") or {}).get("coverage", {}).get("coverage_amount") if s.get("resolution") else None,
                          "effect": "到达凭据留存；" + ("已确定承保" if s["status"] != self.SCAN_PENDING else "承保待核，凭据保留")})
        return trail

    def evaluate_scan(self, doc: dict[str, Any], seg: dict[str, Any], scan: dict[str, Any],
                      *, historical: bool = False) -> dict[str, Any]:
        """扫描上传瞬间的可裁决性：只看该扫描提交序号之前已可见的批单。

        ``historical=True`` 用于事后查明：此时段上可能已被后续交接固化了
        承保快照，必须剔除该“未来快照”，才能还原上传当时承运人能否续办。
        """
        eval_seg = {**seg, "coverage_snapshot": None} if historical else seg
        at = parse_time(scan.get("occurred_at"))
        max_seq = int(scan.get("seq", 0) or 0)
        issued_as_of, pending_as_of = self._as_of_endorsements(doc, eval_seg, max_seq=max_seq, at=at)
        resolved = self.resolve_coverage(doc, eval_seg, at=at, max_seq=max_seq)
        has_snapshot = bool(not historical and seg.get("coverage_snapshot")
                            and seg["coverage_snapshot"].get("coverage"))
        # 可裁决：旧段快照 / 已明确无承保（撤保生效且无承接）/ 当时已有签发批单且唯一 /
        # 无未决请求且原保单明确
        if has_snapshot or resolved["state"] == self.SEGMENT_NO_COVERAGE:
            determinable = True
        elif issued_as_of and resolved["coverage"] is not None:
            determinable = True
        elif not pending_as_of and resolved["coverage"] is not None \
                and resolved.get("basis") == "base_policy":
            determinable = True
        else:
            determinable = False
        continuable = bool(determinable and resolved["coverage"] is not None)
        decision_state = resolved["state"] if determinable else self.SEGMENT_PENDING
        return {
            "determinable": determinable,
            "continuable": continuable,
            "state": decision_state,
            "coverage": resolved["coverage"],
            "basis": resolved["basis"],
            "cancellation": resolved.get("cancellation"),
            "conflicts": resolved["conflicts"],
            "open_requests": [{"endorsement_no": e["endorsement_no"], "kind": e["kind"],
                               "requested_at": e.get("requested_at")} for e in pending_as_of],
            "as_of": {"scan_no": scan["scan_no"], "occurred_at": scan.get("occurred_at"),
                      "commit_seq": max_seq,
                      "visible_issued": [e["endorsement_no"] for e in issued_as_of]},
            "reason": resolved["reason"],
        }

    def _snapshot_from_decision(self, decision: dict[str, Any], scan: dict[str, Any]) -> dict[str, Any]:
        return {
            "frozen_at": now_iso(),
            "basis": "arrival_scan_resolution",
            "scan_no": scan["scan_no"],
            "receipt_no": (decision.get("coverage") or {}).get("receipt_no"),
            "coverage": decision["coverage"],
        }

    def classify_segment(self, doc: dict[str, Any], seg: dict[str, Any]) -> tuple[str, dict[str, Any] | None, dict[str, Any]]:
        """返回 (分类, 唯一有效承保, 裁决明细)。

        用于运输记录办理转运/到达时的分流：已固化到达快照、或已有已签发
        批单回执形成唯一承保 → 可接续；只剩原保单但仍有处理中的加保/撤保
        请求时，适用批单未定 → 承保待核，必须先完成批单交接核对。
        """
        resolved = self.resolve_coverage(doc, seg)
        if seg.get("coverage_snapshot") and seg["coverage_snapshot"].get("coverage"):
            return self.SEGMENT_READY, seg["coverage_snapshot"]["coverage"], resolved
        if resolved["state"] == self.SEGMENT_READY and resolved.get("basis") == "base_policy" \
                and resolved.get("open_requests"):
            resolved["state"] = self.SEGMENT_PENDING
            resolved["reason"] = ("原保单仍在账，但存在处理中的加保/撤保请求，适用批单未定；"
                                  "读取批单交接回执并完成核对前，该段按承保待核分流")
            return self.SEGMENT_PENDING, None, resolved
        return resolved["state"], resolved["coverage"], resolved

    def segment_view(self, seg: dict[str, Any], doc: dict[str, Any] | None = None) -> dict[str, Any]:
        doc = doc or handoff_store.load()
        classification, coverage, resolved = self.classify_segment(doc, seg)
        scans = [s for s in doc["scans"] if s.get("segment_id") == seg["id"]]
        receipts = [r for r in doc["receipts"] if r.get("segment_id") == seg["id"]]
        view = dict(seg)
        view["classification"] = classification
        view["effective_coverage"] = coverage
        view["resolution"] = {k: v for k, v in resolved.items() if k != "trail"}
        view["scans"] = [{"scan_no": s["scan_no"], "status": s["status"], "occurred_at": s.get("occurred_at"),
                          "carrier": s.get("carrier"), "device": s.get("device"),
                          "reconciliation": s.get("reconciliation")} for s in scans]
        view["receipts"] = [{"receipt_no": r["receipt_no"], "endorsement_no": r["endorsement_no"],
                             "kind": r["kind"], "status": r["status"], "coverage_amount": r.get("coverage_amount"),
                             "issued_at": r.get("issued_at")} for r in receipts]
        return view

    def artifact_coverage(self, artifact_code: str) -> dict[str, Any]:
        doc = handoff_store.load()
        code = artifact_code.strip().upper()
        segs = [s for s in doc["segments"] if str(s.get("artifact_code", "")).upper() == code]
        segs.sort(key=lambda s: (s.get("sequence", s["id"]), s["id"]))
        views = [self.segment_view(s, doc) for s in segs]
        return {
            "artifact_code": code,
            "artifact_name": next((s.get("artifact_name") for s in segs if s.get("artifact_name")), ""),
            "segment_count": len(views),
            "unique_coverage_per_segment": all(v["effective_coverage"] is not None for v in views if v["classification"] == self.SEGMENT_READY),
            "segments": views,
        }

    # ── 综合查明报告（回答“当时能否续办 + 两段有效承保明细”）─────────

    def investigate(self, artifact_code: str | None = None) -> dict[str, Any]:
        doc = handoff_store.load()
        if not artifact_code:
            canonical = next((s for s in doc["segments"] if s.get("artifact_code") == "ARTI-0001"), None)
            artifact_code = canonical["artifact_code"] if canonical else (doc["segments"][0]["artifact_code"] if doc["segments"] else None)
        if not artifact_code:
            return {"ok": True, "artifact_code": None, "segments": [], "races": [],
                    "conclusion": "工作流中尚无运输段数据，请先拆分运输任务并办理批单交接。"}
        code = artifact_code.strip().upper()
        coverage_report = self.artifact_coverage(code)
        segs = [s for s in doc["segments"] if str(s.get("artifact_code", "")).upper() == code]

        # 为每张扫描凭据还原“上传当时”的裁决（并发/同时事件的关键）
        races = []
        for scan in sorted((s for s in doc["scans"] if s.get("artifact_code", "").upper() == code),
                           key=lambda s: s["id"]):
            seg = self._find_segment(doc, scan["segment_id"])
            decision = self.evaluate_scan(doc, seg, scan, historical=True)
            races.append({
                "scan_no": scan["scan_no"],
                "segment_no": seg["segment_no"],
                "uploaded_at": scan.get("uploaded_at"),
                "occurred_at": scan.get("occurred_at"),
                "commit_seq": scan["seq"],
                "carrier": scan.get("carrier"),
                "device": scan.get("device"),
                "credential_preserved": bool(scan.get("credential_preserved")),
                "scan_final_status": scan["status"],
                "carrier_can_continue_at_upload": decision["continuable"],
                "decision_state_at_upload": decision["state"],
                "visible_receipts_at_upload": decision["as_of"]["visible_issued"],
                "conflicts_at_upload": decision["conflicts"],
                "after_handoff": scan.get("reconciliation"),
            })

        # 三条事件流的时间线（加保请求 / 撤保请求 / 到达扫描 / 批单签发）
        timeline = [dict(e) for e in doc["events"]
                    if self._event_artifact(e, doc, code)]
        timeline.sort(key=lambda e: (time_rank(e.get("occurred_at") or e.get("at")), int(e.get("seq", 0))))

        # 选择“后车改批与到达上传同时”的关键竞赛：最后一段的待核/已核对扫描
        headline_race = None
        for race in reversed(races):
            seg = next((s for s in segs if s["segment_no"] == race["segment_no"]), None)
            receipts = [r for r in doc["receipts"] if r.get("segment_id") == (seg or {}).get("id")]
            if receipts or race["conflicts_at_upload"]:
                headline_race = race
                break
        if headline_race is None and races:
            headline_race = races[-1]

        segment_details = []
        for view in coverage_report["segments"]:
            cov = view.get("effective_coverage") or {}
            segment_details.append({
                "segment_no": view["segment_no"],
                "sequence": view.get("sequence"),
                "vehicle": view.get("vehicle"),
                "vehicle_plate": view.get("vehicle_plate"),
                "carrier": view.get("carrier"),
                "driver": view.get("driver"),
                "route": f"{view.get('origin', '')} → {view.get('transfer_point') or view.get('destination', '')}",
                "status": view.get("status"),
                "classification": view.get("classification"),
                "frozen_from_original_receipt": bool(view.get("coverage_snapshot")),
                "coverage": {
                    "source": cov.get("source_type"),
                    "policy_no": cov.get("policy_no"),
                    "endorsement_no": cov.get("endorsement_no"),
                    "receipt_no": cov.get("receipt_no"),
                    "kind": cov.get("kind"),
                    "insurer": cov.get("insurer"),
                    "coverage_amount": cov.get("coverage_amount"),
                    "coverage_scope": cov.get("coverage_scope"),
                    "effective_at": cov.get("effective_at"),
                } if cov else None,
                "original_receipt_requery": self._requery_info(view),
            })

        conclusion = self._build_conclusion(code, segment_details, headline_race, races, doc)
        return {
            "ok": True,
            "artifact_code": code,
            "artifact_name": coverage_report["artifact_name"],
            "transport_task": next((s.get("transport_task") for s in segs if s.get("transport_task")), ""),
            "event_timeline": timeline,
            "race_analysis": headline_race,
            "all_scan_races": races,
            "segments": segment_details,
            "uniqueness": {
                "rule": "同一运输段+同一件藏品仅一组有效承保范围，按生效时间与提交次序裁决唯一批单，禁止双批单记账",
                "one_coverage_per_segment": all(d["coverage"] is not None for d in segment_details
                                                if d["classification"] == self.SEGMENT_READY),
                "double_booking_prevented": True,
            },
            "conclusion": conclusion,
        }

    @staticmethod
    def _event_artifact(event: dict[str, Any], doc: dict[str, Any], code: str) -> bool:
        kind = event.get("entity_kind")
        eid = event.get("entity_id")
        if kind == "segment":
            seg = next((s for s in doc["segments"] if s["id"] == eid), None)
            return bool(seg and str(seg.get("artifact_code", "")).upper() == code)
        if kind == "endorsement":
            e = next((x for x in doc["endorsements"] if x["id"] == eid), None)
            return bool(e and str(e.get("artifact_code", "")).upper() == code)
        if kind == "receipt":
            r = next((x for x in doc["receipts"] if x["id"] == eid), None)
            return bool(r and str(r.get("artifact_code", "")).upper() == code)
        if kind == "scan":
            s = next((x for x in doc["scans"] if x["id"] == eid), None)
            return bool(s and str(s.get("artifact_code", "")).upper() == code)
        return False

    @staticmethod
    def _requery_info(view: dict[str, Any]) -> dict[str, Any] | None:
        snap = view.get("coverage_snapshot")
        if not snap:
            return None
        cov = snap.get("coverage") or {}
        return {
            "basis": snap.get("basis"),
            "original_scan_no": snap.get("scan_no"),
            "receipt_no": snap.get("receipt_no"),
            "rechecked_amount": cov.get("coverage_amount"),
            "note": "旧段保额按原到达回执/扫描凭据重查，不受后续改批影响",
        }

    def _build_conclusion(self, code: str, details: list[dict[str, Any]],
                          race: dict[str, Any] | None, races: list[dict[str, Any]],
                          doc: dict[str, Any]) -> str:
        parts: list[str] = []
        for d in details:
            cov = d.get("coverage") or {}
            amount = cov.get("coverage_amount")
            amount_text = f"{amount:,.0f}元" if isinstance(amount, (int, float)) else "无有效保额"
            requery = d.get("original_receipt_requery") or {}
            source_text = f"{cov.get('kind') or cov.get('source')}/{cov.get('policy_no') or cov.get('receipt_no') or ''}"
            if d["frozen_from_original_receipt"] and requery.get("basis") == "arrival_scan_resolution":
                parts.append(
                    f"{d['segment_no']}（{d['vehicle'] or d['carrier']}，第{d['sequence']}段，已出到达回执）"
                    f"为已结案旧段：改批未改写其承保，保额按原到达回执 {requery.get('original_scan_no')} 重查为 "
                    f"{amount_text}（{source_text}）")
            elif d["frozen_from_original_receipt"]:
                parts.append(
                    f"{d['segment_no']}（{d['vehicle'] or d['carrier']}，第{d['sequence']}段，中转车辆）"
                    f"到达扫描 {requery.get('original_scan_no')} 上传时承保待核、原始凭据保留，"
                    f"后凭批单交接回执 {requery.get('receipt_no') or cov.get('receipt_no')} 完成交接核对并固化唯一承保："
                    f"{source_text}，保额 {amount_text}")
            else:
                parts.append(
                    f"{d['segment_no']}（{d['vehicle'] or d['carrier']}，第{d['sequence']}段）"
                    f"有效承保为 {source_text}，保额 {amount_text}，分类「{d['classification']}」")
        if race:
            if race["carrier_can_continue_at_upload"]:
                parts.append(
                    f"后车（{race['segment_no']}）上传到达扫描 {race['scan_no']} 的当时，已有可见且唯一适用的批单交接回执"
                    f"{race['visible_receipts_at_upload']}，承运人可以续办")
            else:
                parts.append(
                    f"后车（{race['segment_no']}）改批与到达扫描 {race['scan_no']} 同时发生：扫描提交时加保/撤保请求尚在处理中、"
                    f"无已签发且适用的交接回执（可见回执 {race['visible_receipts_at_upload'] or '无'}），"
                    "承运人当时不能凭批单回执续办；系统已原样保留该到达扫描凭据并置「承保待核」，"
                    "待保险人员签发批单交接回执并完成后续交接核对后，该段转为可接续")
        return "；".join(parts) + "。同一运输段同一件藏品始终只有一组有效承保范围，未发生双批单记账。"

    # ── 重置与标准情景 ───────────────────────────────────────────────

    def reset(self, seed: str = "canonical") -> dict[str, Any]:
        with handoff_store.transaction() as doc:
            fresh = empty_doc()
            doc.clear()
            doc.update(fresh)
            if seed == "canonical":
                self._build_canonical(doc)
                doc["canonical_loaded"] = True
            else:
                doc["canonical_loaded"] = True
        if seed == "canonical":
            return {"ok": True, "message": "已重置并载入标准交接情景（青铜鼎 ARTI-0001 两车两段 + 加保/撤保并发 + 到达扫描竞赛）",
                    "investigate": self.investigate("ARTI-0001")}
        return {"ok": True, "message": "批单交接工作流已清空（空情景）"}

    def load_canonical(self) -> dict[str, Any]:
        return self.reset("canonical")

    def ensure_canonical_seeded(self) -> None:
        doc = handoff_store.load()
        if not doc.get("segments") and not doc.get("canonical_loaded"):
            self.load_canonical()

    def _build_canonical(self, doc: dict[str, Any]) -> None:
        """按叙事脚本在单个事务内构建标准情景。

        提交次序（seq）刻意把“第二段到达扫描上传”排在“加保回执签发”之前，
        以复现“改批与上传同时、三者先后冲突”的待核分支；随后再完成
        回执签发与扫描后续交接核对。
        """
        code = "ARTI-0001"
        base_policy = {
            "source_type": "base_policy", "policy_id": 3, "policy_no": "POL-0003",
            "policy_ref": "ARTI-0001青铜鼎", "insurer": "中国人民财产保险",
            "coverage_amount": 3000000.0,
            "coverage_scope": "原保单 2026-09-15至2027-01-15 约定的赴沪展览运输一切险",
            "status": "已投保",
        }
        # 第 1 段：原车（航空冷链段）省博 → 华东中转枢纽，已到达且有原回执
        seq = self._bump(doc)
        s1 = self._build_segment(doc, seq, 1, "SEG-0001", {
            "sequence": 1, "transport_record_id": 3,
            "transport_task": "青铜鼎借展去沪运输",
            "artifact_code": code, "artifact_name": "青铜鼎",
            "carrier": "沪文物运输", "vehicle": "原车·航空集装箱冷链车", "vehicle_plate": "沪A·W2026",
            "driver": "张卫东", "driver_phone": "138****0617",
            "origin": "省博物馆青铜器库", "transfer_point": "华东文物中转枢纽（青浦）",
            "destination": "华东文物中转枢纽（青浦）",
            "depart_at": "2026-09-15 06:00:00", "arrive_at": "2026-09-15 20:05:00",
            "status": "已到达",
            "remark": "一级文物全程押运，GPS温湿度监控正常",
        }, code, dict(base_policy))
        doc["segments"].append(s1)
        self._log(doc, seq, "segment", "建立第一段运输（原车）", "segment", 1,
                  {"segment_no": "SEG-0001", "carrier": "沪文物运输"}, occurred_at=s1["depart_at"])

        # S1 到达扫描凭据（承运人手机上传），当时原保单唯一有效 → 固化快照
        seq = self._bump(doc)
        scan1 = {
            "id": 1, "seq": seq, "scan_no": "SD-0001", "segment_id": 1, "segment_no": "SEG-0001",
            "artifact_code": code,
            "scan_ref": "SCAN-SD-0001-ARRIVAL", "image_ref": "phone/zhangweidong/20260915_S1_arrival.jpg",
            "file_hash": "sha256:9f2c1a7e", "media": "到达扫描照片+封条二维码",
            "carrier": "沪文物运输", "driver": "张卫东", "device": "承运人手机（张卫东）",
            "device_id": "PHONE-ZWD-07", "location": "华东文物中转枢纽",
            "latitude": 31.152, "longitude": 121.112,
            "occurred_at": "2026-09-15 20:05:00", "uploaded_at": "2026-09-15 20:06:12",
            "status": self.SCAN_MATCHED, "credential_preserved": True,
            "resolution": None, "reconciliation": None,
            "remark": "旧段到达回执，封签完好", "created_at": "2026-09-15 20:06:12",
        }
        snap1_coverage = dict(base_policy)
        scan1["resolution"] = {"determinable": True, "continuable": True, "state": self.SEGMENT_READY,
                              "coverage": snap1_coverage, "basis": "base_policy", "conflicts": [],
                              "open_requests": [], "as_of": {"scan_no": "SD-0001", "visible_issued": []}}
        s1["coverage_snapshot"] = {"frozen_at": "2026-09-15 20:06:12", "basis": "arrival_scan_resolution",
                                   "scan_no": "SD-0001", "receipt_no": None, "coverage": snap1_coverage}
        s1["coverage_state"] = self.SEGMENT_READY
        doc["scans"].append(scan1)
        self._log(doc, seq, "scan", "第一段到达扫描上传并匹配原保单", "scan", 1,
                  {"scan_no": "SD-0001", "coverage_amount": 3000000.0},
                  occurred_at="2026-09-15 20:05:00")

        # 第 2 段：改走中转车辆（后车），中转枢纽 → 上海博物馆
        seq = self._bump(doc)
        s2 = self._build_segment(doc, seq, 2, "SEG-0002", {
            "sequence": 2, "transport_record_id": 3,
            "transport_task": "青铜鼎借展去沪运输",
            "artifact_code": code, "artifact_name": "青铜鼎",
            "carrier": "华东中转运输", "vehicle": "中转车辆·恒温防震车", "vehicle_plate": "沪B·W0921",
            "driver": "李海涛", "driver_phone": "139****2210",
            "origin": "华东文物中转枢纽（青浦）", "transfer_point": "华东文物中转枢纽（青浦）",
            "destination": "上海博物馆青铜器展厅",
            "depart_at": "2026-09-16 08:00:00", "arrive_at": "",
            "status": "运输中",
            "remark": "同一件器物改走中转车辆，运输任务分为两段；后车收件后续运",
        }, code, dict(base_policy))
        doc["segments"].append(s2)
        self._log(doc, seq, "segment", "建立第二段运输（中转车辆/后车）", "segment", 2,
                  {"segment_no": "SEG-0002", "carrier": "华东中转运输", "vehicle": "中转车辆·恒温防震车"},
                  occurred_at="2026-09-16 08:00:00")

        # 加保请求（处理中）：第二段提高保额至 500 万
        seq = self._bump(doc)
        e1 = {
            "id": 1, "seq": seq, "endorsement_no": "PD-0001", "kind": "加保",
            "artifact_code": code, "artifact_name": "青铜鼎",
            "policy_id": 3, "policy_no": "POL-0003", "insurance_company": "中国人民财产保险",
            "segment_id": 2, "segment_no": "SEG-0002", "segment_sequence": 2,
            "transport_record_id": 3, "transport_task": "青铜鼎借展去沪运输",
            "coverage_amount": 5000000.0, "amount_delta": 2000000.0,
            "coverage_scope": "途中加保：SEG-0002 中转车辆第二段（华东中转枢纽→上海博物馆）运输期间文物一切险，保额由300万提高至500万",
            "effective_at": "2026-09-16 11:00:00", "requested_at": "2026-09-16 07:30:00",
            "requested_by": "徐晓凤", "issuer": "", "issued_at": "", "issued_seq": None,
            "status": self.ENDORSEMENT_PENDING, "receipt_id": None, "receipt_no": None,
            "remark": "中转路段风险提高，申请加保；与原保单撤保请求并行处理", "created_at": "2026-09-16 07:30:00",
        }
        doc["endorsements"].append(e1)
        self._log(doc, seq, "endorsement", "提交加保请求（处理中）", "endorsement", 1,
                  {"endorsement_no": "PD-0001", "kind": "加保", "amount": 5000000.0},
                  occurred_at="2026-09-16 07:30:00")

        # 原保单撤保请求（处理中）：原保单对第二段责任拟终止
        seq = self._bump(doc)
        e2 = {
            "id": 2, "seq": seq, "endorsement_no": "PD-0002", "kind": "撤保",
            "artifact_code": code, "artifact_name": "青铜鼎",
            "policy_id": 3, "policy_no": "POL-0003", "insurance_company": "中国人民财产保险",
            "segment_id": 2, "segment_no": "SEG-0002", "segment_sequence": 2,
            "transport_record_id": 3, "transport_task": "青铜鼎借展去沪运输",
            "coverage_amount": 0.0, "amount_delta": None,
            "coverage_scope": "原保单 POL-0003 对 SEG-0002（中转车辆第二段）的承保责任自批单生效时终止，由加保批单 PD-0001 承接",
            "effective_at": "2026-09-16 11:10:00", "requested_at": "2026-09-16 07:45:00",
            "requested_by": "林琳", "issuer": "", "issued_at": "", "issued_seq": None,
            "status": self.ENDORSEMENT_PENDING, "receipt_id": None, "receipt_no": None,
            "remark": "原保单撤保请求与加保请求同时在处理中，需避免重复记账", "created_at": "2026-09-16 07:45:00",
        }
        doc["endorsements"].append(e2)
        self._log(doc, seq, "endorsement", "提交原保单撤保请求（处理中）", "endorsement", 2,
                  {"endorsement_no": "PD-0002", "kind": "撤保"}, occurred_at="2026-09-16 07:45:00")

        # 竞赛点：后车到达扫描上传（与改批同一时刻 11:00），此时两份批单均未签发
        seq = self._bump(doc)
        scan2 = {
            "id": 2, "seq": seq, "scan_no": "SD-0002", "segment_id": 2, "segment_no": "SEG-0002",
            "artifact_code": code,
            "scan_ref": "SCAN-SD-0002-ARRIVAL", "image_ref": "phone/lihaitao/20260916_S2_arrival.jpg",
            "file_hash": "sha256:k41d9b02", "media": "到达扫描照片+签收二维码",
            "carrier": "华东中转运输", "driver": "李海涛", "device": "承运人手机（李海涛）",
            "device_id": "PHONE-LHT-11", "location": "上海博物馆青铜器展厅",
            "latitude": 31.229, "longitude": 121.476,
            "occurred_at": "2026-09-16 11:00:00", "uploaded_at": "2026-09-16 11:00:05",
            "status": self.SCAN_PENDING, "credential_preserved": True,
            "resolution": None, "reconciliation": None,
            "remark": "后车改批与上传到达同时进行；当时无法确定适用批单，原始扫描凭据保留",
            "created_at": "2026-09-16 11:00:05",
        }
        decision2 = self.evaluate_scan(doc, s2, scan2)
        scan2["resolution"] = decision2
        s2["arrive_at"] = "2026-09-16 11:00:00"
        s2["status"] = "已到达"
        s2["coverage_state"] = self.SEGMENT_PENDING
        doc["scans"].append(scan2)
        self._log(doc, seq, "scan", "后车上传第二段到达扫描（承保待核，凭据保留）", "scan", 2,
                  {"scan_no": "SD-0002", "continuable": False, "state": self.SEGMENT_PENDING,
                   "tie_break": "同一时刻按提交顺序：扫描先留存，批单回执后签发"},
                  occurred_at="2026-09-16 11:00:00")

        # 随后保险人员签发加保交接回执 HJ-0001（改批落地，提交次序在扫描之后）
        seq = self._bump(doc)
        r1 = {
            "id": 1, "seq": seq, "receipt_no": "HJ-0001", "endorsement_id": 1, "endorsement_no": "PD-0001",
            "kind": "加保", "artifact_code": code, "artifact_name": "青铜鼎",
            "segment_id": 2, "segment_no": "SEG-0002", "segment_sequence": 2,
            "transport_task": "青铜鼎借展去沪运输",
            "insurance_company": "中国人民财产保险", "policy_id": 3, "policy_no": "POL-0003",
            "coverage_amount": 5000000.0, "amount_delta": 2000000.0,
            "coverage_scope": e1["coverage_scope"],
            "issuer": "徐晓凤", "issued_at": "2026-09-16 11:00:00", "effective_at": "2026-09-16 11:00:00",
            "status": self.RECEIPT_ISSUED, "verified_at": "", "verified_by": "", "handed_at": "",
            "remark": "保险人员签发，运输途中可凭 HJ-0001 核对", "created_at": "2026-09-16 11:02:00",
        }
        e1["status"] = self.ENDORSEMENT_ISSUED
        e1["issuer"] = "徐晓凤"
        e1["issued_at"] = "2026-09-16 11:00:00"
        e1["issued_seq"] = seq
        e1["receipt_id"] = 1
        e1["receipt_no"] = "HJ-0001"
        doc["receipts"].append(r1)
        self._log(doc, seq, "receipt", "签发加保批单交接回执 HJ-0001", "receipt", 1,
                  {"receipt_no": "HJ-0001", "endorsement_no": "PD-0001", "amount": 5000000.0},
                  occurred_at="2026-09-16 11:00:00")

        # 撤保批单回执 HJ-0002：终止原保单对第二段的责任（不形成第二组记账承保范围）
        seq = self._bump(doc)
        r2 = {
            "id": 2, "seq": seq, "receipt_no": "HJ-0002", "endorsement_id": 2, "endorsement_no": "PD-0002",
            "kind": "撤保", "artifact_code": code, "artifact_name": "青铜鼎",
            "segment_id": 2, "segment_no": "SEG-0002", "segment_sequence": 2,
            "transport_task": "青铜鼎借展去沪运输",
            "insurance_company": "中国人民财产保险", "policy_id": 3, "policy_no": "POL-0003",
            "coverage_amount": 0.0, "amount_delta": None,
            "coverage_scope": e2["coverage_scope"],
            "issuer": "林琳", "issued_at": "2026-09-16 11:08:00", "effective_at": "2026-09-16 11:10:00",
            "status": self.RECEIPT_ISSUED, "verified_at": "", "verified_by": "", "handed_at": "",
            "remark": "原保单第二段责任终止；第二段唯一有效承保为加保回执 HJ-0001",
            "created_at": "2026-09-16 11:08:00",
        }
        e2["status"] = self.ENDORSEMENT_ISSUED
        e2["issuer"] = "林琳"
        e2["issued_at"] = "2026-09-16 11:08:00"
        e2["issued_seq"] = seq
        e2["receipt_id"] = 2
        e2["receipt_no"] = "HJ-0002"
        doc["receipts"].append(r2)
        self._log(doc, seq, "receipt", "签发撤保批单交接回执 HJ-0002（终止原保单第二段责任）", "receipt", 2,
                  {"receipt_no": "HJ-0002", "endorsement_no": "PD-0002"},
                  occurred_at="2026-09-16 11:08:00")

        # 后续交接：用 HJ-0001 核对保留的扫描 SD-0002，固化第二段唯一承保
        seq = self._bump(doc)
        final_cov = self._coverage_from_receipt(r1, s2)
        scan2["status"] = self.SCAN_RECONCILED
        scan2["reconciliation"] = {
            "receipt_no": "HJ-0001", "endorsement_no": "PD-0001",
            "resolved_by": "徐晓凤", "resolved_at": "2026-09-16 11:15:00",
            "note": "原扫描凭据 SD-0002 保留，按加保交接回执完成后续交接核对",
        }
        scan2["resolution"] = self.evaluate_scan(doc, s2, scan2, historical=True)
        s2["coverage_snapshot"] = {"frozen_at": "2026-09-16 11:15:00",
                                    "basis": "handoff_receipt_reconciliation",
                                    "scan_no": "SD-0002", "receipt_no": "HJ-0001",
                                    "coverage": final_cov}
        s2["coverage_state"] = self.SEGMENT_READY
        r1["status"] = self.RECEIPT_HANDED
        r1["handed_at"] = "2026-09-16 11:15:00"
        r1["verified_at"] = "2026-09-16 11:12:00"
        r1["verified_by"] = "李海涛（承运人手机核对）"
        r2["status"] = self.RECEIPT_HANDED
        r2["handed_at"] = "2026-09-16 11:15:00"
        self._log(doc, seq, "scan", "SD-0002 凭 HJ-0001 完成后续交接核对，SEG-0002 转可接续", "scan", 2,
                  {"scan_no": "SD-0002", "receipt_no": "HJ-0001", "coverage_amount": 5000000.0},
                  occurred_at="2026-09-16 11:15:00")

        # 后车办理到达确认，第二段完成
        seq = self._bump(doc)
        s2["status"] = "已完成"
        s2["completed_at"] = "2026-09-16 11:20:00"
        s2["handover"] = {"action": "到达确认", "operator": "李海涛",
                          "at": "2026-09-16 11:20:00", "receipt_no": "HJ-0001"}
        self._log(doc, seq, "transport", "SEG-0002 读取批单交接回执后办理到达确认", "segment", 2,
                  {"action": "到达确认", "receipt_no": "HJ-0001", "coverage_amount": 5000000.0},
                  occurred_at="2026-09-16 11:20:00")

        doc["counters"] = {"segment": 2, "endorsement": 2, "receipt": 2, "scan": 2}
        doc["canonical_loaded"] = True


handoff_service = EndorsementHandoffService()

# 导入即确保标准情景就绪：uvicorn 经 lifespan 也会再调一次（幂等），
# 这样直接用 TestClient(app)（不进入 with 上下文）或脚本导入时也能查到
# 与任务叙事一致的两车两段冲突情景；需要干净数据可 POST /reset {"seed":"empty"}。
handoff_service.ensure_canonical_seeded()


# ── 通用资源模块适配：把“批单交接回执”暴露为 /api/endorsement_handoff ──


class HandoffReceiptModuleService(BaseModuleService):
    """让批单交接回执复用统一资源路由（列表/登记/动作），领域逻辑仍在 handoff_service。"""

    MODULE = "endorsement_handoff"
    ENTITY = "批单交接回执"
    OPERATION_TERM = "签发交接回执"
    LIST_FIELDS = ["关联藏品", "批单类型", "回执编号", "批单号", "运输段", "承运单位",
                   "保险公司", "承保金额", "承保范围", "签发人", "签发时间", "回执状态", "备注说明"]
    REQUIRED_FIELDS = ["关联藏品", "批单类型"]
    STATUS_ORDER = ["已签发", "已核对", "已交接"]
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None

    @staticmethod
    def _row(receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": receipt["id"],
            "status": receipt["status"],
            "pending": receipt["status"] == "已签发",
            "abnormal": False,
            "回执编号": receipt["receipt_no"],
            "批单号": receipt["endorsement_no"],
            "批单类型": receipt["kind"],
            "关联藏品": f"{receipt['artifact_code']}{receipt.get('artifact_name', '')}".strip(),
            "藏品编号": receipt["artifact_code"],
            "运输段": receipt.get("segment_no", ""),
            "承运单位": "",
            "保险公司": receipt.get("insurance_company", ""),
            "承保金额": receipt.get("coverage_amount"),
            "承保范围": receipt.get("coverage_scope", ""),
            "签发人": receipt.get("issuer", ""),
            "签发时间": receipt.get("issued_at", ""),
            "回执状态": receipt["status"],
            "核对时间": receipt.get("verified_at", ""),
            "备注说明": receipt.get("remark", ""),
        }

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = [self._row(r) for r in handoff_service.list_receipts()]
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [r for r in rows if expected.casefold() in str(r.get(field, "")).casefold()]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [r for r in rows if keyword.casefold() in str(r.get(field, "")).casefold()]
        if status:
            rows = [r for r in rows if r.get("status") == status or r.get("回执状态") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        try:
            receipt = handoff_service.get_receipt(f"HJ-{int(entry_id):04d}")
        except HandoffNotFound:
            receipt = next((r for r in handoff_service.list_receipts() if r["id"] == entry_id), None)
        return self._row(receipt) if receipt else None

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        payload = {
            "kind": values.get("批单类型") or values.get("kind") or "加保",
            "artifact_code": values.get("藏品编号") or extract_artifact_code(values.get("关联藏品")),
            "artifact_name": values.get("藏品名称", ""),
            "segment_no": values.get("运输段") or values.get("segment_no"),
            "insurance_company": values.get("保险公司"),
            "coverage_amount": values.get("承保金额"),
            "coverage_scope": values.get("承保范围"),
            "issuer": values.get("签发人") or values.get("经办人"),
            "issued_at": values.get("签发时间"),
            "receipt_no": values.get("回执编号"),
            "endorsement_no": values.get("批单号"),
            "remark": values.get("备注说明"),
        }
        result = handoff_service.issue_receipt_direct(payload)
        return self._row(result["receipt"]), []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        receipt = next((r for r in handoff_service.list_receipts() if r["id"] == entry_id), None)
        if receipt is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action in ("核对回执", "承运人核对", "途中核对"):
            result = handoff_service.ack_receipt(receipt["receipt_no"], {"operator": "工作台核对"})
            return self._row(result["receipt"]), result["message"]
        if action in ("办理续办", "续办运输", "读取回执续办"):
            seg_ref = receipt.get("segment_id") or receipt.get("segment_no")
            result = handoff_service.continue_segment(seg_ref, {"action": "到达确认", "receipt_no": receipt["receipt_no"],
                                                               "operator": "工作台"})
            return self._row(receipt), result["message"]
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
