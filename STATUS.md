# StockQAbyLLM 当前状态（PWF）

> 最后更新：2026-12-28
> 归档基线 Tag：`archive/pre-simplification-2026-12-23`（commit `04c9bf8`）
> 本文件与 `AGENTS.md`、`docs/ACTIVE_PLAN.md` 共同构成最小三文件 PWF。

## 同步瘦身与去循环依赖（路线 1）— 已完成并同步 `origin/master`

| 指标 | 基线（`04c9bf8`） | 收口后（2026-12-28） | 变化 |
|---|---:|---:|---:|
| 全仓追踪文件 | `807` | `527` | `-34.7%` |
| 全仓追踪体积 | `14.12 MB` | `7.61 MB` | `-46.1%` |
| 生产代码（`main*.py` + `src/`） | `219` 文件 / `71,079` LOC | `206` 文件 / `64,967` LOC | `-13` 文件 / `-6,112` LOC |
| 外部治理/验收工具（`tools/` + `experiments/`） | `23` 文件 / `9,474` LOC | `0`（已移除） | `-100%` |
| Tarjan 循环依赖 | `1` 组（**23 文件环**） | **`0`** | 清零 |
| 离线测试收集 | — | `3,980` collected, `0` errors | 全部可收集 |

### 提交记录（已同步推送至 `origin/master`）

- Wave 3 (`2b342c7`)：归档基线 Tag `archive/pre-simplification-2026-12-23`；迁移 3 个纯 stdlib 测试辅助至 `tests/support/`；删除 `tools/`（`anti_trick_gate_spec` + `installed_acceptance`）、`pilot_runs/`（3.53 MB）、`experiments/`、`.planning/`、历史 `docs/{implementation,plans,handoff}`、根目录遗留 HTML/JS/报告、4 个一次性脚本，以及退役的 `shared_company` / `company_agent_lab` / `llm_research_client` 等 14 个零调用/退役模块（`-141,130` 行）；建立三文件 PWF。
- Wave 4 (`06b2ee4`)：提取 `src/storage/external_journal_read.py` 消除 `src/storage -> src/utils` 的 2 条逆向依赖边，彻底打破 23 文件存储/工具循环依赖至 **0 环**；清理退役的 `company_agent_public_api`；同步修复 `test_quick_scan_external_context.py` 外部搜索预留断言。
- CI 收口与安全/稳定性补丁（2026-12-24 ~ 2026-12-28）：
  - `08317d7`：修复 Ruff、Mypy 与 MkDocs API 文档中的退役模块引用；
  - `ad04034`：在 Mypy 中跳过第三方 `rpds` stub 避免 py310 目标下的 PEP 695 语法错误；
  - `1feb8e4`：修复无法解析 usage 的 429 费用结算、隔离 `_corpus_key`、同步 Wave 3–5 测试与 Windows CI 超时；
  - `e864050`：锁定 CI 依赖版本、移除退役 `installed-wheel.yml` 工作流、新增 `scripts/ci_preflight.py`；
  - `c8aebc1`：消除 `llm_client` 中 Bandit B105 误报并规范 `--exit-zero` 顺序；
  - `aa2b2d4`：在 `successful_scan` 复用校验中同时兼容整秒与亚秒 `cache_valid_until` 精度；
  - 2026-12-28 收口修复：将默认只读 SQLite 超时 `sqlite_read_timeout_seconds` 从 `5.0s` 提升至 `30.0s`（`src/config/settings.py`），并在 `open_owned_read_connection` 中显式设置 `PRAGMA busy_timeout`（`src/storage/sqlite_engine.py`），配合实盘运行库 WAL 模式彻底消除 `SQLITE_BUSY` 并发锁队列；同步对齐 4 档旗舰路由文档（`MiniMax-M4 -> glm-5.4 -> mimo-v2.6-pro -> deepseek-flash` + DeepSeek Search `$2/day` 硬顶）、清理 `anti_trick_gate_spec` 配置残留并钉扎 `docs.yml` / `release.yml` 依赖版本。

### 保留与兼容边界

- **`invest-quick-scan`**：完整保留 `main_with_llm.py`、6 个在用 `quick_scan_*_cli`、`$2.00/day` 原子预算与 `work.sqlite` 兼容、以及 `answer_validation.py`（`iqs.answer-validation-api/1.1.0`）对接。
- **`iqs-company-agent-lab`（冻结只读归档）**：实盘执行链路已退役，仅 `src/utils/quick_scan_saved_publication_inspect.py` 保留惰性可选导入用于历史已保存出版物只读核验。
- **验收摘要（2026-12-28）**：
  - `python -B scripts/ci_preflight.py`（Workflow 路径、Docs API、内部导入、Ruff、Mypy `--platform linux`、CLI 冒烟、`test_check_tool_pins`）：**全部 PASS**；Tarjan 循环依赖：**`0`**。
  - SQLite 并发与时钟精度回归（`test_quick_scan_store_concurrency` + `test_live_wal_refresh_readers` + `test_owner_refresh_clock_precision`）：**20 passed, 0 failed**。
  - 跨仓 `StockWiki` 组合验证：`tests/composition/test_ready_checkpoint_freshness.py` 已在本地具备 `StockWiki` 环境下验证通过。
