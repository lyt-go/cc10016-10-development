# 野生动物追踪与研究系统

生态学家、野外考察队员和数据分析师共同追踪野生动物活动轨迹，记录行为观测数据，分析种群迁徙规律后按研究周期汇总报告。

这是一个前后端分离的管理平台：前端 Vue 3 + Vite + TypeScript，后端 FastAPI（Python）。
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
| 物种登记 | `species_register` | 物种档案 | 物种名称、保护等级、分布区域 |
| 追踪设备 | `tracking_device` | 设备档案 | 设备编号、设备类型、佩戴对象 |
| 位置记录 | `location_record` | 位置数据 | 设备编号、经纬度、海拔高度 |
| 行为观测 | `behavior_observe` | 观测记录 | 观测对象、行为类型、起止时间 |
| 栖息地调查 | `habitat_survey` | 调查数据 | 调查区域、植被类型、水源距离 |
| 种群普查 | `population_census` | 普查记录 | 普查区域、目标物种、调查方法 |
| 迁徙路线 | `migration_track` | 迁徙路径 | 追踪个体、起点区域、途经区域 |
| 救护记录 | `rescue_record` | 救护档案 | 救护对象、发现地点、伤病情況 |
| 遗传样本 | `genetic_sample` | 样本档案 | 样本编号、来源个体、样本类型 |
| 巡护记录 | `patrol_record` | 巡护日志 | 巡护路线、巡护人员、发现情况 |
| 影像档案 | `photo_archive` | 影像记录 | 拍摄对象、拍摄地点、影像类型 |
| 研究成果 | `research_output` | 研究产出 | 成果标题、研究主题、作者团队 |
| 威胁评估 | `threat_assessment` | 评估报告 | 评估对象、威胁类别、威胁程度 |
| 装备管理 | `equipment_mgmt` | 装备档案 | 设备编号、装备名称、装备类型、购入日期 |
| 巡护装备领用许可 | `patrol_equipment` | 许可/预约/回执 | 设备编号、队伍、领队、起止时间 |
| 公众宣教 | `public_education` | 宣教资料 | 资料名称、宣教主题、目标受众 |
| 合作项目 | `cooperation_project` | 项目档案 | 项目名称、合作机构、项目周期 |
| 数据分析 | `data_analysis` | 分析记录 | 分析主题、数据来源、分析方法 |
| 年度总结 | `annual_summary` | 总结报告 | 报告年份、覆盖物种、主要发现 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 每个模块仍保留独立`backend/app/services/<模块>.py`；纯前端保留
  `frontend/src/domain/<模块>.ts`，用于承载真实业务差异并维持36题位容量。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 巡护装备领用许可

装备管理新增按日期查可领设备、领用许可、预约回执、领用签出与归还核销的完整链路，
领域逻辑集中在 `backend/app/equipment_access.py`，路由在
`backend/app/routers/equipment_access.py`（前缀 `/api/patrol-equipment`）。

| 能力 | 接口 |
| --- | --- |
| 查设备哪几天可领（含部分时段可领的空闲窗口） | `GET /api/patrol-equipment/devices/{设备编号}/available-days` |
| 查某天不可领的原因 | `GET /api/patrol-equipment/devices/{设备编号}/blocked-days` |
| 按时间窗查可领设备编号 | `GET /api/patrol-equipment/available-devices` |
| 查询某设备某时段能否领用（返回回执） | `GET /api/patrol-equipment/devices/{设备编号}/availability` |
| 登记部署/计划 | `POST /api/patrol-equipment/deployments` |
| 登记领队负责的队伍 | `PUT /api/patrol-equipment/leaders/{领队}/teams` |
| 创建/提交/审核领用许可 | `POST /api/patrol-equipment/permits`、`.../permits/{id}/submit`、`.../permits/{id}/approve` |
| 装备管理领用接口（消费许可并签出实际占用日期） | `POST /api/patrol-equipment/permits/{id}/checkout` |
| 库管按同一许可核销归还 | `POST /api/patrol-equipment/returns` |
| 登记保障预约 / 候选预约 | `POST /api/patrol-equipment/reservations` |
| 按回执继续领用 / 接办更换 | `POST /api/patrol-equipment/receipts/{回执}/continue`、`.../replacement` |

业务规则：

- 时间窗按半开区间 `[开始, 结束)` 判断，08:00-12:00 与 12:00-14:00 不算重叠，
  11:30 开始的领用会与 08:00-12:00 的部署重叠。
- 领队只能申领自己负责的队伍时段；救护组时段只能由救护组负责人申领，其他领队
  不能挤占已确认的救护出勤。
- 预约可以是“保障”（有明确兑现责任人，会形成占用）或“候选”（尚未承诺，不形成
  占用）；实际确认领用仍要检查归还状态和时间冲突。
- 同一领用许可重复提交（创建/提交/签出/归还）幂等，只生效一次；同一设备的重叠
  时段不得发两份有效领用。
- 待维修的设备即使日期空闲也不能从装备库领出。
- 审核过的历史领用按审核时承诺的日期核销；设备再次可领的时间以实际归还时间为准。
- 装备管理的动作接口也消费许可：`POST /api/equipment_mgmt/{id}/actions`，
  `{"action": "确认领用", "values": {"permit_id": 1}}`。

领域：应用开发
子方向：web前端/全栈开发
