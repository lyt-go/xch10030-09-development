# 文物修复保护档案系统

文物修复师、检测分析师和保护规划师共同管理可移动文物的检测评估、修复方案和预防性保护记录，核验修复效果后按年度汇总保护成果报告。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 文物登记 | `artifact_register` | 藏品档案 | 藏品编号、藏品名称、年代 |
| 病害评估 | `damage_assess` | 评估记录 | 关联藏品、病害类型、病害程度 |
| 材料分析 | `material_analysis` | 分析报告 | 分析样品、分析方法、成分结果 |
| 修复方案 | `restore_plan` | 方案文档 | 关联藏品、修复目标、修复工艺 |
| 修复实施 | `restore_process` | 实施记录 | 关联方案、操作步骤、使用材料 |
| 修复验收 | `restore_accept` | 验收记录 | 关联方案、验收项目、验收标准 |
| 环境监控 | `env_monitor` | 环境记录 | 监测区域、温度、湿度 |
| 虫霉防治 | `pest_control` | 防治记录 | 监测区域、虫害种类、霉变程度 |
| 展览筹划 | `exhibit_plan` | 展览项目 | 展览名称、展览主题、借展文物 |
| 外借管理 | `loan_out` | 借展档案 | 藏品编号、借用单位、借展项目 |
| 运输记录 | `transport_record` | 运输档案 | 运输任务、文物清单、运输方式 |
| 保险管理 | `insurance_policy` | 保单档案 | 关联文物、保险公司、保险金额 |
| 数字化项目 | `digitize_project` | 采集任务 | 关联藏品、采集方式、分辨率 |
| 技艺培训 | `skill_training` | 培训记录 | 培训主题、培训对象、培训讲师 |
| 学术成果 | `research_pub` | 研究成果 | 成果标题、研究领域、作者 |
| 年度报告 | `annual_report` | 保护年报 | 报告年份、保护项目、完成数量 |
| 设备校准 | `equipment_calib` | 计量档案 | 设备名称、设备型号、校准参数 |
| 标准管理 | `standard_reg` | 标准文献 | 标准编号、标准名称、发布机构 |

## 批单交接流程（运输途中加保/撤保）

针对“同一件藏品改走中转车辆、运输任务拆成两段，加保请求、原保单撤保请求与承运人到达扫描同时到达”的冲突场景，新增独立的批单交接领域（后端 `app/services/endorsement_handoff.py`、`app/handoff_store.py`、路由 `app/routers/handoff.py`，前端 `src/views/EndorsementHandoffView.vue`，导航「批单交接」）。

核心规则（由服务端裁决，不依赖前端）：

- **一段一保**：同一运输段 + 同一件藏品只有一组有效承保范围；多个已签发批单按生效时间与提交次序裁决唯一承接批单，禁止双批单记账。
- **旧段不可改写**：已出过到达回执的旧运输段在到达时固化承保快照；后续改批只新增批单版本，旧段保额按原到达回执/扫描凭据重查（`original_receipt_requery`）。
- **扫描凭据留存**：到达扫描上传时若加保/撤保仍在处理中、无法确定适用批单，扫描凭据（扫描号、照片引用、校验值、承运人手机、时间位置）原样保留并置「承保待核」；批单交接完成后凭回执做后续交接核对。
- **分流续办**：运输段办理转运/到达时读取批单交接回执，分类为「可接续」（有唯一有效承保/固化快照）或「承保待核」（冲突未决，阻止续办并返回原因）。
- **并发线性化**：所有工作流变更在 SQLite `BEGIN IMMEDIATE` 事务内读-改-写并加进程锁，并发的签发与上传按提交序号形成唯一次序；查明报告按扫描提交序号还原“上传当时”的可见回执与能否续办。

主要接口（同时挂载 `/api/endorsement-handoff` 与 `/api/endorsement_handoff` 两套前缀）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/endorsement-handoff/scenario/canonical` | 载入标准情景（青铜鼎 ARTI-0001 两车两段 + 加保 PD-0001/HJ-0001 500万、撤保 PD-0002/HJ-0002、扫描 SD-0001/SD-0002 竞赛） |
| GET | `/api/endorsement-handoff/investigate?artifact_code=ARTI-0001` | 查明报告：竞赛当时承运人能否续办、两段各自有效承保明细、事件时间线、唯一性结论 |
| POST | `/api/endorsement-handoff/split` | 把运输任务拆为多个运输段（两车依次收件） |
| POST | `/api/endorsement-handoff/endorsements` | 受理加保/撤保/批改请求（状态：处理中） |
| POST | `/api/endorsement-handoff/endorsements/{id}/issue` | 保险人员签发批单交接回执（生成 `HJ-xxxx` 回执编号） |
| POST | `/api/endorsement-handoff/receipts/issue` | 一步受理并签发回执 |
| GET | `/api/endorsement-handoff/receipts/{receipt_no}` | 回执详情与承保核对（运输途中可查） |
| GET | `/api/endorsement-handoff/verify/{code}` | 按回执号/批单号/扫描号/段号核验 |
| POST | `/api/endorsement-handoff/receipts/{receipt_no}/ack` | 承运人途中核对签收 |
| POST | `/api/endorsement-handoff/scans` | 承运人手机上传到达扫描凭据（不确定批单时保留并置承保待核） |
| POST | `/api/endorsement-handoff/scans/{scan_no}/reconcile` | 凭已签发回执对保留扫描做后续交接核对 |
| POST | `/api/endorsement-handoff/segments/{segment_no}/continue` | 办理 `转运交接`/`到达确认`，按回执分流可接续/承保待核 |
| GET | `/api/endorsement-handoff/artifact/{artifact_code}/coverage` | 藏品各段有效承保明细 |
| GET | `/api/cross/endorsement-handoff?artifact_code=...` | 跨模块查明（同上报告） |
| GET/POST | `/api/endorsement_handoff`、`/api/endorsement_handoff/{id}/actions` | 回执作为第 19 个通用资源模块（动作：`核对回执`、`办理续办`） |
| POST | `/api/transport_record/3/actions` | 既有运输动作入口新增只读动作 `批单交接查明`，返回该任务两段承保结论 |

标准情景的裁决结论：第一段 `SEG-0001`（原车，已有 SD-0001 到达回执）按原回执重查为原保单 POL-0003（中国人民财产保险）300 万元，后续改批未改写；第二段 `SEG-0002`（中转车辆/后车）到达扫描 SD-0002 与加保改批同一时刻竞争，扫描提交时两份批单均未签发，承运人当时不能凭回执续办，扫描凭据保留为「承保待核」；随后签发加保回执 HJ-0001（保额 500 万元）与撤保回执 HJ-0002（终止原保单对第二段责任），SD-0002 凭 HJ-0001 交接核对后第二段转为可接续，两段各只有一组有效承保。

领域不变量测试：`cd backend && .venv/bin/python -m unittest discover -s tests -v`（含并发竞赛与 HTTP 契约，HTTP 用例在安装 httpx 时自动启用）。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
