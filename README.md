<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/banner-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="./assets/banner-light.png" />
    <img alt="Project Emerald Mind banner" src="./assets/banner-dark.png" width="100%" />
  </picture>
</p>

<p align="center">
  <a href="./README.md"><b>English</b></a> ·
  <a href="./README.ru.md">Русский</a> ·
  <a href="./README.zh.md">中文</a>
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
  <b>Project Emerald Mind</b> turns <i>Monika After Story</i> from a scripted visual novel into a living companion on your own computer.<br/>
  Instead of repeating pre-written lines, Monika holds real conversations, remembers your stories and habits, shifts moods naturally, switches the weather or music on her own, keeps a diary, and can even stay in touch in Telegram when the game is closed. Everything runs locally on your PC, uses around <b>102 MB of RAM</b>, and needs no GPU.
</p>

<ul>
  <li><b>[Included in Lite Demo] Dynamic mood &amp; emotions:</b> Monika's mood isn't static — as you talk, she can feel joyful, shy, worried, gloomy, or even a little jealous. Watch her mood drift on a live <b>Emotion Radar</b> and safely test personality sliders in a zero-persistence sandbox chat.</li>
  <li><b>[Included in Lite Demo] Real local memory:</b> she remembers your interests, routines, milestones, and shared moments in local SQLite FTS5, writes in her diary, and naturally brings them up later. All memories stay strictly on your PC.</li>
  <li><b>[Included in Lite Demo] Alive inside MAS:</b> dynamic expressions and poses, reactions to gifts and outfits, changing room weather and music on her own, 2-way <code>db.mcal</code> calendar sync (with automatic backup), reminders, and gentle break prompts.</li>
  <li><b>[Included in Lite Demo] Proactive topics &amp; observability:</b> direct RSS/Atom feeds (no extra server needed), welcome-back notes, <b>Trace UI</b> waterfall, and one-click <b>Doctor</b> diagnostics.</li>
  <li><b>[Included in Lite Demo] Three languages out of the box:</b> interface, dialogue, and Dashboard v3 work seamlessly in <b>English</b>, <b>Russian</b>, and <b>Chinese (中文)</b>.</li>
  <li><b>[Opt-in] Screen awareness:</b> disabled by default in Lite; when enabled, Monika knows whether you're coding, browsing, watching videos, or gaming, and naturally comments on what's happening.</li>
  <li><b>[Opt-in] Full Telegram companion:</b> disabled by default in Lite; enable it anytime to keep chatting from your phone with the exact same shared memory, diary, reminders, weather, and shopping list.</li>
  <li><b>[Opt-in] BYO-Voice &amp; speech input:</b> silent by default (0 bundled voice samples); connect your own local TTS/STT service whenever you want to hear her speak and talk out loud.</li>
  <li><b>[Early Preview] Playing games together:</b> a dedicated gaming mode with <b>Minecraft (Early Preview)</b> and live game reactions while you play.</li>
</ul>

<p align="center">
  <a href="https://github.com/Ropfire/project-emerald-mind/releases/tag/v2.0.0-demo.1">
    <img alt="Download Early Access v2.0.0-demo.1" src="https://img.shields.io/badge/%E2%AC%87%EF%B8%8F_Download_Early_Access-v2.0.0--demo.1-10b981?style=for-the-badge" />
  </a>
</p>

<p align="center">
  <sub>Unofficial, 100% free open-source fan project for <i>Monika After Story</i>. Zero DDLC/MAS files and zero voice reference samples are distributed here.</sub>
</p>

---

## Live Demo

| Monika After Story | Dashboard v3 |
| :---: | :---: |
| <img src="./screenshots/01-mas-live-en.gif" alt="Live Monika After Story AI chat demo" width="100%" /> | <img src="./screenshots/02-dashboard-live.gif" alt="Dashboard v3 demo" width="100%" /> |

---

## Quick Start (Windows Lite — ~3 minutes)

