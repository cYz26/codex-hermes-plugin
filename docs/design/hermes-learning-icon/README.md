# Hermes Learning 图标：学习回路

左下是 Codex，右上是 Hermes。两段弧形箭头分别表示把任务经验交给 Hermes 学习，以及把学到的经验带回后续 Codex 任务。深靛蓝底让两枚标识在浅色和深色界面上都能看清。

- [插件使用的 PNG](../../../assets/hermes-learning-icon.png)：256 × 256，圆角外透明。插件清单的 `logo` 和 `composerIcon` 引用同一份文件。
- 项目通知以蓝色文件夹为主体。Codex 和 Hermes 并排放在文件夹内，回弯箭头指向 Codex，表示 Hermes 把经验带回当前项目。[项目 PNG](../../../assets/hermes-project-notification.png) · [项目 SVG](../../../assets/hermes-project-notification.svg)
- 全局共享以琥珀色环形网络为主体。Codex 在下方，通过向上箭头连接 Hermes，环上的三个节点表示经验可供多个项目复用。系统版本检查及更新也使用这个发送方。[全局 PNG](../../../assets/hermes-global-notification.png) · [全局 SVG](../../../assets/hermes-global-notification.svg)
- 两份通知 SVG 都引用本目录源稿中的品牌标识。通过同源 HTTP 在浏览器中打开 SVG，以透明背景导出 256 × 256 PNG。文件夹和节点环在 16px 和 32px 下提供轮廓差异。
- macOS 安装器用系统 `sips`／`iconutil` 从各自的 PNG 创建 16–1024px 和 Retina 尺寸，再放入 App 的 `Contents/Resources/`。文件名带内容摘要，由 `CFBundleIconFile` 指定。
- [SVG 源稿](./hermes-learning-icon.svg)：底板、箭头和 Hermes 头像是矢量；Codex 云形标识内嵌原始 PNG。

Hermes 头像取自 [Nous Research 官方仓库的白色 Nous Girl](https://github.com/NousResearch/hermes-agent/blob/1fa5fea74f69566196707c7039c35c26155cfb9d/assets/nous-girl-white.svg)。Codex 云形标识取自 [OpenAI 官方 Codex 扩展](https://marketplace.visualstudio.com/items?itemName=OpenAI.chatgpt) `26.1007.21434` 的 `webview/assets/codex-app-ga-logo-3e5209898ca3.png`。两枚标识均按原比例排版，归各自品牌所有。
