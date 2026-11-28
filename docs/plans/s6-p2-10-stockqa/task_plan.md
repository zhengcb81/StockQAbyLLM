# S6 P2-10 · StockQA 所属运行日志与原回执

父计划为 company-wiki `ecosystem-quality-audit-2026-11-27` Phase 2，M10。冻结本仓基线 `75da3590522a806f09cb34c9db07161abad8a7f7`。工作目录 `C:/Temp/s6a/qa2`，分支 `codex/s6-p2-10`。其余活跃工作树、已部署宿主和原付费账不在写入范围。

## Step 0 · 公开入口

| 入口 | 已有运行范围 | 缺口与验收 |
| --- | --- | --- |
| `main.py` 与 `src.runners.basic_runner` | 无模型的主入口、基本批次执行，已有失败包装 | 真实启动、参数、退回及退出与原尝试号关联。保持正常人用结果 |
| `main_with_llm.py` 与 `src.runners.llm_runner` | LLM 主命令、普通/合同执行、搜索、条件性模型与缓存、预算、取消与批次。只有这两路已启用完整阶段簿 | 离线回环真正派发、付费 checkpoint 未知和正常读取，原预算和原子快照不重做。补齐提前退出、原号与真实故障尾栈 |
| 六条 JSON 控制 CLI | `src.utils.quick_scan_{continuation_bank,delivery_control,delivery_scope,model_policy,refresh_admission,registered_permissions}_cli` | 已有运行包装，曾用进程级 stdout 重定向以绕开日志。统一日志到 stderr 后删除重定向，真实 stdout 只有原机器对象 |
| 另外四条 JSON CLI | `src.utils.quick_scan_{execution_inspect,refresh_inspect,work_decision_apply,work_decision_inspect}_cli` | 已有包装，但缺完整启动/退出及原版本、操作输入哈希。维护调用合同和 read-only 语义 |
| StockQA F4 owner | `python -m src.utils.quick_scan_feedback_owner`，triage/repair/replay/report/reconcile/get-action/runtime-history | 唯一未接普通运行包装；不允许错误产生新的 F4 缺陷循环。所有正常冷读继续对原付费、许可及账不作写入 |
| 按需 worker | 已有执行的 worker 由 LLM runner/公开调用入口负责，同一 job 和预算 ledgers。异步模型客户端保留已发送状态 | TCP 本机真实回环，分别中止发送前和 checkpoint 后验证。StockQA 自有 HTTP 服务或周期计划任务不存在 |
| 工程入口 | docs、security-scan、scripts/checks.py 与 CI | 原 checks 面静态/单独工程运行，保持已有编排和适用库存 |

## 实施与验收

1. 核对 15 个直接业务 CLI，有参数、真实错误、不受影响的正控；先保留 Windows 原生失败。
2. 在现有日志/feedback 边界统一 lifecycle、配置的 logger、P2 红线的尾栈脱敏和 stdout 归属。对旧原号读回使用兼容投影，不修改历史账和原记录。
3. 用合成 TCP 夹具核对强停恢复和原单请求；坏 checkpoint、故障阶段、两个诊断落点和轮转现实恢复。缺任何诊断不能修改业务回执。
4. 精确候选 Windows/Ubuntu CI、Phase 2 AT-11 清点、独立审查。复用本仓真实锁、存储 owner 和既有 CI；不引入 Phase 3 包迁移或新业务许可。

## 下一步

按本仓测试入口采集候选的精确 Windows/Ubuntu 回执，委托独审后再由总控发布。跨仓耦合和包层搬移在 Phase 3 单列。
