# S6 P3-01-B2 交接（Wave 2：外部搜索与续查 SQL 归仓）

| 项目 | 值 |
| --- | --- |
| 工区 | `C:/Temp/s6a/p3-01-b2-qa`（独立 worktree + 新分支） |
| 候选分支 | `codex/p3-01-b2-qa-ext-sql-20261206` |
| 冻结基线（origin/master） | `d4c29a2181631f67fa323f739271a364e8c11388` |
| 源码冻结 SHA | `02c99bd6da713df02d081fa4e57a64c6f3e06f71` |
| 审查回执提交 SHA | `587ec99e6445aec848860756039b01ab9db0df85` |
| PR | `#34`（ready，非草稿）https://github.com/zhengcb81/StockQAbyLLM/pull/34 |
| `ci.yml`（`workflow_dispatch` 全量离线） | success：https://github.com/zhengcb81/StockQAbyLLM/actions/runs/47729672230 |
| `ci.yml`（`pull_request`） | success：https://github.com/zhengcb81/StockQAbyLLM/actions/runs/47729660393 |
| `installed-wheel.yml`（`workflow_dispatch`） | success：https://github.com/zhengcb81/StockQAbyLLM/actions/runs/47729674822 |
| 卡状态 | 本地施工、门禁、对抗审查与双 workflow 全部完成 |

## 1. 范围与结论

按 Option A 只抽离外部搜索日志与外部续查两个模块的 `AT-07` 字面 SQL：
`src/utils/quick_scan_external_journal.py` 22 处、
`src/utils/quick_scan_external_continuation.py` 13 处，共 35 处，
分别归入新建的 `src/storage/external_search_repo.py`（16 条语句）与
`src/storage/external_continuation_repo.py`（12 条语句）。

上层保留全部业务规则（身份/收据/派发/上下文使用/续查准入），不再持有任何
SQL 字面量、连接对象或 owner 事务缝；写入仍走同一个 owner 事务，
读取仍走同一事务内连接或 owner 的只读快照。

未触碰：`quick_scan_work_store.py` SQL、`question_pack` / `saved_publication` /
`refresh_admission` 系、13 个业务 `ContextVar`、`tools/anti_trick_gate_spec/`
（冻结规范目录 git-clean）。

## 2. Before → After 量化对照

| 指标 | Before (`d4c29a2`) | After (`02c99bd`) | Δ |
| --- | --- | --- | --- |
| `AT-07` 总计 | 72 | 37 | **−35** |
| `quick_scan_external_journal.py` AT-07 | 22 | 0 | −22 |
| `quick_scan_external_continuation.py` AT-07 | 13 | 0 | −13 |
| `AT-06`（延迟导入） | 255 | 255 | 0 |
| `AT-05`（共享 ContextVar） | 13 | 13 | 0 |
| `STORE_SQL_ADAPTERS` 白名单 | 11 | 9 | −2 |
| 扫描源文件清单 | 217 | 219 | +2 |
| 内部导入边 | 915 | 921 | +6 |
| baseline 记录条目 | 171 | 169 | −2 |
| `baseline-diff --old d4c29a2 --new ...` | — | `valid: true, errors: []` | — |

新增文件行数：`external_search_repo.py` 400 行、
`external_continuation_repo.py` 219 行。

## 3. SQL 归仓映射（35 处 → 28 条语句）

日志侧 22 处调用点复用 16 条语句（`operation_row` 4 次、
`use_intent_row` 2 次、`work_item_row` 2 次，其余 13 条各 1 次）。
续查侧 13 处调用点复用 12 条语句（`registration_sha` 2 次，其余各 1 次）。

未新增 SQL 语义：语句文本、表名、`WHERE`、参数顺序、
`fetchone`/迭代语义与行序全部与基线一致；`SELECT * FROM work_item WHERE
work_item_id=?` 两处改为复用既有纯仓储 `src/storage/work_item_repo.py`
的 `find_work_item`（字面量逐字节相同）。
唯一可观测差异：`sealed_rows` 由 `.fetchall()` 改为返回 owner 游标，
调用方在同一事务内一次遍历完成，语义等价，已在模块文档中注明。

