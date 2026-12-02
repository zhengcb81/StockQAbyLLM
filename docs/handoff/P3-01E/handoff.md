# P3-01E 交接 · StockQA 洁净安装与公开命令业务验收（B-03）

**2026-12-02 正式接收。** 此文件记录作者在 `7773f770` 的初始实测。最终修复、双平台复验、独审与合并的唯一当前入口是[本仓 PWF 发布记录](../../plans/s6-p3-01-stockqa/progress.md)。下文的安装态扫描故障、opt-in 说明和旧回执均按当时版本留存。

父卡：P3-01（`docs/plans/s6-p3-01-stockqa/task_plan.md`，M10/AP-03）。
开工基线：`7773f770ae84824d264aefe318e7fab34a84fc5b`（分支 `codex/s6-p3-stockqa-installed-acceptance`，工作树干净）。

## 交付物

| 交付物 | 位置 |
| --- | --- |
| 验收驱动（仅标准库，可跨平台重跑） | `tools/installed_acceptance/driver.py` |
| 驱动说明与重跑指南 | `tools/installed_acceptance/README.md` |
| 专用测试（随常驻套件跑） | `tests/unit/test_installed_acceptance_driver.py`（8 项，全过） |
| 专用测试（全量驱动，opt-in） | `tests/integration/test_installed_acceptance.py`（`STOCKQA_INSTALLED_ACCEPTANCE=1`，默认跳过） |
| 验收记录 | `docs/handoff/P3-01E/acceptance.md` |
| 机器回执（schema `stockqa.installed_acceptance_receipt/1.0.0`） | `receipts/windows.json`（sha256 前12 `d0de9f514cad`）、`receipts/linux.json`（`278c41566480`） |
| 机器可读交接 | `handoff.json` |

## 实际执行结果

- **Windows 11（Python 3.13.9）**：源码隔离（`--source-sha 7773f770…` 钉住卡面基线）→ 独立构建 wheel `3a07057d31e4…` → wheelhouse 62 个依赖 → `--no-index` 安装 `[docs]` extra 共 63 发行版 → 全部溯源自本次安装、wheel 元数据与 pyproject 契约逐一断言、RECORD 全量重哈希通过、版本绑定 0.1.0 → 26 用例（18 命令全量真实业务行为）全部通过。
- **Linux（WSL2 Ubuntu，Python 3.12.3）**：同一基线 SHA 的隔离源码树 → 同一流程 → wheel `a12776ad43e4…` → 63 发行版验真 → 26 用例全部通过。
- 测试目录恢复：两平台的验收临时目录（`C:/Temp/s6a/acc-final5-win`、`/tmp/p3-01e/run5`）由 `--keep` 保留供复查，回执 `restored_dirs` 如实记录；未加 `--keep` 的运行会自动清理。
- 共享文件按既有交接惯例最小增补（先例：QA-C06-02 lane 与 B01-b pilot lanes）：`.gitignore` 追加本卡 handoff 机器回执的 3 条反排除；`.secrets.baseline` 登记本卡 3 个含 SHA-256 哈希的 JSON（136 条，全部为内容哈希非凭据）。pyproject、CI 配置、src/ 与其他在途测试零改动。
- 全程零真实供应商、零生产目录：子进程 audit hook 拒绝并记录所有非回环网络事件（docs-serve 仅允许 127.0.0.1:8000），LLM HTTP 边界以进程内合成 stub 替换并记录发送，费用状态按原行为如实记录（启动失败=unknown，CLI 本地阶段=not_applicable）。

## 命令清单与结果（18/18）

见 `acceptance.md` 的覆盖表；回执 `command_cases` 逐命令映射 26 用例。要点：

- 4 个核心入口全部真实执行（本地管线 2 题、LLM 旧管线 stub 2 题、C06 31 题冷跑 `result_ready` → 复用 0 模型调用 → 封存 31/31）。
- 11 个 utility 在真实安装账本上执行真实读写（含 delivery-control 的 consumer binding + 原 ACK 结算写账本、work 项转 `delivered`），拒绝型用例均逐字节验证账本不变。
- `stockqa-feedback-owner` 以真实 F4 失败回执证明原 run/attempt、阶段链、退出码、原失败原因（`ProjectFileNotFoundError`/`basic.run`）、费用状态与 durable 回放。
- `stockqa-execution-inspect` 用钉死 SHA 的冻结原账本（`tests/fixtures/c06_execution_ledger.sql`）证明原 observation `verified`。
- 3 个工具命令：`docs-build` 真实构建站点、`docs-serve` 真实 HTTP 200、`security-scan` 记录安装态契约（见缺陷）。

## 实际成功与失败

- 成功：26/26 用例 × 2 平台（回执逐用例逐断言可核）。
- 失败用例：无。
- 已记录产品缺陷（未修复，移交 owner）：
  - **PROD-security-scan-installed-path（P2）**：安装态 `security-scan` 以 `Path(__file__).parent.parent` 找 `pyproject.toml`，永远指向 site-packages，最小复现＝空目录运行安装后的 `security-scan`（输出 `Error: …\site-packages\pyproject.toml not found`，退出 1），两平台一致。修复归属打包/工具 owner；本卡不改产品与打包清单。

## 独立复核

交付前由独立 agent 只读复核覆盖与同版绑定，结论 **COVERAGE AND BINDING VERIFIED**（全文见对话记录；要点如下）：

- 覆盖：18 命令均有真实行为用例，无 --help/跳过替代；驱动自带覆盖闸（缺命令即报 `launch coverage missing`）。
- 同版绑定：wheel 0.1.0 == installed 0.1.0 == pyproject 0.1.0；RECORD 重哈希；wheelhouse 溯源；空目录导入探针落在 site-packages。
- 其 5 条改进项（Windows 回执完整性、security-scan 机器契约+打包互锁、permissions 断言优先级、RECORD 全发行版重哈希、描述漂移）已全部在最终回执生成前修复并复跑两平台通过。

## 总控并线事项

1. 在合成 SHA 上重跑同一驱动（`python tools/installed_acceptance/driver.py --repo-root <合成检出> --out-dir <空目录>`，Windows/Linux 各一次），核对回执后并线本卡分支。
2. `security-scan` 安装态路径缺陷（P2）转交打包 owner；修复后驱动用例的安装态退出契约（0=扫描完成 / 1=该特定查找失败）需同步更新。

## 本卡边界（未触碰）

- 工作树、运行源码（src/）、打包清单（pyproject）、CI 配置、其他在途测试：零修改。新增交付物之外仅按既有 handoff 惯例增补 `.gitignore` 反排除与 `.secrets.baseline` 登记（见上文）。
- 三组件 owner 运行时相关的完整 apply/admit 成功路径（P3-01D/IQS 域）、外部 operation 注册的 found=true 投影、15-of-15 日志覆盖全矩阵：按 M10 表保持其既有 owner 契约，本卡未重叠。
