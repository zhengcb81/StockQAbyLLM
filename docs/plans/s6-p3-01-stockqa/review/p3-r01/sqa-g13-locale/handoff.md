# SQA-G13 子项 · 外部检索的语言标签 — 交接报告

## 2026-12-02 · 总控正式验收

本子项通过并入 `master` 的 `6c8280764921cd139aa90ddb380b15d84bf0425b`。冻结源码 `99595fd24626d8c35dc9ed9bef1784649099bd9a`，作者源 `83ae8e30` 及交接提交 `64202dab` 保留在合并历史。[PR #24](https://github.com/zhengcb81/StockQAbyLLM/pull/24)

接收复验发现，原放宽版还会拒绝不同大小写、可合法展开的扩展和私用标签。其 35 字符上限来自 RFC 对存在有限缓冲区时的最低兼容要求。现在按实际结构验真，不改变账本冻结字符串，不新增字符数量门禁。三版 schema 由测试与同一份语法对齐。[RFC 5646 第 2.1 节和第 4.4 节](https://www.rfc-editor.org/rfc/rfc5646.html#section-4.4)

Brave 在边界只接收到其公开枚举支持的市场和语言。脚本或地区无对应时沿同一语言选取最接近的支持项，市场不支持则用 `ALL`。语言无支持项时省略语言参数，并明确记录会落入供应商默认。没有新增能力探测、重试或付费调用。其它供应商继续沿原有传输协议。[Brave OpenAPI](https://api-dashboard.search.brave.com/openapi.json)

实测旧候选 21 项误拒、46 项基线对照通过。新候选定向 296 项通过，4 项既有 IQS 可选协同检查没有发现 checkout，照旧跳过。正式 CI 的 Windows 与 Ubuntu 分别通过 4261、4257 项，各另有 34 个子测试。各测试使用合成凭据和离线 HTTP 对照，已清理独立测试目录。在项目外从本次实体 wheel 验证了三个配置版本和公开入口，三个标签分别为 54、14、10 字符。独审见 [接收收据](owner-acceptance.json)。[双平台 CI](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46994364679) · [文档检查](https://github.com/zhengcb81/StockQAbyLLM/actions/runs/46994364675)

## 作者阶段记录

## 子项与父项状态

- **子项**：SQA-G13 · 外部检索的语言标签（冻结计划 locale 从 `[a-z]{2}-[A-Z]{2}` 放宽为 RFC 5646 结构化标签；Brave 适配器按供应商字段表达）
- **父项其余 OPEN**：SQA-G13 的摘要条数、响应大小、token、pack、其他 G13 子项继续 OPEN；费用、已付授权、重试、去重、安装和其他仓库仍由原 owner 处理。门禁台账见 company-wiki `docs/plans/ecosystem-quality-audit-2026-11-27/p3-runtime-gate-relaxation.md`（SQA-G13 RELAX 行），整卡见 `harness_lanes/p3-r01-stockqa-remediation.md` 所述 PWF。

## 基线与版本

- **原基线**：`4b53ea2f257fe32aeb6d99aea643f4f3c7e7b4f3`（业务基线 `36828c48141fd5cbdcad2577e04be3de6c882ed5` 合并 PR #23 之后仅更新 4 份安装卡文档；起点未快进，业务文件比对一致）
- **功能提交**：`df3c2beb4f98573c2b96cc511c23dd23d85d60d8` — Carry RFC 5646 locale labels through frozen external plans（7 文件，+404/−11）
- **独审修复提交**：`83ae8e30f098c7874f58d2d85a30165aadd7d69f` — Reject trailing newline in frozen policy locale patterns（4 文件）
- **最终源码**：`83ae8e3`，分支 `codex/s6-p3-r01-stockqa-remediation`，发布线 `master`
- **分支与候选**：已推送 origin（`69ac40f`，含本报告）；PR 创建入口：https://github.com/zhengcb81/StockQAbyLLM/pull/new/codex/s6-p3-r01-stockqa-remediation — 由 ROOT 接收并协调并线到 master

## 改动内容

| 文件 | 变化 |
| --- | --- |
| `src/core/quick_scan_locale_values.py`（新增） | 纯 RFC 5646 解析器 `parse_external_locale`：语言 2-8 小写字母、文字体系 4 字母 Titlecase、地区两位大写字母或三位数字、RFC 形式变体、35 字符上限（RFC 5646 §2.1/§4.4）；无 I/O，计划边界与 provider 消费同一语义 |
| `src/config/quick_scan_external_values.py` | `validate_external_plan` 的 locale 校验改用共享解析器；错误消息保持 `invalid external plan locale` |
| `src/config/quick_scan_search_policy_v1_{1,2,3}.schema.json` | `execution_plan.locale` pattern 同步放宽 + `maxLength: 35`；pattern 为 `^(?:BODY)(?!\n)$`（见独审修复） |
| `src/providers/external_search_provider.py` | `fetch` 入口校验用同一解析器（消息保持 `external locale is invalid`）；新增 `_brave_locale_params`：`country`=字母地区原样、数字地区/无地区退化到供应商文档的全球范围 `ALL`；`search_lang`=语言+可选文字体系小写，既有 `zh-CN`→`zh-hans` 兼容保持；变体无供应商字段，明确退化到支持的内容语言；非 Brave 分支不变 |
| `tests/unit/test_s6_external_search_locale.py`（新增） | 46 个测试：计划边界正负例、三版本 schema 放行/拒绝、Brave 参数矩阵与账本读回、无地区参数 provider、全链路 1.1.0 策略、HTTP 次数（合法 1 次/非法 0 次）、冻结意图不可偷换 |

既有 `en-US` / `zh-CN` 冻结记录、缓存身份（`external_operation_cache_key` 含完整计划原文）与已有请求行为不变；账本无需迁移。

## RED 证据（基线 `4b53ea2` 实测）

- `validate_external_plan`：`en-US`、`zh-CN` 原样返回；`en`、`zh-Hant-TW`、`es-419`、`de-CH-1901` 全部 `ValueError("invalid external plan locale")`
- provider 旧入口：三个新标签均被 `[a-z]{2}-[A-Z]{2}` 门拒绝；`en`（单段）与 `zh-Hant-TW`（三段）即使放行也会在 `locale.split("-")` 解包处崩溃；`es-419` 会把 `419` 当国家码发送
- 既有测试基线：`test_external_search_provider.py` + `test_quick_scan_external_context.py` = 226 passed, 4 skipped
- RED 运行（新测试文件对旧实现）：14 failed, 31 passed——14 个失败全部是新语义正例（计划边界 1、三版本 schema 放行 9、Brave 映射 1、无地区参数 provider 1、全链路 1、冻结意图不可偷换 1）；31 个通过均为旧行为锚与负例锚

## GREEN 与静态检查证据（最终源码 `83ae8e3`）

- 验收命令与退出码（Windows 私有控制台上执行；证据运行经 `C:/Temp/s6a/p3-win-private-tree-v2.ps1` 同款离线隔离约定，仅合成凭据）：
  ```
  python -B -m pytest -q -p no:cacheprovider --basetemp=<全新目录> \
    tests/unit/test_s6_external_search_locale.py \
    tests/unit/test_external_search_provider.py \
    tests/unit/test_quick_scan_external_context.py
  → 272 passed, 4 skipped, exit 0
  ```
  （4 skip 为既有 IQS 可选集成测试，基线同样 skip。注意：basetemp 必须用全新目录，复用旧目录在 Windows 上因残留文件锁产生大量假 ERROR。）
- 证据提交：`df3c2be` 上 271 passed, 4 skipped, exit 0；`83ae8e3` 上 272 passed, 4 skipped, exit 0（新增 `en-US\n` 拒绝用例）
- 静态检查（black 26.5.1 / isort 7.0.0 / mypy 1.19.0 / bandit 1.9.3，与 `requirements-lock.txt` 同版本）：black、isort（`--profile black`，CONTRIBUTING 约定）、bandit exit 0；mypy 改动文件 0 错误，39 个错误为基线既有（分布在 4 个既有测试文件，经 import 链带入，stash 对比确认）
- pre-commit hooks 全部通过（trim whitespace、black、isort、mypy、detect secrets 等）

## 独审与复验

- **第一轮独审（df3c2be，独立 agent 通读完整 diff 并复跑）**：通过；1 项非阻塞发现——jsonschema 以 Python `re.search` 实现 pattern，`$` 匹配结尾换行前，`load_search_policy` 会放行 `en-US\n`（下游 `validate_external_plan` fullmatch 拒绝、fail-closed 零请求，但违反"schema 与解析器同判"）。
- **作者修复（83ae8e3）**：三份 schema pattern 改为 `^(?:BODY)(?!\n)$`，测试参数化补入 `en-US\n`。
- **复验（83ae8e3，另一位独立 agent）**：pytest 272 passed, 4 skipped, exit 0；同判抽查 `en-US\n`→`SearchPolicyRejected` 且 `parse_external_locale`→`None`（同判），`en-US`/`zh-Hant-TW`/`es-419` 均 ACCEPTED；工区干净。**通过交接。**

## 复现

```bash
cd C:/Temp/s6a/qa-r01
git checkout 83ae8e30f098c7874f58d2d85a30165aadd7d69f
python -B -m pytest -q -p no:cacheprovider --basetemp="C:/Temp/s6a/locale-repro-tmp" \
  tests/unit/test_s6_external_search_locale.py \
  tests/unit/test_external_search_provider.py \
  tests/unit/test_quick_scan_external_context.py
```

预期：272 passed, 4 skipped, exit 0。
