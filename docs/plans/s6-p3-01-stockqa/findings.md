# S6 P3-01 StockQA 所属读边界发现

## 2026-12-04 · IQS 选择与原工作绑定

- 下游在同一原问卷中选择某主体的一部分题目。原 manifest 入口默认读整问卷，无法代表这个用户选择。StockQA 直接消费显式题目坐标、所属范围和可选路由与缓存时钟，通过原问卷完成验真。
- 混合缓存命中的响应在原接口返回 `work_item_id` 或 `reference`（原 `observation_id` 和 `payload_sha256`）。IQS 冻结仅需执行的题目和对应的原工作 ID。运行和封存以已登记工作为准，不再从同题最新工作猜测。
- 原工作决策继续由公开账本读入口按精确 ID 恢复。保留真实下一次派发约束和模型归属，未引入跨仓许可流程。

## 2026-12-03 · 历史账本可以影响哪些新作业

**服务端第一阶段的真实输入与结果**

| 调用面 | 可复现的观察 | 下一阶段的设计责任 |
| --- | --- | --- |
| 模型请求、单工作项与预算直连 | 一笔结算未知时，另一公司仍有真实余额；同一个已发请求重启后不能获得第二张许可。故意让 SDK 对不同输入返回同一标识，原先用纯标识判重会误挡第二次合法执行。 | 用现有工作项或已有执行及其实际输入确定原单；现金与并发由账本分别结算。历史 v27 的冷读与 v28 后原进程写回旧上限一起验收。 |
| 原生搜索 | 在临时库对同一公司开 IQS_05、IQS_06 两道题。Brave 给第一题返回结果，费用待核。冷启动查另一题的新查询同样得到 `external_search_unresolved`。此时只用了 1/10 次、占款 1/25 美元、在途 0。 | 查回已得材料、重试同一笔付费调用、新题开始新的调用分别由原有检索与账本入口负责。按单操作约束重派。 |
| 预付搜索与 MCP 控制阶段 | 第一题的 initialize 已发、结果未知。重复原阶段及未就绪的原后续应受约束，但第二题的新 initialize 和搜索也报 `mcp_control_unresolved`。当时额度已用/占用均为 0，上限 2,400,000。完整序列的对照为 4 次、实扣 1,200,000 预付额度、现金待核、冷读 0 次新发送。 | 协议依赖看同一序列与父回执，账户余额看对应账户，历史未知费用仍留在原单。搜索及阶段共用一次付费准入判断。 |
| 已证明成本高于预留的计价路线 | 代码查看发现现有范围仅按公司与预算版本，是否会误挡不同路线或漏挡同路线另一公司仍待运行验证。 | 先查清费用推断属于哪条路线、账户与费率版本，再统一决定能否发下一笔。 |

用本仓 `tests/unit/test_quick_scan_external_context.py` 的 `test_unpriced_search_success_retains_reservation_and_requires_reconciliation` 构造原单，保持同一 entity/scope，加入另一 question 和新查询后冷开同一 SQLite。MCP 入口复用 `tests/unit/test_prepaid_search_quota.py` 中的 `test_unknown_control_never_receives_quota_proof_or_replays` 和 `test_complete_protocol_and_search_use_quota_without_fabricated_cash`；比较同序列、另一题新序列和完成后回读。三个入口统一比对原单、请求数、在途数、现金及预付余额，不按文案或错误码单独建修复。


1. 三种未定价状态共用全局阻断计数。现由同一金额计算服务供准入与只读查询使用，保留原单的占款、请求数和实际仍在使用的并发槽。已经证实进程终止的占款继续留账、槽位可用。
2. 把连接客户端传入的预算当作新的配置，旧进程可恢复旧上限。现在打开作业只读取有效预算；显式改变预算在原 SQLite 事务中推进修订。已连接的旧写入者不能覆盖真实限制，有意调整回原配置仍可执行。v27 历史数据可直接只读打开，迁移保留原收费收据。老二进制本身可能不能冷开升级后的库，组合消费者应通过当前 owner 公开接口访问。
3. 原生预算传输原来在每次调用重新产生 dispatch，已携带相同执行号也可能获得第二张许可。预算 owner 绑定已有执行号，未知的同一独立任务也只检查该任务自己的未决尝试。输入文字相同的不同执行仍可运行；调用者在缺少任何稳定工作或执行身份时，不能靠猜测文本认定它是同一收费请求。

## 检索语言根因

之前将标签大小写和有限缓冲区的最低要求当成检索许可，也误把供应商字段当成通用地区值。现有动作仅共享结构解析，把 Brave 的已公开能力留在适配器，账本保留实际冻结值和已付动作。[SQA-G13 检索语言交接](review/p3-r01/sqa-g13-locale/handoff.md)

