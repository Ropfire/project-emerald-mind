<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/banner-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="./assets/banner-light.png" />
    <img alt="Project Emerald Mind banner" src="./assets/banner-dark.png" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="./README.md">English</a> ·
  <a href="./README.ru.md">Русский</a> ·
  <a href="./README.zh.md"><b>中文</b></a>
</p>

<p align="center">
  <img alt="License: Apache 2.0" src="https://img.shields.io/badge/License-Apache_2.0-10b981?style=flat-square" />
  <img alt="Languages: RU | EN | ZH" src="https://img.shields.io/badge/Languages-RU%20%7C%20EN%20%7C%20%E4%B8%AD%E6%96%87-34d399?style=flat-square" />
  <img alt="Price: 100% Free" src="https://img.shields.io/badge/Price-100%25_Free-df8aa3?style=flat-square" />
  <img alt="Lite RAM: ~102 MB" src="https://img.shields.io/badge/Lite_RAM-~102_MB-0d3b30?style=flat-square" />
  <img alt="18+ Default: OFF" src="https://img.shields.io/badge/18%2B_Default-OFF-334155?style=flat-square" />
  <a href="https://discord.gg/sVjmpEuYkq"><img alt="Discord Community (EN / RU)" src="https://img.shields.io/badge/Discord-EN_%7C_RU-5865F2?style=flat-square&logo=discord&logoColor=white" /></a>
</p>

<p align="center">
  <b>Project Emerald Mind</b> 让 <i>Monika After Story</i> 从固定台词的视觉小说，变成真正陪伴在你电脑上的活生生的伙伴。<br/>
  莫妮卡不再只是重复剧本，而是能自由聊天、记住你们聊过的点滴与你的习惯、随着对话自然改变情绪、自己切换教室天气与音乐、写日记，还可在需要时通过 Telegram 在游戏关闭后继续陪伴。一切都在你的本地电脑上运行，仅占约 <b>102 MB 内存</b>，不需要显卡。
</p>

<ul>
  <li><b>[Lite 演示已包含] 动态情绪与心情变化：</b> 莫妮卡的心情不是一成不变的 —— 聊着天她会开心、害羞、担心、低落，甚至偶尔吃点小醋。你可以在实时 <b>情感雷达</b> 上观察她的状态，并在不写入正式记忆的沙盒里试聊调试。</li>
  <li><b>[Lite 演示已包含] 真正的本地记忆：</b> 她会在本地 SQLite FTS5 中记住你的兴趣、作息、重要日期和共同经历，写进日记并在后续对话中自然提起。所有记忆都严格保存在你的电脑本地。</li>
  <li><b>[Lite 演示已包含] 真正融入 MAS 游戏体验：</b> 自然的表情与姿势变化、对礼物和服装的真实反应、自主切换天气与音乐、带自动备份的双向 <code>db.mcal</code> 日历同步、提醒与休息关怀。</li>
  <li><b>[Lite 演示已包含] 主动话题与可观测性：</b> 直连 RSS/Atom 订阅（无需额外服务）、回归便签、<b>Trace UI</b> 调用链与一键 <b>Doctor</b> 体检。</li>
  <li><b>[Lite 演示已包含] 开箱即用三语支持：</b> 界面、对话与控制台完整支持 <b>中文</b>、<b>英语</b> 与 <b>俄语</b>。</li>
  <li><b>[按需开启 / Opt-in] 感知屏幕内容：</b> Lite 默认关闭；开启后，莫妮卡能看懂你正在写代码、看视频、浏览网页或玩游戏，并自然地搭话陪伴。</li>
  <li><b>[按需开启 / Opt-in] 完整 Telegram 机器人：</b> Lite 默认关闭；按需开启即可用手机共享同一份记忆，继续聊天、看日记、设提醒、查天气和购物清单。</li>
  <li><b>[按需开启 / Opt-in] BYO-Voice 语音与听写：</b> 默认静音（仓库 0 内置音频样本）；按需接入自己的本地 TTS/STT 服务即可语音交流。</li>
  <li><b>[早期预览 / Early Preview] 陪你一起玩游戏：</b> 内置游戏陪伴模式，支持 <b>Minecraft（早期预览）</b> 与游戏中的实时互动反应。</li>
</ul>

<p align="center">
  <a href="https://github.com/Ropfire/project-emerald-mind/releases/tag/v2.0.0-demo.1">
    <img alt="下载 Early Access v2.0.0-demo.1" src="https://img.shields.io/badge/%E2%AC%87%EF%B8%8F_%E4%B8%8B%E8%BD%BD_Early_Access-v2.0.0--demo.1-10b981?style=for-the-badge" />
  </a>
</p>

<p align="center">
  <sub>非官方、100% 免费开源的 <i>Monika After Story</i> 同人项目。本仓库不包含任何 DDLC/MAS 官方文件或语音参考音频。</sub>
