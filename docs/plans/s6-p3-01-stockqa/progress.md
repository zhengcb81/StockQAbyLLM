# S6 P3-01 StockQA 进度

## 2026-12-04 验证规则同步

记录本仓定向入口、公开账本与作业回归、双平台发布和回执复用规则。当前自动选择方式沿用已发布工作流。StockQA 服务端正式发布已完成，后续仍按 IQS、Dashboard 的公开调用切换推进。[本仓规则](task_plan.md#2026-12-04-定向回归与发布批次)

## 2026-12-04 · Windows 定向检查的 stdout 编码

正式全量通过后，普通 PR 的 Windows 作业在 pytest 27 分 04 秒后报 1 项失败、3,448 项通过。失败原因是子进程已经按 UTF-8 写出 JSON，普通检查的父进程按 Windows 默认代码页解码。正式入口设置过 UTF-8，所以两条入口对同一源码给出不同结果。按 GitHub 的 cp1252 父进程条件复现同样的 0x8F 解码错误，给冷读测试的子进程通信指定 UTF-8 后，同一用例约 9 秒通过。调整的是测试读写边界，不改生产、收费逻辑或发布检查范围。 [普通 PR Windows 日志](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/47430634000/job/145382840881)

## 2026-12-04 · GR-01 服务端正式发布

StockQA 正式批次已通过，Ubuntu 4,295 项、Windows 4,299 项，各另有 34 个子用例通过。独审通过后已合入 `master@e74c889080dc3e2fa5a4cf4a18cd54856f1f8bc9`。合并树与通过的 `af919270` 树 `8a678aede5135e59b922a8040894386f857bc0f0` 完全一致，沿用正式回执。 [StockQA PR #25](https://github.com/zhengcb81/StockQAbyLLM/pull/25) · [双平台验收](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/47431173327)

StockQA 原生选题和原工作 ID 已通过公开入口验收。IQS 后续切换保留原任务冻结范围与真实缓存引用。已付归档复验 102 行费用无变更，零外部发送。正式回执复用至相同合并树。

## 2026-12-04 · GR-01 选题接线定向验收

在 `cc84502` 后的独立工区落地原生选题。首次原样复现三项红灯并通过对应入口修好。组合定向 110 项通过，覆盖存档 CATL 102 行账本逐行相同、零网络、按题绑定原工作、错 ID、封存、混合缓存、非交互和模块边界。新增挂牌题不能被实体文档误接受，对照两项通过。缓存时钟保持原设置，主路径没有新的许可调用。

此前 `cc84502` 的正式 Ubuntu 全量 4290 项通过、1 项失败。429 原故障和费用待核在 CLI 输出层应并存，已在同批补齐 `1281b69`，相关定向 19 项通过。合流后等待独审、推送和同版双平台正式全量。

## 2026-12-04 · GR-01 三项回归合批

业务基线 `34c1d518`，CI 流程基线 `97684b63`。第一次定向 377 通过，4 项断言将供应商内部错误码当作公开投影字段。保留原异常、401、请求编号与原账，改用公开投影验证，并核对费用待定由原单触发。最终传输和原作业组合共 37 项通过，覆盖原生共享恢复的原工作 ID、102 行账目逐行不变及零外部请求。原任务及来源篡改反例一并通过。第一轮已通过的其他用例输入和实际实现未变。

等待本候选独审和双平台发布全量。不以定向回归代替发布结果。

## 2026-12-03 · SQA-G11 预算切片候选

本轮节点已完成模型预算、付费搜索与 MCP 三类入口的现状核对。独审已复现两处通过公司范围互相阻断的路径和一条正确的零发送复用路径。设计与后续测试统一以 [本仓发现](findings.md) 的矩阵为准。分支保留已实施的模型与预算所有者改动；整组统一实施与正式发布仍开放。

旧版 SDK 标识碰撞与历史库迁移曾在扩大回归时暴露；使用同一历史夹具、区分同 SDK 标识下的不同实际请求后，原失败组和预算隔离共 19 项通过。完整付款流程的前一轮曾为 17 败、486 过、2 跳过，本节点记录该结果和后续定向进展，未据此宣称整轮再验通过。


- 旧 owner 和同一个隔离 SQLite 复现了跨公司误拒、已连接的旧进程恢复 11 美元/12 次覆盖新配置 2 美元/1 次，以及同执行号被授予两张可消费许可。全程使用本地账本与伪供应商回执，真实网络账单为零。独审使用原生旧客户端和新进程，不依赖 pytest mock。
- 两个已固化的回归先红后绿。迁移覆盖 v22/v25/v26/v27 和原收据，金额/次数/在途槽位各自记账。公开执行号的反例在修复前确实失败，不同作业使用相同 prompt 的正例一同保留。
- 实施与测试在独立分支 `codex/s6-g8-qa-budget`；最终版本、独审和托管结果在正式并线后补入本节。

## 2026-12-02 · SQA-G13 检索语言发布

`master` 已合并 `6c8280764921cd139aa90ddb380b15d84bf0425b`。本机 296 项通过、4 项既有可选 IQS 测试跳过，正式双平台及独审记录见 [SQA-G13 检索语言交接](review/p3-r01/sqa-g13-locale/handoff.md)。[双平台 CI](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46994364679) · [文档检查](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46994364675)

## 2026-12-02 P3-01E 已合入主线

本仓正式接收 B-03 洁净安装与公开命令业务验收。实际验收源码为 `841a6c400bd0f6b8ce933190329b2407c6247689`，含已发布的前序 MCP 仓储改造。Windows 和 Ubuntu 都从这份 Git 归档构建 wheel，以关闭系统依赖继承的新环境从本次 wheelhouse 安装，切换到空工作目录逐个调用 18 个已发布命令，完成全部 26 个业务用例。测试结束后，临时工作区只保留验收回执。[产品并线 PR #23](https://github.com/zhengcb81/StockQAbyLLM/pull/23)

| 平台 | 正式安装与回执 | 本次归档摘要（SHA-256） | 同版常规离线 CI |
| --- | --- | --- | --- |
| Windows | [安装作业](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46967634970/job/143773010599) · [回执 15654536612](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46967634970/artifacts/15654536612) | `456900458dcf153cc07a1f5d0f0bd67220f7655c01e14b677d11ca65a8d9c9f0` | [4191 项通过，另 34 项子测试通过](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46967634770/job/143773249356) |
| Ubuntu | [安装作业](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46967634970/job/143773011621) · [回执 15653381640](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46967634970/artifacts/15653381640) | `5fe2e7d927ee80b5400aeb62e7eb41626aa180310cd94de12f31c40f120019c8` | [4187 项通过，另 34 项子测试通过](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46967634770/job/143773249836) |

本地驱动回归 18 项通过；ROOT 独立复验子进程退出 7 后仍可读取原回执、错误输出和退出码，并复核超时、POSIX 继承环境、显式空环境及关闭隔离的负例。在最后一个修复提交上，ROOT 重跑直接模块调用并通过。正式 master 合并提交为 `36828c48141fd5cbdcad2577e04be3de6c882ed5`。此处完成 P3-01E，父卡其余架构工作见[本仓计划](task_plan.md)。

## 下列为初接收及历次复验记录

## 2026-12-02 · P3-01E 总控接收

前序 MCP 仓储候选 97adda57 在 Windows、Ubuntu 和文档 CI 通过，PR #22 已合并到远端 master 7e76170cc8ff42efda6bbf7fa0f6e024cb41032b。

安装卡作者交付 7ea8c45，原回执在 7773f770 上运行。接收复验确认安装命令原先以缺少源码 pyproject 作为预期结果，冻结命令清单可以读到未提交改动，默认收据声称清理但临时 wheel、虚拟环境仍在。原回执保留为历史数据。三项 RED 已复现，修复后驱动单测 13 项通过。核对安装回执以合成源码 SHA 为准。

合成版 9ed4a620 的首次双平台安装均在核对 boolean.py==5.0 时误拒。已改用 pip 安装事务报告中的本地源 URL、实际归档 SHA、版本与 wheelhouse 配对，并增加进程失败、超时、清理后回执冷读。17 项快速回归通过。

Windows 安装实测在 d38a4a0 已绿。Linux 的真实故障回执显示 pip-audit 调用当前隔离解释器查询 pip 版本，夹具将该直接子进程错分为 shell。按是否继承隔离处理器区分直接模块和未隔离子进程。

e03bcd05 的正式安装套件已在 Windows、Ubuntu 通过。Ubuntu Python 3.13 的常规套件独立发现，未显式传环境的 POSIX 子进程可以将继承环境记为 None；修复前该用例在本机也能复现 AttributeError。接受继承时读取实际父环境，显式空环境和关闭隔离的 Python 选项继续按原义判断。

真实 wheel 套件由 installed-wheel.yml 在包装及其入口变化或发布标签时分平台运行，每个平台只构建并运行一次。常规 CI 独立检查快速契约。安装态通过真实 pip-audit 执行依赖清点和隔离空目录扫描。公网漏洞库检查沿原有 Security 工作流执行。


- TDD 已留证。C:/Temp/s6a/q31-proof/read-owner-red.xml 复现继承错误，frozen-pack-red.xml 复现原问组读失败，loan-red.xml 复现三种实际原事务提前结束。
- SQLite 定向复验 36 通过，覆盖真实原文件字节，WAL 并发、v18 历史、关闭和重叠借用、原冻结问组。公开 API、结构和既有 S6 静态扫描 29 通过。历史原付费授权与比较复用 15 通过。资源与引用均来自隔离测试夹具。
- 本机对应收据为 sqlite-native-final.xml、public-boundaries-final.xml、paid-reuse-final.xml，类型检查覆盖 130 源文件。上述收据在 C:/Temp/s6a/q31-proof。
- old-original101 专项测试依赖另外授权的隔离数据集，本轮未启用，依旧按其原有显式 fixture 执行。历史付费状态由本仓可复现临时库与正常 F4 冷读接口验证。
- 当前交付状态为候选待总控独审及发布。
- 第二轮独审问题已复现并修复。loan-lifetime-red.xml 的 7 项确认旧候选实际越界，loan-lifetime-green.xml 的 40 项全部通过，包含原冻结问组、独立 WAL、借用与关闭。既有读写回执和返回协议维持原组成。新冻结候选待独审复验。
- 独审复验发现 fetchmany 指定大小仍走未检查的分支。loan-sized-fetch-red.xml 仅该分支失败。两种批量读取均先检查借用寿命，测试同时覆盖逐项与批量读取、迭代和光标元数据。
- Hosted Linux/Windows 两条精确测试指出 Control 与 Generation 夹具还在写所有者旧路径注入失配。真实本地复现见 hosted-retry-kernel-red.xml。改在 ReadOnlyWorkView 原只读 SQLite 响应上注入，并明确断言逐次命中登记的目标，保留两个真实失配拒绝、正常重试、原 cohort 拒绝和账本字节不变。实现和 CI 检查未改。复验见 hosted-retry-kernel-green.xml。

## 发布后续施工

- 真实起点为本地及 GitHub master 的 b66f3eff。此前只读引擎切片已发布，原内容过滤分支仍在自己的工区。当前隔离候选 C:/Temp/s6a/qa31。
- RED 收据为 budget-red.xml、evidence-red.xml、delivery-red.xml。首次复测 50 项预算与接口通过、105 项原生冷读与原历史费用恢复通过。最终候选另跑定向回归及类型检查，收据目录 C:/Temp/s6a/qa31-proof。
- OBS 保持原收据和原价，未调用外部供应商。SQLite 架构与纯合同组合已切换，旧存储仍有业务剩余。完整 P3-01 退出仍待后续事务、运行上下文、安装、依赖环和全包独审，不能沿用第一片验收。

## Lease, runtime and installation checkpoint

- The first candidate is 478bfeff30099b4be7ad93332831ef7256853fd3. The regular local pre-commit suite completed under the inherited private Windows console. The console observer recorded no popup during that commit.
- An earlier in-progress Windows suite recorded 4110 cases and 18 failures. That snapshot preceded 478bfeff and used a different process launcher. The 478bfeff native-console failure-group replay independently reproduced only 10 failures out of 20 selected cases. It passed the six original native, async or child-process harness cases checked in this selection. The remaining 10 exposed removed private test call sites and the real loss of typed budget diagnostics.
- RED receipts in C:/Temp/s6a/qa31-proof include runtime-ownership-red.xml, runtime-forgery-red.xml and native-budget-scope-red.xml. The final native receipt native-boundaries-final.xml contains 125 passed and three skips for the absent optional IQS native host. No paid calls were issued. It covers historical SQLite responses, payment ownership, running-suite CLI boundaries, and the existing anti-trick scanner.
- Wheel SHA-256 DEDF3F16B6EF8A4C861B787417EB74C3461329C96CB05A931BE3107C78ADD872 installed successfully in the offline venv. All 18 registered Windows console commands returned help from an empty working directory, with no checkout on PYTHONPATH. Installed owner module provenance and bundled schema were checked. Dependencies supplied from the host and the incomplete M10 application decomposition remain open.

## Delivery and read ownership checkpoint

- The prior isolated head is f4591771e8bca0defc978d61fc7900a45930f17c. Its original pre-commit checks passed using the verified private no-window console.
- C:/Temp/s6a/qa31-proof/outbox-read-owner-red.xml reproduces a delivered item whose event replay opens the writer engine even though all inputs are persisted. The delivery owner now commits send intent, confirmed-not-sent, exact ACK and associated events using the existing engine and one original database.
- C:/Temp/s6a/qa31-proof/outbox-owner-ratchet-final.xml records 205 passed on Windows. It includes existing outbox and work-ledger history tests, live WAL, read-only replay and the unchanged module/anti-trick scanners. The first run's only scanner finding was a deferred import to the new owner. It was replaced with a direct lower-layer dependency. Mypy checked 140 source files. No downloads or payments occurred.

## Dispatch snapshot and ordered recovery

- Prior isolated candidate 1b537eedbee987a3774a064443700f97cfde751d contains the delivery and read ownership work. All applicable pre-commit checks completed under the native no-window console.
- C:/Temp/s6a/qa31-proof/dispatch-input-authority-red.xml reproduces a changed caller-owned context rejecting the original approval. Dispatch now owns its copy of accepted values. Ordered routes are constructed from explicit inputs and the original owner.
- C:/Temp/s6a/qa31-proof/dispatch-input-authority-green.xml has 145 passed and one skip for the optional three-component host. The separate scoped test in dispatch-original-route-green.xml checked original quota and owner identity with no new budget, file reads or paid calls.
- The unchanged current S6 scan reports one 55-module strongly connected component, largest file 6000 lines, largest function 882 lines, largest port 27 methods, and 18 raw Store SQL waivers. Phase 3 remains open.

## Native research intent and packed replay

- Prior candidate 4c866c1a04e8735412385216e17e503e01a2bfed passed applicable original pre-commit hooks. The owner PWF keeps the preceding native dispatch test receipts.
- C:/Temp/s6a/qa31-proof/intent-read-owner-red.xml exposed a writer-dependent single-work replay. A separate reproduction in intent-pack-read-owner-red.xml exposed a writer-dependent original pack read after the main lookup moved. Both production reads now use the original query capability. Active write-time question-pack reads keep their existing transaction.
- C:/Temp/s6a/qa31-proof/intent-owner-final.xml records 83 passed on Windows, including exact native receipts, one scripted provider POST per source, frozen pack membership, live WAL and the original versioned schema rule. The app has no raw connection. Its specific raw SQL exemption was removed, reducing the remaining count from 18 to 17. No live provider calls or payments occurred.

## Shared committed archive

- Prior candidate af99c3941a3d5b3f80f7978a159eeaefe32edfd0 passed applicable original hooks and the research-intent receipts remain bound to that candidate.
- C:/Temp/s6a/qa31-proof/work-archive-owner-red.xml exposed the same writer acquisition needed for actual historical attempts and report replay. Eleven related read operations now use the archive repository and its committed SQLite snapshot.
- C:/Temp/s6a/qa31-proof/work-archive-owner-green.xml records 238 passes on Windows across the same original attempts, durable delivery, C06 seal, public contracts and live WAL. The native test prohibits opening a writer after committing the fixture and compares the write facade and read view payloads. No provider calls occurred.

## Native migration ownership

- Prior candidate c36f25d3c212c5e5a4e0c03e6ffdc4a90a638382 passed the actual pre-commit hooks and holds the archive proof.
- C:/Temp/s6a/qa31-proof/migration-version-red.xml caught 21 assignments of the final version during a genuine v6-to-current SQLite upgrade. The new migration owner uses an ordered catalog and sets the version once, after applying the steps and before the same commit. Existing current-schema validation stays read-only.
- C:/Temp/s6a/qa31-proof/migration-owner-green.xml records 228 passed on Windows, including failure rollback, original historical rows and ACK continuity, native owner boundaries, live WAL and unchanged static scanning. Source data was exercised only through isolated fixtures.

## Native lifecycle consumer contracts

- Prior candidate b7d1503a8c7b66e39789d077f7a0ec16d812aeb8 passed the original applicable hooks and contains the atomic native schema migration owner.
- C:/Temp/s6a/qa31-proof/lifecycle-consumer-port-red.xml reproduces a read projection rejecting original approved inputs solely because their adapter cannot send or select routes.
- C:/Temp/s6a/qa31-proof/lifecycle-consumer-port-green.xml records 133 passed on Windows. It covers original capability admission, mismatched owner and store rejection, open and recovered routes, answer-engine workflows, the original compatibility protocol and source boundaries. No network or production dispatch was used.

## Owner input role and compatible extensions

- Prior candidate b2c1c997490ff345d408f51cf142d50300be4d6a passed original applicable hooks and isolates real registration, routing and execution clients.
- C:/Temp/s6a/qa31-proof/owner-source-role-red.xml and owner-source-extension-red.xml show the missing read-only capability and false refusal of one optional owner input extension. Existing prompt and company-contract calls now use a dedicated source role. It does not expose owner store, execution, or raw input operations.
- C:/Temp/s6a/qa31-proof/owner-source-role-green.xml records 140 passed and three skips for unavailable optional IQS original scripts. A further 25 passed with the same three opt-in skips in owner-source-extension-green.xml cover safe additions and refusal when a required original is missing. The authorized source and data stay in the original owner.

## Original routing capability

- Prior candidate dc8e50a81d8a32c2d5cdec9537f384bd44b98e4d passed original native hooks and holds the source input-role proof.
- C:/Temp/s6a/qa31-proof/owner-routing-role-red.xml reproduces route fingerprinting attempting a full owner bundle copy. Routing and paid research now use the independently typed original route and budget capability. The fingerprints are unchanged and the projection no longer needs unrelated files or state.
- C:/Temp/s6a/qa31-proof/owner-routing-role-green.xml records 147 passed and three opt-in skips for absent isolated IQS scripts. It includes native owner validity, historical routing, fee controls, compatibility contracts and unchanged anti-trick tests. No provider work was started.

## Original paid checkpoint recovery

- Prior candidate 89e0586cd5a19fc86031c6feda33531e1c79e80e passed original native hooks and contains the original route policy capability.
- C:/Temp/s6a/qa31-proof/owner-recovery-role-red.xml reproduced a legitimate registered recovery failing while copying the full owner bundle merely to classify its mode. The engine now uses its small existing projection and calls the dedicated recovery authority. Existing readback proceeds without rechecking today's send authorization.
- C:/Temp/s6a/qa31-proof/owner-recovery-role-green.xml records 125 passed and three optional original IQS scripts skips, including a frozen original-context integration, real paid-intent persistence, issuer scope and source architecture tests.
- C:/Temp/s6a/qa31-proof/m10-owner-roles-metrics.json reports the largest individually declared port at 13 methods, one 55-member runtime cycle, 17 SQL waivers, largest file 5095 lines and largest function 882 lines. The aggregate compatibility surface stays available for old clients. No live provider work occurred.

## Atomic report and feedback outputs

- Prior candidate b40e4176730e3f36cd8e1779357f8d3385a8d7e3 passed all original applicable hooks and contains the original paid recovery proof.
- C:/Temp/s6a/qa31-proof/native-atomic-output-red.xml demonstrated that the main result writer published and reported success without passing a required file flush. Existing reports now remain byte-identical after a failed sync and no sibling temporary file remains.
- A broad combined diagnostics and smoke invocation reached its native timeout and generated no final pass receipt. The focused group in C:/Temp/s6a/qa31-proof/native-atomic-output-final.xml completed 163 passes across real published report and settings paths, existing feedback and cold diagnostics, original frozen-context integration and unchanged source checks.

## Owned async runtime

- Prior candidate 06efa0bf71551eb872ae98a2035cf0431296bf5b passed all original applicable hooks and holds the atomic publication receipts.
- C:/Temp/s6a/qa31-proof/native-provider-loop-red.xml reproduces both sync entry failures. StockQA borrowed a caller-provided event loop and created a new request before declining a nested active-loop invocation. The new bridge owns and closes a per-call loop, cancels its leftover child tasks, and preserves the caller's ambient runtime.
- C:/Temp/s6a/qa31-proof/native-provider-loop-green.xml records 67 passed on Windows across ordinary provider/async batch behavior, original typed fault reporting, native runtime cases, and the original architecture checks. No provider work or external acquisition occurred.

## Company provider composition

- Prior candidate 2cb28025aab032bcef0d8e38fbb9ea18b5cfd68d passed original applicable hooks with the native async ownership evidence.
- C:/Temp/s6a/qa31-proof/company-provider-composition-red.xml records the missing direct setup seam. The new plan binds the original executor policy once before constructing clients and preserves exact original ledger and route identities, model generation settings and warm-policy reload.
- An intermediate 168-test native run passed. The direct type check also caught three downstream references to formerly local route/client collections. The final plan now returns both explicitly. The exact focused receipt company-provider-composition-final.xml records 74 passed on Windows. No provider acquisition occurred. The runner function is now approximately 765 source lines and the real provider module is 229 lines.

## Original input, search and publication boundaries

- Prior candidate 6f6f350eccf27e3bb8ef1f3a7c44937ebe689b03 passed the original hooks and contains the distinct provider setup.
- C:/Temp/s6a/qa31-proof/company-run-io-red.xml defines independent coverage for early stable question identity and native partial report publication. Actual path preparation, bound search admission and report output are now separate from company dispatch. Original approved scope is obtained once during preflight.
- C:/Temp/s6a/qa31-proof/company-run-io-final.xml records 77 passed after a cycle discovered by the unchanged source checker was removed. The initial extraction imported the Question DTO through the application package, so the real composition root now supplies that runtime type. No static waiver changed.
- C:/Temp/s6a/qa31-proof/company-run-io-external-final.xml records 43 passed after keeping the original receipt function independent of the prepared receipt value. It includes the real runner's offline external evidence, complete C06 body and bound source mismatch with zero reservations.
- C:/Temp/s6a/qa31-proof/m10-company-io-final-metrics.json measures largest function 596 and individual port 13. The 55-member runtime component, 17 SQL waivers and largest file 5095 remain open. No released repository or paid service changed.

## Native work item transaction ownership

- Prior candidate 854b33850c1976577d8352347800bd2771b2f415 passed the original applicable hooks for company input and output boundaries.
- C:/Temp/s6a/qa31-proof/work-owner-red.xml shows the missing independent work state owner. C:/Temp/s6a/qa31-proof/work-owner-lifecycle.xml records seven Windows passes including independent actual SQLite transactions, prior-lease fencing and preserved original send intent. C:/Temp/s6a/qa31-proof/work-owner-contracts.xml records 46 additional passes across complete C06 sealing, public API compatibility and unchanged boundary checks.
- Broader combined selections timed out and have no passing receipt. No real provider call, acquisition or spend was made.
- C:/Temp/s6a/qa31-proof/work-owner-c16-metrics.json reports a 365-line native work-item repository and reduces the largest production file from 5095 to 4880 lines. The measured SCC remains 55 nodes, and 17 raw SQL waivers remain.

## Detached identity, task construction and component contract

- Prior candidate e59500b49cd317345763ba64421baac3a80f9cef passed the original normal hooks. The outer receipt checker reported a byte-hash change in the separate unstaged next slice after the hooks restored its patch. Native Git separately confirmed the expected candidate, an empty index and only the known identity slice changes after ignoring carriage-return-at-EOL differences. This work now verifies those owner files in their own acceptance run.
- C:/Temp/s6a/qa31-proof/detached-identity-red.xml and company-task-wiring-red.xml reproduce the missing detached reader and the original factory forwarding cycle. The exact frozen identity bytes still determine the source hash, including formatting, and the original ordered listing anchor remains intact.
- C:/Temp/s6a/qa31-proof/company-task-boundary-exact.xml recorded 164 Windows passes and one skip for the separate installed three-component composition host. It includes original native Q06, public tasks, independent owner capabilities and the unchanged source gate.
- C:/Temp/s6a/qa31-proof/strict-subset-scc-c17-receipt.json records the strict 55-to-39 shrink and verifies no scope or other allowance was changed. The last runtime cycle and 17 raw-storage waivers remain open. No external provider request, spend or production implementation changed.

## Cold evidence and original main entry

- Prior clean candidate b4ad0c92387ef6c9a0c2b89186b61c15e19b63a5 passed all original hooks after their end-of-line-only corrections.
- C:/Temp/s6a/qa31-proof/work-result-cold-red.xml reproduces the missing cold proof owner. The earlier combined invocation reached its Windows timeout and has no result. The first focused invocation also surfaced a wrong budget ID in its new test; the corrected version compares the complete ledger snapshot from the actual fixture before and after the read.
- C:/Temp/s6a/qa31-proof/work-result-cold-proof-final.xml records 12 passes including genuine original SQLite cold proof, current saved receipt checks, refusal of caller-provided drift and unchanged scripted request counts and budget state.
- C:/Temp/s6a/qa31-proof/work-result-cold-public.xml exposed the previous native manifest NameError, which was reproduced in a new positive test recorded in bound-manifest-runtime-red.xml. C:/Temp/s6a/qa31-proof/work-result-cold-entry-fixed.xml records 58 Windows passes after removing the erroneous type indirection. Both actual company entry cold-to-warm shapes pass with unchanged original authority, and the existing source gate remains enabled.
- C:/Temp/s6a/qa31-proof/strict-subset-scc-c18-receipt.json records the strict 39-to-32 decrease with no additional legacy allowance or scan exclusions. Hosted exact deployment, complete matrix and the remaining runtime/SQL boundaries stay open. No vendor acquisition, charges or production files were written.

## Native deployment snapshots and owner wire

- Prior clean candidate 324469f49f80d60777b5064a70c89d6f14a1f8ee passed original hooks and carries the real company entry cold/warm repair.
- C:/Temp/s6a/qa31-proof/native-admission-inputs-red.xml reproduced the missing independent native readers.
- C:/Temp/s6a/qa31-proof/native-admission-inputs-green.xml records 90 Windows passes. It covers exact frozen bytes, duplicate-key refusal, existing read-only budget checks, consent subprocess isolation and original control decisions.
- C:/Temp/s6a/qa31-proof/native-admission-inputs-contract.xml records three Windows passes for the unchanged S6 production-source scan and original reactivated lease recovery.
- C:/Temp/s6a/qa31-proof/strict-subset-scc-c19-receipt.json independently verifies the existing runtime cycle members narrowed from 32 to 30. No source scan area or other legacy record changed. The remaining 30-member cycle, 17 application SQL adapter waivers and maximum file 4881 still require work. No production files, provider requests or paid operations were involved.
- C:/Temp/s6a/qa31-proof/native-admission-inputs-replay.xml records 22 additional Windows passes with the actual prior work decision and received-checkpoint recovery. The first decision replay selected an older test fixture using the removed private row accessor. The fixture now creates the same durable subject receipt through the existing transaction contract and all previous decision assertions are retained.

## Native schema source deduplication

- Prior clean candidate 61af5c2328812ea4f0fe09b7defa5030d00fc1ca passed all original hooks and kept the original-input and prior decision receipts.
- The isolated pre-implementation probe C:/Temp/s6a/qa31-proof/check-native-schema-layout-c20.py exercised all 27 actual baseline upgrades through SQLite 3.51.0. Each matched the prior inspection recipe, and the fresh and fully upgraded layouts matched.
- C:/Temp/s6a/qa31-proof/work-schema-plan-layout-red.xml reproduced the missing migration-derived shape. C:/Temp/s6a/qa31-proof/work-schema-plan-layout-migration-final.xml records 20 native Windows passes covering legacy physical layouts, real rollback for three specific DDL operations and original cold evidence.
- C:/Temp/s6a/qa31-proof/work-schema-plan-layout-contract.xml records 29 Windows passes on existing versioned boundaries and the unchanged source gate. C:/Temp/s6a/qa31-proof/work-schema-plan-layout-c20-metrics.json records the largest file at 4629 lines, with the existing 30-member cycle and 17 raw SQL allowances still open. No real original, provider or external charge was touched.

## Actual native journal dependencies

- Prior clean candidate 4fb13c26a7a834a39b9cfa077ceabd2885a3bb80 passed original hooks and carries the native schema ownership and explicit rollback proof.
- C:/Temp/s6a/qa31-proof/ledger-canonical-journal-red.xml reproduces the independent cold read failing when the application response alias is unavailable. C:/Temp/s6a/qa31-proof/ledger-canonical-source-match-red.xml reproduces the missing independent origin/cutoff matcher.
- C:/Temp/s6a/qa31-proof/ledger-canonical-journal-external-final.xml records 12 passes including the original query/mixed source cold proof, exact prior paid recovery and detached source matching.
- C:/Temp/s6a/qa31-proof/ledger-canonical-journal-settled.xml records 116 Windows passes across native prepaid quota, research sessions, subject transport and MCP. C:/Temp/s6a/qa31-proof/ledger-canonical-journal-contract.xml records 29 existing public/source contract passes.
- C:/Temp/s6a/qa31-proof/ledger-canonical-journal-c21-final-metrics.json measures deferred runtime imports 458→422 and alias findings 82→81. One SCC with 30 members and 17 SQL adapter allowances remain; the source scanner and original coverage are unchanged. No provider acquisition or real charges occurred.

## Original external context kept independent of paid execution

- Prior clean candidate 2812ffbb82cad05fe120b759415f62ef1ac9326d passed the normal hooks and carries the native journal readers.
- C:/Temp/s6a/qa31-proof/external-reconstruction-port-red.xml reproduced the original concrete WorkStore requirement when a real native read projection supplied all three operations. C:/Temp/s6a/qa31-proof/external-reconstruction-c22-native-port-final.xml records 14 Windows passes, including actual public external and hybrid CLI cold/warm cases, valid and stale lease generations, plus original bound evidence reads.
- C:/Temp/s6a/qa31-proof/external-reconstruction-c22-native-owners-final2.xml records 99 Windows passes and 19 passing subtests for native prepaid quota, frozen external continuation, original receipt boundaries and MCP. The first check surfaced two misplaced validation field sets and an original fixture that retained a removed private read. Both original sets moved with their validator. The existing fixture now reads the same row in the same transaction through the SQLite owner, retaining its refusal and budget assertions.
- C:/Temp/s6a/qa31-proof/external-reconstruction-c22-existing-contract-final.xml records 29 existing test passes. C:/Temp/s6a/qa31-proof/strict-subset-scc-c22-receipt.json records 30 to 22 runtime SCC members with the unchanged scan and no new exemptions. The remaining SCC and 17 direct SQL allowances stay open. No production files or real provider calls were touched.

## Decision and checkpoint owner read separation

- Prior clean candidate da767f84e1ce8520ef816e55697403deac6f7547 passed the unmodified normal Git hooks with the native external read and receipt owners.
- C:/Temp/s6a/qa31-proof/owner-decision-native-read-c23-red.xml reproduces the missing independently usable decision read. The exact C:/Temp/s6a/qa31-proof/owner-decision-c23-late-native.xml records eight native Windows passes on the own-connection decision proof, settled late packs, unchanged original spend and actual missing/foreign-generation events.
- C:/Temp/s6a/qa31-proof/owner-decision-c23-contract-final.xml records 29 existing API and source-gate passes. The known-decision local module capability now publishes three additive read operations and preserves the v1 callable shapes.
- C:/Temp/s6a/qa31-proof/owner-decision-c23-external-cold-final.xml records 40 original checks of native checkpoints, exposure and cold/warm main; C:/Temp/s6a/qa31-proof/owner-decision-c23-native-saved-replay.xml adds three real saved-output replay cases. The focused ACK successor group records 11 passes; the batched rollback and wrong event group records two. The original oversized test group reached a Windows timeout and does not count as a pass.
- C:/Temp/s6a/qa31-proof/owner-decision-c23-metrics.json records maximum source size 4641 to 4368 and deferred imports 405 to 399 with the existing scanner. The 22-member runtime cycle and 17 SQL exceptions remain unresolved. Mypy passes all 162 source files. No production data, external calls or real costs were involved.

### Independent native recovery review

The read-only review identified three existing history and delivery cases. C:/Temp/s6a/qa31-proof/owner-decision-c23-shadow-red.xml reproduces a newer decision covering the immutable successor's original decision. C:/Temp/s6a/qa31-proof/owner-decision-c23-outbox-history-red.xml reproduces the old decision disappearing from reads after the ordinary C06 sealer adds a later diagnostic.

The fix authenticates the exact frozen successor binding, verifies the original blocked outbox row against the append-only event prefix, and lets an ACKed successor resolve the historical block for any properly authenticated later binding. An exact retry still requires today's owner permission. New authorization still derives the current state. The original context, attempt, paid response and immutable scope checks remain in use.

C:/Temp/s6a/qa31-proof/owner-decision-c23-controlled-real-ack-final.xml and owner-decision-c23-later-standard-ack.xml each record a native SQLite test with real package, consumer binding, ACK and paid ledger comparison. The former covers the previously blocked authenticated successor. The latter confirms the original blocked-delivery proof remains independently replayable when the previously missing full material is later accepted. Test figures describe offline owner protocol fixtures and actual SQLite, without claiming production authority.

The additional late-delivery replay revealed a distinct old fail: reading the already-registered replacement invoked current dispatch readiness after its original had been delivered. C:/Temp/s6a/qa31-proof/owner-decision-c23-read-vs-dispatch-red.xml records that failure. The repaired history remains readable while an actual paid send is refused with an already-delivered result. Generation adjacency is verified before recursing into a source, including the explicitly corrupted native binding fixture.

The final contract/runtime follow-up reports 35 API/owner cases and 27 late receipt and delivery cases. C:/Temp/s6a/qa31-proof/owner-decision-c23-final-review-boundaries.xml records 16 focused Windows passes including the original source gate; the final original-proof subset is kept separately. A larger group and a separate mixed-scope matrix hit their respective Windows deadlines, so neither is counted. Final source complexity remains open, including the 22-node cycle, 17 SQL allowances, 4368 maximum file lines and 397 deferred imports. Final independent verification and the dual-host and installed matrices remain pending.

C:/Temp/s6a/qa31-proof/owner-decision-c23-original-proof-final.xml records the final eight exact native branch tests with zero failures or skips, including late real ACK, self-reference corruption, exact sealed lineage and genuine old evidence reads.

## Budget read ownership

- Candidate a22b15bdfcfcd874fdda598b488ba955169f4a34 kept the original proof and passed all applicable normal hooks. C:/Temp/s6a/qa31-proof/git-hook-launch-probe/qa31-original-recovery-b2729cf2d78d40cdb2427de029a49b7d/receipt.json records the clean scoped commit.
- C:/Temp/s6a/qa31-proof/native-budget-projection-c24-red.xml reproduces the missing standalone native budget query. C:/Temp/s6a/qa31-proof/native-budget-projection-c24-final.xml records 37 Windows passes on a borrowed native snapshot, legacy policy and unknown-fee preservation, paid reserve/settle handling, existing API boundaries and source coverage.
- The actual budget SQL now lives with budget persistence. The old entry point borrows its original reader and calls that owner. The v18 physical schema and deep checks, one transaction and original money semantics remain active. No real fee or outside network was used.

## One detached physical schema program

- Base 966683d61fd222048e7fa8d0f3300ffc79adc85e was clean on the StockQA isolated branch.
- C:/Temp/s6a/qa31-proof/detached-native-schema-c25-red.xml reproduced the missing independent native program. The old and new native program materials include the initial and fresh schemas and all 26 upgrade steps. Both hash to 9bfc5c3aceb4cb11d3298335fd5dec3e1aeffbbf07866d530cbff6f40a0d2beb.
- C:/Temp/s6a/qa31-proof/detached-native-schema-c25-old-schema-final.xml records 32 Windows passes for actual upgrades, legacy version reads, rollback, consistency and original receipt reads. Existing tests that read removed private DDL aliases now take the same original SQL from the native owner.
- C:/Temp/s6a/qa31-proof/detached-native-schema-c25-contracts-final.xml records 29 existing owner, API and source checks. C:/Temp/s6a/qa31-proof/strict-subset-scc-c25-receipt.json verifies the existing SCC shrank from 22 to 21 and removed research output. No other baseline record or scan boundary changed.
- C:/Temp/s6a/qa31-proof/detached-native-schema-c25-original-payments-final.xml keeps the independent cold native ledger proof, v18 unknown fee and direct public cold/warm regression. Mypy passed 166 source files. All process trees used verified private console launchers and isolated fixture data. No real payment, acquisition or provider request occurred.
- The physical migration lifecycle is in storage. Deep record audit and the full application read projection remain to be split. Latest scanner maximum file 4131 lines, maximum function 595, port width 13. Remaining 21-member cycle, 17 SQL exceptions, 397 deferred imports, original CLI coverage and the full M10 host and release matrix stay open.

## Paid visible archive and original recovery ownership

- C:/Temp/s6a/qa31-proof/paid-archive-c26-red.xml reproduced failure to read a genuine original paid archive from native storage without importing any provider or QuickScan application module. Today the original normal, recovery-only and dual projections all replay by physical and provider IDs through SQLite in a fresh process. The native receipt is read once per lookup. The original bytes, one synthetic outbound request and exactly 1000 fixture micros are unchanged.
- C:/Temp/s6a/qa31-proof/paid-archive-c26-owner-exact.xml records 105 Windows passes for the native archive, original paid/unknown state, write rollback, session continuation, collision, tamper detection and old public compatibility. Storage writer failure is injected at the real archive owner. The three historical test modes and unchanged anti-trick gates passed.
- C:/Temp/s6a/qa31-proof/paid-archive-c26-parser-final.xml and paid-archive-c26-privacy-final.xml record 118 parsing and 23 focused provider privacy passes. A separate wider grouped provider attempt timed out at the private launcher ceiling and was excluded. Mypy passed all 169 source files.
- C:/Temp/s6a/qa31-proof/paid-archive-c26-metrics.json shows one fewer application SQL exception (17 to 16), 385 deferred imports (from 397), 325 package-boundary findings (from 335) and the largest file at 4127 (from 4131). The actual SCC is still 21 members. Linux, real install lanes, remaining architectural metrics and independent M10 acceptance stay open. All fixtures ran without provider fees.

## Hosted PR 6 focused correction

Hosted Linux and Windows checks rejected candidate cdc041e5. Locally reproduced B101 on a Python assert in the native research recovery branch and two collection errors from one removed private owner JSON parser import. The production archive now selects the recorded recovery row directly from its SQLite projection kind. The historical wire test exercises the same original parser through its storage-owner API. The ordered-route tests inherit the repaired fixture import without changing any checks or test selection.

The exact local CI static command passed Black, isort, mypy and Bandit. The local collection of all declared Windows offline roots and the existing marker policy found 4,116 applicable tests without import errors. This check used the offline no-console harness with pytest-benchmark disabled. The 52 affected cases passed. The external IQS route-oracle case is independently marked owner composition, so it was separately run against the local original read-only IQS fixture and passed. The candidate did not run the whole 4,116-case execution; hosted dual-platform execution remains open. No matrix, scanner or gate was removed.

## Hosted 5be49e4 full-suite correction

Linux job 141414562448 in GitHub run 46284699699 reported 68 failed, 4044 passed and 34 successful subtests. The host failed after getting past the earlier static and collection defects. The exact 68 node IDs from hosted stderr were run in one local Windows group, with 68 passing and zero skips in hosted-5be-exact-68-final.xml. Earlier focused evidence also includes 98 real write/rollback/read cases and 158 routing, diagnostics and paid recovery cases. The standalone Windows roots collected 4116 applicable items without error. Black, isort, mypy and Bandit passed the exact hosted static command under the private no-window process tree. No live provider or primary database was used.

The three prior mis-projection branches now corrupt an actual fixture SQLite row and retain the original native immutability trigger by restoring it in the same setup transaction. The checked read is still byte-stable and rejects invalid successor authority separately from preserving the original visible history. Hosted Linux and Windows full execution for this correction remain open. The local collection count is recorded separately from cases executed.

The wider mixed module suite reached the private launcher's ceiling and was excluded. Receipt-bound retry and the original architecture gates were checked as separate groups. The original boundary tests found the new read-only projection was missing from the journal's versioned surface. The owner exposes that native operation directly. Its separate strict write operation and all test rules stay in place.

## Native C06 cold decoder closure

- Isolated checkout C:/Temp/s6a/qard frozen at 9f78c289a8a764d7dddab1f0fc4d94dc1aee8695. The original C06 process control passed and the same actual process with provider imports blocked failed. See C:/Temp/s6a/qard-proof/codec-red.xml. The retained F4 cause follows the original observation replay into provider initialization. The direct writer dependency was separately reproduced in red.xml.
- The pure codec fix passes the same native process and preserves verified original observation, original scope and the actual SQLite and source file byte checks. The exact compatibility, C06, retention, concurrency, registered route and original architecture group passed 153 tests and 15 subtests without skips. See C:/Temp/s6a/qard-proof/codec-focus.xml. Black, isort, mypy and Bandit passed C:/Temp/s6a/qard-proof/codec-static.runner.json.
- Neither the work ledger transaction nor model/config routing changed. All fixtures are isolated and no provider was used. The draft that attempted to move the whole query and audit owner was withdrawn after the original public-surface and architecture tests found a widened cycle. Its exploratory receipts remain local. The next slice must isolate callback-free native readers before separating the full WorkStore implementation.

## Native C06 observation selection and rebinding

- Exact parent `cc1d841b9f0ad5fb82add5e124cfd56502ff8f3a` was checked in the separate `C:/Temp/s6a/qac6` worktree. A real public execution-inspection CLI failed after its import control blocked the delivery writer and provider, despite the original SQLite and its source being intact. See `C:/Temp/s6a/qac6-proof/c06-red.xml`.
- The original Windows C06, sealing, native ledger, historical inspection, public wire and source ratchet group passed 299 tests, zero skips or failures, in 75.58 seconds. The test now cold-reads successfully with both forbidden imports and confirms unchanged source/ledger hashes, zero writes and zero API requests. See `c06-native.xml`.
- The configured full-source Black, isort, mypy and Bandit command passed after using the workflow's Black isort profile. Mypy checked 170 files. See `c06-static-exact.runner.json`. The complete WorkStore/query-base split and exact hosted dual-platform acceptance remain open.
- On the final formatted source, the native CLI, seal, public contract and original unmodified ratchet group passed all 62 tests in 27.76 seconds. See `c06-exact.xml` and its no-window runner receipt. Ready for independent review on this slice.


## Native C06 cold read, deep audit and writer isolation

- Exact parent 3f47dbd3f3cc263fc2192fea1e3f7fffaeee1167, isolated C:/Temp/s6a/qadp. The original C06 CLI failed with a blocked WorkStore import despite the intact recorded source. See C:/Temp/s6a/qadp-proof/c06-workstore-red.xml.
- The same command now verifies the original in a new process with WorkStore, delivery writer and provider imports blocked. The process forbids native writer construction and requires mode=ro for every on-disk SQLite connection. The source and working ledger bytes are unchanged. The C06 source contains an original unpriced response. Separate original archive cases verify the known 1000 synthetic micros and unchanged native receipt, with no new provider request or duplicate accounting.
- The directional evidence in c06-old-scc-strict-delta.json compares the exact clean parent to the isolated result. The original 21-member component split into the two older-member groups of 13 and 6. Two members and three original internal edges disappeared, with zero additions. Only the corresponding legacy inventory entry was updated. The scan rules, source selection and non-cycle inventory are unchanged. The measured maximum file fell from 3959 to 3717 lines.
- The focused native C06, frozen archive, exact schema, historical migration rollback, refresh, work decision, concurrency and original contract group passed 135 tests in 66.95 seconds. See c06-native-cold-final.xml. Hosted and independent review stay open.
- Final formatted C06, original archive and existing public/architecture checks passed all 47 tests in 37.60 seconds. Black, isort, mypy (175 source files) and Bandit also passed. See c06-exact-final-frozen.xml and the c06-*-final-check runner receipts.

## Native work-decision history

- Isolated checkout C:/Temp/s6a/qasv based on df1a381489b9655cf3316bf2f17ad8f76df6de53. The original inspection entry fails under the cold writer-import control. See C:/Temp/s6a/qasv-proof/red.xml.
- The same read entries return the exact original physical proof and recorded resolution. The native synthetic fixture contains one already-settled request and 20,000 micros. The test forbids the old refresh view and writer, requires mode=ro for all file-backed SQLite opens and compares stored receipt, budget and ledger bytes. The cold run and unchanged source ratchet both passed. See exact.xml and its private runner receipt.
- Source comparison records the strictly smaller existing 13-to-12 member component and the removed direct facade queries in ownership-static-delta.json. Hosted testing and independent review remain at ROOT.
- The matching singleton, older v18 quote, compact checkpoint CLI, settled-attempt writer and versioned contracts passed nine targeted cases. See compat.xml.

## Shared native refresh and owner-control inspection

- Exact parent ae38bb75d0a2bd252306ce95be10a6abf95a5e0c, isolated C:/Temp/s6a/qarh. The original public refresh query fails before opening the intact ledger when the old writer is blocked. See C:/Temp/s6a/qarh-proof/red.xml.
- The same cold child can now quote the original budget and use the real owner-controls CLI to return the original retry decision. Native 20,000 micros and one settled request remain unchanged, SQLite opens are read only, and outputs disclose neither physical evidence body nor a new reservation. The test compares complete original ledger bytes and physical records.
- Exact production comparison in strict-owner-delta.json shows the previous 12-member component reduced to eight, with four members and ten edges removed from that component and no added internal edges. The other six-member component is unchanged. Five application SQL findings and related moved obligations disappear without changes to scanners or source coverage.
- The final native refresh, original paid proof, continuation, public interface and unchanged architecture suite passed 118 cases. Ordered refresh concurrency, historical v18 read, original CLI and control compatibility passed 31 more. See native.xml and compat.xml in the proof directory.

## Retained and saved native research proofs

- Candidate based on 5b6a725768607d3f1d3b2cb9e5ddb401f8b4ec6a in C:/Temp/s6a/qaip. Red receipts in C:/Temp/s6a/qaip-proof bind two unmigrated v24 copies. Both actual read routes hit the old sender import. With that restriction removed, V15 also demonstrated a real SQLite missing-recovery-table failure.
- Both archives now succeed in fresh, no-network processes with sender, write and provider imports blocked. Exact archived request counts are 101 and 102, historical actual spend 655435 and 669972 micros, and existing reserved 300000 micros in both copies. The retained physical attempt is still unpriced. The public saved-research CLI returns the two original dispatch proofs, with zero requests and zero database writes. File hashes are unchanged, no migration or sidecars.
- The stock fixture regression cold-reads a valid v25 ledger and compares the original bound attempt, visible output and budget. The primary native tests passed all 73 cases. Exact original proof, public contract and source ratchet receipts are in the same proof directory.
- Source comparison removes three dependencies inside the old components, including both directly back to the sender. Existing cycle memberships remain 8 and 6, with no added internal edges. The scanner is unchanged and the affected historical inventory only reduces.

## Native delivery preparation and publisher separation

- Exact base 406af2fa009292b3ad92a393e17af477ca1523e8 in C:/Temp/s6a/qaws. red.xml real cold ordinary send intent failed precisely while importing the blocked saved-publication workflow.
- The same entry now commits send intent and stops with native exit 73. On reopen the original ready package is uncertain, the second send is denied by that state, and the matching original ACK settles once. The original provider attempt is unchanged. The original public complete/legacy package tests, native recovery, and owner interface suite passed 110 tests and 15 subtests. See native.xml.
- Four native copied-archive publication and authority tests passed in owner.xml. The separate authority.xml case confirmed a revoked publisher cannot write dispatch, the correct original publisher can proceed, and the paid budget rows remain byte-equivalent.
- Exact final replay, old-head ACK rejection and original source ratchet passed four tests in exact.xml. Original static checks cover 181 source files. strict-owner-delta.json reports the actual 8-member component reduced to six, with four internal edges removed and no additions. The other six-member group stays unchanged.

## Native research turn and original continuation budget

- Exact base 881b466001bb0e911929995f4519b67c8042d0e0 in C:/Temp/s6a/qars. The first regression fails on the old loaded session workflow when the same paid original turn is reopened. On the candidate the ordinary writer receives the original duplicate-intent result while the separately cold process returns the original physical receipt. The fixture records one local HTTP call and a settled 1000 micros. The attempted repeat changes neither the original database bytes nor the fee state. See red.xml and runtime-owner-final.xml in C:/Temp/s6a/qars-proof.
- Two unmigrated native v24 archives passed in separate cold tests with all provider, sender, application session and writer imports blocked. Mode=ro, no socket, no added SQLite sidecar. Counts remain 101/102, actual spend 655435/669972 micros, and reserved 300000 micros each. The original unpriced physical response remains unpriced and saved publication links both original receipts.
- The unchanged production scanner records four removed dependencies and elimination of one six-member strongly connected component. It records 49 removed non-owner SQL findings and two removed non-owner SQLite connections. The single existing approved refresh token moved to its common application owner. The same name, initializer and unique instance are shown in owner-graph-delta.json. No scanner change or new allowance.
- The native and transport group passed 423 earlier in the implementation with five optional external IQS integration skips. The final session/intent, continuation/profiles and existing public/architecture group passed 123. The remaining independent journal component and the exact hosted comparison are open.

## Native journal reconciliation and frozen original state

- Exact base 3154dbc462b6995ec183b96d1eb807a9f97cf233, C:/Temp/s6a/qajc. See C:/Temp/s6a/qajc-proof/red.xml and green.xml. A cold subprocess disables all four writing journals, WorkStore, provider modules and network. It reads the prior paid original from a true native read-only SQLite connection, compares exact physical and subject hashes and verifies unchanged original bytes, one request and 20,000 settled micros.
- Deliberately altering the original request receipt hash returns the established rejection. An independent process reads the resulting F4 packet via triage and reconcile, reconstructing its typed cause. Neither inspection call creates a reservation or calls a provider. Both real v24 copies also pass the prior native cold checks at their original fee, request and hold totals.
- The production graph has zero SCCs. The own-rule delta in zero-journal-ownership-delta.json shows 18 deferred imports, 56 cross-owner SQL findings, five alias/export findings, and two obsolete raw-connection exceptions removed. Scanner and coverage stay unchanged. The integrated M10 acceptance table tracks the remaining raw SQL, ambient state, private and size inventory, package runtime and hosted CI.

## Original external-search receipt lookup

- Base 46b62643ff7c70ee4e0a6ae1cfca3f8740937869, C:/Temp/s6a/qab15. The same public CLI formerly rejected the request even with a known operation. See C:/Temp/s6a/qab15-proof/red.xml.
- Cold public tests run with provider, network and logical writer disabled. The lookup preserves first occurrence order, separates missing operations from absent or corrupt ledgers, and the latter emit F4 records that the public reconciliation command can cold-read. Correct and failed lookups leave the original test source bytes and paid state unchanged.
- The same independent IQS B15 fixture has schema v27, original operation and nonexistent ID, and read-only unchanged database hash and totals of 2 original counted requests, 13,000 actual micros and 0 reserved. See iqs-native-positive-negative.json. Cross-owner wiring and release stay with ROOT and IQS.

## Decision write ownership and original confirmation replay

- Base a4c3d561421c30da23d8404af265c2030ddb788f in C:/Temp/s6a/qajw. red.xml contains two real SQLite lock failures while invoking the original owner callback. The same tests now permit the independent process to take and release the lock.
- owner-green.xml also covers an exactly matching competing decision reused once and a conflicting payload rejected on its stored idempotency key. Existing current-owner expiry/revocation behavior remains covered. The original physical pack receipt and once-counted 20,000 micros remain unchanged.
- decision-owner-delta.json shows SCC unchanged at zero, three deferred imports and three non-owner SQL findings removed, and one obsolete store adapter exception removed. The native B15 held-ledger test in C:/Temp/s6a/qab15-proof/native-lock-f4-receipt.json independently verifies typed SQLite lock failure and cold feedback readback on the older fixture.

## Native original send admission and the pause checkpoint

- Exact base ba9158b9c7ce5d4ed6128923ac6e0287948d5d2b in C:/Temp/s6a/qaa. red.xml captures actual single and frozen pack failures due to the old journal import. exact-green.xml confirms that both start without those workflows, reject a missing subject receipt, accept the matching original and prevent a duplicate send. The pack records one reservation and no spend.
- Native C06 subject and question-pack tests passed all 74 cases in native-carriers.xml. The scanner records zero cycles, 291 deferred imports and 192 non-owner SQL findings, down from 305 and 196. 13 raw store adapter entries stay open. See admission-owner-delta.json.
- Local milestone stops here. The separate PR 13 ACK fixture seam correction and any later B15 integration belong to ROOT. The next source group is actual native pack write ownership and the published transaction compatibility seam.

## Native send owner scope retained on the original permit

- Exact released base d16127afe0fddcbcbd254c774fc4560acaa6e7db, isolated C:/Temp/s6a/qa-ctx. Native SQLite RED proved that consuming a permit after leaving the original ambient binding skips the original owner check. A changed owner could pass the last pre-POST check and a valid owner was never consulted. [RED](C:/Temp/s6a/qactx-red.xml)
- The original permit now owns its captured role, ledger and work item IDs. Existing native owner validation uses that isolated scope when the handle is consumed. The valid control consumes once, the changed owner retains the original failure cause, and the exact original attempt and usage remain unchanged. No additional external owner check is added to answer sends.
- Four focused cases, 30 standalone native/architecture cases, and the separately executed real IQS route composition passed. The initial group skipped that composition case because the sibling path was absent. The explicit IQS checkout was the accepted 9c6de473f7faa35fbfe17eba08f647975858d806. [Native](C:/Temp/s6a/qactx-native.xml) · [Composition](C:/Temp/s6a/qactx-iqs.xml)
- This isolates the permit lifetime. Removal of the remaining ambient entry adapters, model runner and journal splits, and the package exit remain in P3-01.

- Initial hosted Linux run 46507987859 found two older external/MCP callers that construct the permit before entering the owner scope. Retirement of ambient selection now preserves late bind only if no original was captured, then pins the first active scope without changing validation mode. 57 native/contract cases plus all four actual IQS composition fixtures passed. [Native](C:/Temp/s6a/qactx-late-scope.xml) · [Composition](C:/Temp/s6a/qactx-late-iqs.xml)
- Independent follow-up reproduced an already-admitted answer consulting an unrelated late owner. Only external retrieval or MCP where the native intent is still deferred may attach a first active scope. A model permit keeps its original binding, including an unscoped admission, through the existing one-shot POST check. Final 62 native and actual IQS composition checks passed with no skips. [RED](C:/Temp/s6a/qactx-unrelated-red.xml) · [Final](C:/Temp/s6a/qactx-final.xml)

- 精确 95b0a82f 通过 Windows 和 Ubuntu 正式 CI，已推 master 并读回确认。[正式 CI](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46514323649)

## Company progress reads the existing owner snapshot

- Two native regressions on 95b0a82f showed that reading company progress connects via the writer lifecycle, even recreating an empty SQLite file when the original ledger disappears. Queries now belong to the native read owner and share one ordered snapshot. The writer's decisions and the read projection use the same original terminal budget fact. The caller sees the original error and no replacement file on a lost ledger.
- True native RED and 62 focused cases preserve company isolation, request counting, result shape and architecture tests. [RED](C:/Temp/s6a/qa-company-snapshot-red.xml) · [GREEN](C:/Temp/s6a/qa-company-snapshot-green.xml)

## External journal reads preserve the original ledger

- Two actual SQLite failures on published 5cef158 demonstrate that read-only lookup opens a writer and can recreate a missing original. Lookup by original operation or request and context-use reads now use one mode-ro transaction in the storage owner. Scope/recovery decisions and the original charge projection share that snapshot.
- The exact candidate passed 237 native cases, 10 subtests, and a separate four-case recomposition against the published IQS consumer. The four native-suite skips were run explicitly with the IQS checkout. No real provider or write to an original was used. Independent review checked the original state, wire, charge and stale/unknown branch.
- [Native RED](C:/Temp/s6a/qa-extern-journal-red-exact.xml) · [Native green](C:/Temp/s6a/qa-extern-journal-owner-native.xml) · [IQS](C:/Temp/s6a/qa-extern-journal-iqs.xml)

## GR-01 StockQA 原生费用与请求身份

- 前序暂存树 0b38245686b4 的 30 个路径保持原有修改。初次 5 个新反例覆盖原 Brave 未计费资料、另一道题的预留、现金及预付 MCP、同一来源的实际费率。原 SQLite 在目标范围中继续保有 invoice、现金占位、调用数与原发出尝试。[首轮 RED](C:/Temp/s6a/gr01-qa-red.xml)。
- 真实 SQLite 与原生适配/协调器的第一轮为 346 项通过、10 个子测试通过、4 项需要显式 IQS 工区。供应商 HTTP 在临时夹具内回放。v28 的历史 MCP 控制响应可只读重开，升级到 v29 后由同一会话继续流程。[首轮验收](C:/Temp/s6a/gr01-qa-external-and-service.xml)。
- 普通 CLI 一次接收多项旧字段时仅记一项弃用诊断。该题已有原结果可按实体、题目、范围或原 work ID 查询。[原参数对照](C:/Temp/s6a/gr01-qa-old-args-accepted.xml)。

### GR-01 服务端执行、复用与冻结

- 费用候选树 d729ca7fe6eff2e03be26614ebdd4ed6047294b3 归入原账本事务、独立来源费率与原请求防重。账本原调价/调限组通过 61 项和 15 个子测试，真实来源费率与交付范围组通过 40 项。[当前账本](C:/Temp/s6a/gr01-qa-active-policy-final.xml) · [费率和交付范围](C:/Temp/s6a/gr01-qa-fare-scope-results.xml)
- 指定部署与原工作可用 stockqa refresh-admission CLI 的 --config、--native-task-bundle（或已部署 --question-manifest）定位。main_with_llm.py 使用 --refresh-admission-config 与相同原任务；普通执行不需历史确认、费用同意或另外的 owner/authority 路径。原作业恢复用 --seal-deliveries --recover-checkpoints，封存用 --seal-deliveries，共享恢复追加 --company、--require-search、--shared-company-config。旧 IQS 的 --config 与 --confirmation-id（没有 task/manifest）首次登记和 registered-permissions 仍在过渡使用，Stage 2 切换后一起删除。
- 公开执行、原生报价、物理 pack、共享引擎选择的一组 112 项中 111 项通过。真实 CATL 输入、恢复和封存已通过时，最后一步共享报告暴露旧确认别名依赖。修复后以原 102 笔账本、原任务两个物理成员和原五份输入完整重开，整个公开链通过；全程真实新收支为零。[整组原始回执](C:/Temp/s6a/gr01-qa-native-public-batch.xml) · [完整原件链复验](C:/Temp/s6a/gr01-qa-native-shared-recovery.xml)
- 基线 3cd08f63fdd094f90b2f0454abe43923e2160d86；归档阶段的候选树交总控与 StockWiki 进行公开联合、托管 CI 和发布。本地没有合并或改变任何生产数据。

服务端源码冻结树为 fa6ced7ef70d664d2ab114d30590341938aa6992。[首次登记的现行消费者](C:/Users/郑曾波/Projects/invest-quick-scan/scripts/iqs_scan/workbench/dashboard_prepare.py:1138) · [旧登记状态读取](C:/Users/郑曾波/Projects/invest-quick-scan/scripts/iqs_scan/workbench/dashboard_execution.py:490)。

冻结后增量 mypy 报告 4 个文件共 6 项。补足原请求、物理成员和 SQLite 行的类型，费用预留先在写事务绑定原任务，预览直接复用同一已停机 SQL 谓词。费用规则、SQL 条件和执行次序照旧。4 个原报错文件在同一类型复验中通过，业务验收沿用上述公开链。[原类型回执](C:/Temp/s6a/gr01-qa-native-typecheck.log) · [四文件复验](C:/Temp/s6a/gr01-qa-native-typecheck-final.log)。

## 2026-12-03 · GR-01 hosted CI batch

Hosted CI on 8d1e3b15 found 34 failures on Windows and 35 on Ubuntu. Grouped remediation keeps physical dispatch identity with the original attempt, resolves previous C06 work from its actual source inputs, and moves raw reads and dependency imports to their owning boundaries. The transport group passed 22 checks. The runtime group passed 205 of 207 on its first run, then passed the two affected tests after aligning the fixtures with the actual structured budget outcome and registered subject. The combined architecture assertions passed. The two explicitly historical IQS acquisition endpoints remain compatible until Stage 2.
