# Codex 与 Hermes 自进化实现（0.4.2）

Codex 完成用户任务；同机、独立数据目录中的 Hermes 从执行证据学习，再通过 Codex hooks 和 MCP 提供项目记忆与经过检查的通用技能。外围版本为 0.4.2，Linux／SSH 与本地 macOS 共用学习核心。原生版本及 Learning API v1 补丁按 [兼容清单](../patches/compatibility.json) 固定，包含 v0.23.0 和 v0.23.1。

## 执行与学习闭环

```mermaid
flowchart LR
    C[Codex 执行任务] --> H[hooks：资料准入与持久采集]
    H --> B[Bridge：回合归一化与来源关联]
    B --> R[Hermes 原生串行复盘]
    R --> P[项目记忆和技能]
    R --> G[通用候选检查与版本发布]
    P --> M[按工作区召回的 MCP]
    G --> M
    M --> C
    R --> N[独立通知回执]
```

hooks 不调用模型。`capture.py` 先确定真实 cwd 对应的 Git 根目录／工作目录与宿主来源，再处理资料准入，最后写入 SQLite 事件箱。`normalize.py` 合并工具开始、执行、轮询与回合结束；整数退出码可证明命令终态，自由文本、布尔退出码和未识别结果保留 unknown。迟到结果不会覆盖已记录的中断。

原生复盘和知识发布期间，`codex_ingest.py` 使用独立的 SQLite 连接处理 Codex 的会话启动、进行中的用户输入和普通工具事件。每个聊天遇到结束事件、待补证据或需要原生处理的记录时会暂停，其他聊天可以继续。回合更新和对应的工具事件交付一同提交。启用逐条资料评估的配置仍由主循环处理。后台归并线程不调用 Hermes，也不修改原生复盘状态。原生复盘结束时先收回事件处理权，再优先处理排队的结束事件。中途停止服务时，未交付记录保留在事件箱。

非复盘阶段，Codex 结束事件等待原生写入时，其他聊天仍可归并普通事件。同一聊天的后续输入等待当前写入返回。Hook 提交后唤醒后台，通知丢失时仍按秒轮询。新事件同步记录聊天标识和是否需要恢复上下文，旧记录缺少该信息时按原路径读取。恢复检查只在已处理的位置保存进度。历史重试按批检查，有新事件时让出处理权，迟到的结束事件和委派凭证会重新触发检查。

进行中的 Codex 回合达到约 1 MiB 时，普通工具事件会改用增量写入。超过 1 KiB 的工具参数和结果、超过 64 KiB 的用户输入按回合和 SHA-256 保存到同一数据库的 `codex_open_parts`。同一回合内相同内容只保存一份。`turns.payload` 记录当前工具状态和大字段引用，`revision` 校验这份工作记录。后续追加只需编码新字段和工作记录，已有大字段保持原样。新增分块、移除不再引用的分块、更新回合和标记事件已处理在同一事务内完成。切换版本前已有的进行中回合在下一次符合条件的写入时转换，无需扫描或重写历史。

工作台查看、测试反馈和父回合取证按需读取分块。结束、中断和超时收尾时会校验分块，再生成原格式的完整 UTF-8 正文和修订哈希。写回和释放分块一起提交。缺失或损坏的分块会阻止提交残缺的复盘输入。进程异常退出后，新版可从已提交的工作记录续接。正常更新或回退时，通过 `quiesce_for_update` 停止接收任务并将进行中的回合还原为旧版可读的完整记录。

回合状态索引建在 `turn_facts` 上。写入至少 1 MiB 的完整 Codex 回合时，同一事务内临时提供索引所需字段，避免 SQLite 再解析整份工具输出。后台消费连接禁用语句缓存，写入后释放绑定的整份正文。macOS 监督进程默认只在启动学习 worker 时设置 `MallocSpaceEfficient=1`，保留已有显式设置。

`daemon.py` 把已结束的回合投影到 Hermes Learning API，复用原生触发阈值、review、Memory、Skills 和 Curator。观察、投影和复盘都有持久状态；状态不确定的复盘不能换 ID 盲目重放。技能加载回执只证明某个内容版本交付给了 Codex，实际应用和任务验证需要独立证据。

## 资料准入与流程学习

新建全局配置默认开启 `data_policy.workflow_projection` 与 `checked_publication`。正文未通过配置的评估程序时，仅采集固定动作类别及执行状态。原提示词、代码、工具参数／输出和助手正文不进入这条学习路径。流程关联标识保留在本地，原生复盘使用派生标识。

