# S6 P2-10 · 根因与验收证据

- 业务入口已有装饰器和日志库，但大多数入口只记录失败收据，没有运行阶段。由同一个原生参数解析器和运行作用域保存启动、原坐标、真实因果和退出。F4 冷读成功保持只读，F4 自身失败只写所属日志，防止向自身投递故障循环。
- Windows 无控制台时，四个不发送请求体的 StockWiki owner 调用继承了无效的 stdin。改为显式无人输入，保留原超时和公开线协议。三条原本只写到普通 logger 的子进程拒绝保持 stderr 尾段，并保存为本仓结构化原因。
- 写入点共用凭据处理政策，包括 HTTP 折行、URL userinfo 及常见令牌。人用 stdout 结果和机器 JSON 保持原形，诊断走 stderr。异常翻译保留真实 cause。已有可恢复分支把异常类和根栈写进日志，保持原业务结果、重试政策和费用状态。
- 两个所属诊断位置可独立冷读。最终失败收据内容一致，读取以原证据号去重。轮转与投递追加共用跨进程文件锁；旧半写末行保留原字节，后续完整 JSONL 能独立读取。历史原号与稳定脱敏值查回同一批证据，原账与源文件保持原样。
- Windows 原生 RED 实际运行 17 例，15 例暴露缺入口阶段、反馈控制遗漏、stdout 污染或原字节泄漏。正式源码范围 AT-11 为零，136 个源文件，旧规则和基准未变。
- 冻结 Windows 独立迁移探针以公开 75da3590 实际生产旧失败。新 F4 CLI 用原号和安全号均返回一条相同证据，错 attempt 没有结果，5 份旧文件逐字节不变，派发数为 0。

证据路径为 C:/Temp/s6a/qa-p2-proof/native，包含 red.stdout.log、at11-final.stdout.log、released-history.stdout.log、parser-guard-native.stdout.log、owner-proof-native.stdout.log。

## 独审发现的版本 9577 缺口

- 真实 argparse 的选项值校验会用 repr 显示输入。实际 CRLF 与转义 CRLF 共享认证尾部扫描，直接命令与 F4 命令的空格或混合折行均脱敏。仍返回原 code 2、空 stdout、原选择项及冷读拒绝原因。
- 原始 StockQA 没有写入 hosted binding 时，旧 ready 文件只能凭完整 marker 与真正的 UTF-8 JSONL 原包绑定费用账。保留正常历史 marker 及有 BOM 的 marker。含重复键、未结束末行、错误 body BOM 或外来监督标记的材料没有原身份证明。已有正式绑定直接读，真实账文件和既有证据字节保持。
- 新付费观察事件及绑定表共用同一安全坐标投影。原号和安全号能定位同一个已结算作业，错误配对无法获知该作业的费用。没有重新请求或修改原账。

对应 Windows 原生 RED 见 C:/Temp/s6a/qa-p2-proof/repr-repair 的 repr-red.stdout.log 和 legacy-paid-real-red.stdout.log。独审真实旧行为的前置收据在 C:/Temp/s6a/qa-p2-independent-9577。