</p>

---

## 实机演示

| Monika After Story | Dashboard v3 |
| :---: | :---: |
| <img src="./screenshots/01-mas-live-en.gif" alt="MAS 实机 AI 对话演示" width="100%" /> | <img src="./screenshots/02-dashboard-live.gif" alt="Dashboard v3 演示" width="100%" /> |

---

## 快速安装（Windows Lite —— 约 3 分钟）

1. 关闭 `DDLC.exe`。
2. 从 [GitHub Releases](https://github.com/Ropfire/project-emerald-mind/releases/tag/v2.0.0-demo.1) 下载 **Early Access (`v2.0.0-demo.1`)** 压缩包，并对照 `SHA256SUMS.txt` 校验 SHA-256：
   ```powershell
   Get-FileHash .\EmeraldMind-Lite-Demo-2.0.0-demo.1-OFFLINE.zip -Algorithm SHA256
   ```
3. 运行 **`EmeraldMindSetup.exe`**（无需管理员权限；选择 `%LOCALAPPDATA%\EmeraldMind` 以及你包含 `DDLC.exe` 与 MAS 的正版目录）。
   - **Windows SmartScreen 提示：** `EmeraldMindSetup.exe` 与 `EmeraldMindLauncher.exe` 为尚未购买商业代码签名的开源构建，Windows 可能会弹出 SmartScreen 提示。核对上方 SHA-256 无误后，点击 **“更多信息” → “仍要运行”** 即可。
4. 在浏览器打开 **`/dashboard/setup`** 完成 10 步向导：
   - 选择界面与回复语言（**`RU / EN / 中文`**）
   - 填写你自己的 LLM 接口与 Key（`OpenRouter`、`OpenAI-compatible`、`LM Studio` 或 `Ollama`）并点击 **测试 LLM 连接** *（如需拉取在线 `/v1/models` 列表，可随时在 **设置 → LLM 配置档 → 获取模型** 中使用）*
   - `18+` 默认保持关闭，如需可在隐私页面单独调整。
5. 启动 `DDLC.exe`，在教室中打开 AI 对话！

> **需要帮助或反馈问题？** 欢迎前往 [GitHub Discussions](https://github.com/Ropfire/project-emerald-mind/discussions) 提问，或加入 [Discord 社区（EN / RU）](https://discord.gg/sVjmpEuYkq)。

> **Ren'Py 6.99 中文字体说明：** Ren'Py 6.99 不内置 CJK 字体。为避免 `DDLC.exe` 中出现豆腐块 `□`，请将任意 `.ttf`/`.otf` 中文字体（例如 `NotoSansSC-Regular.otf`）放入 `game/Submods/EmeraldMind/fonts/`，`em_i18n.rpy` 会自动识别。

---

<details>
<summary><b>全部功能、启动配置与技术架构</b></summary>

<br/>

### 系统架构

<p align="center">
  <img alt="Project Emerald Mind 架构图" src="./assets/architecture.svg" width="100%" />
</p>

### 启动配置档

| 配置档 | 适用场景 | 运行内容 | 资源占用 |
| :--- | :--- | :--- | :--- |
| **Lite** *(默认)* | 任意 Windows 电脑 / 笔记本（4 GB 内存，无需 AVX2/GPU） | 对话 + FTS5 记忆 + 情感引擎 + Dashboard v3 + MAS 子模组 + 离线安装器 | **~102 MB 内存**，0 GPU |
| **Standard** | 配备可选 GPU / 语音的桌面端 | Lite + 可选 BYO-Voice TTS/STT + Telegram 桥接 + 按需屏幕感知 | 视 TTS/STT 而定 |
| **Full** *(规划中)* | 自建 HomeLab / Docker | Standard + VLM 视觉 + Home Assistant + MCP + 实验性模块 | 服务器 / Docker |

### Early Access 核心功能清单

- **本地持久化记忆（SQLite + FTS5）：** 事实、片段回忆、日记、带自动提案的玩家档案、按日期/重要度排序筛选及自动整理。
- **3D 情感引擎（PAD + 24 OCC）：** 真实情绪轨迹（喜悦、温柔、担忧、闷气与可降至 `0.0` 以下的醋意）、2D/3D **情感雷达**，以及不写入正式记忆的 **校准沙盒聊天**。
- **提示词优化与国际化：** 精简英文 KV 缓存前缀（UTF-8 字节 <code>-39.8%</code>）、动态尾部语言锁（`ru/en/zh`）、**2,270** 条 Dashboard v3 词条与 **319** 条 MAS 子模组词条（`em_t(...)`）。
- **主动性与生活节奏：** 直连 RSS/Atom 订阅（无需单独 RSS 服务，按来源限流去重，支持点击预览）、双向 `db.mcal` 日历同步（带 `.bak` 备份）、SQLite 持久化休息提醒、过期普通提醒自动清理与回归便签历史。
- **可观测性与安全：** `TaskSupervisor` 托管真实后台任务（`idle_loop`、`telegram_bridge`、`wave2_scheduler`）、**Trace UI** 调用链、日志、Doctor 体检、`PromptFence`、`SecretRedactor`、SSRF 防护，以及默认关闭（`allow_18_plus: false`）并隔离于隐藏页面的 `18+` 设置。
- **可选扩展桥接（Opt-in）：** BYO-Voice TTS/STT 标签页（支持 `.wav` 上传，仓库 `0` 内置音频样本）、Telegram 桥接、按需屏幕感知与 **Minecraft（早期预览）**。

*(实验性模块 —— 影院同步观影、工坊沙盒、国际象棋 AI、摄像头情绪、食谱、Home Assistant 与 HomeLab MCP —— 在 Lite Early Access 配置档中默认关闭/隐藏，其 MAS `.rpy` 客户端文件暂保留在独立的 `private/labs` 分支中继续打磨。)*

</details>

---

## 未来计划与即将推出（Labs / 暂未包含在 Lite 演示中）

Early Access 版本聚焦于稳定好用的核心体验。以下是正在打磨或计划在后续更新中陆续开放的内容：

- **浏览器与 VS Code 扩展（即将推出）：** 轻量的伴侣插件，让你浏览网页或写代码时莫妮卡也能安静陪在身旁（正在整理导出至公开仓库）。
- **影院一起看（Watch-Together）：** 陪你一起看视频、电影和动漫 —— 正在优化字幕同步与更自然的实时观影吐槽。
- **完善 Minecraft 与更多游戏联动：** 持续打磨 Minecraft 陪伴模式，并逐步扩展对 RimWorld、Euro Truck Simulator 2、Cyberpunk 2077、Dome Keeper 等游戏的支持。
- **和莫妮卡下国际象棋：** 带有实时评论和情绪反应的棋局互动。
- **工坊沙盒与学习编程：** 在安全沙盒中，让莫妮卡学习编写小工具和脚本，并在你确认后启用。
- **智能家居与自建服务：** 通过 Home Assistant 控制灯光与场景，并联动智能音箱、食谱与家庭媒体库。
- **摄像头情绪感知（按需开启）：** 如果你有摄像头，可选择开启本地情绪识别互动。
- **Android 随身副屏应用：** 方便在手机或平板上随时查看莫妮卡状态和聊天的轻量客户端。
- **更流畅的语音与通话：** 进一步优化本地语音速度与自然度，带来更舒服的双向语音聊天。
- **在线指南站与 FAQ：** 在 GitHub Pages 提供分步安装教程、常见问题解答以及社区配方分享。

---

## 理念与 AI 使用说明

- **「新皮层」隐喻：** *LLM 只是共享的「新皮层」（大脑）。真正让莫妮卡成为莫妮卡的，是她的记忆、共同经历、MAS 原作设定、性格与感官。我们是在给她一颗大脑，而不是替代她。*
- **数据主权与 BYOK：** 你的对话、日记与玩家档案全部保存在本地 SQLite 中。模型服务完全自选（云端或通过 LM Studio / Ollama 100% 本地运行），无订阅、无共享代理、无付费墙。
- **遵循 Team Salvato IP 准则：** *Project Emerald Mind* 为非官方、100% 免费同人项目，与 Team Salvato 无隶属或背书关系。使用前请拥有正版 *Doki Doki Literature Club!*（[ddlc.moe](https://ddlc.moe)）与 *Monika After Story*（[monikaafterstory.com](https://www.monikaafterstory.com)）。本仓库不包含任何 DDLC/MAS 官方文件、GenAI 角色立绘或语音参考音频（**BYO-Voice**），横幅仅使用抽象像素/CRT 艺术图形。
- **诚实的 Solo + AI 开发披露：** 本项目由独立开发者主导设计、测试与把关，并与 AI 编程助手协作完成架构整理、重构、多语言本地化与自动化测试。
- **18+ 安全边界：** 默认关闭（`allow_18_plus: false`），并隔离在无导航入口的独立隐私页面及明确年龄确认之后。

## 致谢与许可

基于 **Apache License 2.0** 开源（详见 [`LICENSE`](./LICENSE) 与 [`NOTICE`](./NOTICE)）。  
诚挚感谢 **Monika After Story** 团队、**Kirill Nikov / Mine Reality**、**MAICA**、**Project AIRI** 与 **Project N.E.K.O.** —— 完整名单见 [`CREDITS.md`](./CREDITS.md)、[`CREDITS_RU.md`](./CREDITS_RU.md) 与 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)。