## 2026-12-02 安装验收的四个根因

- 冻结的 Git 源码和当前工作区混用，会把未提交的命令清单或夹具记到旧的源码版本。验收从同一份 Git 归档读取命令、依赖声明和业务夹具。
- 解压文件名不能证明已安装包的来源。含点发行名曾让两平台同时误拒。以 pip 实际安装报告中的源文件、版本和归档 SHA 核对独立 wheelhouse；安装态安全扫描通过本环境的 pip-audit 和已声明的 security extra 工作。
- 先断言成功再复制收据使故障最需要的回执失落。现在先持久保存已有回执和真实子进程上下文，再传播原退出或超时；临时资源按实际归属清理，供复验的结果保留。
- POSIX 直接启动同一个受隔离解释器运行模块时，被测试守卫误判成 shell。依赖真实进程的隔离环境能否继承判定，受控子进程可继续，主动清掉隔离的子进程仍被拒绝。

- 写类继承加属性黑名单让已公开的 get_question_pack 实际进入写事务后报 AttributeError。冻结问组在有真正写锁时仍应按原顺序读取。
- 借用连接原有只读范围允许 COMMIT、ROLLBACK、END。临时 SQLite 的三项故障均可改变原写事务，原因是 query_only 禁止 DML 而允许事务控制。
- 独立快照通过 mode=ro、query_only 与同一读事务观察 SQLite 原库及 WAL。借用原事务可看到未提交行，接口仅有只读能力并且不转移生命周期。验证和值读取复用原持久化代码。
- 状态、余额、费用、收据、来源和过去原号恢复继续由原 owner 定义。只读仓库和引擎没有建立第二个 SQLite、余额或许可状态机。
- 仓库活跃的内容过滤分支及其根目录 PWF 与本卡隔离。逐步拆分其余工作存储、日志与业务适配器还在父计划。
- 二次独审发现持有借用端口的程序仍能拿到原 SQLite 句柄，子视图可越过已经关闭的父借用，光标可在权限结束后读取。引擎改为持有父只读能力并派生受约束子借用。光标读取、迭代和状态查询共同检查能力寿命。子借用不能恢复或结束原写连接事务。

## 预算、冷读和封存边界

- 独立预留先提交策略、再预留费用。原生 SQLite trace 拿到两组 BEGIN/COMMIT。第二步拒绝未知路线后，原库字节改变，旧支付记录虽存在，其预算策略却意外更新。修复后配置与预留同事务，原账本及冷读结算保持原样。
- 已验证研究 checkpoint 的封存需要先读取一条都在 checkpoint 里的发布记录，原入口却从应用层借写连接。应用现在消费原公开 checkpoint，写入 owner 对实际事务状态继续核实。
- 旧 C06 冷读装配器接触 SQL 连接与存储验证。新入口只读一个带原证的快照，核对请求身份及报告摘要。实际原始 C06 数据、故障、原文件哈希、Windows 原生 CLI 仍由既有回归验证。
- 模型身份合同原处于 eager provider 包，原生账本导入该合同会提前打开上层 provider 并扎进旧环。将实际合同置于纯接口层。旧导入名沿用，生产调用使用纯合同。预算事务和不可变模型响应分开，费用 owner 通过三个明确依赖使用现有原籍绑定、保留额和风险预留规则。

## Native runtime ownership

- A weak registry held values that retained their keys through bound refresh callbacks. The owner and research runtime remained alive after the callers dropped them. The real owners now hold their own sealed state. Owner-specific, expired and forged handles are exercised in the native tests.
- The old shared reservation flag was inherited by every nested call. An actual second SQLite lease entered the runner and inherited authority from the first paid lease. The paid-use mode now travels with the exact active work binding. The durable payment and lease evidence stays in the store.
- Diagnostic codes originally depended on the declaring module name of BudgetAdmissionError. Moving the canonical type removed otherwise valid rejection diagnostics. Logging now uses the canonical exception type. Updated query and historical tests exercise the actual native repositories and keep the original assertions.
- The default setuptools src-layout heuristic packed core as a top-level module, though the official programs import src.core. It installed no StockQA commands. The wheel now explicitly packages the actual import surfaces, command adapters and schema. Existing checkout commands still work.

## Delivery cold replay and dispatch

- The original Store read facade accepted a writer opener for all inherited queries. Delivery event replay reached the writer engine and had no corresponding ReadOnlyWorkView operation. The shared native SQLite opener now uses mode=ro and query_only, retains committed WAL state, and returns delivery events from a single ordered SELECT.
- C06 send transitions, ACK and work state originally shared the large work-store class. The delivery dispatch repository now owns actual SQL transitions and calls the work-item repository in the same transaction for terminal settlement. The original consumer binding, byte and hash validation, idempotency, stale state refusal and retry rules stay in place.
- Public v1 compatibility names are retained where declared. The internal owner refresh journal uses the lower-level storage read contract directly. No scanner exemptions or unrelated permission rules were added.