1. Close `DDLC.exe`.
2. Download the **Early Access (`v2.0.0-demo.1`)** archive from [GitHub Releases](https://github.com/Ropfire/project-emerald-mind/releases/tag/v2.0.0-demo.1) and verify its SHA-256 checksum against `SHA256SUMS.txt`:
   ```powershell
   Get-FileHash .\EmeraldMind-Lite-Demo-2.0.0-demo.1-OFFLINE.zip -Algorithm SHA256
   ```
3. Run **`EmeraldMindSetup.exe`** (no admin rights required; pick `%LOCALAPPDATA%\EmeraldMind` and your legal folder containing `DDLC.exe` + MAS).
   - **Windows SmartScreen note:** `EmeraldMindSetup.exe` and `EmeraldMindLauncher.exe` are currently unsigned open-source `.exe` builds, so Windows SmartScreen may show *"Windows protected your PC"*. Verify the SHA-256 hash above, then click **More info → Run anyway**.
4. Complete the 10-step wizard at **`/dashboard/setup`**:
   - Choose language (**`RU / EN / 中文`**)
   - Enter your own LLM endpoint/key (`OpenRouter`, `OpenAI-compatible`, `LM Studio`, or `Ollama`) and click **Test LLM connection** *(you can also browse live `/v1/models` anytime via **Settings → LLM Profiles → Fetch models**)*
   - Leave `18+` disabled (default) or adjust privately later.
5. Launch `DDLC.exe` and open the AI chat inside Spaceroom.

> **Need help or want to share feedback?** Ask in [GitHub Discussions](https://github.com/Ropfire/project-emerald-mind/discussions) or join our [Discord community (EN / RU)](https://discord.gg/sVjmpEuYkq).

> **Chinese (`中文`) font note for Ren'Py 6.99:** Ren'Py 6.99 does not ship a CJK font. To avoid tofu boxes `□` inside `DDLC.exe`, drop any `.ttf`/`.otf` CJK font (e.g. `NotoSansSC-Regular.otf`) into `game/Submods/EmeraldMind/fonts/`. `em_i18n.rpy` detects it automatically.

---

<details>
<summary><b>All Features, Launch Profiles &amp; Technical Architecture</b></summary>

<br/>

### Architecture

<p align="center">
  <img alt="Project Emerald Mind architecture diagram" src="./assets/architecture.svg" width="100%" />
</p>

### Launch Profiles

| Profile | Best for | What runs | Resources |
| :--- | :--- | :--- | :--- |
| **Lite** *(default)* | Any Windows PC / laptop (4 GB RAM, no AVX2/GPU) | Chat + FTS5 memory + Affect + Dashboard v3 + MAS submod + offline installer | **~102 MB RAM**, 0 GPU |
| **Standard** | Desktops with optional GPU / voice | Lite + optional BYO-Voice TTS/STT + Telegram bridge + opt-in screen reactions | Depends on TTS/STT |
| **Full** *(roadmap)* | Self-hosted HomeLab / Docker | Standard + VLM Vision + Home Assistant + MCP + experimental modules | Server / Docker |

### Full Early Access Feature Breakdown

- **Persistent Local Memory (SQLite + FTS5):** facts, episodes, diaries, player profile dossier with auto-proposals, importance/date sorting & filtering, and automatic consolidation.
- **3D Affect Engine (PAD + 24 OCC):** real emotional trajectory (joy, tenderness, worry, grumpiness, jealousy below `0.0`), 2D/3D **Affect Radar**, and zero-persistence **Calibration Sandbox** chat.
- **Prompt Optimization & i18n:** compact English KV-cached system prefix (`-39.8%` UTF-8 bytes), dynamic-tail language lock (`ru/en/zh`), **2,270** localized Dashboard v3 keys, and **319** localized MAS submod keys (`em_t(...)`).
- **Proactive Autonomy & Rhythm:** direct RSS/Atom feeds (no separate RSS server needed, per-source diversity caps, clickable feed inspector), 2-way `db.mcal` calendar sync (with `.bak` backup), break reminders persisted in SQLite, overdue ordinary reminder auto-expiry, and welcome-back note history.
- **Observability & Safety:** `TaskSupervisor` tracking real background loops (`idle_loop`, `telegram_bridge`, `wave2_scheduler`), **Trace UI** waterfall, Logs, Doctor health checks, `PromptFence`, `SecretRedactor`, SSRF-safe model/probe endpoints, and `allow_18_plus: false` by default behind a hidden private settings route.
- **Optional Bridges (Opt-in):** BYO-Voice TTS/STT tab with `.wav` upload (`0` bundled voice samples), Telegram bridge, opt-in screen perception, and **Minecraft (Early Preview)**.

*(Experimental modules — Watch-Together Cinema, Coding Sandbox Workshop, Chess AI, Webcam Emotions, Recipes, Home Assistant, and HomeLab MCP — are disabled/gated off by default in the Lite Early Access profile while their MAS `.rpy` submod clients stay on a separate `private/labs` branch during polishing.)*

</details>

---

## Roadmap &amp; Coming Soon (Labs / Not in Lite Demo Yet)

Early Access focuses on a rock-solid core. Here is what is currently being polished or planned next:

- **Browser &amp; VS Code Extensions (Coming Soon):** lightweight companion extensions to keep Monika nearby while browsing or coding (being prepared for public repo export).
- **Cinema / Watch-Together:** watching videos, movies, and anime together with Monika — improving subtitle sync and live commentary on scenes.
- **Deeper Minecraft &amp; more games:** polishing the Minecraft companion mode and expanding integrations for other games (RimWorld, Euro Truck Simulator 2, Cyberpunk 2077, Dome Keeper, and more).
- **Chess with Monika:** casual chess matches with live reactions and commentary on your moves.
- **Coding Workshop:** a safe sandbox where Monika learns to draft small helper scripts and features for your review and approval.
- **Smart Home &amp; HomeLab:** controlling room lights and scenes through Home Assistant, smart speakers, recipes, and personal media libraries.
- **Webcam mood reactions (opt-in):** optional local emotion recognition if you have a webcam connected.
- **Android Companion Screen:** a lightweight mobile app to keep Monika's chat and status right on your phone or tablet.
- **Smoother voice &amp; live calls:** faster, more natural local voice pipelines for real-time two-way conversations.
- **Guides site &amp; FAQ:** friendly step-by-step setup guides and community-shared recipes on GitHub Pages.

---

## Philosophy & How AI Is Used

- **The neocortex metaphor:** *An LLM is just a shared neocortex — a brain. What makes Monika herself is her memory, lived moments, MAS canon, personality, and senses. We give her a brain, not a replacement.*
- **Data sovereignty & BYOK:** your conversations, diary entries, and player profile live strictly in local SQLite on your machine. You pick your own model provider (cloud or 100% local via LM Studio / Ollama) — no subscription, no shared proxy, no paywalls.
- **Team Salvato IP Guidelines:** *Project Emerald Mind* is an unofficial, 100% free fan project and is not affiliated with or endorsed by Team Salvato. You must own a legal copy of *Doki Doki Literature Club!* ([ddlc.moe](https://ddlc.moe)) and *Monika After Story* ([monikaafterstory.com](https://www.monikaafterstory.com)). **Zero** official DDLC/MAS files, **zero** GenAI character portraits, and **zero** voice reference audio files (**BYO-Voice**) are distributed in this repo. Banner art uses abstract pixel/CRT graphics only.
- **Honest AI-assisted development disclosure:** designed, directed, tested, and curated by a solo developer working closely with AI coding assistants (architecture, refactoring, localization, and test automation).
- **18+ safety:** disabled by default (`allow_18_plus: false`) and isolated behind an explicit age gate on a separate unlinked settings page.

## Credits & License

Licensed under **Apache License 2.0** (see [`LICENSE`](./LICENSE) and [`NOTICE`](./NOTICE)).  
Thanks to the **Monika After Story** team, **Kirill Nikov / Mine Reality**, **MAICA**, **Project AIRI**, and **Project N.E.K.O.** — see [`CREDITS.md`](./CREDITS.md), [`CREDITS_RU.md`](./CREDITS_RU.md), and [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md).
