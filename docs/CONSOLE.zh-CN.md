# Hermes 自进化本地工作台

自进化本地工作台把过程观测、跨项目审批/撤回、知识资产总览与每日日报收敛到 Mac 本机 `127.0.0.1` 的常驻网页中，复用既有 SSH 接收器配置与版本校验审批契约，不暴露公网端口、不调用模型、不改写 Codex 上下文。

## 核心视图

- **自进化过程**：展示「Hook 采集 → 后台复盘 → 知识写入 → 人工审批与共享 → 跨项目召回」全链路统计；支持查看按时间倒序的复盘结论、模型/Token/耗时、各阶段状态与完整执行回执，并可切换到**实时回合追踪**观察近期 Codex/Claude 回合的消费与复盘进度。
- **审批与撤回**：跨项目汇总所有待审记忆提案与通用技能共享候选，提供左右行级/字符级 Diff、批准/丢弃、重复与过期清理、`autonomous` 自动共享版本撤回、共享策略切换（`manual` / `smart` / `autonomous`）及隔离自检。
- **知识资产**：查看跨项目共享与项目内技能状态、来源项目、文件列表与后续应用/验证证据，并按选定项目预览项目记忆。
- **日报与健康**：浏览每天 09:30 生成的自进化日报（`reports/self-evolution/YYYY-MM-DD.md`），处理异常与重试队列（预览后确认重试或关闭），并核对学习后台、模型与运行时更新状态。

## 开发机前置

先在开发机更新并重启学习服务，使 `scripts/bridge console` 与 `console_capabilities` 生效；可先只读自检：

```sh
scripts/bridge console overview --settings /ABS/pilot/bridge.json
scripts/bridge console timeline --settings /ABS/pilot/bridge.json --limit 10
scripts/bridge console digest --settings /ABS/pilot/bridge.json
```

## Mac 常驻安装（复用既有 SSH 接收器）

在已配置 SSH 接收器的 Mac 上运行：

```sh
python3 desktop/setup_console.py --dry-run
python3 desktop/setup_console.py --open
```

安装器在 `~/Library/Application Support/HermesLearningSSH/` 写入 `console.py`、`console.html`、私有权限 `0600` 的 `console-token` 与 `open-console.command`，安装仅监听 `127.0.0.1:18765` 的用户级 LaunchAgent（`com.cy.hermes-learning-console`），并生成三种一键快捷方式（均会在后台未启动时自动拉起服务并打开浏览器，不弹终端窗口）：

- **Spotlight / Dock / Finder 应用**：`~/Applications/Hermes 自进化工作台.app`（`⌘ + 空格` 搜「Hermes 自进化工作台」回车即开，也可直接拖到程序坞 Dock 固定）。
- **终端命令**：`~/.local/bin/hermes-console`（若 `~/.local/bin` 在 `PATH` 中，直接输入 `hermes-console`）。
- **双击脚本**：`~/Library/Application Support/HermesLearningSSH/open-console.command`。

如需临时单次启动（例如在开发机配合 SSH 端口转发或本机调试）：

```sh
python3 desktop/console.py --settings /ABS/pilot/bridge.json --port 18765 --print-url
```

## 安全与验证边界

- HTTP 服务严格绑定 `127.0.0.1`，校验 `Host`、`X-Hermes-Console-Token`、CSP nonce 与写请求 `Origin`。
- 所有写操作（记忆批准/丢弃/清理、共享批准/保留/撤回、策略切换、复盘重试/关闭）均要求明确确认，并校验授权项目范围与精确 `revision`。
- 开发机离线回归与只读冒烟不替代 Mac 浏览器真实界面与 SSH 连通性验收。
