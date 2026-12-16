# Hermes 主动检查与受验证升级

学习服务启动时检查绑定的本机 Hermes 安装，默认每 24 小时同时检查本机安装和官方稳定版。启动时若已到周期，只运行一次合并检查。远端查询失败时仍会单独核对本机安装。候选通过原生学习合同、外围回归、worker 启动与 stdio MCP 检查后，在当前复盘结束时切换。从 0.3.1 起可绑定 Hermes App 的官方安装，共用它发布的 Python 依赖环境。

## v1.0.4 与自动跟随

[v1.0.4 清单](../patches/v1.0.4/manifest.json)固定官方提交 `3158e0779add50282a6fa69e16e4eb2a26a9a623`、Learning API v1 的 25 个文件及原生更新器校验值。App 和学习服务各有源码目录，升级完成后两者的 Git HEAD 一致，学习补丁只应用于学习目录。后台进程租用 App 当前发布的 Python 依赖环境。独立测试环境同时保留作回退。

使用 `updates.official_source` 指定官方安装根目录。启用 `mode=auto` 和 `auto_adapt=true` 后，监督进程会为尚未收录的新稳定版启动适配。另设 `upgrade_official=true` 后，学习服务也可在独立预检通过后发起官方更新。检查和执行可分别使用以下命令。

```sh
scripts/bridge update check --installed --settings /ABS/pilot/bridge.json
scripts/bridge update run --installed --settings /ABS/pilot/bridge.json
scripts/bridge update status --settings /ABS/pilot/bridge.json
```

检查本机安装时，目标是实际安装的提交。未知版本可能需要联网核对上游。判断升级是否完成时，查看 `check` 和 `official_check` 中时间较新的安装记录，核对提交、`candidate` 的版本及验证记录、`transaction.state` 和在线 `worker_health` 的源码与解释器路径。对照 Desktop 的 `install-stamp.json` 和 Gateway 的 `code_sha`。旧的适配任务和错误有自己的时间与构建摘要，不能单独证明当前版本。新版 MCP 客户端每次查询更新状态时都会重新读取当前配置，已连接的旧客户端可能保留启动时的路径。

## v0.23.1 适配

主分支保留 Hermes v0.23.1 的兼容入口。[适配清单](../patches/v0.23.1/manifest.json)固定官方提交、源码树和 14 个适配文件的哈希，复用 v0.23.0 的 Learning API v1 补丁及无人值守复盘保护。上游传入复盘会话标识并新增 Curator 完成钩子，其原生触发与存储语义继续保留。

原 0.3.3 适配的临时会话库验证了 schema 32→33 迁移，以及 v0.23.0 重新打开后读取和追加已有会话。当时由插件主动发起官方更新的宿主校验绑定 v0.23.0。此前适配见 [v0.23.0 核对记录](./UPGRADE-v0.23.0.zh-CN.md)。

## 策略与入口

`bridge.json` 的 `updates` 对象可配置为 `{"mode": "auto", "interval_seconds": 86400}`。
`auto` 检查、验证并自动切换；`check` 只检查，后续准备和切换使用 CLI；`off` 关闭周期检查。周期范围是一小时至 30 天。修改策略后监督进程自动读回；旧版本服务首次采用监督进程需要重启一次。

```sh
scripts/bridge update status
scripts/bridge update check
scripts/bridge update prepare --version v1.0.4
scripts/bridge update apply
scripts/bridge update rollback
scripts/bridge update policy --mode check
```

每个子命令都接受 `--settings /absolute/path/bridge.json`，也支持 `HERMES_LEARNING_CONFIG`。`apply`、`rollback` 提交持久请求，由监督进程在复盘边界处理；返回 `queued` 不表示已经升级。MCP 的 `update_status`、`update_check` 分别读取状态和显式检查。即使候选解释器损坏，标准库客户端仍可读取状态并采集 hooks。

## 共用官方安装

