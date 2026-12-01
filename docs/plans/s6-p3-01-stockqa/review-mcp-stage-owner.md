# S6 P3-01 MCP 原生阶段账本

## 根因和边界

在预付额度候选 `174fa7c35a7aba5a39085f803ae3080d415974e1` 上，已经结算的 MCP stage 和完整 binding 两条冷读在原账本暂时不可用时打开了 writer。SQLite 因而创建一个空文件，阻碍原文件恢复。两条真实的 SQLite 回归在旧版都复现了该行为。

MCP 仓储现在拥有 stage、发送意图、原回执、搜寻绑定及其 SQL。读原 stage 或三阶段 binding 全程使用一个只读快照。写入使用既有 owner 的 transaction，费用预留或结算、原租约及回执证明依然原子。provider 仅消费独立的协议值模块。旧 MCP 模块版本化导出和正常 WorkStore 方法签名继续有效。

## 验证

- RED 两条真正的原生 SQLite 回归，收据 `C:/Temp/s6a/qa-mp-red.xml`。
- 116 项定向通过，包含原地恢复原账本、冷读、隔离账本不写、三阶段暖跑零请求、原费用、兼容导出及现有 S6 边界，收据 `C:/Temp/s6a/qa-mp-target.xml`。
- 原扫描 AT-07 从 121 减至 101，raw SQL 例外从 12 减至 11，延迟导入从 277 减至 268，别名从 51 减至 48，运行期循环为零。完整指标 `C:/Temp/s6a/qa-mp-source.json`。
- 总控独审核对了真实 SQLite、已有账本的写入组装、单次预留/结算、两条冷读证明和 compatible 模块。正式 Windows 和 Linux CI 按最终候选验证。所有测试均使用合成隔离数据。

## 剩余门禁核查

旧 30 KB MCP intent 校验沿用。v13 本地 SQLite `metadata_json` CHECK 限制的是文本字符，应用预检则限制 UTF-8 字节。该内部元数据和发给供应商的控制 `message` 是不同对象，当前代码未显示该数值来自 MCP wire 限额。仍需用合法的大型非 ASCII 请求对照历史库和实际协议，决定统一的本地约束及是否需要迁移。该条列入剩余门禁盘点。
