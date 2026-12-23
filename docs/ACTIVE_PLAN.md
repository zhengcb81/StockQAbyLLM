# StockQAbyLLM Active Plan

> 归档基线：`archive/pre-simplification-2026-12-23`（`04c9bf8`）
> 状态：**Wave 3–5 已全部完成并离线验收通过（2026-12-23）**

## 已完成工作

1. **Wave 3 (`2b342c7`) — 基线归档、清仓降噪与退役死代码清理**
   - 归档 Tag `archive/pre-simplification-2026-12-23`；迁移 3 个纯 stdlib 测试辅助至 `tests/support/`。
   - 删除 `tools/`、`pilot_runs/`、`experiments/`、`.planning/`、历史 `docs/{implementation,plans,handoff}`、根目录遗留 HTML/JS/报告及 14 个零调用/退役模块（含 `shared_company`/`company_agent_lab`/`llm_research_client`）。
   - 建立最小三文件 PWF（`AGENTS.md`、`STATUS.md`、`docs/ACTIVE_PLAN.md`）。
2. **Wave 4 (`06b2ee4`) — 打破 23 文件循环依赖与清理残留**
   - 提取 `src/storage/external_journal_read.py`，彻底消除 `src/storage/` ↔ `src/utils/` 的 23 文件循环依赖（Tarjan **0 环**），保持 `work.sqlite` schema、`$2/day` 预算与 6 个 IQS CLI 100% 兼容。
   - 清理 `quick_scan_component_api.py` 中退役的 `company_agent_public_api`。
3. **Wave 5 — 三仓离线联验与 PWF 收口**
   - 与 `invest-quick-scan`、`investment-dashboard` 完成离线跨仓冒烟与测试验证，所有四条硬底线与接口兼容均保持绿灯。

## 后续（主力机 `StockWiki` 环境）

- 在具备本地 `StockWiki` 的主力机上补跑 `tests/composition/`（本机因未检出 `StockWiki` 未纳入离线验收）。
