# 待审记忆处理与验证

0.8.0 为原生 Hermes 的待审记忆增加项目范围内的查询、差异展示、批准／丢弃、清理预览和处理记录。后台新增事实仍遵循原有写入策略；修订或删除已有记忆继续经过原生待审机制。通知已读不会批准任何修改。

## 开发机入口

每次查询与决定都明确指定同一份学习配置和目标项目 cwd，不切到主 Hermes 的 home。

```sh
scripts/bridge approvals list --settings /absolute/learning/bridge.json --cwd /absolute/project
scripts/bridge approvals show --settings /absolute/learning/bridge.json --cwd /absolute/project --id <id>
scripts/bridge approvals approve --settings /absolute/learning/bridge.json --cwd /absolute/project --id <id> --revision <revision-from-show>
scripts/bridge approvals reject --settings /absolute/learning/bridge.json --cwd /absolute/project --id <id> --revision <revision-from-show>
scripts/bridge approvals history --settings /absolute/learning/bridge.json --cwd /absolute/project
```

`show` 返回修改前、修改后、状态和 `revision`。批准或丢弃必须使用看过的那份版本；内容变化后会拒绝提交并要求重新核对。批准调用原生 `apply_memory_pending`，使用原生记忆锁、容量与条目校验。原条目变化后不会按旧搜索片段改写新条目。成功结果保存在处理记录中，批准后的条目继续保留项目与企业范围归属。

逐条批准时，在 `approve` 后带 `--operation <zero-based-index>`，并使用当前批次的 `revision`。单条写入后，用 `show` 重新读取余项和最新版本。待审队列更新中断时，学习服务先核对正式记忆，再恢复原决定的回执和余项。整份提案的预计字数和容量缺口也显示在工作台与通知审批页。

MCP 的 `pending_reviews(cwd, id?)` 只提供项目范围内的查询，不提供自动批准工具。Agent 只能在用户明确决定某条提案后调用对应 CLI；修复插件或运行自检不代表用户批准了现有提案。

## 自动复盘何时生成项目记忆提案

使用隔离存储的项目默认在写入或创建待审前核对本轮对话、正式记忆、同项目待审差异，以及项目的 AGENTS.md、README 和相关指南。重复提出同一个结论、只换措辞、普通完工记录和指南中已经写清的实现细节，复盘可以直接结束。正式记忆与新决定冲突时，仍可提出有依据的最小修订。

例如，用户询问「棋盘能否左右拖动」时，问题留在对话里。用户明确选定放大棋盘并允许横拖，并且需要修订正式记忆时，后台可以提出这一项修订。它会区分用户选中的方案原文和用户自己的回答。同一个选择已有提案时沿用已有待审。

一批操作混有无关改写时，整批不入队，复盘可以单独重提有本轮证据的变更。新增内容超出容量时，复盘可以缩短本次新增内容，或将事实留在来源对话里。核对服务暂不可用时也不会替用户生成审批。符合条件的修订继续经过 Hermes 原有的写入或审批流程。

## 容量不足时的整理稿

在隔离存储中，批准或采用改写会使记忆超出上限时，Hermes 按这一作用域的记忆生成整体整理稿。整理会压缩表述、合并重复事实，保留条件、例外、数字与归属。以原生字符上限为准，整理时尽量留下上限的 10% 作为余量，最多预留 200 个字符。

整批超限时，整理稿成为原提案的新版本。核对更新后的差异，确认满意后再批准。逐条审批时若所选条目超限，会生成独立的容量整理稿。先确认整理稿，再按原提案逐条选择。审批页会显示整理进度，模型暂时无法给出可用稿件时，可以修改待审内容或再次请求整理。

## 重复与过期提案

隔离存储支持按项目开启记忆后台整理。在 `bridge.json` 的 `learning.memory_housekeeping_projects` 中列出项目根目录的绝对路径，重载学习服务后生效。服务检查该项目现有和新进入的原生后台提案。完全重复的提案可自动收起。独立复核确认等义的压缩、可从当前项目 README 或 docs 指南读回依据的功能说明，通过原生审批队列写入。新旧文字明确引用的项目子目录 README 也可作为依据。审批历史记录后台处理，结果计入自进化日报。

后台缩写漏了出处、阶段或限定词时，保留原记忆。工作台和通知打开的审批页默认折叠这些草稿，可在「后台整理」中查看。普通功能描述缺少依据时等待核实，核对服务暂不可用时自动退避重试。提案提出更改玩法规则、成功判据、授权等实质选择时，审批页列出具体条目。后台把同项目一批新问题汇成一条提醒，持续有新提案时，五分钟后先提醒已核实的问题。逐项处理后，只剩已经提醒过的问题时继续沿用原提醒。

混合批次中的独立整理项可以先写入。仓库文档已完整说明的纯新增项遇到容量不足时，把文档出处留在日报。其他容量问题或相互影响的提案暂缓整理。人工改写或压缩生成的草稿保留在审批页。项目范围、原文、提案版本以及文档版本和引文在写入前再次核对。个人记忆和跨项目共享使用各自的审批设置。

