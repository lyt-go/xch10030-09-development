"""批单交接流程的领域不变量测试（标准库 unittest，无需额外依赖）。

运行：cd backend && .venv/bin/python -m unittest discover -s tests -v
HTTP 契约测试在安装了 httpx（FastAPI TestClient 依赖）时自动启用。
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path

# 必须在导入 app.* 之前指定独立数据库，避免污染开发库。
_TMP_DB = Path(tempfile.gettempdir()) / "handoff_unittest_workbench.sqlite3"
if _TMP_DB.exists():
    _TMP_DB.unlink()
os.environ["WORKBENCH_DB"] = str(_TMP_DB)

from app.services.endorsement_handoff import (  # noqa: E402
    HandoffRuleError,
    handoff_service,
)


class CanonicalScenarioTests(unittest.TestCase):
    def setUp(self) -> None:
        handoff_service.reset("canonical")

    def test_investigate_answers_race_and_two_segment_coverages(self) -> None:
        inv = handoff_service.investigate("ARTI-0001")
        self.assertEqual(inv["artifact_code"], "ARTI-0001")

        race = inv["race_analysis"]
        self.assertEqual(race["scan_no"], "SD-0002")
        self.assertFalse(race["carrier_can_continue_at_upload"],
                         "扫描与改批同时且回执尚未可见时，承运人当时不能续办")
        self.assertEqual(race["decision_state_at_upload"], "承保待核")
        self.assertEqual(race["visible_receipts_at_upload"], [])
        self.assertTrue(race["credential_preserved"])
        self.assertEqual(race["scan_final_status"], "已交接核对")
        self.assertEqual({c["endorsement_no"] for c in race["conflicts_at_upload"]},
                         {"PD-0001", "PD-0002"})

        by_no = {d["segment_no"]: d for d in inv["segments"]}
        s1 = by_no["SEG-0001"]
        s2 = by_no["SEG-0002"]

        # 旧段：按原到达回执重查，300 万原保单，未被后续改批改写
        self.assertTrue(s1["frozen_from_original_receipt"])
        self.assertEqual(s1["coverage"]["coverage_amount"], 3_000_000.0)
        self.assertEqual(s1["coverage"]["policy_no"], "POL-0003")
        self.assertEqual(s1["original_receipt_requery"]["original_scan_no"], "SD-0001")
        self.assertEqual(s1["classification"], "可接续")

        # 中转第二段：唯一有效承保为加保回执 HJ-0001，500 万
        self.assertTrue(s2["frozen_from_original_receipt"])
        self.assertEqual(s2["coverage"]["coverage_amount"], 5_000_000.0)
        self.assertEqual(s2["coverage"]["receipt_no"], "HJ-0001")
        self.assertEqual(s2["coverage"]["kind"], "加保")
        self.assertEqual(s2["original_receipt_requery"]["receipt_no"], "HJ-0001")
        self.assertEqual(s2["classification"], "可接续")

        self.assertTrue(inv["uniqueness"]["one_coverage_per_segment"])
        self.assertTrue(inv["uniqueness"]["double_booking_prevented"])
        self.assertIn("不能凭批单回执续办", inv["conclusion"])
        self.assertIn("3,000,000", inv["conclusion"])
        self.assertIn("5,000,000", inv["conclusion"])

    def test_receipt_verification_in_transit(self) -> None:
        result = handoff_service.verify_code("HJ-0001")
        self.assertTrue(result["found"])
        self.assertEqual(result["kind"], "receipt")
        self.assertEqual(result["verification"]["coverage"]["coverage_amount"], 5_000_000.0)
        self.assertIn("核对一致", result["verification"]["check_result"])
        with self.assertRaises(Exception):
            handoff_service.verify_code("NO-SUCH-CODE")


class FreshFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        handoff_service.reset("empty")

    def _split_two_segments(self) -> None:
        handoff_service.create_split({
            "artifact_code": "ARTI-9001", "artifact_name": "测试青铜器",
            "transport_record_id": 999, "transport_task": "测试器物中转运输",
            "segments": [
                {"sequence": 1, "carrier": "一车运输", "vehicle": "一号车", "driver": "甲",
                 "origin": "库房", "transfer_point": "中转场", "destination": "中转场",
                 "depart_at": "2026-12-01 08:00:00",
                 "base_coverage": {"source_type": "base_policy", "policy_no": "POL-T1",
                                   "insurer": "测试保险", "coverage_amount": 1_000_000.0,
                                   "coverage_scope": "原保单第一段"}},
                {"sequence": 2, "carrier": "二车中转", "vehicle": "二号中转车", "driver": "乙",
                 "origin": "中转场", "transfer_point": "中转场", "destination": "展厅",
                 "depart_at": "2026-12-01 14:00:00",
                 "base_coverage": {"source_type": "base_policy", "policy_no": "POL-T1",
                                   "insurer": "测试保险", "coverage_amount": 1_000_000.0,
                                   "coverage_scope": "原保单第二段"}},
            ],
        })

    def test_pending_scan_preserved_then_reconciled_and_old_segment_immutable(self) -> None:
        self._split_two_segments()

        # 第一段到达扫描：仅原保单、无未决请求 → 可直接确定，固化 100 万
        s1_scan = handoff_service.upload_scan({
            "segment_no": "SEG-0001", "scan_no": "SCAN-S1",
            "occurred_at": "2026-12-01 12:00:00", "driver": "甲",
            "image_ref": "phone/a.jpg"})
        self.assertTrue(s1_scan["decision"]["continuable"])
        self.assertEqual(s1_scan["scan"]["status"], "已核保")
        handoff_service.continue_segment("SEG-0001", {"action": "到达确认", "operator": "甲"})

        # 第二段：加保与撤保同时处理中
        handoff_service.create_endorsement({
            "kind": "加保", "artifact_code": "ARTI-9001", "segment_no": "SEG-0002",
            "coverage_amount": 6_000_000.0, "coverage_scope": "第二段加保至600万",
            "requested_at": "2026-12-01 13:00:00"})
        handoff_service.create_endorsement({
            "kind": "撤保", "artifact_code": "ARTI-9001", "segment_no": "SEG-0002",
            "coverage_amount": 0, "requested_at": "2026-12-01 13:05:00"})

        # 后车到达扫描在批单未签发时上传 → 承保待核，凭据保留，不能续办
        scan2 = handoff_service.upload_scan({
            "segment_no": "SEG-0002", "scan_no": "SCAN-S2",
            "occurred_at": "2026-12-01 15:00:00", "driver": "乙",
            "scan_ref": "original-credential-xyz", "file_hash": "sha256:abc"})
        self.assertFalse(scan2["decision"]["continuable"])
        self.assertEqual(scan2["scan"]["status"], "承保待核")
        self.assertTrue(scan2["scan"]["credential_preserved"])
        self.assertEqual(scan2["scan"]["scan_ref"], "original-credential-xyz")
        self.assertEqual(scan2["segment"]["coverage_state"], "承保待核")

        with self.assertRaises(HandoffRuleError) as ctx:
            handoff_service.continue_segment("SEG-0002", {"action": "到达确认"})
        self.assertEqual(ctx.exception.detail.get("classification"), "承保待核")

        # 签发加保回执并完成后续交接核对
        issue = handoff_service.issue_endorsement("PD-0001", {"issuer": "保险员小王"})
        self.assertEqual(issue["receipt"]["receipt_no"], "HJ-0001")
        reconciled = handoff_service.reconcile_scan("SCAN-S2", {"receipt_no": "HJ-0001"})
        self.assertEqual(reconciled["coverage"]["coverage_amount"], 6_000_000.0)
        self.assertEqual(reconciled["scan"]["status"], "已交接核对")
        # 原始凭据要素未被改写
        self.assertEqual(reconciled["scan"]["scan_ref"], "original-credential-xyz")
        self.assertEqual(reconciled["scan"]["file_hash"], "sha256:abc")

        cont = handoff_service.continue_segment("SEG-0002", {"action": "到达确认"})
        self.assertTrue(cont["ok"])
        self.assertEqual(cont["classification"], "可接续")

        # 事后对旧段（SEG-0001）再做改批，旧段保额仍按原回执重查为 100 万
        handoff_service.create_endorsement({
            "kind": "加保", "artifact_code": "ARTI-9001", "segment_no": "SEG-0001",
            "coverage_amount": 9_000_000.0})
        handoff_service.issue_endorsement("PD-0003")
        coverage = handoff_service.artifact_coverage("ARTI-9001")
        by_no = {s["segment_no"]: s for s in coverage["segments"]}
        self.assertEqual(by_no["SEG-0001"]["effective_coverage"]["coverage_amount"], 1_000_000.0)
        self.assertEqual(by_no["SEG-0001"]["coverage_snapshot"]["scan_no"], "SCAN-S1")
        self.assertEqual(by_no["SEG-0002"]["effective_coverage"]["coverage_amount"], 6_000_000.0)
        self.assertTrue(coverage["unique_coverage_per_segment"])

    def test_duplicate_segment_rejected(self) -> None:
        handoff_service.create_segment({
            "artifact_code": "DUP-1", "sequence": 1, "transport_task": "T", "carrier": "c"})
        with self.assertRaises(HandoffRuleError):
            handoff_service.create_segment({
                "artifact_code": "DUP-1", "sequence": 1, "transport_task": "T", "carrier": "c"})

    def test_concurrent_operations_keep_single_linearized_state(self) -> None:
        handoff_service.reset("empty")
        handoff_service.create_segment({
            "artifact_code": "RACE-1", "sequence": 1, "transport_task": "Race",
            "base_coverage": {"policy_no": "POL-R", "insurer": "X", "coverage_amount": 500_000.0}})
        handoff_service.create_endorsement({
            "kind": "加保", "artifact_code": "RACE-1", "segment_no": "SEG-0001",
            "coverage_amount": 800_000.0})
        errors: list[Exception] = []
        # 6 个上传线程 + 1 个签发线程在屏障处对齐；状态读取线程不参与屏障。
        barrier = threading.Barrier(7, timeout=15)

        def upload(i: int) -> None:
            try:
                barrier.wait()
                handoff_service.upload_scan({
                    "segment_no": "SEG-0001", "scan_no": f"RACE-SCAN-{i}",
                    "occurred_at": "2026-12-02 10:00:00"})
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def issue() -> None:
            try:
                barrier.wait()
                handoff_service.issue_endorsement("PD-0001")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def read_state() -> None:
            try:
                handoff_service.state()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=upload, args=(i,), daemon=True) for i in range(6)]
        threads += [threading.Thread(target=issue, daemon=True),
                    threading.Thread(target=read_state, daemon=True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])
        doc = handoff_service.state()
        # 文档始终可解析、计数一致；批单最多一张回执，扫描凭据全部留存
        self.assertEqual(len(doc["receipts"]), 1)
        self.assertEqual(len(doc["scans"]), 6)
        self.assertTrue(all(s.get("credential_preserved") for s in doc["scans"]))
        inv = handoff_service.investigate("RACE-1")
        self.assertEqual(len(inv["all_scan_races"]), 6)
        self.assertTrue(inv["uniqueness"]["double_booking_prevented"])


class HttpContractTests(unittest.TestCase):
    """通过 FastAPI TestClient 验证路由挂载与统一返回结构。"""

    def setUp(self) -> None:
        try:
            from fastapi.testclient import TestClient
            from app.main import app
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"TestClient 不可用：{exc}")
        self.client = TestClient(app)
        with self.client:
            self.client.post("/api/endorsement-handoff/reset", json={"seed": "canonical"})

    def test_health_and_canonical_investigate_over_http(self) -> None:
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

        r = self.client.get("/api/endorsement-handoff/investigate", params={"artifact_code": "ARTI-0001"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["race_analysis"]["carrier_can_continue_at_upload"])
        amounts = {d["segment_no"]: (d["coverage"] or {}).get("coverage_amount") for d in data["segments"]}
        self.assertEqual(amounts["SEG-0001"], 3_000_000.0)
        self.assertEqual(amounts["SEG-0002"], 5_000_000.0)

        # 下划线前缀别名与 cross 聚合端点
        self.assertEqual(self.client.get("/api/endorsement_handoff/receipts/HJ-0001").status_code, 200)
        cross = self.client.get("/api/cross/endorsement-handoff", params={"artifact_code": "ARTI-0001"})
        self.assertEqual(cross.status_code, 200)
        self.assertIn("conclusion", cross.json())

        # 通用资源模块：回执列表 + 动作
        page = self.client.get("/api/endorsement_handoff", params={"size": 20})
        self.assertEqual(page.status_code, 200)
        body = page.json()
        self.assertIn("items", body)
        self.assertGreaterEqual(body["total"], 2)
        action = self.client.post("/api/endorsement_handoff/1/actions", json={"action": "核对回执"})
        self.assertEqual(action.status_code, 200)
        self.assertTrue(action.json()["ok"])

        # 业务冲突返回 200 + ok=False（与既有动作接口约定一致）
        bad = self.client.post("/api/endorsement-handoff/segments/SEG-9999/continue", json={"action": "到达确认"})
        self.assertEqual(bad.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
