# Hermes 自进化本地工作台

自进化本地工作台把过程观测、跨项目审批/撤回、知识资产总览与每日日报收敛到 Mac 本机 `127.0.0.1` 的常驻网页中，复用既有 SSH 接收器配置与版本校验审批契约，不暴露公网端口、不调用模型、不改写 Codex 上下文。

## 核心视图

- **自进化过程**：展示「Hook 采集 → 后台复盘 → 知识写入 → 人工审批与共享 → 跨项目召回」全链路统计；支持查看按时间倒序的复盘结论、模型/Token/耗时、各阶段状态与完整执行回执，并可切换到**实时回合追踪**观察近期 Codex/Claude 回合的任务/引用/回复与复盘上下文概述、消费及复盘进度。
- **审批与撤回**：跨项目汇总所有待审记忆提案与通用技能共享候选，提供左右行级/字符级 Diff、批准/丢弃、重复与过期清理、`autonomous` 自动共享版本撤回、共享策略切换（`manual` / `smart` / `autonomous`）及隔离自检。
- **知识资产**：查看跨项目共享与项目内技能状态、来源项目、文件列表与后续应用/验证证据，并按选定项目预览项目记忆。
- **日报与健康**：浏览每天 09:30 生成的自进化日报（`reports/self-evolution/YYYY-MM-DD.md`），处理异常与重试队列（预览后确认重试或关闭），并核对学习后台、模型与运行时更新状态。

页面顶部的**待处理事项栏**汇总后台离线、采集中断、待审批、待处理重试、近 7 天复盘失败与可撤回版本，点击直接跳到对应视图；五个流水线阶段卡片同样可点击跳转。当前标签、子视图、时间线筛选与项目写入 URL hash（如 `#tab=process&view=turns`），刷新或收藏后可回到同一视图。每 60 秒的后台刷新会保留已展开的回执、Diff 与已加载的更早时间线；共享策略切换在取消确认或提交失败时回到原值。重试队列默认只显示待处理记录，知识资产支持按名称、来源项目或拦截原因搜索。

采集卡片把回合分为“运行中”（`status=running` 且 24 小时内仍有活动）与“结果未判定”（`status=incomplete`：回合已由 Stop 或超时收尾，但工具结果没有被判定为成功或失败），后者不是仍在执行的回合。项目下拉框把验收、`/tmp`、系统临时目录与 `.runs/` 等目录归入“临时与验收目录”分组；审批页把它们排在最后并加标签，撤回其中的共享版本仍会影响共享技能库。

重试队列按状态给出动作：“立即重试”只对 `waiting` 记录显示；“核对后关闭”对原因为 `unconfirmed_outcome`、`review_deadline`、`non_transient`、`model_unavailable` 或 `native_rejected`、且尚未派生后续复盘的 `blocked` 记录显示，需要填写关闭原因与核对依据（如审计文件路径），对应 `bridge review-retry --close-without-retry --note … --evidence …`。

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
- 主令牌不出现在 URL 或页面中：启动器通过请求头（经 stdin 传给 `curl`，不进入进程参数）向 `POST /api/launch-ticket` 换取 60 秒内有效、只能使用一次的票据，浏览器打开 `/?ticket=…` 后被 303 跳转到 `/`，并获得 `HttpOnly; SameSite=Strict` 的会话 cookie；页面只注入由主令牌 HMAC 签名、30 天有效的会话凭证。轮换 `console-token` 并重启服务后，所有旧会话立即失效。旧版 `/?token=` 链接仍可兑换会话，但不再由启动器生成。
- 从页面提交的操作需要明确确认，并校验授权项目范围及相关版本。记忆处理进入后台队列时，页面会等到对应回执，再更新待审列表和计数。后台自动丢弃经复核已失效的项目记忆提案，结果记入处理历史。
- 开发机离线回归与只读冒烟不替代 Mac 浏览器真实界面与 SSH 连通性验收。
