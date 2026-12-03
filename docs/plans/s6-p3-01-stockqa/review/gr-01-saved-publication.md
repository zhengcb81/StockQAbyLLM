# GR-01 已付研究原件与历史检查点

2026-12-03。从 StockQA 正式基线 `3cd08f63fdd094f90b2f0454abe43923e2160d86` 核对同一宁德时代任务。两个工作成员是 `IQS_12` 与 `IQS_16`，对应同次 SDK 响应 `4d46a825-728f-4372-8947-26ec3737ff3f`。原任务文件 SHA-256 为 `8446eedafc292069ac1b200f2a79bc126d856a659b76c83359ddf815b50ea3b5`。原生输入中 391,056 字节的 `authority.json` 由任务和主体绑定共同引用，SHA-256 为 `39e27d3e745f5b4171e3fee68825d5c588696627b82f475584bff75b84d8aa96`。

`evidence_epoch_sha256` 标识回答校验当时使用的证据板状态。Company Agent 的 `src/iqs_company_agent_lab/public_port.py:218` 从任务创建校验器，核对回答后从证据板读取此值。`src/iqs_company_agent_lab/evidence.py:123` 按该版本的规则散列证据板条目与适用上下文。原任务内另有独立的 `raw.evidence_epoch_ref`，指向证据板原文件，其字节 SHA-256 为 `20fd74fa4a5614dbe781e62bf3a3dd183a99954a127b7b7f32e9747b3502bac2`。

旧 `public02/test_public_native_publication0/publication-request.json` 与当前公开 QA 从原库重新派生的完整 decision，仅证据板校验摘要不同。历史值为 `997cdb4fdb856f0252736e4fcff8765bbb67f105ce60e93903286769ad64efd5`，当前组件返回 `57cdb8459cfde83fd10b68b53cdb6a1936328398f9e3673de00e2c789a246e3d`。同一归档的 `temp/realpub-prep/publish-copy.sqlite` 已持久保存两个旧检查点、两份 outbox 和当时的确认收据。`fixtures/actual102-uncertain.sqlite` 则保留了 102 笔预算记录、有原回答、尚待发布的现场。验收分别使用两个数据库的独立副本。

历史冷读以原检查点、原 SDK 回执、任务字节、原主体、工作代次和已封存包为准；返回当时的校验摘要及原收据。新要求发布时，所属组件从同一原始输入派生当前 decision，StockQA 将收到的整件与原库核对。变更的主体、代次、原件字节或无法验证的决策仍须给出实际失败。这个区分无需历史哈希白名单。

StockWiki 原生供读使用 `stockwiki.work_decision_inspection/1.3.0` 的 `request.decision_request` 和 `publication_source`。后者指定任务文件及其 SHA，以及操作者已选 StockWiki 工作区 `config` 下的部署文件。实际消费目标与 ACK 留给原 outbox 处理。仅本地发布时，工作为 `result_ready`，包为 `ready`。

## 公开入口复核

真实原始的跨进程 QA 验收收据在 `C:/Temp/s6a/grqapub-owner-mpcqu5ti/acceptance.json`。StockWiki 所属工程独立发起的 QA 1.2.0 只读预检，随后两个新进程使用同一原生任务、同一 SDK 和隔离账本调用 QA apply。三次得到的决策 SHA 为 `66b19a76bf52e5a3e170bb496c9bc33053da0c93493c6161212e729b4f5391be`。两个工作成员各封存一份包，第二次返回原收据，接收端绑定数为 0。历史 102 行预算逐字段不变，内容摘要为 `43f33d7ae04d256c9ba78b9c1efe60e64db6360b48b3b946c90a53e2d3491eb6`；原 SQLite SHA 为 `b84f1118b3fc67b22f0aec6009e3461b21b43fa5b0b553a685e9f108e50ccdc2`。外部供应商调用数为 0。

已封存的旧库也经 StockWiki 实际调用的 QA 预检选项复核。相同原件的 `--intent` 新点击和 `--request` 历史整件曾均 exit 2，见 `C:/Temp/s6a/grqa-previews-k9pp40op`；复用本地发布的原件查找后，两次都 exit 0。原请求 SHA 为 `ef2b43fe209b8aae737b2585711b5deb239dcbccdab80a5d7925c7b3d63565b3`，冷读证据保存在 `C:/Temp/s6a/grqa-previews-zw0wzi3j`。换成当前组件真实算出的 epoch 时，apply 仍返回原先的确认号与包；伪造 epoch、主体、原件或代次均被拒绝。已付原件只读预检还覆盖现行预算由 25 降为 1，两个公开模式都能读取原派发。替换原成员实际币种会失败。该组收据为 `C:/Temp/s6a/grqapub-epoch-budget-check.xml`。

StockWiki 的存储身份来自原工作区。把历史 CATL 的 StockWiki 数据库直接复制到另一位置，会改变该库身份；原 IQS 派发回执正确拒绝这个副本。QA 上述 1.2.0 原件收据与 StockWiki 1.3.0 输入契约分别验收，整条 StockWiki 同源进程验收由总控在两个服务端源码冻结后联合执行。

旧生产器也会在 `raw.native_inputs` 记录 C06 的绝对数据路径而不输出 `owner_binding`。该任务的 QA 账本按 task、SDK、attempt 固定原回答。C06 3.0.0 的逐题上下文自带原主体，封包入口核对它与冻结的工作及派发收据。读取两种任务表示均按原任务记录的 C06 字节 SHA 定位。历史原包及字段保持原样，初始红例见 `C:/Temp/s6a/grqa-old-task-99qgxaaq`。

最终源码及测试的初始冻结树为 `649687b2645961a3b94ff8facb368750fcd6ad58`。一次定向运行覆盖原 `temp/s2c763fd6` 任务写入与冷读、相同 SDK 的其他任务以及其他主体的有效 C06 文件，1 项通过。另按两份已保存的真实 CATL 预检收据逐题核对 `receipt.dispatch_request.work_attempt_id` 和原工作，并验证两种公开模式返回同一组派发。该运行记录为 `C:/Temp/s6a/grqapub-grouped-native.xml`。Ruff、Black、isort 与四个源码模块的 mypy 均通过。

较早的八组回归在 `c3ed259ddac6395a49b01f91609fff92f6308bcd` 上 115 项通过。随后 `d5ba42379f76e5aede034f2ef50c4b3250676670` 上 114 项通过，1 项新断言错误地将派发回执的工作尝试标识当作顶层字段；最终运行已用原回执复核修正。完整 StockWiki 1.3.0 待服务端全批联合验收。该环节将原样 inspection 交给 `src.utils.quick_scan_work_decision_apply_cli --ledger <隔离的原 QA 库副本> --request <StockWiki 1.3.0 的公开输出> --owner-workspace <注册原派发的 StockWiki 工作区>`。联合材料保存在 `C:/Temp/s6a/grsw-j94koyj8`，使用其中 `qa3/native.sqlite` 的副本与原 `owner-workspace`。