付费不变量保持：`reserve_tx → insert_operation → (bind_search) →
insert_dispatch` 仍在同一个 owner 事务内；`consume` 仍是一次性
（`dispatch` 已存在即 `WorkConflictError`）；`record_result` 重放仍按
`input_receipt_sha256` 与 `charge` 双重比对；DDL 侧
`quick_scan_external_dispatch.operation_id`、`quick_scan_external_result.operation_id`
主键与 `quick_scan_budget_attempt.budget_attempt_id` 唯一约束未变。

## 4. Harness 自检门禁

| 门禁 | 结果 |
| --- | --- |
| `RT-01` manifest v2.0.0 | `valid: true`（LF SHA-256 `84568690…cd032e4` 与卡一致） |
| `RT-01` `baseline-diff` | `valid: true, errors: []`（AT-07 净降 35） |
| `RT-01` `scan --strict --no-slack --zero-rule AT-11/13/14` | exit 0，`zero_rule_violations=0`，`unregistered_sources=[]`，`stale_baseline_sources=[]` |
| `RT-01` `test_quick_scan_module_boundaries.py` | 13 passed，`STORE_SQL_ADAPTERS` 11 → 9 |
| `RT-01` `ci-contract` | `valid: true, errors: []` |
| `RT-01` 契约套件 | `tests/contract` 12 passed |
| `RT-02` 18 个 `[project.scripts]` | 13 个模块全部模块级可导入（18/18 命令） |
| `RT-02` 离线全量回归 | unit 4038 passed / 8 skipped；integration+smoke 275 passed / 1 skipped（跳过项均为未配置的可选 IQS 检出） |
| `RT-03` `ruff` / `compileall` | 全 0 error |
| `RT-03` `mypy --platform win32/linux --warn-unused-ignores` | 219 files，0 issue，0 新增 `# type: ignore` |
| `RT-03` `black --check` | 6 个新增/修改文件 unchanged |
| `RT-04` 脱敏/轮转契约 | `test_redaction_compliance` / `test_rollover_durability` 通过 |
| `RT-04` 冷恢复与防重发 | 新增 5 例：单次计费、单次派发、单条准入、重启不重放 |
| `RT-06` 独立只读对抗审查 | Round-1 ACCEPT（0 P0/0 P1，6 P2 + 7 Nit）→ 全部 P2 修复 → Round-2 ACCEPT（0 P0/0 P1/0 P2，5 Nit）；回执 `review` exit 0、`valid: true` |
| `RT-05` 推送 / PR / 双 workflow | 分支已推送 `09fec91`；PR `#34`；`ci.yml` 全量离线 + `installed-wheel.yml` 均 success（见顶部表） |

## 5. 已拦截并修复的问题

1. **本轮最重要的自我回归**：`register()` 重命名循环变量时，把
   “已存在操作是否已封存”的判定从 `budget_attempt_id` 误写成 slot key。
   新增的冷恢复/续查注册用例当场捕获
   （`ValueError: unsealed or unpriced original operation blocks continuation`），
   已修正并复跑通过。
2. **独立审查 P2-2（IR-11 风险）**：我曾为满足类型检查在续查
   `register()` 中加入 `budget is None` 死分支（不可达且新增运行时拒绝点）。
   已回退为原始条件，仅保留 `cast(Any, ...)`（纯类型行为，运行时逐字节等价）。
3. **独立审查 P2-1**：两处 `validate_context` 未透传端口。因续查端口与搜索端口
   不同源，正确做法是由续查 owner 自行解析，已在两处注明该刻意回退。
4. **独立审查 P2-3 / Nit-7**：冷恢复用例改为按属性（`result is None and
   dispatch is not None`）选取记录，去掉易碎下标；移除恒真断言。
5. **独立审查 P2-4**：既有 `assertRaises(Exception)` 收紧为具体规则消息
   `source task has no eligible sealed external uncertainty`。
6. **独立审查 P2-5 / P2-6**：修正 `STORE_SQL_ADAPTERS` 注释与 B-01 文档表述，
   不再声称子进程测试覆盖字面 SQL（该点由独立 AST 测试守护）。
7. **Nit 清理**：`consume` 端口参数补类型、删除未用变量、单例改为
   `_REPOSITORY`、`sealed_rows` 流式语义写入模块文档。
8. **构建事故**：一次 PowerShell 重写给两个新仓储引入了 UTF-8 BOM，
   被边界 AST 测试（`SyntaxError: invalid non-printable character U+FEFF`）
   拦截并已清除；已复核无 BOM。

## 6. 已知环境限制（需接管或知悉）

