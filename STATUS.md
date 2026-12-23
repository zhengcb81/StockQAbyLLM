# StockQAbyLLM 当前状态（PWF）

> 最后更新：2026-12-23
> 归档基线 Tag：`archive/pre-simplification-2026-12-23`（commit `04c9bf8`）
> 本文件与 `AGENTS.md`、`docs/ACTIVE_PLAN.md` 共同构成最小三文件 PWF。

## 同步瘦身与去循环依赖（路线 1）— 已完成

| 指标 | 基线（`04c9bf8`） | 收口后（Wave 3–4） | 变化 |
|---|---:|---:|---:|
| 全仓追踪文件 | `807` | `526` | `-34.8%` |
| 全仓追踪体积 | `14.12 MB` | `7.61 MB` | `-46.1%` |
| 生产代码（`main*.py` + `src/`） | `219` 文件 / `71,079` LOC | `206` 文件 / `64,965` LOC | `-13` 文件 / `-6,114` LOC |
| 外部治理/验收工具（`tools/` + `experiments/`） | `23` 文件 / `9,474` LOC | `0`（已移除） | `-100%` |
| Tarjan 循环依赖 | `1` 组（**23 文件环**） | **`0`** | 清零 |
| 离线测试收集 | — | `3,980` collected, `0` errors | 全部可收集 |

### 提交记录（本地 `master`，未推送）

- Wave 3 (`2b342c7`)：归档基线 Tag `archive/pre-simplification-2026-12-23`；迁移 3 个纯 stdlib 测试辅助至 `tests/support/`；删除 `tools/`（`anti_trick_gate_spec` + `installed_acceptance`）、`pilot_runs/`（3.53 MB）、`experiments/`、`.planning/`、历史 `docs/{implementation,plans,handoff}`、根目录遗留 HTML/JS/报告、4 个一次性脚本，以及退役的 `shared_company` / `company_agent_lab` / `llm_research_client` 等 14 个零调用/退役模块（`-141,130` 行）；建立三文件 PWF。
- Wave 4 (`06b2ee4`)：提取 `src/storage/external_journal_read.py` 消除 `src/storage -> src/utils` 的 2 条逆向依赖边，彻底打破 23 文件存储/工具循环依赖至 **0 环**；清理退役的 `company_agent_public_api`；同步修复 `test_quick_scan_external_context.py` 中 5 处遗留的旧 `$6.00` 外部搜索预留断言（对齐既有提交 `b610f11` 的 `$0.003` 精确预留）。

### 保留与兼容边界（路线 1）

- **`invest-quick-scan`**：完整保留 `main_with_llm.py`、6 个在用 `quick_scan_*_cli`、`$2.00/day` 原子预算与 `work.sqlite` 兼容、以及 `answer_validation.py`（`iqs.answer-validation-api/1.1.0`）对接。
- **离线验收摘要**：
  - `compileall -q main.py main_with_llm.py src`：PASS；Tarjan 循环依赖：`0`。
  - 7 项 CLI 冒烟（`main_with_llm.py` + 6 个 `quick_scan_*_cli`）：**7/7 PASS**。
  - 核心离线测试（`test_quick_scan_external_context`、`test_quick_scan_work_store`、`test_quick_scan_budget`、`test_quick_scan_b3_storage_isolation`、`test_redaction_compliance`、`test_rollover_durability`、`test_upper_layer_isolation_b01_b02`、`test_sqa_g01_g08_dead_gates_and_guardrails`、`test_sqa_g12`、`test_sqa_g13`、`test_strict_json_fields`、`test_unified_flash_external_search_and_gate_cleanup`、`test_s1_p0_provider_and_subprocess_logging`、`test_stockqa_cli`）：**全部通过（0 failed）**。
