# Third-Party Notices — Project Emerald Mind

Project Emerald Mind is licensed under the **Apache License, Version 2.0**. Below is the inventory of third-party libraries, AI runtimes, and optional external binaries referenced by the project.

---

## 1. Core Python Dependencies (`backend/requirements.txt`)

| Package | License | Usage |
| :--- | :--- | :--- |
| `fastapi` | MIT | HTTP/WebSocket API backend |
| `uvicorn` | BSD-3-Clause | ASGI server |
| `pydantic` / `pydantic-settings` | MIT | Configuration & schema validation |
| `httpx` | BSD-3-Clause | Async HTTP client (LLM, Telegram Bot API, DownloadSafetyGuard) |
| `aiofiles` | Apache-2.0 | Async file I/O |
| `orjson` | Apache-2.0 / MIT (dual-licensed) | Fast JSON serialization |
| `pyyaml` | MIT | Persona & recipe YAML loading |
| `aiosqlite` | MIT | Async SQLite + FTS5 storage |
| `colorama` | BSD-3-Clause | Console logging formatting |
| `python-dotenv` | BSD-3-Clause | Environment configuration |
| `psutil` | BSD-3-Clause | Optional OS telemetry metrics |
| `ddgs` | MIT | DuckDuckGo search / image lookup |
| `pillow` | HPND (MIT-CMU) | Safe image normalization & meme card rendering |
| `pypdf` | BSD-3-Clause | Read-only PDF text extraction |

---

## 2. Web Dashboard v3 (`frontend/package.json`)

| Package | License | Usage |
| :--- | :--- | :--- |
| `preact` / `@preact/signals` / `preact-iso` | MIT | SPA framework, state & routing |
| `lucide-preact` | ISC | Vector UI icons |
| `tailwindcss` / `@tailwindcss/vite` | MIT | Styling |
| `vite` / `typescript` | MIT / Apache-2.0 | Build & typechecking |

---

## 3. Optional Desktop, AI Models & External Subprocess / Service Integrations

These components are **NOT bundled** in `backend/requirements.txt` and are either dynamically imported by the user's local desktop environment or connected as standalone external services/subprocesses:

* **`pystray` (LGPLv3):** Optional dynamically imported Python library used solely by the local desktop system tray helper (`tools/pc_observer.py`), unmodified and without static linking.
* **`Qwen3-TTS` (Apache 2.0):** Optional local voice synthesis engine run in a separate user-managed container/service.
* **`MediaPipe` (Apache 2.0) / `ONNX Runtime` (MIT):** Optional local CPU webcam emotion detection (`tools/webcam/`).
* **`faster-whisper` (MIT):** Optional local STT transcription.
* **`Stockfish` (GPLv3):** **CRITICAL ISOLATION NOTICE** — Stockfish is NEVER linked into our Python code or redistributed in this repository. When enabled by the user for chess analysis, it is invoked strictly as an external standalone binary over UCI `subprocess`.
* **`fish-speech` / Fish Audio (CC-BY-NC-SA 4.0):** **CRITICAL ISOLATION NOTICE** — Never bundled in `backend/requirements.txt` or redistributed. Supported strictly as an optional user-hosted external HTTP API (`FISH_AUDIO_URL`).