指定当前 App 的官方源码目录后，插件会从同一固定提交准备只供学习 worker 加载的源码视图，并应用 Learning API v1 补丁。App 继续使用官方源码，后台使用相同的官方 Python 依赖环境，并用原生租约保留正在使用的依赖。源码视图独立固定提交，避免 App 替换检出目录时正在执行的复盘混用两个版本。学习配置、数据和队列独立。

```sh
scripts/bridge update prepare --official-source /absolute/path/hermes-agent --upgrade-official
scripts/bridge update apply
```

绑定后两种升级入口共存：

- **插件发起的更新**先验证稳定版与补丁，再调用 Hermes 原生更新器。版本清单固定原生更新接口的文件摘要。若官方稳定频道的实际目标与预检提交不一致，停止升级。官方依赖发布后立即验证实际运行环境并安排同步，无需等待下一次周期检查。
- **App 或官方 CLI 发起的更新**在学习服务启动或下次周期检查时跟进。若依赖尚未就绪，进入 `official_pending`，等待下次检查。需要提前同步时可运行上面的 `update run --installed` 命令。App 比学习后台更新时优先适配 App 已安装的版本，即使远端已有更新的稳定版。适配器直接验证该安装，发布后复核目标及候选，再排队切换。目标漂移、验证失败和需要重新设计的变更都会阻止切换。

官方更新和学习切换分别记录。App 已更新但补丁或学习流程尚待适配时，学习服务继续运行已验证的版本。原生 PM 若在服务停止期间回收旧依赖，恢复时可以用同一源码视图的已测试私有环境启动。旧版本保留作回退点。

早期验收曾将 v0.23.0 学习服务切到官方依赖环境，并读回 worker 持有的原生租约。官方更新入口通过了目标一致与目标漂移的演练。当时官方版本已是 v0.23.0，未发生跨版本的 App 升级。见 [0.3.1 验收记录](../evidence/updates/v0.3.1.json)。

自动适配优先使用 `hook.codex_monitor_cli` 指定的绝对路径，让只带系统 PATH 的后台服务也能找到 Codex CLI。未配置时才在 PATH 中查找 `codex`。如果找不到可执行文件，状态会显示 `cli_unavailable`，本次跳过源码下载和适配作业。修复路径后，下次自动检查会重新检测，已有的人工审核和失败保护仍然有效。

## 自进化机制重大变化：先商定方案

用户选择了自动验证后升级，同时要求：**新版自进化机制有较大变化、需要重新设计整套流程时，先提示并商定修改升级方案。** 自动更新策略不包含对这类重设计的预先授权。

未适配版本会比较原生 review、触发计数、记忆/技能工具、Curator、插件 API 和数据实现。涉及关键文件或比较不完整时，先标记 `mechanism_review_required`。自动适配可继续核查完整源码。确认需要重新设计时，进入 `plan_required` 并等待商定方案。

遇到重设计，由维护技能说明：官方变化和证据、现有采集→触发→复盘→写入→维护→召回各环节的影响、建议替代流程、数据迁移及回退方案、验证边界。与用户商定后再改流程、补丁和适配记录。未商定时，旧学习服务照常运行，新版不进入构建与激活。

`patches/compatibility.json` 索引确切 tag/commit/补丁/文件哈希及必需回归；对应 manifest 的 `mechanism_review` 记录人工审查结论。小幅兼容变更使用 `compatible`；重设计完成后使用 `adapted`，并以 `agreed_plan` 引用实际商定的方案。缺失结论或 `redesign_required` 均不能准备或激活。不能根据版本号、补丁应用成功或单独的 release notes 声称兼容。

## 验证和切换

在支持写时复制的 Mac 上，从官方安装准备候选时只克隆目标提交跟踪的普通文件，并用全新的 Git 索引复核内容。未跟踪的配置、构建产物、凭据和 App 本地目录不会复制到候选。其他文件系统使用普通 Git 检出。