1. **本机无 GitHub CLI**：`gh` 不存在、环境变量无 `GITHUB_TOKEN`/`GH_TOKEN`，
   因此 PR 与 `workflow_dispatch` 改用仓库已配置的 Git 凭据（`git credential
   manager`，scope `repo, workflow`）直接调用 GitHub REST/GraphQL API 完成；
   未在日志中输出凭据。后续维护仍建议安装 `gh`。
2. **安装态验收在本机不可运行（与本卡无关）**：`tests/integration/
   test_installed_acceptance.py` 的 2 例在 `tools/installed_acceptance/driver.py`
   的 `phase_verify` 处报
   `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xd4`。
   原因是家目录 `C:\Users\郑曾波` 含非 ASCII 字符，子进程 stdout 以本地代码页
   输出后被按 UTF-8 解码。已在**未修改的基线检出**（`d4c29a2`）复现完全相同的
   栈与错误，确认是既有环境缺陷，非本卡回归；远端 `installed-wheel.yml`
   （Linux）已 success，正是该用例的权威环境。
3. 卡中 `POST_AB1_MASTER_SHA` 为占位符，按 `origin/master` 实际 HEAD
   `d4c29a2181631f67fa323f739271a364e8c11388` 解析并作为冻结基线使用。

## 7. 复验入口

- 门禁链（与 `.github/workflows/ci.yml` 同参）：
  `verify-manifest` → `scan --strict --no-slack --zero-rule AT-11/13/14` →
  `ci-contract`。
- 关键用例：
  `tests/unit/test_quick_scan_external_storage_isolation.py`（B-01/B-02）、
  `tests/unit/test_external_bank_cold_recovery.py`（付费冷恢复）、
  `tests/unit/test_quick_scan_module_boundaries.py`（白名单收缩）、
  `tests/unit/test_external_research_continuation.py`（续查准入）。
- 回执校验：
  `python -m tools.anti_trick_gate_spec review docs/plans/s6-p3-01-stockqa/review/p3-01-b2/review_receipt.json --revision 02c99bd6da713df02d081fa4e57a64c6f3e06f71 --root .`

## 8. 卡片条目逐项对照（可核查）