相同修改保留一份主提案，其他显示为重复。后台复盘会去重完全相同的待审修订。使用隔离存储时，后台定期复核原条目已变化的项目记忆提案，确认失效后通过原生接口移出待审队列，并留下处理记录。个人记忆及结果待核对的审批继续走各自的审核流程。针对同一原条目但内容不同的有效提案仍需分别核对。

```sh
scripts/bridge approvals prune --settings /absolute/learning/bridge.json --cwd /absolute/project
scripts/bridge approvals prune --settings /absolute/learning/bridge.json --cwd /absolute/project --apply --revision <review_revision-from-preview>
```

默认只返回清理预览。执行时绑定同一份队列版本，只通过原生丢弃接口移除已核对的重复、过期或已包含新内容的提案，不修改记忆。每次最多处理 20 项，保留主提案；队列变化则需要刷新预览。

## Mac 桌面入口

macOS 用蓝色文件夹图标显示项目学习，用琥珀色节点环图标显示跨项目技能共享。两个图标都带有 Codex 和 Hermes 标识。普通学习回执、自动检查中的候选和已共享回执均为静音。待审批通知单独分组，显示 ⚠️、提醒附件和对应操作。在 macOS 为该发送方开启通知声音时，待审批会使用系统提示音。

同一轮复盘的待审提案合成一条项目审批提醒。若同时有生效变更、失败或重试结果，学习回执另行送达。提醒按复盘结果去重，升级前已生成的回执保留原记录。

点击记忆待审横幅或「查看项目审批」直接打开对应项目的记忆差异页。工作台和通知审批页都可以丢弃提案、清理重复或过期提案，并查看最近处理结果。原生技能写入和用户档案提案可从「查看待审说明」进入 Hermes 的 `/skills pending` 或 `/memory pending`。审批页绑定本机浏览器会话、项目与提案版本。

项目记忆和共享文件都使用左右 Diff。当前内容在左，待审内容在右。删除和新增分别用「−」「+」及红绿底色标记，同行中的修改会进一步高亮。每处改动保留前后各三行，可展开其余未变内容。窄窗口按变更块先旧后新排列，较长内容可以展开完整原文对照。

在工作台「审批」或通知打开的项目审批页，展开某项差异下的「讨论这条」，就可以提问、补充事实或请 Hermes 建议改写。两个入口显示同一段讨论，可继续追问。每段讨论都绑定来源项目、提案版本及其中一项变更。发送意见后提案仍待审批，最近处理记录可回看对应讨论。

Hermes 给出完整的「建议改写」后，点「采用建议」可更新对应条目并定位到新差异。批量提案中，可以在确认的差异下点「批准此条」。该条写入记忆，其余条目随提案的新版本继续待审。互相依赖的条目按能安全应用的顺序审批，也可一起确认。容量不足时，页面会显示单独写入还需要的空间。底部「批准全部待审条目」会写入整份提案的余项。

```sh
scripts/bridge approvals comment --settings /absolute/learning/bridge.json --cwd /absolute/project \
  --id <id> --revision <revision-from-show> --operation <zero-based-index> --request-id <unique-id>
```

意见从标准输入读取。用 `approvals show` 查看答复，用原审批入口确认最终决定。

```sh
scripts/bridge approvals adopt --settings /absolute/learning/bridge.json --cwd /absolute/project \
  --id <id> --revision <revision-from-show> --operation <zero-based-index> --message-id <reply-id>
```

首次打开、切回审批页或保持页面可见时，待审列表会自动更新，并显示最近更新时间。同一版本的文件和上下文保留展开状态。操作按钮显示处理进度和结果，批准共享后可在当前页看到后台发布状态。

### 通用技能待审

个人学习库开启跨项目共享检查后，可以为通过前置检查、仅缺数据分类的单项目候选选择以下审批方式。配置了专用数据策略的部署使用该策略的评估入口。

| 模式 | 自动处理范围 |
| --- | --- |
| `manual` | 由你确认候选能否跨项目共享。全新安装默认使用此模式。 |
| `smart` | 已有人工批准基线的技能，由独立审查判断同范围的文档澄清能否共享。首次共享由你确认。 |
| `autonomous` | 首次共享和后续修订都可交给独立审查。适用范围、限制和验证方法清楚的通用文档可以自动共享，重复或仅适用于本项目的内容可自动留在项目内。 |

自主模式会对照来源项目、已共享版本和已有的人工批准基线，核对候选的全部文件。沿用既有权限的相邻只读咨询、诊断和核查可以自动通过。新增写入或撤回、改变数据去向、改变可执行工具的信任来源、设定个人长期默认，仍需你决定。

事实依据不足时，后台可以核对候选引用的已共享文档，以及兼容清单中固定到具体提交的 Hermes 版本源码。遇到可以核实的文档错误，后台生成只修改正文的修订，另起一次独立审查，从来源项目写回并读回完整文件，再发布核验过的新版本。暂时查不到依据时，后台有限次重试，随后等待来源更新。在此期间审批页会显示后台状态。

