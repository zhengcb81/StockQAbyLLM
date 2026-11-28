# S6 P3-01 StockQA 只读账本边界

用 PLAN_ID=s6-p3-01-stockqa、PWF_PLAN_ROOT=docs/plans 读取本卡。父计划是 company-wiki 的 docs/plans/ecosystem-quality-audit-2026-11-27/module-blueprints.md 中的 M10 和 AP-03。

## 已实施

- 短工作树 C:/Temp/s6a/q31，分支 codex/s6-p3-qa-read-ownership。TDD 起点是 fee2ba149，候选父提交是已检查的启动修复 639b2446b2e39c20a6ddc05cf4fba641810322dd。
- ReadOnlyWorkView 不再继承写所有者或拦截属性。只读 SQLite 引擎统一管理原 SQLite 的独立快照和有界借用，原写者独占初始化、迁移、事务和写入。查询复用原存储算法和问组 journal。
- 用户可依原号读原付费授权、结果和复验记录。保留已有公开方法合同和旧库版本，读端不会创建、升级或替换账本。

## 验收与移交

1. 回归冻结问组、只读连接借用、真实 WAL 快照、写者回滚及字节不变。
2. 审查真实 SQLite 层的连接和事务持有人，核对实际只读及原付费状态分类。跑已存在的 API、模块结构、历史保留和静态扫描。
3. 由总控独审并核对实际主线候选，按本仓发布线签收。没有新增小步骤签收或生产许可。
4. 后续拆分本仓其他 SQL 域 repository 及大模块、替换遗留跨层 SQL 白名单，沿父计划实施。本卡避开内容过滤的在途工作区。
