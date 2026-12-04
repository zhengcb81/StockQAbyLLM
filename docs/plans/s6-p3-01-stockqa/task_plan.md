# S6 P3-01 StockQA 只读账本边界

## 2026-12-04 定向回归与发布批次

按[总控验证与发布规则](https://github.com/zhengcb81/company-wiki/blob/master/docs/plans/ecosystem-quality-audit-2026-11-27/priority-and-dispatch-20261202.md#模块提交与批次发布)执行。以下为 G8 复盘后的 StockQA 本仓入口。

- **本仓改动与修复。** 首轮从目标分支起步，先用最小公开入口覆盖原失败、正常输入及变动的直接消费者。返修从最近一次实际通过的受测树计算增量，合跑本轮差异、上次失败组和变化的接口接缝。若基线或证据不足，或依赖、夹具、协议、工具链发生变化，扩到实际受影响的范围。相同根因合批修复。 本地用 `python .github/scripts/ci_scope.py test --base <实际已验候选>`，通过重复的 `--target` 或 `python -m pytest -q <用例节点>`补原失败组或直接消费者。费用和恢复改动重点走公开 CLI，选择 `tests/integration/test_quick_scan_cli.py` 和 `tests/unit/test_quick_scan_work_decision_inspection.py` 的相关用例。用原 401 或 429、已付恢复和在余额内可新派发三类情形核对用户可见状态、原工作 ID、发送次数、费用行和 F4 冷读。选题登记、读回或封存协议变化时，加验 IQS 对同一题集和已付原工作的消费。
- **冻结和发布。** 受影响用例及已有关键节点独审通过后，选定最终的受测版本，再触发一次所属仓正式批次。开发提交留在普通分支，专用发布引用只承载冻结候选。失败先汇总各平台现象、按根因修复并定向复验，再决定新的冻结候选。中断后先查原运行号。 用 [CI 手动工作流](../../../.github/workflows/ci.yml)的 `checks_mode=default`，由 `tools.stockqa_release_tests` 跑 Ubuntu 和 Windows 离线矩阵。保留实际运行号、版本、平台、用例及相关对端版本。
- **复用已有结果。** 本仓可信的成功回执可以跨触发事件覆盖同一输入的普通或正式验证。核对实际 checkout 的受测树和变更范围、测试与夹具、锁定依赖、工具链和运行环境、平台、相关对端版本及实跑步骤。PR 的 head SHA 只用于定位，若 CI 实测合并树，须按合并树核对。正式成功结果已覆盖同版普通范围时统一引用，只补真实缺口或正式入口未执行的检查。失败和取消只作诊断。 尤其核对普通、正式入口同一 Python 版本、UTF-8 子进程通信和隔离夹具，避免把环境差异认成同版验证。
- 当前 PR 自动检查仍以目标分支为起点。PR 描述里的 `S6-Tests:` 可补直接消费者节点。纯 PWF 改动只核文档、链接和差异，沿用工作流的轻量检查。自动增量与普通、正式回执自动归并仍待实现，当前按实际验证结果记录复用范围。 [GR-01 正式回执](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/47431173327)

## GR-01 服务端发布已验收

正式主线为 `e74c8890`，发布回执与独审见 [进度](progress.md#2026-12-04--gr-01-服务端正式发布)。原工作与付费归本仓。后续按 IQS、Dashboard 的公开接口切换和独审结果确认可以清除的旧服务端入口。

## GR-01 · IQS 选择与原工作绑定

在已有 StockQA 注册、运行和封存入口增加 `--native-work-selection`，与本仓部署定位及原问卷一起使用。注册按调用选定的题目有序返回工作 ID 或缓存引用，验证题目属于原主体，沿用现有路由与缓存规则。历史决策由本仓账本按原 work ID、decision ID 读取，只能作用于对应题目与实际目标。

运行、恢复和封存用等长唯一的题目 ID、原工作 ID 列表一一对应。每条记录仍由原主体、题义、来源和代际绑定验证。已付结果读原账，新增发送才由实际派发者判断额度。

该候选与 429 原拒绝投影同批通过独审及正式双平台验收，随 StockQA PR #25 发布。下游仍按 IQS 再 Dashboard 的顺序切换。

## 2026-12-04 · GR-01 发布批次

将 PR #25 最后三项失败按两个根因收为一批。确定性 HTTP 拒绝正常留存和上报，只有重发或切备用供应商前才读取原物理请求费用状态。已付共享恢复先由部署定位打开原工作账本，复用已登记输入和原结果，不提前读取旧准入上下文。StockQA 发布后才切 IQS。IQS 切换须用公开接口精确绑定所选问题及原工作 ID，含部分缓存命中；保持另外一份在途历史审批兼容工作区。

本批验收分定向回归、同版独审及一次正式双平台全量。验证记录见 [本仓进度](progress.md)。

## 2026-12-03 · SQA-G11 费用与原作业恢复

预算作业由 StockQA 的 SQLite 账本独占。真实入口复现的一笔未知费用过去会阻断其他公司；修复后按已支出、原单占款和仍然活跃的并发槽位计算。原单恢复使用已有工作号、独立任务或已提供的执行号。重复打开同一单据不可获得第二个发送许可，另一次分析可以使用相同提示。已做的模型预算改动是整组候选。下一阶段在同一份验收矩阵中处理模型、原生搜索、预付搜索和 MCP，合流后才给 SQA-G11 整项记完成。独审和双平台发布进度见 [进度](progress.md)。

## SQA-G13 检索语言子项

已验收并入 `master@6c8280764`。P3-01 其余范围及 G13 其它表示、摘要和预算条目继续按所属任务推进。[SQA-G13 检索语言交接](review/p3-r01/sqa-g13-locale/handoff.md)

## 2026-12-02 当前验收范围

P3-01E（B-03，洁净安装和公开命令业务验收）已随 [PR #23](https://github.com/zhengcb81/StockQAbyLLM/pull/23) 合入 master。它接续已合入的 [PR #22](https://github.com/zhengcb81/StockQAbyLLM/pull/22)。本仓以[进度中的发布记录](progress.md)为验收入口。

P3-01E 已关闭。P3-01 其余 SQLite 读写归属、运行依赖及 S6 门禁治理按各自父卡追踪，安装验收不替代这些检查。下文按实施顺序保留早期基线和设计。

P3-R01 / SQA-G13 子项（外部检索的语言标签）已完成并交接：[review/p3-r01/sqa-g13-locale/handoff.md](review/p3-r01/sqa-g13-locale/handoff.md)（分支 codex/s6-p3-r01-stockqa-remediation，最终源码 83ae8e3）。父项其余 G13 子项继续 OPEN。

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

## 后续实施

1. 从已发布 b66f3eff 的隔离工作树继续。先用原生 SQLite 证明预算配置、费用预留和原支付结算的一致性，再把交易归属收进存储 owner；书面协议和数据库版本沿用。
2. 分离只读和写入 SQLite 引擎与各领域数据仓，逐项把 SQL 调用迁回 owner。用已发布工作项、冻结问组、重启和真实竞争锁验证。
3. 消除重复模块协议、值别名、运行期循环和隐式上下文。保留已安装包的真实公开入口。合格后独审与发布。

本轮在 C:/Temp/s6a/qa31。主页内容过滤分支及未提交文件继续独立。

## Runtime authority and installation checkpoint

The isolated start is b66f3eff and the first architecture candidate is 478bfeff. The second candidate binds a paid dispatch to its active lease and makes runtime and owner refresh sessions instance-owned. It makes the existing entrypoints installable with their runtime schema.

1. Preserve paid history, prevent cross-lease reuse, and reject forged handles through actual SQLite, owner ingress and runner tests.
2. Build a wheel and run its registered commands from an empty working directory. The offline checkpoint supplies third-party packages from the host. Full independence requires a fresh install resolving the declared dependencies in an isolated environment and a representative installed end-to-end execution.
3. Continue the actual QuickScanWorkStore and llm_runner decomposition. Move SQL, transaction lifecycle and immutable record writes into domain repositories. Let the application dispatch with explicit role context and frozen route identity. Preserve checkpoint, paid recovery and public command contracts.
4. Remove remaining cross-layer raw SQL routes and close the actual runtime dependency cycles. Run the parent M10 gates from the final source candidate on Windows and Linux. Obtain independent review of the final scope before requesting release.

## Delivery transaction checkpoint

The original delivery dispatch, confirmed-not-sent transition, immutable ACK and event append now use the dedicated SQLite delivery owner. The related work-item status and event update stay in that transaction. Read-only closure uses the original ledger and can replay delivery events without taking a writer capability.

Remaining work includes immutable runner route construction, native owner ports for the remaining journals, removal of raw cross-area connections, settings and diagnostics completion, and final architecture CI and native E2E. Existing historical schemas and external protocols are preserved.

## Dispatch input ownership checkpoint

Ordered routes are recreated from explicit owner, ledger, run, scope and immutable input authority. Recovery-only dispatch can carry its existing quota and route references without installing a new budget. The larger carrier and runner split remains open.

Use the current S6 scanner as a ratchet during subsequent domain extraction. Shrink the WorkStore and runner by moving actual code and state to owner packages. The final checkpoint still requires zero runtime cycles or bypasses and the remaining M10 package, logs and real cross-owner acceptance.

## Original intent recovery checkpoint

The intent use case consumes the native read and write owner rather than opening a ledger connection. The read port returns validated original single-work or packed response evidence. Table ownership stays with the original ledger. Continue extracting the remaining journal SQL and reduce the large coordinator as planned.

## Committed work archive checkpoint

Read-only run items, delivery catalog, answer and original transmit projections now form a committed archive repository. Compatibility methods use its single real read capability. A separate owner still performs actual writes and migrations. Next extract the ordered migration transaction and compatibility catalog, then continue the remaining paid journals and runner boundaries.

## Ordered native migration checkpoint

The SQLite owner runs one version-ordered migration plan and publishes the result inside the same transaction. Early DDL and schema identifiers remain with that owner. The current module continues to supply the existing historical validation and extension catalog while the remaining journal owners are extracted.

Next split working lifecycle and owner-refresh capabilities by their real consumers. Keep original owner authority and narrow the checks to the operation at hand. Use native C06, workload and recovery regressions before widening the integration set.

## Consumer capabilities checkpoint

The original company inputs, route coordinator and question engine now consume their own contracts. Existing clients can still use the aggregate compatibility contract. Continue applying the same design to the refresh session's owner-specific registration, dispatch, source and recovery responsibilities.

## Original input capability checkpoint

Prompt and company-contract callers consume the original owner's read-only identity, input references and frozen semantic resources. The compatibility facade delegates to the same role. The next boundary is live transport and paid continuation authority. Move the actual bound reservation scope into its transaction and keep cold recovery independent of send permission.

## Routing authority checkpoint

Original route and budget assertions are owned by a dedicated capability. The role reads the two fields used by the existing route fingerprint. Continue extracting the original recovery and live send capabilities. Keep old compatibility methods until the corresponding consumers use their explicit roles.

## Original recovery checkpoint

Original paid checkpoint recovery has its own capability. Its callers consume the original owner and its registered scope without requesting a route, starting work, or reading the whole bundle. The aggregate public compatibility interface keeps the same supported operations.

The standalone static scanner now measures a 13-method largest individual port. Runtime cycle removal, the remaining journal boundaries, atomic published outputs, diagnostics and the combined release proof are still open.

## Durable report publication checkpoint

The engine, run and scope reports, configured LLM policy and native feedback records share the same atomic file primitive. Each output keeps its established JSON structure and newline rule. Continue resolving the remaining async runtime ownership, oversized coordinators and cross-layer journals before the exact full release proof.

## Synchronous async-runner checkpoint

The async provider's two sync endpoints and the async batch strategy use the same owned runtime bridge. Active async callers use the existing awaitable interfaces. Continue extracting the single-company preflight, provider alignment and result publication from its long coordinator while keeping the native acceptance paths.

## Provider composition checkpoint

The single-company coordinator delegates model config, original route and budget policy composition to its own module. Setup returns the established provider plan and retained recovery routes. Continue splitting input preparation and report publication through their actual contracts.

## Single-company command boundaries

Questionnaire preparation, bound external search policy and result publication have their own implementations and tests. The actual company coordinator now delegates file and report processing and operates within the individual function size target.

Continue the work ledger owners, remaining cross-layer SQL and runtime dependency cycles, original host composition and release. Reuse the final isolated current-source scanner and original owner PWF when checking acceptance.

## Logical work state ownership

Logical work creation, refresh attachment, native leases and pending cancellation now execute through the dedicated work-item repository. WorkStore retains the released operations and shares its real transaction with refresh group claim. The lower claim helper requires that transaction before recording any state change.

Continue dependency direction at the original refresh admission input boundary, where reading identity still imports the company runner. The broader storage split, exact release proof and cycle removal remain open.

## Detached identity and native task dependency direction

The original refresh admission consumes the frozen identity bytes directly through the same native reader as the company CLI. The versioned task API binds to its task factory, which receives StockQA's actual context contract and uses the independent peer API connector.

Continue with cold result-evidence projection currently importing the transport execution module. Preserve the legacy live result path through its existing caller adapter. The remaining runtime cycle, storage split, complete release verification and final M10 exit stay open.

## Cold original evidence and main entry

The core projects result evidence through the actual original read port without importing transport execution. The live transport still resolves its admitted work before calling the shared projection. The native read-only ledger can verify the original attempt and external-use proof within one snapshot.

The main company preflight now imports the canonical Question model from its newly independent core boundary. Continue with the remaining dependency from read-only quote policy to the full registration service and the remaining M10 release conditions.

## Native deployment read boundaries

Permissions-only quotes, registration, consent and recovery use the same immutable input bytes and native JSON decoder without importing the registration or live-session implementation. Keep the existing boundary and error types. Continue from the remaining SQLite work ledger, native budget read and raw journal owners. The exact combined deployment verification remains separate.

## One physical schema source

The native migration plan is the single descriptor for writer upgrades and historical expected layout. Verify existing database objects against the cached native layout and continue the scoped historical record audits. The remaining implementation work is the direct runtime dependency from journal parsers to the application facade, domain ownership of the remaining queries and writers, and exact installed/host acceptance.

## Canonical journal dependencies

Keep journal semantics on their native attempt repository and the shared value contracts. Source eligibility and its time/perimeter conditions are independent of paid acquisition. Continue extracting the context reconstruction read port and the remaining journal data ownership from the shared application layer. The exact hosted matrix remains open.

## Original external context and paid wire ownership

Reconstruct saved external evidence through its three read operations and validate the original lease in the storage owner. The paid route retains the existing span, case and money rules and supplies its own command callbacks. Keep receipt fields and validation together in the wire contract.

Continue with the original known-result and owner-refresh journal cycle. Separate the durable read algorithms from the application store and preserve their old shared transaction. The remaining application SCC, direct SQL exceptions, complete deployment matrix and signed exit remain open.

## Verify the original decision in one native read

The read side validates the original decision record, its actual paid final attempt, bound source context and any compact checkpoint in the same SQLite snapshot. The separately versioned research checkpoint keeps its original publication verifier. Preserve recent and legacy records, publication and retry semantics.

Next, build the real read-only inspector from a standalone native schema verifier and narrower budget, archive and checkpoint roles. Keep schema migration inputs and live write policy independent. The existing 22-member dependency cycle and direct SQL exceptions still precede final installed and independent M10 acceptance.

## Native budget read ownership

Budget reads now consume an already borrowed original SQLite snapshot or open the read snapshot within their owning query. They retain the existing registered legacy schema validator and do not need the active writer instance. Continue to separate the read verifier and immutable migration declarations from the application facade before extracting all remaining journal roles and checking the exact combined deployment.

## Detached physical migration lifecycle

The native migration program owns the exact fresh layout and ordered historical upgrades. The original writer invokes that program with its existing record audit. Stable read snapshots verify physical SQLite layout through the same program without loading application journals.

Remaining P3-01 implementation starts at deep record verification and the read inspector's dependency on WorkStore query implementation. Keep the original audit order, attempt and cash semantics and checkpoint dialects. After that, continue removing application SQL and import cycles and satisfy the M10 full release matrix.

## Native paid research archive

Keep settled visible evidence and recovery projection under the original SQLite owner. The existing writer supplies one native transaction and its clock. Storage binds output to the original attempt, receipt and recorded accounting. Cold readers validate both projection kinds on the same original read snapshot. The provider and storage share only visible-output value and JSON decoding contracts.

Next, split research-session registration, exact turn-chain validation and the original attempt read from the ambient session coordinator. Authenticate the actual owner once, persist through a narrow native command, and read existing turns from original storage with no provider path. Keep lease and fee history exact across legacy and current entry points. Remaining owner cycles, source boundaries and installed M10 validation still apply.

## Native read inspection without the provider runtime

Freeze the original C06 execution CLI with a persisted ledger, original attempt and sealed observation. Prove a cold process can reopen that observation with the whole provider package blocked. Use the same visible-answer codec from its existing interface owner. Retain the original attempt, source file, SQLite hashes and exposed statuses.

The direct read dependency on the write-facade module remains open. Move the durable journal readers and deep verification through independent ownership before switching the whole inspector. Then repeat the process with both provider and writer blocked and pass the original source ratchet without allowances.

## Native C06 observation selection and rebinding

- [x] Use the original public execution-inspection CLI and the owned historical SQLite fixture to reproduce a blocked delivery writer import.
- [x] Move the original observation rebuild to the native read repository. Sealing and cold read share the validator and value codecs, with the transaction retained by each owner.
- [x] Pass exact Windows and existing source checks in the isolated worktree.
- [ ] Obtain independent ROOT review and native CI on this candidate.
- [ ] Extract the remaining deep audit and query-base dependency before claiming the whole inspector can run with the WorkStore module blocked.


## Native C06 cold read without WorkStore

- [x] Add an isolated process regression for the existing C06 command and original SQLite receipt. Block WorkStore, provider and delivery-writer imports, reject any writer construction, and permit only read-only opens of the original database.
- [x] Move deep ledger audit, checkpoint reads and archived research checkpoint proof to storage. The read side uses the existing evidence protocol and the writer uses the same check order and physical schema.
- [x] Separate the persisted research-intent codec from the write binding and the refresh admission value contract from the writing batch. Use fresh native cold read and original regression tests to check the common root.
- [ ] ROOT independent review and matching Windows/Linux hosted CI. General refresh and work-decision inspectors still use the legacy query facade. Two old dependency components and the remaining M10 installation and source-size work stay open.

## Native work-decision history

- [x] Freeze a settled historical attempt and recorded logical resolution with the existing writer. Reproduce failure when the actual read entry cannot load legacy refresh or WorkStore modules.
- [x] Route known-response resolution and retry lookups through one native read snapshot, sharing the original receipt, checkpoint, budget and lease validators. Preserve existing callers and response protocols.
- [x] Verify historical fee and subject receipt remain unchanged after cold read. Compare the unchanged source scanner with the base inventory.
- [ ] ROOT review and hosted comparison on this candidate. General refresh, the owner-control projection and saved research publication still use the legacy read facade. P3-01 and the full M10 exit remain open.

## Shared native refresh and owner-control inspection

- [x] Freeze a settled original attempt, checkpoint and controlled retry in an isolated native ledger. Run the original refresh and owner-controls entries with the writer and provider disabled.
- [x] Give shared work-history queries and read-only ledger transactions a native ownership boundary. Retain both original published entry points and the writer's native transaction behavior.
- [x] Move the original refresh policy, decision, exposure and continuation allocation queries to storage. Keep legitimate policy, identity, budget and evidence refusals, and the exact known and uncertain fee states.
- [ ] ROOT independent review and dual-platform CI on the frozen candidate. The remaining 8-member and 6-member dependencies and full M10 installed validation stay open.

## Retained and saved native research proofs

- [x] Reproduce legacy sender dependency on both original v24 archive copies before changing code. Verify the public retained-work operation and the actual saved-research decision CLI with provider, send, write and network paths unavailable.
- [x] Verify original intent, work membership, native receipt, provided context and stored output in one native read snapshot. Preserve the sender's existing duplicate-send protection through the same read capability.
- [x] Resolve original visible output from the schema that was actually written. Preserve v23–v25 reads and current recovery-table verification without migrating or rewriting the archive. Preserve unknown accounting state.
- [ ] Independent review and exact hosted CI. The residual 8-member and 6-member components and full installed M10 exit stay open.

## Native delivery preparation and publisher separation

- [x] Reproduce normal C06 dispatch depending on the unrelated saved-publication workflow even with no saved publisher or fresh provider.
- [x] Let the storage owner prepare, block, revise and address an immutable package. Preserve the facade and original transactions, frozen provenance, ACK and budget behavior.
- [x] Make both workflows consume one complete package builder on a read evidence port. Validate native checkpoint publisher grants without loading publication composition.
- [x] Pass native hard-stop and same-ACK recovery, old-head rejection, paid saved-publication and grant revocation, and the unchanged source ratchet.
- [ ] Independent review and exact hosted CI. Two remaining six-member native workflow cycles and installed M10 validation are tracked independently.

## Original research turns and continuation budget ownership

- [x] The original native reservation owns the session registration, turn sequence and intent check in one transaction. The send facade consumes the current work or pack scope as a value. The same historical public interfaces remain available.
- [x] V14 and V15 share the same canonical values and owned SQLite queries. The existing approved refresh scope remains a single request capability for the send and original-budget transaction. Persisted confirmation, member binding, provider and route checks remain authoritative.
- [x] Reproduce a duplicate registered turn in a cold process, verify that the original physical response remains usable, and retain the exact native attempt and charge. Verify both actual v24 archives under read-only SQLite with all network and sender paths blocked.
- [ ] ROOT independently reviews this candidate and compares it with hosted canonical product jobs. One distinct six-member journal component remains. Start there with the transaction relay between subject and provided context, followed by pack read and work-control ownership. Complete the remaining P3-01 and M10 invariants under the existing full test matrix.

## Native journal reconciliation and measured M10 exit

- [x] Cover the existing inspection CLI with a completed original paid pack, physical receipt and prior resolution; prove no write-side journal imports are required. The rejected altered proof must be recoverable through the public F4 intake and reconciliation.
- [x] Keep all verification on the original transaction, including the strictly older-generation check on recursive owner control, the pack/subject joins and the known-vs-unpriced accounting classification. Move pure value definitions and frozen-record queries out of the writes.
- [x] Measure the original production graph with no rule or scope change. Finish the native journal family and remove obsolete budget/provided-context SQL exceptions.
- [ ] Review this exact source independently and use the existing Windows/Linux hosted run. Then continue the remaining M10 boundaries below; a zero SCC count only completes the dependency-cycle item.

| M10 target | Measured at native journal reconciliation | Evidence or remaining action |
| --- | --- | --- |
| Production import cycles | 0 SCC, from 1 six-member component on 3154dbc | Source ratchet unchanged. Keep the native reconciliation cold regression and compare the exact hosted revision. |
| Native read/write boundary | Read-only composition uses the SQLite engine without inheriting a writer. Targeted exception inventory is 14, down from 16 on 3154dbc. The unchanged scanner still finds 199 AT-07 SQL instances outside its declared owners. | Move remaining writer transaction seams and checks to real storage owners, then remove each verified exception. Whole SQL isolation remains open. |
| Imports, aliases and private scope | 308 deferred imports, 51 AT-02 alias/export findings. The existing test rejects private WorkStore/ReadOnlyWorkView access. | AT-02 does not measure all cross-module private attributes. Recheck the original private-access inventory and finish caller/runtime ownership before claiming zero. The shared-company loading path still uses a path insertion. |
| Request-local ownership | 14 AT-05 context or weak-registry findings, unchanged in this slice. Public Protocol width is 13 against a maximum of 15. | Replace execution-authority ambient state with owned request capabilities, keeping exact native replay and fee invariants. Do not reclassify global findings. |
| Module size and settings | WorkStore 2,978 LOC, runner 3,475, client 1,946. Largest file remains 3,475 against 600; scoped settings exist. | Split native writes and the runner/transport into cohesive owners. Explicitly finish provider defaults and remaining runtime path/limit ownership. |
| Logs and F4 cold replay | Public cold inspection succeeds with writers disabled; the wrong receipt hash becomes a recoverable F4 failure. | Do not infer 15-of-15 CLI log coverage from one repaired path. Exercise original startup and business failures for the remaining registered entries, including installed native code. |
| Packaging and canonical CI | 15 product commands and 3 tooling commands declared. Earlier wheel installed with host third-party packages and all 18 help commands worked. Canonical Windows/Linux full offline workflow exists. | Run exact-revision installed native reconciliation with independently resolved declared dependencies. Keep full M10/B-01/B-02/B-03 and independent review open pending their actual evidence. |

## B15 public lookup of original external search operations

- [x] Reproduce the missing owner query using IQS-style operation IDs and the real StockQA local execution ledger. Route the query through the installed execution inspection command and a single native read-only snapshot.
- [x] At the public boundary preserve each first-seen ID and its presence in the original owner ledger. Keep an unavailable ledger diagnosable through machine output and F4. Reuse the existing SQLite engine and original receipt lifecycle.
- [ ] ROOT reviews and integrates this public operation with IQS. The new StockQA endpoint is scoped to actual external operation IDs. The distinct external context-use IDs and full original-execution inspection follow their existing owner contracts.

## Native owner decision write transaction

- [x] Reproduce a blocked native lock from an independent SQLite process during both original resolution and retry authorization.
- [x] Collect the original request in a read-only snapshot. Close that snapshot before the configured owner callback. Use a fresh writer transaction to rederive the exact request and preserve original lease, decision, budget, event and accounting semantics. A matching competing write is reused. A competing payload for the same idempotency key remains a conflict.
- [x] Declare decision write SQL in the actual storage owner. Preserve the existing public WorkStore and compatibility exports.
- [ ] ROOT independently reviews this exact candidate and matches hosted validation. The latest source comparison reduces raw connection exceptions to 13, AT-07 findings to 196 and deferred imports to 305. Other open M10 items remain in the measured table above.

## Native owner and subject send admission

- [x] Use the existing single and question-pack writer APIs in a cold process with the two legacy journal modules and the provider disabled.
- [x] Keep subject receipt verification, owner binding and pre-send checks in native storage using the existing transaction. Restore the original receipt before permitting send intent. Request and receipt identities remain stable.
- [ ] ROOT independently reviews, combines the separate PR 13 test correction, then matches the hosted runs on the combined head. Native pack write scope and remaining M10 source, packaging and logging items stay open.

## P3-01 latest measured boundary

Published `e596620aef37b4efebb14482a4214235dfa2ed62` includes the reviewed terminal/checkpoint, provider-health and single-company orchestration releases. P3-01D has completed hosted validation. The prepaid quota source `174fa7c35a7aba5a39085f803ae3080d415974e1` is the MCP candidate base. [Prepaid quota evidence](review-prepaid-quota-ownership.md) and [MCP stage ownership](review-mcp-stage-owner.md) capture the native regressions, independent review and bounded test groups.

| M10 item | Latest measured candidate | Remaining |
| --- | --- | --- |
| Dependency cycles | 0 runtime SCC. | Keep the existing scan in the hosted suite. |
| Native storage | AT-07 144 → 121 → 101. Raw SQL adapter exceptions 13 → 12 → 11. | Assign the external operation/use (24), continuation (13), feedback observation (10), question-pack (10) and saved publication (10) to their native owners, then inspect the remaining sites. |
| Runtime imports and interfaces | 268 deferred imports, 48 alias/export findings, 14 context/registry findings, 3 contamination findings. | Continue retiring shared mutable authority and internal import paths. |
| Module size | Single-company orchestration has a 307-line entry after formatting. | Remaining large runtime and ledger modules still exceed the published size objectives. |
| Original read/replay and installed validation | Targeted native quota, MCP, history and repeat-send checks passed. | P3-01E installed proof remains with the separate owner. Complete the full installed entry and failure-replay matrix before declaring P3-01 complete. |

The remaining closing work starts with external operation/use and continuation ownership. Feedback and native pack/publication can proceed on their own paths after defining ownership of shared callers. Recheck the legacy MCP metadata-size policy in the gate inventory. Exact independent B-01, B-02 and B-03, hosted CI and a released-owner cold composition close the card; the installed validation stays with P3-01E.

### GR-01 服务端交付范围

- [x] 原账本事务统一处理真实费用、可用槽位、费率归属与同一物理请求恢复。
- [x] 普通、打包、共享、原任务恢复与封存使用已部署输入和已登记的物理工作；旧首次登记与既有登记状态读取保留至 Stage 2 消费者切换后一起删除。
- [x] 以真实归档和隔离供应商传输验收；原始失败与修复后复验分别记入本仓进度。
- [ ] 总控完成服务端合流、托管 CI 和发布后暂停。消费者迁移留在下一阶段。