## Route input ownership

- Mutating a caller's original nested document after the lifecycle accepted it changed the current dispatch view. This caused an unrelated owner hash comparison to reject the original case. The lifecycle now takes its own value snapshot of caller-owned settings, identity, scopes and evidence reference DTOs.
- Fallback reused a shallow clone of the whole live runner. An approved route now builds a new scope with the same sealed owner and original ledger. Recovery retains the original provider/model/quota identity without obtaining a new spending plan.

## Intent storage and retained schema

- The original intent's immutable lookup and native receipt anchor previously took a writer connection. Replaying a question pack also entered its transaction for committed history. This adds writer contention and denies a reader the original paid context even when its own data is intact.
- The intent repository owns schema and SQL. A single lookup joins the two possible original physical origins and preserves zero or ambiguous membership refusal. The packed branch reuses the existing verifier in a read transaction. The exact original receipt and membership proof survive reopen, with no second post.

## Committed archive owner

- Historical listing, original transmission time, standard answer and delivery revision reads were still implemented in the large writer class. The archive owns their actual SQL and makes related multi-statement projections in one SQLite read snapshot. The checkpoint reader is an explicit dependency of the archive.
- Existing write-time operations stay in their native transaction. Ordinary archive projections no longer compete for a write capability or allow one to escape. The read view adds the previously writer-only catalog operations without changing their return values.

## Ordered migration owner

- The previous initializer duplicated version decisions and stamped the final schema after each intermediate change. A native trace exposed 21 assignments for v6. The SQLite owner now locks, validates the source, executes applicable steps in version order and assigns the terminal version once. Failed steps restore the old schema and history.
- Data transformations remain scoped to their actual version. Legacy budget truth, original C06 deliveries, unknown consumer authority and exact checkpoint contents are preserved. The work facade supplies the existing catalog and validation without opening a second store.

## Narrow lifecycle consumers

- The old lifecycle interface required a projection to supply all 16 operations. An authentic projected original binding was rejected before the owner accepted it. The reader now requires its original registration value. The engine and routing consumers depend on separate typed surfaces and no longer demand unrelated capabilities.
- Existing original owner, store and immutable context checks still govern accepted input. The aggregate compatibility type remains for clients that explicitly use both roles. The production call sites no longer use it as their admission rule.

## Owner inputs

- The owner refresh handle gave read-only input consumers access to dispatch and history operations. Actual source projection now runs in a typed native role, extracted from the old implementation. The owner facade still preserves its original input calls for existing customers.
- A matching original bundle with extra optional metadata was rejected just because the set was larger. The role now verifies the declared original files and returns only their stable hashes and context. Additional owner files do not expand authority or appear in the projection.

## Original route authority

- The original route hash only uses the subject key and one request identity per question. It formerly called the whole owner snapshot, deep-copying input bundles and interpretation state. The native route role reads the exact required fields and retains the original canonical bytes rule.
- Routing and budgeting are separate from raw source data, work claiming and recovery. The current owner policy and provider checks still use the actual original session. The legacy facade delegates to the same role.

## Original paid recovery authority

- Reading an already-registered response used the full mutable dispatch view merely to identify an approved owner. The separate recovery role uses the original frozen source and durable scope without exposing the send path or raw store. Scoped original bindings, leases, ACK handling and immutable response checks remain with their respective owners.
- The scanner measures actual role definitions, and production callers use the separated capabilities. Existing external consumers can still use the documented combined compatibility type.

## Atomic publication owner

- Core results and runner scope reports used direct overwrites. A disk or process failure could leave a partial report in the published path. Settings and feedback owned duplicate atomic algorithms.
- The shared storage primitive writes a sibling temporary file, syncs it, and replaces the result path after the full content is durable. An unsuccessful flush preserves prior bytes and removes its own temporary file. Existing per-file publication paths, serialization formats and platform line rules stay authoritative.

## One owned async bridge

- Two provider entrypoints previously depended on ambient loop lookup and optional installation, while the batch entry matched an interpreter exception string. They now share one explicit sync-to-async boundary with deterministic ownership and cleanup. Active-loop requests fail before constructing a coroutine.
- Original retry failures keep their source errors and use the runtime exception family. Awaitable provider and batch paths keep their ordinary behavior.

## Provider composition boundary