验证子进程优先使用本次测试环境的 `python3`，避免 launchd 的最小 `PATH` 选中缺少 `tomllib` 的系统解释器。此设置仅在验证阶段生效。原生回归每个文件的时限为 600 秒，整套首次运行的时限为 1,200 秒。只有整套命令超时会在同一候选中重跑一次全部文件，第二次时限为 3,600 秒。断言失败仍会阻止该候选通过。

1. 只发现官方非预发布稳定 tag，按数字比较版本。网络失败保留当前环境并按周期重试。
2. 在学习 home 旁的私有 `updates/` 目录准备候选。核对官方提交、补丁及完整补丁文件哈希。原生 PM 从冻结锁文件构建测试环境，共用模式另外用官方安装的已发布依赖环境验证启动。
3. 运行 Learning API、阈值/空闲复盘、真实原生工具循环（本地脚本化 provider）、写入保护、暂存、技能锁、Curator、认证回退、外围桥接及 MCP 回归。验证前后源树和插件指纹必须一致。缺文件、测试失败或验证后代码变化都禁止激活。
4. 监督进程向旧 worker 请求完成当前复盘，不为升级强行取消复盘。hooks 在此期间继续写持久队列。
5. 旧 worker 完全退出后，以单 owner 锁保存学习数据快照及切换事务。修改 source/python 指针，候选以暂停学习状态启动，读回 API、状态和项目作用域 context；检查通过后才提交事务并恢复学习。
6. 新 worker 启动失败则停止候选、恢复快照和旧指针。监督进程崩溃留下的未提交事务在下次启动时恢复；已经提交的事务不回放旧快照覆盖新知识。

快照覆盖 Learning API v1、native review 和 Curator 使用的 `config.yaml`、`SOUL.md`、`memories/`、`skills/`、`learning/`、`sessions/`、`state/`、`.curator_backups/` 与 `state.db` 及其 WAL/SHM。新的机制如果增加存储，必须在适配时重新核对这个集合。恢复不覆盖 `bridge/` 事件箱，不复制或回放根账号认证；已有旧运行时保留。成功升级后的手动 rollback 用**当前**学习数据启动旧运行时，经暂停启动检查后启用，失败则返回原运行时，不丢弃升级后新学到的知识。

macOS 在同一卷支持文件克隆时，快照和恢复使用写时复制。原件与副本可以独立修改，改写数据仍需要可用空间。其他环境会逐个文件检查剩余空间并复制。创建快照失败时，只清理本次新建的快照目录，保留已完成的快照与当前运行时。

原生学习服务启动时会先检查日志中的未完成记录。监督进程只读取日志文件大小，在默认的 60 秒启动时限上按每 64 MiB 增加 1 秒，合计最多 180 秒。服务通过健康与项目上下文检查后立即就绪，提前退出或调用方显式指定时限时仍按原有规则处理。

隔离启动检查只使用预置的桥接插件和测试技能，在检查进程及其子进程中关闭按需安装，避免临时目录清理后仍有默认插件在后台下载。日常学习服务的插件安装设置保持不变。

失败候选不会在同一插件指纹下每日反复构建/切换；修改适配器或显式 `prepare` 才重试。关闭自动策略会取消尚未开始的自动激活请求。更新检查、待商定方案、验证失败和切换/回退结果通过现有学习通知通道显示；详细状态保存在私有目录，MCP 不导出事务中的完整配置。

## 验证边界

合同测试、脚本化 provider、隔离 worker/MCP 检查证明所测接口和行为，不等于新版真实 provider 或实际 Codex App 全链路验收，更不代表学习质量提升。历史 v0.22.7 App/provider 证据保留原版本，不重标成当前版本。真实 App hooks 信任仍按原生 Codex 界面处理。

候选构建不使用生产学习数据或账号凭据。运行时切换后仍按现有 native auth fallback 使用原登录。通知是否被系统展示、长期真实学习和新 provider 行为需要相应运行证据，不能由启动状态替代。
