# P3-01E 验收记录 · StockQA 洁净安装与公开命令业务验收

- 基线 SHA：`7773f770ae84824d264aefe318e7fab34a84fc5b`（分支 `codex/s6-p3-stockqa-installed-acceptance`，工作树干净）
- 驱动：`tools/installed_acceptance/driver.py`（仅标准库，Windows/Linux 同一入口，总控可在合成 SHA 上原样重跑）
- 机器回执：`receipts/windows.json`、`receipts/linux.json`（schema `stockqa.installed_acceptance_receipt/1.0.0`）

## 安装与依赖验真（两平台一致）

| 平台 | Python | wheel SHA-256（前16） | 安装发行版 | 版本绑定 | RECORD 校验 | 导入探针 |
| --- | --- | --- | --- | --- | --- | --- |
| Windows 11 | 3.13.9 | `3a07057d31e40f57` | 63 | 0.1.0 ✓ | 全部 63 个发行版 ✓ | site-packages/src/cli/entrypoints.py |
| Linux（WSL2 Ubuntu） | 3.12.3 | `a12776ad43e4cbc3` | 63 | 0.1.0 ✓ | 全部 63 个发行版 ✓ | /…/lib/python3.12/site-packages/src/cli/entrypoints.py |

- wheel 元数据契约：METADATA 的 Name/Version 与 pyproject 一致，无条件 `Requires-Dist` 与 pyproject 基础依赖逐条相等，`[docs]`/`[dev]` extra 依赖与 `extra ==` 标记逐一核对（`metadata_contract_verified: true`）。
- 账本哈希入回执：C06 冷跑账本（win `17f460070a11…` / lin `8e204faa44ca…`）、ACK 结算后账本、冻结原账本（win `73cee81dd80d…` / lin `eca474237040…`）均记录于对应用例；31 个原 observation id 随 ACK 用例保存。

- 源码隔离：`git archive HEAD` 解包，无 `.git`，独立构建环境（pip 构建隔离）。
- 依赖来源：62 个依赖 wheel 先解析入 wheelhouse，安装用 `--no-index --find-links wheelhouse`（含 `[docs]` extra，共 63 个发行版）；每个非引导发行版都匹配回 wheelhouse 文件，`pip check` 通过。
- 两平台 wheel SHA 不同是 zip 时间戳差异，内容打包清单一致（file_count 相同）。

## 命令覆盖（18/18，非 --help）

| 命令 | 用例 | 实际业务结果 |
| --- | --- | --- |
| stockqa | basic_mode / startup_failure_f4 | 本地占位管线 2 题成功；缺配置 → 退出 1 + F4 原生回执 |
| stockqa-basic | local_pipeline | 同上成功路径 |
| stockqa-with-llm | c06_cold / c06_warm_reuse / c06_seal | 31 题冷跑全部 `result_ready`；复用 0 模型调用；封存 31/31 |
| stockqa-llm | llm_pipeline | 旧管线经合成 HTTP stub 完成 2 题分析并写出报告 |
| stockqa-execution-inspect | settled_projection / invalid_request_rejected | 冻结原账本（`c06_execution_ledger.sql`，SHA 钉死）迁移后原 observation `verified`；非法请求退出 2 + F4 |
| stockqa-continuation-bank | bank_bindings | 真实账本上无 owner-refresh 绑定 → 原因 `existing_work_binding_unavailable` 退出 2 |
| stockqa-delivery-scope | inspect_scope | 只读投递目录投影 31 条 |
| stockqa-delivery-control | bind_receiver / acknowledge_delivery | 真实写：31 条 consumer binding；原 ACK 落账后 work 全部 `delivered` |
| stockqa-model-policy | policy_read | provider 策略投影（read） |
| stockqa-registered-permissions | unregistered_confirmation | 未注册确认 → 原始拒绝原因退出 2 |
| stockqa-refresh-admission | input_locations / confirm_without_owner | 输入路径投影成功；无 owner 运行时 → 拒绝且账本字节不变 |
| stockqa-refresh-inspect | policy_route_inspection | 预算策略+路由一致的检查信封 |
| stockqa-work-decision-inspect | owner_controls_projection / invalid_intent_rejected | 原 journal 只读投影 2 行；非法 intent 退出 2 + F4 |
| stockqa-work-decision-apply | rejected_without_owner | 无 owner 检出 → 拒绝且账本字节不变 |
| stockqa-feedback-owner | runtime_history / triage_and_get_action | 原失败 run/attempt、阶段、退出码、费用状态还原；triage 复原 `needs_evidence` + 原诊断；get-action 持久回放 |
| docs-build | real_site_build | 真实 mkdocs 站点构建（site/index.html） |
| docs-serve | real_http_serve | 默认 127.0.0.1:8000 HTTP 200 后干净停止 |
| security-scan | installed_contract | 安装态行为记录（见缺陷） |

## F4 与终态证明

- 启动失败（`stockqa --mode basic --config 缺失`）：原生回执进入 `RESEARCH_FEEDBACK_DIR`，`runtime-history` 还原 `invocation_status=failed`、阶段 `cli.started→cli.exited(1)`、费用状态 `unknown`（basic.run 不属于 local-only 阶段，为原行为）、根因 `ProjectFileNotFoundError`/`basic.run`。
- `triage` 用真实 observation 行复原 `needs_evidence` + 原诊断；`get-action` 从 durable state 回放同一结果。
- 真实账本哈希在拒绝型用例（refresh-admission、work-decision-apply）前后逐字节比对不变。

## 安全边界

- 子进程 audit hook：除 docs-serve 的 127.0.0.1:8000 外拒绝并记录全部网络事件；每用例 `network-attempts.jsonl` 均不存在。
- 写边界限定在用例根目录；LLM HTTP 边界以进程内合成 stub 替换并记录发送。全程零真实供应商、零真实目录。

## 记录的产品缺陷

- `PROD-security-scan-installed-path`（P2）：`security-scan` 以 `Path(__file__).parent.parent` 解析 `pyproject.toml`，安装后指向 site-packages，安装态永远找不到项目配置。最小复现：空目录运行安装后的 `security-scan` → `Error: …\site-packages\pyproject.toml not found`，退出 1。证据见两份回执 `defects[0]`。修复归属打包 owner，本卡不改。

## 独立复核（交付前）

独立 agent 只读复核结论：**COVERAGE AND BINDING VERIFIED**。其提出的问题已在最终回执前修复：

- E-1 两平台回执均由最终驱动一次完整运行生成（Windows 回执此前缺 verify 块的问题已消除）。
- E-2 `security-scan` 用例增加安装态退出契约（0=完整扫描或 1=pyproject 查找失败），并加打包互锁：wheel 缺 `scripts/security_scan.py`（P1 打包缺陷）会直接判该用例失败。
- E-3 `registered-permissions` 断言改为必须同时满足协议与规范原因码（消除优先级绕过）。
- E-4 RECORD 重哈希扩展到全部 63 个已安装发行版。
- E-5 修正 `continuation-bank` 用例预期描述、ok 断言的误导性 detail、wheel entry_points 读取的前缀大小写。

复核报告全文见 `handoff.md` 附录。

## 未决事项（移交总控）

1. 合成 SHA 上由总控重跑同一驱动并并线（卡面要求）。
2. `security-scan` 安装态路径缺陷（P2）修复，归属打包 owner。
