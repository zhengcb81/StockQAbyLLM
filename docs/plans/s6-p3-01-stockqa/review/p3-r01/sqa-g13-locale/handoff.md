# SQA-G13 子项 · 外部检索的语言标签 — 交接报告

## 子项与父项状态

- **子项**：SQA-G13 · 外部检索的语言标签（冻结计划 locale 从 `[a-z]{2}-[A-Z]{2}` 放宽为 RFC 5646 结构化标签；Brave 适配器按供应商字段表达）
- **父项其余 OPEN**：SQA-G13 的摘要条数、响应大小、token、pack、其他 G13 子项继续 OPEN；费用、已付授权、重试、去重、安装和其他仓库仍由原 owner 处理。门禁台账见 company-wiki `docs/plans/ecosystem-quality-audit-2026-11-27/p3-runtime-gate-relaxation.md`（SQA-G13 RELAX 行），整卡见 `harness_lanes/p3-r01-stockqa-remediation.md` 所述 PWF。

## 基线与版本

- **原基线**：`4b53ea2f257fe32aeb6d99aea643f4f3c7e7b4f3`（业务基线 `36828c48141fd5cbdcad2577e04be3de6c882ed5` 合并 PR #23 之后仅更新 4 份安装卡文档；起点未快进，业务文件比对一致）
- **功能提交**：`df3c2beb4f98573c2b96cc511c23dd23d85d60d8` — Carry RFC 5646 locale labels through frozen external plans（7 文件，+404/−11）
- **独审修复提交**：`83ae8e30f098c7874f58d2d85a30165aadd7d69f` — Reject trailing newline in frozen policy locale patterns（4 文件）
- **自查补强提交**：`2e5b3f2d67463865146a5f7af6089a8e0ae666d0` — Cover all three policy versions for each relaxed label shape（测试参数化：三版本 schema 对原输入 `en-US`、无地区 `en`、文字体系 `zh-Hant-TW`、数字地区 `es-419`、变体 `de-CH-1901` 逐一显式放行）
- **最终源码**：分支顶端 `codex/s6-p3-r01-stockqa-remediation`（含本报告），发布线 `master`
- **分支与候选**：已推送 origin；PR 创建入口：https://github.com/zhengcb81/StockQAbyLLM/pull/new/codex/s6-p3-r01-stockqa-remediation — 由 ROOT 接收并协调并线到 master

## 改动内容

| 文件 | 变化 |
| --- | --- |
| `src/core/quick_scan_locale_values.py`（新增） | 纯 RFC 5646 解析器 `parse_external_locale`：语言 2-8 小写字母、文字体系 4 字母 Titlecase、地区两位大写字母或三位数字、RFC 形式变体、35 字符上限（RFC 5646 §2.1/§4.4）；无 I/O，计划边界与 provider 消费同一语义 |
| `src/config/quick_scan_external_values.py` | `validate_external_plan` 的 locale 校验改用共享解析器；错误消息保持 `invalid external plan locale` |
| `src/config/quick_scan_search_policy_v1_{1,2,3}.schema.json` | `execution_plan.locale` pattern 同步放宽 + `maxLength: 35`；pattern 为 `^(?:BODY)(?!\n)$`（见独审修复） |
| `src/providers/external_search_provider.py` | `fetch` 入口校验用同一解析器（消息保持 `external locale is invalid`）；新增 `_brave_locale_params`：`country`=字母地区原样、数字地区/无地区退化到供应商文档的全球范围 `ALL`；`search_lang`=语言+可选文字体系小写，既有 `zh-CN`→`zh-hans` 兼容保持；变体无供应商字段，明确退化到支持的内容语言；非 Brave 分支不变 |
| `tests/unit/test_s6_external_search_locale.py`（新增） | 52 个测试：计划边界正负例、三版本 schema 对原输入 `en-US` 与各放宽形态（`en`/`zh-Hant-TW`/`es-419`/`de-CH-1901`）的逐版放行、policy 层坏标签拒绝、Brave 参数矩阵与账本读回、无地区参数 provider、全链路 1.1.0 策略、HTTP 次数（合法 1 次/非法 0 次）、冻结意图不可偷换 |

既有测试未编码原先的误拒行为（全仓无 `invalid external plan locale` 断言），无需修改既有测试；既有 `en-US` / `zh-CN` 冻结记录、缓存身份（`external_operation_cache_key` 与 `slot_key` 均以计划原文为素材）与已有请求行为不变；账本无需迁移。

## RED 证据（基线 `4b53ea2` 实测）

- `validate_external_plan`（直接调公开入口，基线源码）：`en-US`、`zh-CN` 原样返回；`en`、`zh-Hant-TW`、`es-419`、`de-CH-1901` 全部 `ValueError("invalid external plan locale")`
- provider 旧 `fetch` 入口（基线源码实测）：`en`、`zh-Hant-TW`、`es-419` 均被 `[a-z]{2}-[A-Z]{2}` 门拒绝。若入口放行，旧代码路径显示：`en`（单段）与 `zh-Hant-TW`（三段）会在 `locale.split("-")` 解包处抛 ValueError，`es-419` 会把 `419` 当国家码发送（代码路径分析，非实测）
- 既有测试基线（直接运行）：`test_external_search_provider.py` + `test_quick_scan_external_context.py` = 226 passed, 4 skipped
- RED 组合运行（基线 worktree `4b53ea2` + 新测试文件，经无控制台 harness，49 用例时点）：**15 failed, 260 passed, 4 skipped**——15 个失败全部是新语义正例（计划边界 1、三版本 schema 放行 9、Brave 映射 1、无地区参数 provider 1、全链路 1、冻结意图不可偷换 1）及 `en-US\n` 拒绝用例 1（jsonschema `$` 匹配结尾换行前的行为在基线的直接体现，见独审发现）
- 参数化补强后（52 用例）基线单文件：**18 failed, 34 passed**（15 + `en`×3 版本），最终源码单文件 52 passed