流程 review 只允许查看其拥有的 `workflow-*` 技能，或用原生 Skills 工具写入这些技能的 Markdown 正文。它排除已有私人记忆、其他技能目录、命令执行和资源文件写入；提示词重建也保留同一边界。完整合同见 [流程学习](./WORKFLOW-METADATA.zh-CN.md)。

这套固定结构不是通用资料分类或脱敏服务。业务正文需要用户配置的 `assessment_command` 明确准入；共享还要求公开分类及共享许可。旧配置保持其既有策略，升级包不会替用户改写已部署的配置。`doctor`、模型探针与业务验证的结果须分别判断。

## 项目归属与通用发布

`knowledge.py` 维护 Memory 条目和 Skills 的来源索引。项目记忆只随匹配的工作区返回。通用技能需要声明 `learning_scope: global_candidate`，并通过来源、路径、内容摘要、凭据和私有标识检查；当前检查不批准任意可执行资源。

`policy.py` 将接受的内容快照绑定到版本。流程复盘的来源凭证绑定实际写入版本和原生回执，后续 Curator 或其他写入者不能继承旧凭证。新候选被拒绝时，上一已发布版本继续可用。未准入正文不会因为技能名称看起来通用而获得共享许可。

## 运行时、适配与更新

`configuration.py` 构造原生 provider 配置，支持显式具名 provider、模型、API 模式、推理档位和会话亲和头。`authentication.py` 区分原生 OAuth 登录与 custom provider 配置状态；配置有效不等于模型调用通过。认证始终由原生 Hermes 管理，不复制根账号 Token。

`updates.py` 发现官方稳定版本、核对精确提交和补丁、准备独立候选并运行固定测试。`adaptation.py` 在显式开启 `updates.auto_adapt` 后，允许 Codex CLI 使用现有模型／provider／策略在私有候选中维护兼容材料。维护作业不能修改验证器、旧版本或原生测试，其自报成功也不能激活候选。每个目标／控制器指纹最多尝试两轮；不确定结果先保留记录。

学习机制重设计和不可逆迁移返回 `plan_required`，普通升级不会自动执行这些方案。`migration.py` 保留原安装改动，逐项记录冲突与遗漏；`site_updates.py` 单独核对适配层和固定回归，机器配置与凭据不进入补丁。Linux gateway 的平滑重启合同只在已配置相应托管服务时使用。

`supervisor.py` 等待当前复盘结束，以暂停学习的方式启动候选，核对实际解释器、API 和召回后再提交切换。启动失败恢复原生数据、来源索引、共享版本及流程技能凭证；事件箱、交付回执和根账号认证保留当前状态。提交后的回退先检查旧运行时与当前数据，不用旧快照覆盖新知识。worker 暂时缺失时，监督进程继续保留更新与恢复入口。

## 通知与验证

`notices.py` 管理独立的持久通知队列，按 scope 查询并为各 consumer 保存 sent／read 状态。通知不进入 MCP 或 hook 的模型上下文。macOS 回执窗口和 SSH 接收器使用相同回执结构，sent 表示系统接受，read 表示明细窗口被打开。

即时提醒用于明确待审批、复盘结果需人工核对、重试阻塞或耗尽，以及升级需要确认或发生回滚。发送前会再次核对审批是否仍待处理。常规复盘、技能共享、自动重试进度和普通升级记录进入日报。已归档的回执仍可打开。

学习 worker 每天 09:30 将前一日活动写入学习 home 下的 `reports/self-evolution/YYYY-MM-DD.md`，并更新同目录的 `latest.md`。日报在本地生成，重启后补齐到期日期。默认采用宿主本地时区，可用 `notification_digest.timezone` 指定 IANA 时区，或将 `notification_digest.enabled` 设为 `false` 关闭日报。

```sh
python3 -B scripts/check_release.py
scripts/bridge --help
scripts/bridge doctor --settings /ABS/pilot/bridge.json --json
scripts/bridge update status --settings /ABS/pilot/bridge.json
```

发布检查运行离线回归、包版本／补丁摘要、历史证据完整性、文档链接及凭据扫描；不会调用模型或安装服务。`probes/real_learning.py`、`probes/workflow_learning.py` 需要独立验证 home 和显式调用，合成模型探针不能替代真实 App hooks、跨聊天应用或桌面可见性验收。各分支的当前离线结果与历史宿主验收分开记录。