- The former single-company runner embedded route selection, pricing and provider factories. It called the same original executor policy validation twice in the configured path, once without the pending policy reader. The provider composition now receives the bound original routing role and installs the live policy callback with one call.
- Native recovery receives the exact frozen original route/client list from the provider plan. Ledger ownership stays with the original owner. Local policy reuse and the typed non-search path do not require another lookup.

## Company run ownership

- Provider dispatch previously owned question file parsing, frozen manifest and original authority binding, external search file interpretation, terminal summaries and report publication. Its consumers now use the corresponding actual owners while the coordinator holds only the prepared inputs, native policy result and output context.
- Partial original output is saved with its scope and returns the original failure status. External search planning checks the real subject, period identity and question set before any reservation. Non-external and external receipt paths keep separate data and callable bindings.

## Native logical work owner

The application-facing WorkStore previously contained SQL for creating and attaching logical work, fencing leases, expiring attempts and cancelling work items. Its row-key comparison also matched the proposed fields indirectly through locals. Moving these decisions into the SQLite owner shares the existing writer transaction and records each resulting event atomically. Native tests prove rollback of a failed original refresh binding and distinguish an unsent expired lease from an immutable original send intent.

The broad affected selections reached Windows timeouts during existing refresh and identity contract cases. The targeted lifecycle and complete C06/edge groups finished; both scopes are recorded separately.

## The original reasons for the runtime import cycle

A read-only refresh admission depended on the entire company runner just to decode one identity file. The company context also delegated task construction to a factory which imported that same context back. Peer version and capability checks lived on the outer company API and pulled the application back into lower consumers. A detached byte reader, direct binding to the actual factory, and an independent peer connector remove those edges. The version, original issuer matching, SHA recipe and existing company task operations are preserved.

The unchanged scanner matches cycle membership exactly. All 39 remaining members are a strict subset of the original 55 members. The production scanner reported one replacement for the existing narrower cycle and no other new finding. Only that single historical comparison entry changed. The independent receipt names the 16 removed members, and proves the scan inventory and other records stayed unchanged.

## Cold result evidence and native manifest preflight

The result serializer loaded the entire live transport runtime to validate already recorded evidence. Its owner read also acquired a writer-capable connection. The cold projection now only receives a read port and the ledger checks the native original HTTP response and its actual use in one read transaction. The actual public entry and live transport use the same attribution rules.

Running both public CLI warm recovery cases found an earlier positive-path gap in the extracted company input handler. Parsing valid structured JSON and binding its manifest evaluated Question at runtime even though it was imported only for typing. After cutting the result-to-transport cycle, the input handler can use the actual domain type directly. The redundant type parameter is gone. The positive regression executes native JSON loading and the real entry tests execute the existing external/hybrid query fixtures.

## Reusable frozen input and wire readers

The permissions-only reader used a full mutable registration module for path and snapshot validation and pulled in a live owner session solely to decode its JSON. The snapshot reader now owns the counted read, file identity and exact bytes. Its wire counterpart owns the provider-neutral decode and original error class. Real callers use those reader APIs directly. Existing versioned compatibility exports still resolve to the same underlying read operations.

This preserves strict input and native refusal handling while removing an application dependency from quote, consent and decision authority. No result allowance or new caller permission was introduced.

## Native migration-derived schema layout

The original owner repeated every historic table, trigger and index in a second nominal map. The replacement applies the same frozen migration steps to an isolated in-memory SQLite reference and uses its native layout for exact inspection. No runner or durable database is opened to generate the reference. Compilation happens once per process; record-level audits and transaction semantics are still in the original path.

Three old rollback fixtures previously changed mutable descriptors or patched a removed private migration. They now deny a specific real SQLite DDL operation. Each asserts that the intended late action was reached and that the original version and full dump are recovered.

## Source matching and journal dependency direction

The cold external journal obtained the real attempt decoder through a compatibility alias on the upper WorkStore class. Several native journals also loaded the entire application facade solely for a canonical value, error or policy projection. Real readers now call the actual attempt owner and import the original shared types directly. The same source-matching implementation is used during acquisition and verified cold replay, so host/path/as-of attribution remains unchanged.

## Cold reconstruction and paid wire dependency direction

The original context reconstructor accepted a concrete write facade even though its real operations only read work, a saved operation and the current clock. That concrete check rejected a genuine snapshot. The three-operation read contract now reconstructs the same original evidence and checks its frozen source and lease through the responsible SQLite owner. Its tests cover stale generation and both cold and warm entry points.

The native receipt decoder, strict JSON semantics, prepaid config values and lease-bound request-value construction now have one home each. MCP stage commands still run the same original guards inside their transaction through their invoking work owner. Compiled production imports retain one 22-member cycle. Offloading this part has exposed the next dependency at the known-outcome and owner-refresh journals.