同一来源技能反复修订时，相同的未决问题只提醒一次，待办始终展示最新文件和差异。旧版本的审批按钮无法批准新版。若修订引入另一项需要取舍的权限或数据去向，审批页会显示新的问题。脚本等资源仍按各自的发布检查处理，记忆和命令审批使用各自的设置。

遇到拿不准的候选，可以在通知打开的审批页或工作台「审批」里填写「审批意见」，点「发送意见」。例如可以问「具体哪一步增加了写入？如果只允许核查，哪句话要改？」Hermes 会结合版本、文件差异和可核验的依据答复。两个入口显示同一段讨论，可以继续追问。单独发送意见会保留待办。做出决定时，也可以在意见框写明理由，直接点「批准跨项目共享」或「保留在本项目」。

每条意见和答复会保存在来源项目，关联当时的候选版本。同一个未决问题延续到新版时，讨论随待办保留。结案后可在最近的共享审批中回看，也可按技能查询讨论记录。后续针对该技能的复盘和共享审查会参考你的原话、最终决定及其对应版本。提问和模型提出的改稿建议只作为讨论记录；实际文件修订和发布仍需经过对应检查。

```sh
scripts/bridge publication-review --cwd /absolute/project comment --name <skill-name> --revision <current-revision> --comment-stdin
scripts/bridge publication-review --cwd /absolute/project history --name <skill-name>
```

如果只改了文档，`templates/` 下的非可执行 JSON 模板可以随文档一起接受独立审查。前提是同一来源的人工批准基线、当前发布版和候选版中，模板的路径和文件摘要完全相同。审查会读入完整模板。新增、移动、删除或修改模板仍需人工核对。

```sh
scripts/bridge publication-policy
scripts/bridge publication-policy autonomous
scripts/bridge publication-review --cwd /absolute/project list
```

策略由本机学习服务持久保存。切换为 `smart` 或 `manual` 同样使用 `publication-policy`。项目列表中的 `rollbacks` 列出可撤回的自动共享版本。撤回更新会恢复上一个可验证的共享快照，撤回首次共享会从跨项目目录移除该版本，来源项目仍保有技能。

```sh
scripts/bridge publication-review --cwd /absolute/project rollback --name <skill-name> --revision <revision-from-rollbacks>
```

点击待审横幅或「查看共享审批」直接打开来源项目的共享审批区，可核对技能名、版本和完整文件清单。首次发布时清单列出全部新增文件。展开文件可查看增删修改，旧版文件不可用时会提示并显示仍可读取的待审正文。批准显示「等待发布检查」，后台重新校验并完成发布后发送静音回执。选择「保留在本项目」会关闭该版本的待审，其他项目继续看到仍通过检查的上一个共享版本。候选的内容、清单或来源变化后，旧决定失效。

### 本机学习服务

按[安装与更新](./INSTALL.zh-CN.md#更新现有学习服务)更新本机学习服务，再运行 `scripts/bridge install-notifier` 安装「Hermes 学习」与「Hermes 全局共享」两个通知 App 及审批页。首次使用全局发送方时，在 macOS 允许通知。审批页使用 Hermes 学习 LaunchAgent 的配置，读取回执所属项目的待审内容。

### SSH 接收器

已配置 SSH 接收器的 Mac 可运行：

```sh
python3 desktop/setup_reviews.py --dry-run
python3 desktop/setup_reviews.py
python3 desktop/verify_reviews.py --cwd /absolute/project --show
```

安装器复用现有接收器配置，备份相关审批资源并重建受管通知 App。权限与历史发送方保护继续使用原有安装器；失败时恢复审批资源并留下 `review-setup-report.json`。接收器无需为这次资源更新重启。

如需启用通用技能待审的独立通知，使用更新后的[接收器安装入口](./SSH-NOTIFICATIONS.zh-CN.md#在运行-codex-desktop-的-mac-上安装)同步更新接收程序，沿用原有 SSH 配置。

连接使用已配置的 SSH 别名。客户端从服务状态读取当前运行版本的审批入口。

## 验证边界

```sh
scripts/bridge approvals self-test --settings /absolute/learning/bridge.json
python3 -B scripts/check_release.py
```

隔离自检在临时学习 home 中使用真实原生工具，验证批准、丢弃、重复清理、条目变化和提案版本变化；不会启动模型或修改现有学习数据。Mac 验收程序另检查资源字节、App 标识、协议、源码摘要和代码签名；`--show` 只打开明确标记的本地显示样例，不发布通知、不批准真实提案。

实际 Mac 验收仍需观察：通知窗口能打开审批页、差异与按钮可见、取消确认不提交决定。程序启动、签名通过和隔离测试均不能代替这次界面观察。验收报告保存为接收器目录中的 `review-verification-report.json`。

候选技能内容检查支持 `When to Use`、`Use when`、何时使用和适用场景等表述。缺少限制或验证说明仍不通过；可执行资源仍需独立沙箱验证。验证器摘要参与发布缓存版本，升级后会重查旧候选，避免沿用旧的失败结果。
