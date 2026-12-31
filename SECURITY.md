# Security Policy

## Supported Versions

During Early Access, security fixes are applied to the latest `v2.0.0-demo.x` tag and `main` branch.

| Version | Supported |
| :--- | :--- |
| `v2.0.0-demo.x` (Early Access) | Yes |
| Older snapshots | No |

## Security & Privacy Model

Project Emerald Mind is designed to be **local-first**:

- **Local binding:** The Lite backend binds strictly to `127.0.0.1` (default port `23333`) and stores conversation memory, diaries, and settings locally in SQLite (`backend/data/memory.db`).
- **BYOK isolation:** API keys are stored only in local `backend/.env` (excluded from git) and scrubbed from logs/diagnostic bundles via `SecretRedactor`.
- **SSRF protection:** Profile model discovery (`/v1/models`) and connection probes enforce endpoint URL validation.
- **Safety defaults:** `intimacy.allow_18_plus: false`, `perception.allow_screenshots: false`, and `voice.silent_mode: true` are enforced out of the box.
- **Release integrity:** Windows `.exe` binaries (`EmeraldMindSetup.exe`, `EmeraldMindLauncher.exe`) are currently unsigned open-source builds and may trigger Windows SmartScreen. Always download strictly from official [GitHub Releases](https://github.com/Ropfire/project-emerald-mind/releases) and verify archives against `SHA256SUMS.txt` using `Get-FileHash -Algorithm SHA256`.

## Reporting a Vulnerability

Please **do not** disclose security vulnerabilities in public GitHub Issues or Discord channels.

1. Use **GitHub Security Advisories** (preferred):  
   https://github.com/Ropfire/project-emerald-mind/security/advisories/new
2. Include a clear description, affected component/version, reproduction steps, and potential impact.
3. Please avoid including real API keys, personal chat logs, or private tokens in your report.

We aim to acknowledge reports within **72 hours** and coordinate a fix before public disclosure.