## Original decision and checkpoint queries

The native decision replay and successor guard had to call the application WorkStore as a class to reach static storage helpers. The application is no longer part of that native verification. Final-attempt lookup, model binding and paid response bytes now run in the attempt repository. The checkpoint repository has a common native payload/hash reader and distinct calls for compact proofs and versioned publication validation.

Version-three research publication requires a full standard-answer artifact. The original compact unusable-checkpoint recovery is the path where that artifact is absent. Reading only eligible compact checkpoints there avoids importing the publication and approval service. A native owner decision read still validates its recorded canonical hashes, original scope and stored physical proof.

Some tests injected faults into old application methods that production no longer called. Their existing missing-event and wrong-generation scenarios now exercise the actual event append and verify the resulting SQLite records. Native three-owner tests remain separate from the existing focused ACK boundary doubles.

### Why an original decision became unreadable

The latest retry row is a prospective policy view. An existing successor's evidence is its own immutable registered decision ID and original native payload. The write and read paths now follow the latter, regardless of later valid decisions against the old work.

A decision created when a source had no standard answer must be reproduced against what was recorded then. Actual old outbox rows need no format change. Historical verification checks the original blocked row and exact digest of the original append-only events. Later diagnostics, standard-input completion and delivery continue through the original public owners. Retrying an exact decision reuses the verified frozen request while still consulting current owner permission. Strictly later generations can proceed once the verified successor has its exact bound consumer ACK.

## One fee projection for native inspectors

Cash status, acknowledged prepaid quota and unknown reservations were calculated inside the shared work facade even though they only read native budget tables. The actual SQL now lives with its budget owner. Borrowed native snapshots keep their transaction, so readers do not seek a newer value while validating the original fee history. Legacy v18 still requires genuine schema verification before interpreting absent quota and seal rows.

## The migration catalog belongs to SQLite storage

Physical schema was assembled by importing live request, refresh, research and dispatch journals solely to reach their DDL. That made the original physical contract unavailable to a detached read-only process and left an unnecessary research output edge in the runtime cycle.

Native storage now owns the original chronological SQL. The writer and physical-layout reader use that same program. Runtime journals and legacy consumers retain the public constants pointing at their native definitions. The exact test checks original bytes and paid state without importing any QuickScan application modules. The old layout test now checks the actual migration step and its published tuple identity rather than requiring the formerly cyclic import.

## The paid visible archive belongs to the original ledger

The utility adapter accepted an entire WorkStore to use a clock and obtain a validated native response. Providers imported that adapter solely for visible text normalization, which also loaded persistence state. The SQLite repository now validates the original attempt by its receipt and native phase or terminal outcome. Normal archive, recovery stage and original queries all use the same owner. The archived payload formats, digest basis and provider-reference ambiguity checks are unchanged. When both projections exist, they share the verified native source. Each read verifies the actual immutable receipt once per lookup.

Visible JSON decoding and its privacy checks live in the interface layer and are shared by the provider and archive. The old versioned adapter remains a compatibility entry. Production provider, Store and session paths use the narrower interfaces directly. The observed persistence error can identify the provider attempt without the optional native ID. The original recovery index reconstructs both references and the pressure test checks the original single counted request.

The existing visible-output body size and tool-count rules were carried forward. Their independent owning policy and the transport limits can be reviewed in the remaining M10 provider work. This slice changes ownership and cold replay, with the actual paid receipt and immutable database semantics intact.

## Hosted offline execution exposed composed boundaries

The 5be49e4 hosted Linux run reached the full standalone execution and had 68 failures after static checks. Work registration tried to use an uninitialized inherited WorkStore. The atomic batch now calls the original owner in its outer transaction. Work-item persistence uses that same connection through a savepoint. Explicit rollback and concurrent reuse tests cover the original stage boundaries.

Read repositories cannot infer transaction ownership merely from SQLite's in_transaction bit. The storage engine now separately exposes owned snapshots and borrowed query capabilities. Cold archive, original attempt scope, question pack and fee projections use a snapshot supplied by their owner. An idle borrowed connection remains read-only and does not acquire or close another transaction.

Received-only recovery no longer acquires new-send routing authority. New sends still use the registered session's typed routing policy. Updated fixtures exercise the actual recovery adapter and explicit optional peer boundary. Failure diagnostics identify AdmissionRejected by its canonical type instead of its old Python module string. A bad historical successor proof is recorded and leaves the original checkpoint visible. The native write and send guards continue to require a valid successor proof.

## Historical observation decoding loaded the live provider

