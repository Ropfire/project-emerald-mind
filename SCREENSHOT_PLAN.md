# План визуальных ассетов, GIF и скриншотов (`Project Emerald Mind`)

> **Важно (Team Salvato IPG + приватность):**  
> Снимаем **только живые кадры интерфейса и игры** (0 AI-портретов персонажей DDLC) на **чистом Demo-профиле**: имя игрока `Alex`, синтетический сейв `mas_qa` (не трогаем `%APPDATA%`), чистая `memory.db` без личных переписок, без локальных LAN IP, без API-ключей и без `18+`.

## Готовые финальные ассеты (`docs/release/assets/`)
- `banner-dark.png` (`1280×360`) — шапка README для тёмной темы GitHub (на базе варианта **A** — Deep CRT Pixel Horizon, без углов CRT)
- `banner-light.png` (`1280×360`) — шапка README для светлой темы GitHub (на базе варианта **C** — Soft Dusk Pixel Mist)
- `social-preview.png` (`1280×640`) — готовый PNG для **GitHub → Settings → Social preview** и превью ссылок в Discord/TG (на базе варианта **A**)
- `logo-mark.svg` (`256×256`) — компактный pixel/glitch-знак репозитория / favicon / задел для иконки `.exe`
- `architecture.svg` (`1100×420`) — строгая схема архитектуры EA в CRT-палитре (изумруд + приглушённый розовый)

## Живые GIF и скриншоты (`docs/release/screenshots/`)

| Файл | Что в кадре | Формат | Как снимается чисто |
| :--- | :--- | :---: | :--- |
| `01-mas-live.gif` | Живой AI-чат внутри `DDLC.exe` (100% RU: окно ввода, вопрос и ответ Моники `1hua → 1dku → 6ekbfa`) | GIF (`880×496`, 634 КБ) | Изолированный `mas_qa` Docker (`Alex`, `deepseek-v4.1-flash-1214`) |
| `01-mas-live-en.gif` | Живой AI-чат внутри `DDLC.exe` (100% EN: английский UI сабмода, `Monika`, `5eub → 6ekbfa`) | GIF (`880×496`) | Изолированный `mas_qa` Docker (`submod_prefs=en`, `language=en`) |
| `02-dashboard-live.gif` | Dashboard v3: `Радар эмоций` / `Песочница` / переключение `RU / EN / 中文` | GIF (~`960×540`) | Чистый временный стенд `config.lite.yaml` (`Alex`, 0 ключей, 0 PII, 0 18+) |
| `03-mas-spaceroom.png` | Статичный контрольный кадр из `mas_qa` | `1280×720` | Тот же чистый прогон `mas_qa` |
| `04-dashboard-overview.png` | Dashboard v3 — `Обзор` (`RU / EN / 中文`) | `1280×720` | Тот же чистый демо-стенд |
| `05-affect-radar.png` | `Радар эмоций` (2D + 3D PAD с шлейфом точек) | `1280×720` | Синтетическая траектория эмоций |
| `06-calibration-sandbox.png` | `Калибровка` + тестовый чат-песочница | `1280×720` | Нейтральная фраза без сохранения |

## Чек-лист перед публикацией
- [ ] Никаких личных имён, адресов, LAN IP, токенов и открытых вкладок браузера.
- [ ] `allow_18_plus: false` (0 интимных тем/логов).
- [ ] Все GIF весят разумно (< 5–8 МБ каждый для быстрой загрузки в GitHub README).
- [ ] `python tools/mas_qa/cli.py down` выполнен после записи `01-mas-live.gif`.
- [ ] `.\backend\.venv\Scripts\python.exe scripts/pre_release_lint.py` → `0 issues`.
