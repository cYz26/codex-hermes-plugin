# 安装与更新

需要 Python 3.11+、Codex 或 Claude Code，以及与 [兼容清单](../patches/compatibility.json) 匹配的 Hermes 源码。两个宿主插件共用同一学习服务。macOS 本地宿主使用本页的 launchd 流程；Linux／SSH 宿主使用 [Linux 运行与升级](./LINUX-GLOBAL-UPDATES.zh-CN.md)，桌面 Mac 只需按 [SSH 通知](./SSH-NOTIFICATIONS.zh-CN.md) 安装接收器。

现有 Linux 学习服务可使用 `scripts/bridge install --settings /ABS/pilot/bridge.json` 预览不可变安装包，再加 `--apply --start` 排空复盘并替换服务。继续复用原配置、认证和学习数据，详见 [云端安装合同](./CLOUD-0.5.0.zh-CN.md)。

## Codex 插件

从要发布的 checkout 运行以下命令。以 `--apply` 发布时，脚本把 marketplace 指向按版本和摘要保存的不可变包，并核对 Codex 缓存中的实际构建。已有不可变包时，可通过 `--bundle /absolute/release/plugin-DIGEST` 发布该包。

```sh
scripts/bridge codex-host publish --codex /absolute/path/to/codex
scripts/bridge codex-host publish --codex /absolute/path/to/codex --apply
```

Codex 插件目录中的名称为 **Hermes Learning**。后台或工作台改版按各自流程部署。需要更新 Codex 宿主插件时，再显式发布对应构建。同一构建只变更 marketplace 来源时，可复用已安装缓存。旧开发目录缓存若被重新从发布包生成，Codex 可能要求审阅新的包指纹。发布会立即核对 7 个 hooks 的启用与信任状态。Codex 提示审阅时，在桌面「设置 → Hooks」批准当前版本，并等待一个真实桌面回合完成。工作台显示最近一次同时收到提问和结束事件的回合时间。

在现有 `bridge.json` 的 `hook` 对象中，设置 `codex_monitor_cli` 为目标桌面 App 随附 CLI 的绝对路径。新监督进程读取此设置后，每 5 分钟独立检查一次。发现 Codex 可执行文件、插件缓存或用户配置变化时，会提前复查。检查用 Codex 原生状态读取授权，只读对账桌面回合的 ID、状态和时间，再与本机已经入库的 hook 事件匹配。授权需要处理或连续两个已完成的回合完全漏采时，工作台显示「采集中断」，桌面通知已启用时每次中断提醒一次。空闲期间等待新回合。主动核对可运行以下命令。

```sh
scripts/bridge codex-host check
```

### 从 Codex 历史补跑漏采回合

收到补跑请求后，先用断流时间和原工作区定位本机历史。按聊天 ID 与回合 ID 同时核对 Hook 事件、桥接回合、原生观察和既有学习请求。已有采集或复盘记录的回合沿用原流程。分叉中的同一回合只采用一份有证据的记录。

补跑按原聊天分批，使用历史中可核对的用户消息、最终答复和工具终态。中断回合可提供上下文，缺少结论的记录保留证据缺口。常规的 `learning request --through-turn` 接受已采集的回合。完全漏采的回合需要一次维护操作，从获准的宿主历史构造显式复盘快照，再交给现有 Hermes worker。回执注明历史来源，实时采集仍以真实 Hook 事件为依据。

为每批保留稳定的请求 ID 和回合清单。用 `learning status` 和原生复盘回执验证完成、实际写入、审批与共享结果。重复核对时使用相同身份。包含聊天内容、标识和待审详情的验收记录保存在本机审计目录。

## Claude Code 插件

已有 Hermes worker 时，按下文更新服务到同一构建，保留现有 `bridge.json`。在实际任务工作区开一个测试会话，用绝对路径加载插件；这不会全局安装：

```bash
claude --plugin-dir /absolute/path/to/codex-hermes-plugin
```