## GREEN 与静态检查证据（最终源码）

- 任务卡指定的 Windows 启动方式：`C:/Temp/s6a/p3-win-private-tree-v2.ps1`（及 v1）的 bootstrap 硬编码 `Join-Path $PSHOME 'pwsh.exe'`，本机仅有 Windows PowerShell 5.1（`$PSHOME` 下无 pwsh.exe），脚本在本机无法启动。改用本机等效的无控制台 harness `C:/Temp/s6a/p3-cwp-quiet-pytest.py`（`CREATE_NO_WINDOW` 静默继承 + 禁用 pytest-benchmark，即本仓 progress.md 记录的 offline no-console harness 约定）复跑基线与修改版验收，仅合成凭据（`synthetic-test-only`），无真实供应商访问。
- 验收命令与退出码（工区目录下执行）：
  ```
  python -B C:/Temp/s6a/p3-cwp-quiet-pytest.py -q -p no:cacheprovider \
    --basetemp=<全新目录> \
    tests/unit/test_s6_external_search_locale.py \
    tests/unit/test_external_search_provider.py \
    tests/unit/test_quick_scan_external_context.py
  → 278 passed, 4 skipped, exit 0
  ```
  （4 skip 为既有 IQS 可选集成测试，基线同样 skip。与任务卡字面命令的差异：`-p no:cacheprovider` 避免缓存写入工区；`--basetemp` 必须用全新目录——复用旧目录在 Windows 上因残留文件锁产生大量假 ERROR。）
- 中间版本记录：`df3c2be` 上 271 passed, 4 skipped, exit 0；`83ae8e3` 上 272 passed, 4 skipped, exit 0（新增 `en-US\n` 拒绝用例）；`2e5b3f2` 上 278 passed, 4 skipped, exit 0（参数化补强 +3 用例）
- 静态检查（black 26.5.1 / isort 7.0.0 / mypy 1.19.0 / bandit 1.9.3，与 `requirements-lock.txt` 同版本）：black、isort（`--profile black`，CONTRIBUTING 约定）、bandit exit 0；mypy 改动文件 0 错误，39 个错误为基线既有（分布在 4 个既有测试文件，经 import 链带入，stash 对比确认）
- pre-commit hooks 全部通过（trim whitespace、mixed line ending、black、isort、mypy、detect secrets、check json 等）

## 独审与复验

- **第一轮独审（df3c2be，独立 agent 通读完整 diff 并复跑）**：通过；1 项非阻塞发现——jsonschema 以 Python `re.search` 实现 pattern，`$` 匹配结尾换行前，`load_search_policy` 会放行 `en-US\n`（下游 `validate_external_plan` fullmatch 拒绝、fail-closed 零请求，但违反"schema 与解析器同判"）。
- **作者修复（83ae8e3）**：三份 schema pattern 改为 `^(?:BODY)(?!\n)$`，测试参数化补入 `en-US\n`。
- **复验（83ae8e3，另一位独立 agent）**：pytest 272 passed, 4 skipped, exit 0；同判抽查 `en-US\n`→`SearchPolicyRejected` 且 `parse_external_locale`→`None`（同判），`en-US`/`zh-Hant-TW`/`es-419` 均 ACCEPTED；工区干净。**通过交接。**
- **交接后对照自查（作者）**：对照任务卡清单一一复查发现三处遗漏并修复——(1) policy 三版本放行矩阵缺原输入 `en-US`、无地区 `en` 与变体 `de-CH-1901` 的逐版显式断言（`2e5b3f2` 补齐）；(2) 任务卡指定的 p3-win-private-tree-v2.ps1 未实际使用（本机无 pwsh.exe 无法启动，已改为本机等效无控制台 harness 复跑基线与修改版并如实记录）；(3) handoff 将 provider 层旧代码崩溃路径表述为实测（已改标注为代码路径分析）。修复后最终验收 278 passed, 4 skipped, exit 0；基线 RED 18 failed, 34 passed（单文件）。
- **最终复验**：另一位独立 agent 在分支顶端对完整 diff、harness 回执、同判抽查与工区清洁度复验，结论见下（交接前由 ROOT 收取）。

## 复现

```bash
cd C:/Temp/s6a/qa-r01
git checkout 2e5b3f2d67463865146a5f7af6089a8e0ae666d0
python -B C:/Temp/s6a/p3-cwp-quiet-pytest.py -q -p no:cacheprovider \
  --basetemp="C:/Temp/s6a/locale-repro-tmp" \
  tests/unit/test_s6_external_search_locale.py \
  tests/unit/test_external_search_provider.py \
  tests/unit/test_quick_scan_external_context.py
```

预期：278 passed, 4 skipped, exit 0。（若无控制台 harness 不可用，`python -B -m pytest -q ...` 等效；参数差异见 GREEN 节说明。）
