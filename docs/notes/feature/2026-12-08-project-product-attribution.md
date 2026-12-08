# Agent Note：项目归属增加 PRODUCT 维度（`project_model.match_type`）

Status: implemented
Class: feature
Related: ADR-0029 v2.7；背景 = 2026-12-07 Movi VBUS 刷机战役（15.77/15.78 30 台 MLD_LX3
按 adb product 拆分归入新项目 V552SA，机型规则无法区分 MLD-LX3-Movi / MLD-LX3-Entel /
纯 MLD-LX3，见 [[movi-vbus-flash-2026-12-07]] 与 #4367 上架口径）

## Decision

归属从「`device.model ⋈ project_model`」单维改为双维派生：设备先按 `product` 精确命中
活跃 PRODUCT 成员行，miss 再按 `model` 命中活跃 MODEL 成员行。`project_model` 回补
`match_type`（MODEL/PRODUCT，CHECK 约束，历史行 server default 回填 MODEL，行为不变），
`uq_project_model_active` 改按 `(match_type, lower(match_value)) WHERE is_active`——
同类型同值不得双归属、同值跨类型允许并存。全部归属读路径（设备序列化 / `?project_key=`
过滤 / inventory 聚合 / suite 门禁 / ADR-0067 日志预设快照 / 派发众数推断 / SEED 转正）
归口 `backend/services/project_attribution.py` 共享内核（`device_project_id_expr` =
COALESCE 双相关标量子查询；`attribution_join_on` = join 形态 + 独立 alias 的 NOT EXISTS
防双算；Python 侧 `resolve_project_id` / `_lookup_attribution`），各视图不再复制 join 条件。
API：`ProjectOut` 并列 `match_products`；map/preview、map/apply 带 `match_type`（缺省
MODEL）；`DELETE rules/{value}` 带 `match_type` query 消歧。PRODUCT 值保留设备事实
原大小写（MODEL 沿用大写归一）。前端项目页映射对话框增加「型号/产品」类型切换与
产品输入框（入口按钮不再要求先勾选型号）；项目卡片与详情页并列展示两类规则徽标。

## Alternatives

1. **`device_project_override` 逐台覆盖表**（ADR-0029 D10 预留的「>3 例同型号拆分」出口）：
   拒绝——本次拆分按 product 天然成组（30+29 台），逐台声明会把运营商批次做成手工台账，
   未来新机入位即漏；规则维声明式、自动覆盖新设备。
2. **把运营商变体编码进 model**（如把设备 model 改记 MLD_LX3_MOVI）：污染 getprop 事实
   口径、跨项目共享 model 的写路径全要改，拒绝。
3. **新建独立 project_product 表**：归属唯一事实源被拆成两张表，读路径双 join 优先级
   更难收敛；沿用表历史上曾有过的 `match_type` 形态（c4d5e6f7g8h9），单表 + 类型列最小。
4. **model-only join + Python 层二次过滤**：SQL 聚合计数（inventory/派发众数）无法复用，
   会把优先级逻辑复制成多份——正是 v2.5 消灭的漂移问题变体，拒绝。

## Verification

- `scripts/run_pytest.py backend/tests/services/test_project_attribution.py
  backend/tests/services/test_project_mapping.py backend/tests/services/test_project_catalog.py
  backend/tests/services/test_project_registry.py backend/tests/services/test_project_inventory.py -q`
  → 43 passed（含新增 14 例：product 优先 / miss 回退 / 大小写 / 跨类型共存 /
  同类型双归属 IntegrityError / SQL 表达式相关性回归守卫）
- `scripts/run_pytest.py backend/tests/api/test_project_routes.py -q` → 79 passed
  （新增 TestProductMappingApi 4 例：match_products 出参、设备数按 product 拆分、
  缺省 MODEL 兼容、rules 删除消歧、非法 match_type 422）
- `scripts/run_pytest.py backend/tests/services/test_plan_dispatcher.py
  backend/tests/services/test_suite_binding_gate.py backend/tests/services/test_adr0067_u2_param_layering_4182.py
  backend/tests/test_schema_sync_guard.py backend/tests/test_migration_guard.py -q` → 100 passed
- `scripts/run_pytest.py backend/tests/api/test_devices.py
  backend/tests/api/test_devices_b2_1_pagination_facets_496.py
  backend/tests/api/test_adr0067_u2_api_4182.py backend/tests/api/test_device_retirement_api_2962.py -q`
  → 119 passed
- 前端 `npx tsc --noEmit` 干净；`npx vitest run src/pages/projects/ProjectsPage.test.tsx
  src/pages/projects/ProjectDetailPage.test.tsx` → 46 passed（含产品模式 2 例新增）
- alembic 链：`d20261207c3e4`（down_revision `c20261204a1b2`）；若 #4399 的
  `d20261207a1b2` 先行合入，本 PR rebase 时改链即可（无内容冲突）

## Revisit

- 生产激活：控制面部署后按顺序执行——POST /projects 建 `V552SA` → 该项目
  map/apply `{"models":["MLD-LX3-Movi","MLD-LX3-Entel"],"match_type":"PRODUCT"}`
  （从 V552AA 拆分需 `reassign_conflicts=true`）→ 核对 59 台重归因与 V552AA 余量。
  本 PR 合入 ≠ V552SA 生效；登记动作等 Owner 确认项目口径后执行。
- 设备从未 adb 可见时 `product=NULL` 落 MODEL 回退——若运营商变体需要在关机态即精确
  归因，需把 USB 枚举 product 串纳入发现链（另案，触发条件 = V552SA 出现关机态串项目）。
- 复议触发：若出现第三类匹配键（如 platform 细分或 model 前缀需求），`match_type` 集合
  扩展前先在 ADR-0029 复议归因函数形态，不得直接加类型枚举。