The native C06 inspection imports its query base from the module that owns initialization, leases and writes. A separate cold process identified another real dependency from original observation decoding. That process leaves a native F4 cause that traces from C06 evidence reconstruction to the eager provider initializer and live transport. The storage operation already only needed the shared visible-answer codec. Using it through its source interface removes the runtime dependency and retains the same wire validation.

An isolated experiment also moved the entire query class and auditor. The native CLI could then run with both roots blocked, but the repo's unchanged ratchet detected a larger dependency cycle and transferred deferred imports to storage. The writer's declared callable surface also changed. That draft was withdrawn. The full read-audit split requires extracting real native journal readers and checkpoint validators without importing the application composition. The current change is independently testable and leaves that larger issue open.

## C06 observation rebinding and cold storage selection

The C06 execution reader recovered an original sealed observation through one SQLite snapshot, but the rebuild imported `quick_scan_delivery_seal` solely for timestamp formatting. That module also imports the mutation-capable WorkStore. The real cold CLI failed when the delivery writer was unavailable even though the original database and source were present.

The native observation repository now selects the original frozen context, standard answer, run references and actual send attempt on the caller's owned snapshot. The write-side prepare and supersede paths invoke the same validator under their existing transaction. Legacy compact scores and complete, including vendor-bound, observations retain their original comparisons and errors. Timestamp formatting and run-label validation use one independent value contract shared with sealing.

The complete read inspector still inherits the older query facade and runs the same deep ledger audit. Removing that remaining dependency requires separating historical journal audits from the mutation-capable WorkStore module.


## Deep C06 inspection retained an application writer import

The frozen SQLite receipt was readable in a detached process until the loader refused WorkStore. The C06 command built its view through the refresh inspector, and the shared query class pulled in the writing facade. The application also validated archived research checkpoints by entering its own view merely to read original visible output and observation context.

The C06 entry now opens the storage owner's existing native read snapshot directly. Deep record checks and physical version checks retain their existing order. The original published research checkpoint reads the archive and bound context on the supplied transaction. The former research-intent module supplied its codec from a file that also authorized writing. The persisted refresh admission journal imported a batch executor for a field set. Both shared values now live outside the workflow. This removed real back edges and kept native checks from moving into a larger cycle.

## Work-decision evidence loaded the refresh and write facade

The known-response and retry read operations loaded a broad refresh query view to open an original ledger, then read attempts, dispatch receipts and the policy directly. That view loads the writer module even when the caller only needs proof from an already settled attempt. The first actual cold-process regression failed before it could query the intact original.

The decision evidence repository now opens one read-only native snapshot. Existing journal preflight shares the attempt, lease, resolution and checkpoint rules between reads and commands. Read-side checkpoint and dispatch proof use the same snapshot, and the storage budget owner validates the original policy for both decision and saved-publication inspection.

The original decision facade leaves the existing 13-member source component. Three SQL findings in that facade disappear. The ratchet retains the smaller pre-existing component and removes only findings changed by the decision slice, with the scanner and source roots intact. Other refresh projections, legacy journal SQL and full P3-01 acceptance do not follow from this change.

## The refresh preview loaded the writing ledger

The public refresh query and owner-control route needed a read-only ledger snapshot, but their query base lived in the module for migration, write transactions, leases and dispatch. The original retained budget and owner control became unreadable without loading the writer. Direct SELECTs in the application also exposed unrelated budget, allocation and decision table layout.

The shared native query base now belongs to storage. The existing writer consumes it and retains its write owner; the refresh, related read capabilities and owner-control CLI open the read-only native route. Native leaves select the original policy, decisions, exposure and allocation. The application computes the same business quote and control result from those readings. The original snapshot, registered successor, budget and retry semantics are preserved.

## Original research proof was implemented in the sender

V15 exposure and saved-research publication loaded the module that binds and dispatches a research intent. They only needed the original member, pack, receipt and output evidence. An independent failure appeared on the original schema 24 exposure archive because its read path unconditionally accessed the recovery table introduced in version 27.

The native ledger now verifies original proof in one snapshot independently of the sender. Retention and the publication read operation reuse the same evidence, including validated original membership, payload and receipt hashes. Publication checks the original selected request and policy on that snapshot. Version 23–25 visible output retains the same original evidence validation without scanning for an absent recovery table. Current ledgers still reject ambiguous or inconsistent evidence across both sources. The original authority, dispatch, settlement and source binding rules continue to apply.

## Delivery could not dispatch without saved-publication composition

The ordinary complete package sealed correctly, but an actual public send-intent transition always imported the saved research publication workflow. The writer wanted only the proof for a saved checkpoint when one existed. Saved publication also entered the higher sealing workflow to assemble a package. Those two reverse dependencies tied normal delivery, saved publication and the WorkStore to the same component.

