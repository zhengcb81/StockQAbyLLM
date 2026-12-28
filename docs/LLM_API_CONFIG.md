# LLM API 配置说明

## 概述

系统使用 `llm_apis.json`（不入库，详见 `.gitignore`）与环境变量共同管理多供应商 LLM 路由。模板文件见仓库根目录 `llm_apis.json.example`。

## 当前生产 4 档旗舰路由链与故障转移

在线 IQS / StockQA 生产路由按以下优先级自动执行并在限流/额满（HTTP 429）或超时后自动顺延切换，同时对 PAYG 供应商严格执行 **`$2.00/day` 每日原子预算硬顶**：

| 档位 | Provider | 生产模型 | 接口地址 (`base_url`) | 思考/推理参数 | 计费与角色 |
|---:|---|---|---|---|---|
| 1 | `minimax` | `MiniMax-M4` | `https://api.minimaxi.com/v1/chat/completions` | `reasoning_effort: "low"` | 订阅套餐 `$0` 优先，额满后自动顺延 |
| 2 | `glm` | `glm-5.4` | `https://api.z.ai/api/coding/paas/v4/chat/completions` | `reasoning_effort: "medium"` | 订阅套餐 `$0` 第二主力 |
| 3 | `mimo` | `mimo-v2.6-pro` | `https://api.xiaomimimo.com/v1/chat/completions` | `thinking: true` | 旗舰深度推理备用 |
| 4 | `deepseek` | `deepseek-flash` | `https://api.deepseek.com/chat/completions` | `reasoning_effort: "low"` | PAYG 最终兜底 + DeepSeek 联网搜索（受 `$2.00/day` 硬顶保护） |

> 注：`openai` 为可选扩展项，默认 `enabled: false`。

## 配置文件结构

将 `llm_apis.json.example` 复制为本机 `llm_apis.json`（留空 `api_key`，通过环境变量注入）：

```json
{
  "default_provider": "minimax",
  "providers": {
    "minimax": {
      "enabled": true,
      "api_key": "",
      "base_url": "https://api.minimaxi.com/v1/chat/completions",
      "model": "MiniMax-M4",
      "reasoning_effort": "low",
      "timeout": 240,
      "max_retries": 1,
      "format_repair_budget": 1
    }
  }
}
```

## 环境变量映射

| Provider | 推荐环境变量 |
|---|---|
| `minimax` | `MINIMAX_API_KEY` |
| `glm` | `ZAI_API_KEY`、`GLM_API_KEY` 或 `ZHIPU_API_KEY` |
| `mimo` | `MIMO_API_KEY` 或 `MIMO_PLAN_API_KEY` |
| `deepseek` | `DEEPSEEK_API_KEY` |
| `openai` | `OPENAI_API_KEY` |

## 使用方法

```bash
# 使用默认路由链（按配置优先 MiniMax -> GLM -> MiMo -> DeepSeek）
python main_with_llm.py --company "海康威视" --config config.txt

# 显式指定单一提供商
python main_with_llm.py --company "腾讯控股" --provider glm --config config.txt
```

## 故障转移与预算保护

1. 单个路由先执行配置内的有限重试与格式修复（`max_retries` / `format_repair_budget`）。
2. 当订阅套餐路由返回 `HTTP 429`（额度用尽）或不可用时，由路由策略自动冷却并切换至下一档可用供应商，不阻断后台批处理。
3. 所有 PAYG 付费调用（含 DeepSeek Search 与 `deepseek-flash` 兜底）在发送前经过 `work.sqlite` 原子预算预留，达到 `$2.00/day` 硬顶立即停发；零费用订阅套餐不受 PAYG 预算阻塞。

## 安全注意事项

1. **严禁提交 API 密钥到 Git**：`llm_apis.json` 与 `.env` 均在 `.gitignore` 中，仓库仅保留空白密钥模板 `llm_apis.json.example`。
2. **严禁密钥外泄至日志/收据**：全链路经过脱敏契约检查（`tests/contract/test_redaction_compliance.py`）。
3. **凭据轮换**：如怀疑密钥暴露，应立即在对应控制台吊销并更换环境变量。
