# V0.8.0 W14-A · 业务模块迁移模板与 SDK 核销（条件项子交付一）

执行任务：#311（条件项——W00 核销已实现部分不重做）。本子交付对 #232 已实现能力
逐项核销并补齐「存量迁移模板」缺口；二级导航装配依赖 W06 导航串行（后续子交付）。

## 1. 已实现核销（以实际源码/测试为证据，不重做）

| 要求 | 现状 | 证据 |
|---|---|---|
| 模块 SDK 注册/版本契约 | 已实现（sealed registry、SDK 版本契约、保留 ID） | app/module_sdk.py + tests/test_module_sdk.py 7 项 |
| 路由命名空间与歧义拒绝 | 已实现（路径形状校验 + 模糊冲突检测） | 同上 test_ambiguous_route_and_sealed_registry |
| 模块独立数据库角色 | 已实现（显式角色、禁止共享、禁止回退 Core） | test_module_database_requires_explicit_distinct_role |
| 升级所有权保护 | 已实现（ownership_preflight 保护 app_modules 自有目录） | tests/test_ownership_preflight.py 8 项 |
| 未信任热插拔 | 已实现（注册后密封，运行时不挂载） | mount_modules fail-closed |

## 2. 本子交付新增

- deploy/app-init/module_migration.py：单模块 manifest 模板（schema/id/version/
  sdk_version/name/routes/database_role/owned_paths 全字段校验、保留 ID 拒绝、
  owned_paths 越界拒绝）；存量应用清单（adopted/unadopted）；模板只写一次、
  已有 manifest 只评审不覆盖；adoption 为评审后的仓库变更，禁止运行热插拔。
- tests/test_module_migration.py 4 项（校验矩阵/只写一次/篡改拒绝/清单）。

## 3. 测试与验证

- 全量 pytest 通过（随 CI）；正式 MacCI 回执待队列；前端模块宿主已有测试
  （frontend/src/module-sdk/*.test.mjs 随 npm test）。

## 4. 未验证项

- 二级导航的视觉装配在 W06 导航串行后执行；真实存量应用迁移演练（备份/回滚）
  在 W10-B/W16 实机矩阵；本子交付不改动任何现有模块行为。