Preparation, block, revision and consumer binding now belong to the native delivery preparation owner. Saved-publisher evidence uses the original checkpoint validator directly, and the native dispatch path no longer loads the publication workflow. The same complete package builder reads only checkpoint evidence through a declared port. Existing authority rules still apply to saved research. Ordinary C06 operations require no related workflow. The same successful send intent recovers the original package and settles the same ACK once.

## Research-turn and budget ownership crossed through the sender

The old native attempt entry imported session application code for validation of the persisted turn. The continuation budget loaded the transport just to read its already-bound owner, while V15 called V14 for canonical control values. The registered-intent decorator reached back into transport for work or pack binding. Together these dependencies formed one six-module strongly connected component.

The native database owner now reads and validates the original research session and reserves exposure without SQL in the V14/V15 application modules. The sender supplies the intent scope, both dialects use the same canonical values, and the same approved refresh token serves the actual transport and native reservation. The unchanged scanner keeps its AT-05 finding for that one token under its new owner. Its AST initializer is identical, with one live binding before and after. One separate six-member component remains across known outcome, owner refresh, provided context, pack, subject and work control.

## The reconciliation reader loaded the journal writers

The original decision reader looked backward into the owner refresh, pack and subject journals for immutable proofs, and the refresh binding validator called back to verify its earlier decision. The read/write import cycle was avoidable even though verification must legitimately traverse older generations. The native history owner now composes binding, physical evidence, provided sources and historical decision validation on the same read connection. It checks the strictly older generation before following a predecessor. The command still checks both the exact source bytes and native fee state.

The original cold CLI failed immediately on importing a subject writer. The same installed-style command now derives its recorded paid retry from the original pack and rejects a changed receipt hash. The accepted read and the rejection both leave the physical settlement unchanged. The rejection reaches triage and reconciliation through the persisted feedback packet. The measured exit table in task_plan.md records the real residual work.

## Receipt existence belongs to the StockQA owner

The IQS preflight had to know the private search operation table, and an absent ID could mask a missing or unreadable native store. The original checked scope is operation presence. StockQA now returns both the found value and an explicit store-error outcome through its public command. It reports no search content and the caller needs no private SQLite knowledge.

Execute stockqa-execution-inspect with an explicit --ledger path and --request JSON file. The request has protocol stockqa.external_search_receipt_lookup_request/1.0.0 and an operation_ids array. A successful stockqa.external_search_receipt_lookup/1.0.0 payload contains status ok, ordered receipts with operation_id and found, and counters API_requests and database_writes at zero. Missing or unreadable ledger produces exit 2 and error_code external_search_receipt_lookup_unavailable with originating F4 evidence. A genuine missing ID returns found false. Malformed lookup fields use external_search_receipt_lookup_invalid.

## Original owner confirmation ran under the SQLite write lock

The prior resolution and retry paths opened the native write transaction before calling the configured owner. The callback can run another process or read the original deployment. Two independent SQLite lock probes reproduced the resulting exclusion on both actions.

The decision repository now separates the original read snapshot, owner confirmation and the atomic write. It rederives the original request after taking the write lock. The decision row, logical resolution and event commit together. The storage layer uses the native checkpoint reader on that same transaction and the versioned application facade retains its API.

## Permitting a native send imported application journals

The WorkStore imported legacy owner refresh code at startup for binding and again inside the send paths. Subject receipt validation also re-entered that facade from the native writer. Direct single and question-pack admission now consume the native evidence and transaction owners. The old journal facades retain the existing versioned exports, while the native writer and budget observation no longer load them.

The subject owner verifies the original prepared attempt and writes the same canonical bytes and SHA. The pre-send checks still require the original context receipt where applicable, enforce the existing fences and preserve the already acknowledged predecessor logic.

## GR-01 原生请求、收据和费用边界（2026-12-03）

原暂存树 `0b38245686b4` 的公开入口回归为 5 项失败、9 项通过。[原始 JUnit](C:/Temp/s6a/gr01-qa-red.xml)。第一题已返回有效材料但现金待核，重开原 SQLite 后不能无发送地复用。原 MCP initialize 结果未知时，现金和预付两种配置都错误地拒绝同公司另一道题的独立 initialize。

同一原生 Tavily 适配器收到两个 credits，按冻结价格记录 6,000 micros。重开后执行新的题目，同公司下独立 Brave 账户被 Tavily 的超界误挡；另一公司使用原 Tavily 路线又放过了同一错误费率。回归按实际原操作、费率归属与真实余额断言，原收据仍保留在原费用账中。