长期使用时，从干净的发布 checkout 或不可变安装包添加本地 marketplace，再安装插件：

```bash
claude plugin marketplace add /absolute/path/to/codex-hermes-plugin
```

```bash
claude plugin install hermes-learning@hermes-learning-local
```

新开会话，在 `/mcp` 确认 `plugin:hermes-learning:hermes_learning` 已连接。若使用非默认配置，确保启动 Claude Code 的环境与 worker 指向同一份 `HERMES_LEARNING_CONFIG`。不要再手动添加同一个 MCP 服务。

Claude Code 在 hook 中提供 `session_id`（对应 `chat` / `chat_id`）和 `prompt_id`（对应 `turn`）。插件 skills 可展开当前 `${CLAUDE_SESSION_ID}`。没有 `prompt_id` 的客户端仍可收到会话召回，但不归并回合正文。取消或一次性 `-p` 进程提前退出时可能缺少结束回执，插件不会读取 Claude 私有 transcript 来猜测结果。

项目记忆和 MCP 技能召回不需要额外投影。要让通过发布检查的技能出现在 Claude Code 原生技能列表中，在同一个 `bridge.json` 的 `projection` 对象中设置 `claude_skills_dir` 为 `~/.claude/skills` 的对应路径（若使用自定义配置目录，填该目录下的 `skills`）。重启 worker 后新开会话；检查 `status` 的 `native_projection.claude` 与 `live_claude_symlinks`。投影复用不可变快照，不覆盖同名用户技能；项目私有或未投影版本继续用 `skill_load`。

本地 CLI 2.1.330 已用于隔离验证。用 `claude plugin validate /absolute/path/to/codex-hermes-plugin` 检查清单，用 `learning_status` 在实际工作区核对采集和消费。CLI 通过不代表 Desktop 图形会话或线上模型复盘已验收。

## 新建 macOS 本地学习实例

从[兼容清单](../patches/compatibility.json)选定官方 commit。在独立检出中应用对应 Learning API v1 补丁；[v0.23.1 清单](../patches/v0.23.1/manifest.json)记录补丁和生效文件的校验值。从该检出用 Hermes 的 PM 创建依赖环境：

```sh
HERMES_HOME=/absolute/learning/pilot HERMES_RUNTIME_DIR=/absolute/learning/tools \
python3 -B -m pm.build_env --source . --out /absolute/learning/runtime --group dev --group test
```

回到插件仓库，用上述环境初始化一次：

```sh
/absolute/learning/runtime/bin/python scripts/bridge init \
  --source /absolute/hermes-source --python /absolute/learning/runtime/bin/python \
  --project /absolute/pilot-project --home /absolute/learning/pilot \
  --profile-home /absolute/existing-hermes-root/profiles/.codex-learning-pilot
```

初始化会核对补丁和实际源码，建立独立学习目录及后台 profile。默认只采集指定项目；要采集本机主聊天，在初始化时加 `--capture-scope global`。`profile_home` 保留 `root/profiles/entry` 的路径写法，以便原生认证回退；账号凭据仍由 Hermes 管理。指定其他配置时，用 `--settings` 或 `HERMES_LEARNING_CONFIG` 选择同一份 `bridge.json`。

