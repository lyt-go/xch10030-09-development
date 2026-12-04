"""文物修复保护档案系统 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import ROUTERS
from app.routers.resource import cross_router
from app.routers.handoff import handoff_router
from app.services.endorsement_handoff import handoff_service
from app.store import store


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 首次启动时载入标准批单交接冲突情景，便于运输途中核对与查明演练；
    # 已有工作流数据（或显式 reset 为 empty）时不重复播种。
    handoff_service.ensure_canonical_seeded()
    yield


app = FastAPI(title="文物修复保护档案系统", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 跨模块查询路由，prefix由main.py指定，放在 /api/{module} 之前注册
app.include_router(cross_router, prefix="/api/cross")

# 批单交接流程：同时挂载多套前缀，业务契约完全一致，便于不同调用方约定
app.include_router(handoff_router, prefix="/api/endorsement-handoff")
app.include_router(handoff_router, prefix="/api/endorsement_handoff")
app.include_router(handoff_router, prefix="/api/endorsement")
app.include_router(handoff_router, prefix="/api/handoff")

# 资源路由含 /api/{module}，必须放在 health / overview / cross / handoff 之后注册，
# 否则固定路径会被动态路径抢先匹配。
for module in ROUTERS:
    app.include_router(module.router)