| 卡条目 | 要求 | 证据 | 判定 |
| --- | --- | --- | --- |
| 0 | 独立 worktree + 新分支 | `C:/Temp/s6a/p3-01-b2-qa` / `codex/p3-01-b2-qa-ext-sql-20261206`（`git worktree list`） | ✅ |
| 0 | 冻结基线 = `origin/master` | `d4c29a2`（卡中 `POST_AB1_MASTER_SHA` 为占位符，已按实际 HEAD 解析并记入第 6 节） | ✅ |
| 0 | `tools/anti_trick_gate_spec/` 只读不改 | `git status tools/anti_trick_gate_spec` 为空；manifest LF SHA-256 `84568690…cd032e4` | ✅ |
| 1 | 仅两个模块 35 处 SQL | `AT-07`：journal 22→0、continuation 13→0，其余模块计数不变 | ✅ |
| 1 | 不碰 work_store / question_pack / saved_publication / refresh_admission | `git diff --name-only` 仅 5 个文件；上述模块 `clean` | ✅ |
| 1 | 不动 13 个业务 ContextVar | `AT-05` 13→13 | ✅ |
| 1 | 不做 `>600L` 大拆 | 新仓储 400 / 219 行；未触碰 `>600L` 既有文件拆分 | ✅ |
| 1 | 不新增无理运行时拒绝门禁（IR-11） | 唯一新增分支（`budget is None`）已按审查 P2-2 回退，`cast` 纯类型 | ✅ |
| 2.1 | 22 处日志 SQL 迁移 | `src/storage/external_search_repo.py`（16 条语句） | ✅ |
| 2.1 | 13 处续查 SQL 迁移 | `src/storage/external_continuation_repo.py`（12 条语句） | ✅ |
| 2.1 | 复用 `sqlite_engine.py` | 路径读取：repo → `external_journal_reads` → `sqlite_engine.open_owned_read_snapshot`（运行时同一函数对象，已验证 `is` 为 True）；事务内读取沿用 owner 连接，无需另开引擎 | ✅（间接复用，见备注 A） |
| 2.2 | 白名单永久摘除 2 项 | `STORE_SQL_ADAPTERS` 11→9，两文件已不在集合 | ✅ |
| 2.3 | B-01 新鲜子进程阻断 sqlite3 与 src.storage | 子进程内 `sys.modules` 中 `src.storage*` 共 11 项、**真实模块 0 项**、`sqlite3` 为毒化替身（本轮实测） | ✅（见备注 B） |
| 2.3 | B-02 纯内存非继承 Protocol 替身 | `MemorySearchRepo` / `MemoryContinuationRepo`，`__mro__ == (double, object)` 显式断言 | ✅ |
| 2.3 | 付费银行冷恢复 / 0 重复计费 / 0 重复外呼 | 新增 5 例跨新 store 实例：settled 复用不重复计费、已派发未知拒绝重发且 `consume` 冲突、同 receipt 重放幂等/异 charge 冲突、续查注册幂等（仅 1 条 admission）、已派发槽位重启不二次外呼 | ✅ |
| 2.3 | `stockqa-continuation-bank` 冷读 | 既有 `tests/unit/test_quick_scan_dashboard_owner_ports.py::test_continuation_reads_an_existing_owned_empty_ledger`：CLI 冷读 exit 0、`rows: []`、`API_requests=0`、`database_writes=0`、账本字节不变；另有 `test_quick_scan_refresh_inspect.py` 覆盖 binding snapshot 成功/拒绝 | ✅（见备注 C） |
| 2.4 | `AT-07` 72→37、0 回退、0 slack | `baseline-diff` `valid:true, errors:[]`；契约测试 `slack()` 空 | ✅ |
| 3.RT-01 | manifest / diff / scan / boundaries / ci-contract | 全绿（第 4 节） | ✅ |
| 3.RT-02 | 18 脚本可导入 + 重点回归 | 13 模块/18 命令导入成功；unit 4038 passed / 8 skipped；integration+smoke 275 passed / 1 skipped；`tests/composition` 三个 continuation 文件显式跳过 21 例（需 isolated original101 副本，非失败） | ✅ |
| 3.RT-03 | ruff / compileall / 双平台 mypy | 0 error、0 新增 ignore、219 files | ✅ |
| 3.RT-04 | 脱敏/轮转 + 原子性/只读隔离/防重发 | `tests/contract` 12 passed；只读快照经 `query_only=ON` 与既有 refresh_inspect 用例 | ✅ |
| 3.RT-05 | 推送 + PR + 双 workflow | PR #34；`ci.yml` 全量离线 ubuntu+windows+coverage success；`installed-wheel.yml` ubuntu+windows 双平台 18/18 成功 | ✅ |
| 3.RT-06 | 冻结后独立只读审查 + 回执 | Round-1/Round-2 均 ACCEPT（最终 0 P0/0 P1/0 P2）；`review` exit 0；回执单独提交 `587ec99` | ✅ |
| 3.RT-07 | 完整交接包 | 本文件 + 回执；分支/PR/源码 SHA/回执 SHA/双 Run URL/Before→After/已拦截修复项齐备 | ✅ |

**备注 A（`sqlite_engine` 复用形态）**：续查侧所有语句都在调用方事务内执行，
不需要自建连接；搜索侧的按路径读取经由 `external_journal_reads` 使用
`sqlite_engine.open_owned_read_snapshot` 打开 owner 只读快照。故“复用引擎”
体现为：事务由 owner 提供、快照由引擎提供，新仓储不新开任何连接。

**备注 B（B-01 的“阻断”形态）**：MetaPathFinder 把每个 `src.storage*` 导入
交给惰性替身（属性被调用即抛错），因此**任何真实仓储/连接都不会被加载**；
未声明的存储依赖若被调用会立即失败，字面 SQL/驱动导入另由 AST 用例守护。

**备注 C（银行冷读的证据归属）**：`stockqa-continuation-bank` 为只读投影
（自身返回 `API_requests: 0, database_writes: 0`，`__main__` 注入
`deny_network`）。其冷读成功路径需要一条已持久化的 refresh binding，
因此由既有 `test_continuation_reads_an_existing_owned_empty_ledger`
（空账本成功路径）与 `test_quick_scan_refresh_inspect.py`（含绑定的成功/拒绝
路径）覆盖，二者均在本轮 4038 例全量回归中通过；本轮新增的 5 例负责
“崩溃/未知结果”的计费与外呼不变量。二者合起来覆盖卡中该条。
