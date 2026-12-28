# StockQAbyLLM — Schema（维护规范）

> 本文件与 `STATUS.md`、`docs/ACTIVE_PLAN.md` 共同构成 `StockQAbyLLM` 的最小三文件 PWF。

## 职责边界

`StockQAbyLLM` 是受 `invest-quick-scan` 调用的公司问答 LLM 执行引擎，负责：

- 多供应商 LLM 路由、联网搜索与题包批量执行（`main_with_llm.py`）；
- `work.sqlite` 原子预算预留/结算、工作租约、结果交付与幂等恢复；
- 向 `invest-quick-scan` 提供 6 个受控 CLI：
  `quick_scan_continuation_bank_cli`、`quick_scan_delivery_control_cli`、`quick_scan_delivery_scope_cli`、`quick_scan_model_policy_cli`、`quick_scan_refresh_admission_cli`、`quick_scan_work_decision_inspect_cli`。

## 四条硬底线

1. **费用硬顶**：`$2.00/day` PAYG 每日预算与原子预留/结算不可绕过；零费用订阅模型不被 PAYG 预算阻塞。
2. **发行人身份硬对齐**：每次执行严格绑定 `entity_id` / `security_id` / `identity_snapshot`，禁止跨主体串答。
3. **零凭据泄漏**：API Key 仅通过配置/环境变量注入，严禁进入日志、收据、诊断或仓库提交（`tests/contract/test_redaction_compliance.py` 必须通过）。
4. **已付费结果不静默丢弃**：已收到/已落盘的模型回答和断点必须可恢复、可交付，不得因非核心门禁重试扣费。

## 退役边界

- 实盘/在线 `shared_company` / `company_agent_lab` / `runtime_lab` 执行链路，以及 `tools/anti_trick_gate_spec` / `tools/installed_acceptance` / `pilot_runs` / `experiments` 均已退役并清除，不得重新引入。
- 仅历史只读保存出版物检查（`src/utils/quick_scan_saved_publication_inspect.py`）保留对只读归档仓 `iqs-company-agent-lab`（`iqs_company_agent_lab.api`）的惰性可选导入以兼容历史产物回读，不参与在线扫描执行。
- 不得把文档或外部实验脚本变成第二套权限门禁。

## CI 卫生与推送前预检

- `.github/workflows/*.yml` 中的 lint/typecheck/测试/安全工具须锁定版本（`requirements-lock.txt` 与显式版本钉扎），禁止无版本 `pip install`。
- 删除或重命名模块、脚本或公开 API 时，必须在同一提交同步清理 `tests/`、`docs/api/*.md` 与 `.github/workflows/*.yml` 引用。
- `git push` 前须通过 `python -B scripts/ci_preflight.py`（已由本地 `.git/hooks/pre-push` 自动执行，可用 `--install-hook` 安装）。