从常驻的本机 Python 启动监督进程。它按 `bridge.json` 为 worker 选择 Hermes 的 Python。要绑定 Hermes App 的官方依赖环境，按[共用官方安装](./UPDATES.zh-CN.md#共用官方安装)验证并切换。

```sh
python3 -B scripts/bridge launchd --settings /absolute/learning/pilot/bridge.json --start
```

可选运行 `scripts/bridge install-notifier` 安装 **Hermes 学习**（蓝色文件夹）和 **Hermes 全局共享**（琥珀色节点环）。两个图标都带有 Codex 和 Hermes 标识，发送方在系统设置中分别管理。待审批使用系统提示音，其余重要提醒以静音横幅显示。交互详见[待审批通知](./PENDING-REVIEWS.zh-CN.md#mac-桌面入口)。

从初版全局发送方 `com.cy.hermes-learning-global-receipts` 升级时，为新版「Hermes 全局共享」单独允许通知。旧发送方保留用于打开历史回执。更新学习服务后再升级通知 App。

已有通知 App 时，重新运行此命令可更新图标。从旧项目发送方升级时，按 macOS 提示允许新版「Hermes 学习」发送通知。授权成功并等待运行中的通知 App 退出后，安装器会替换发送方，并在 `~/Applications/.hermes-learning-legacy/` 下保留和重新注册历史发送方，供历史通知打开回执。再次安装时，登记范围为当前发送方及该归档目录中仍存在的历史 App。

## 更新现有学习服务

继续使用原有 `bridge.json` 和学习目录。备份旧 plist 后，用常驻 Python 重新生成 LaunchAgent；有复盘正在执行时，等它结束再重新加载服务。

```sh
python3 -B scripts/bridge launchd --settings /absolute/learning/pilot/bridge.json --replace
launchctl bootout "gui/$(id -u)/com.cy.hermes-codex-learning.pilot"
```

等待 `launchctl print "gui/$(id -u)/com.cy.hermes-codex-learning.pilot"` 报找不到旧服务，再加载新 plist。`bootout` 返回后，macOS 可能仍在注销服务；此时立即 `bootstrap` 会失败。

```sh
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.cy.hermes-codex-learning.pilot.plist
```

## 安装后回读

```sh
codex plugin list --json
python3 -B scripts/check_codex_hooks.py --codex /absolute/path/to/codex
scripts/bridge status --settings /absolute/learning/pilot/bridge.json
scripts/bridge update status --settings /absolute/learning/pilot/bridge.json
```

插件应为已启用。若 hooks 检查退出码为 2，在 Codex 的插件界面审阅并信任对应 hooks；回读为 `trusted` 或 `managed` 后才算采集配置就绪。确认 worker `ready`、Learning API 为 1，并按部署选择 `official_shared` 或 `private`。这些回读不代替实际 Codex App 捕获与真实模型复盘验收。

## 自动分流和每周全库整理

个人学习库启用项目隔离和受检发布后，自动复盘会逐条提取可复用方法、来源项目规则和用户明确表达的长期偏好。个人偏好由独立审查根据用户原话和上下文核对适用范围与例外，再提交原生待审队列。技能触发的自动复盘也能使用项目记忆和个人待审入口。

在 `bridge.json` 的 `learning` 对象中设置 `weekly_library_review` 为 `true`，重载 worker 后开始首轮。之后每七天从头盘点，停机错过的轮次在恢复后补跑。可用 `library_review_consumer` 指定真实消费项目的绝对路径。服务会为该项目自己贡献的技能另选非来源工作区。

整理范围包括当前技能目录、独立的已发布包和来源工作版、项目记忆、个人记忆。每份正文和附件按清单校验，文本逐段审阅。项目规则优先进入来源项目记忆，容量不足时存入项目专用技能。原生待审、所有权冲突、无法读取的附件和独立发布审查均有各自的处理结果。共享验收从消费项目调用 `context` 和 `skill_load`，逐文件比对版本、摘要和启用的宿主投影。每轮报告位于学习 home 的 `bridge/library-reviews/`，`learning_status.weekly_library_review` 提供下次到期时间、各项数量和报告位置。

每轮也核对回执停在 `applying` 或 `uncertain` 的项目记忆批量审批。桥接器在原生写入成功后保留原提案修订号和逐项内容摘要。周检逐项检查来源项目实际记忆，确认整批结果并读回原提案已移出待审后，仅补记原请求的回执，再从审批入口验证 `approved`。证据不足的请求保留原状态，按项目、提案编号和缺失证据单列，发送一条回执待核对通知。回执核对报告路径和计数见 `learning_status.weekly_library_review.approval_receipts`。
