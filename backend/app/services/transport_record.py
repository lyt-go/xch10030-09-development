"""运输记录领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

批单交接流程上线后，运输记录可通过动作「批单交接查明 / 读取批单交接回执」
跨服务读取批单交接回执与运输段裁决结果；原有的安排运输/起运/验收/异常
动作行为保持不变。完整的分段、扫描与续办接口见
``app.routers.handoff``（/api/endorsement-handoff）。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.endorsement_handoff import (
    extract_artifact_code,
    handoff_service,
)
from app.store import store


HANDOFF_INVESTIGATE_ACTIONS = {
    "批单交接查明",
    "读取批单交接回执",
    "批单交接核对",
    "查明两段承保",
}


class TransportRecordService(BaseModuleService):
    MODULE = "transport_record"
    ENTITY = "运输档案"
    OPERATION_TERM = "安排运输"
    ACTION_HOLD = None
    LIST_FIELDS = ["运输任务", "文物清单", "运输方式", "承运单位", "起运时间", "到达时间", "押运人", "备注说明"]
    REQUIRED_FIELDS = ["运输任务", "文物清单", "运输方式"]
    STATUS_ORDER = ["待运输", "运输中", "已到达", "异常滞留"]
    ACTION_RULES = {"安排运输": "运输中", "起运登记": "已到达", "到达验收": "异常滞留", "异常报告": "待运输"}
    NEGATIVE_ACTIONS = []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 批单交接只读查明：复用既有运输动作入口，返回两段承保查明结论。
        if action in HANDOFF_INVESTIGATE_ACTIONS:
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            task_name = str(entry.get("运输任务", ""))
            doc = handoff_service.state()
            linked = [
                s for s in doc["segments"]
                if s.get("transport_record_id") == entry_id
                or (task_name and task_name in str(s.get("transport_task", "")))
            ]
            if not linked:
                code = extract_artifact_code(entry.get("文物清单", ""))
                report = handoff_service.investigate(code) if code else None
                if report and report.get("segments"):
                    return entry, report["conclusion"]
                return entry, (
                    f"运输任务「{task_name}」尚未建立批单交接运输段；"
                    "请先通过 /api/endorsement-handoff/split 拆分两段并签发批单交接回执")
            code = linked[0].get("artifact_code") or extract_artifact_code(entry.get("文物清单", ""))
            report = handoff_service.investigate(code)
            return entry, report["conclusion"]
        return super().run_action(entry_id, action)
