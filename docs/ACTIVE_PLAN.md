# StockQAbyLLM Active Plan

> 归档基线：`archive/pre-simplification-2026-12-23`（`04c9bf8`）
> 状态：**Wave 3–5 架构瘦身、双平台 CI 收口与生产 SQLite 并发修复均已完成（2026-12-28）**

## 已完成工作

1. **Wave 3 (`2b342c7`) — 基线归档、清仓降噪与退役死代码清理**
   - 归档 Tag `archive/pre-simplification-2026-12-23`；迁移 3 个纯 stdlib 测试辅助至 `tests/support/`。
   - 删除 `tools/`、`pilot_runs/`、`experiments/`、`.planning/`、历史 `docs/{implementation,plans,handoff}`、根目录遗留 HTML/JS/报告及 14 个零调用/退役模块（含实盘 `shared_company`/`company_agent_lab`/`llm_research_client`）。
   - 建立最小三文件 PWF（`AGENTS.md`、`STATUS.md`、`docs/ACTIVE_PLAN.md`）。
2. **Wave 4 (`06b2ee4`) — 打破 23 文件循环依赖与清理残留**
   - 提取 `src/storage/external_journal_read.py`，彻底消除 `src/storage/` ↔ `src/utils/` 的 23 文件循环依赖（Tarjan **0 环**），保持 `work.sqlite` schema、`$2/day` 预算与 6 个 IQS CLI 100% 兼容。
   - 清理 `quick_scan_component_api.py` 中退役的 `company_agent_public_api`。
3. **Wave 5 & CI 收口 (`08317d7..aa2b2d4`, 2026-12-24 ~ 2026-12-28)**
   - 完成 `invest-quick-scan` + `StockQAbyLLM` + `investment-dashboard` + `StockWiki` 四仓联验（含本地 `StockWiki` 下的 `tests/composition/test_ready_checkpoint_freshness.py` 实测通过）。
   - 修复双平台 CI（Linux + Windows）、锁定全部依赖版本、落地 `scripts/ci_preflight.py` 与亚秒时间戳复用兼容。
4. **生产并发锁与配置收口（2026-12-28）**
   - 提升 `sqlite_read_timeout_seconds` 至 `30.0s` 并为 `open_owned_read_connection` 显式加装 `PRAGMA busy_timeout`，配合运行期 SQLite WAL 模式消除后台扫描器 `SQLITE_BUSY` 并发冲突。
   - 对齐 4 档旗舰路由配置示例与文档（`MiniMax-M4 -> glm-5.4 -> mimo-v2.6-pro -> deepseek-flash` + DeepSeek Search `$2/day` PAYG 硬顶），清理 `anti_trick_gate_spec` 残余引用并锁定 `docs.yml` / `release.yml` 依赖。

## 后续常态维护

- 持续支撑 `invest-quick-scan` 后台定时扫描与 85 家精研队列复扫，保持四条硬底线与双平台 CI 常绿。
- 若未来需要运行全量三组件 `tests/composition/` 套件，按测试夹具要求提供显式 `STOCKQA_THREE_COMPONENT_ROOT` 隔离环境即可。