原版搜索计划把缺省 operation 解释为 search。同一已发送查询改用显式 search 时应继续按原请求处置。[跨版本 RED](C:/Temp/s6a/gr01-qa-v28-requests-red.xml)。同一用量费率曾实收两单位，而配置上限只认一单位。仅扩大钱包、沿用旧客户端省略费率字段、在普通预留时临时上调单位上限，均不能据此发新单。新配置由原账本接受且单位上限覆盖原证据后，另一题可运行，原收取的 6000 微元保持可查。[旧调用与费率修订 RED](C:/Temp/s6a/gr01-qa-price-revision-red.xml)。

普通公司服务、冷读 receivers/export 在仍携废弃参数时曾报错。真实问题、公司和已存在的原工作足够定位。读一道并不存在的输入文件原生记录本地输入错误，零供应商调用，原 run/attempt 可从冷启动取回。[旧参数 RED](C:/Temp/s6a/gr01-qa-old-args-red.xml) [公开入口](C:/Temp/s6a/gr01-qa-old-args-accepted.xml) [原输入结果](C:/Temp/s6a/gr01-qa-local-source-feedback.xml)。

Stage 1 历史兼容仅限明确名为 registered-permissions 的旧入口中原已登记且可核实的同一次请求。旧 IQS 的 dashboard_execution.py 显式要求 permission_authenticated=true。QA 自身工作登记收据的该位一直是 false。普通原生工作、待核费用和保存发布均不能借用旧位表示所获授权。Stage 2 移除 IQS 调用后再撤该专用旧适配。

独审在 520839cd 找到另一处同类金额误拒。已连接进程在当前 owner 仅调整金额或请求数后，reserve_attempt 仍逐字比对整份 policy SHA 和版本，可能在余额足够时返回 budget_policy_version_stale。该表当前保存上限、路由名与并发数，实际 provider、model、quota group 与外部费率绑定只在提交的政策快照里。分别实测纯限额变化、币种或价目变化、路由改绑、真实新上限不足，使用同一个 SQLite 出入账事务。

原生 Brave 路线另一组对照 gr01-qa-original-fare-scope-red.xml 实测 3 项失败。保留同一外部价目、单次现金上限降至一个微元时，原版仍准备发单。仅更换模型价目则误拒同一已验外部价目。旧交付登记属于别的公司时，指定实体和题号的公开读也误拒。改外部本身的单位价格时原生校验已经正确拒绝。

正常执行的整组阻断位于 run 的前置参数、prepare_execution 取旧授权、ApprovedRefreshSession.check 在 POST 前重复查询。独立历史 registered-permissions 在旧 IQS 已明确传入同一旧登记时保留原语义。新普通路径按真实主体、期次、五件原输入、既有 work/attempt 与原响应绑定，新的付费派单才进入现行 Q09。CATL 原 task 的五个 native_inputs 各有字节数和 SHA，注册输入已由 StockQA 的本地部署按完整 SubjectRef 归位。后续整组验收覆盖 fresh、pack、shared、resume、seal，以及错主体、错原件、已有结果、同一未知单和余额边界。

刷新预览重复比对全政策版本、费用上限、并发并把所有旧待核当作所有新题的拒绝条件。预览共用当前实际费用、当前路线和止付进程释放的在途槽，新的预留事务照常校验。1.4/1.5 的旧输出 schema 只能表达至少一个待核，真实计数为零时原账本仍返回零。1.6 的可替换路线中任何可用的一条都能承担该次请求。

### GR-01 服务端公开作业的最后一次实物对照

CATL 的原始任务有 IQS_12、IQS_16 两成员。10 月归档中使用的 102 笔真实账单含 99 笔 settled、2 笔 response_unpriced、1 笔 outcome_uncertain。两成员各有原始 SDK 返回，工作仍处于 uncertain，普通 checkpoint 恢复如实保留两笔未完成项。原任务、成员和来源无需当前模型配置、付款字样或 StockWiki 新收据。共享报告之前直接读取旧 confirmation 的 provider 别名，导致相同本地原作业在最后一步失败。取原始派发路线与工作坐标后，原生准入、恢复、封存和共享 pack 通过，102 笔账逐行相等。[实物修复验收](C:/Temp/s6a/gr01-qa-native-shared-recovery.xml)

旧 1.4/1.5 wire 要求至少一笔 retained/unreconciled 且 cash_actual_complete=false。SQLite 恰无待核时，StockQA 仍给出真实计数和状态。旧消费者协议的表达限制留在后续消费者阶段；本节点只交付服务端。旧 IQS 的两个明确入口保留到消费者切换。正式 dashboard_prepare.py:1138 调用仅含 --config 和 --confirmation-id 的 refresh-admission 完成第一次登记，此时本地尚无该工作。dashboard_execution.py:490 通过 registered-permissions 查看同一旧登记的真实状态。新任务或已部署 manifest 路径直接走本地原输入和账本。
