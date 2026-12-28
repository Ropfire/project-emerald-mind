# Contributing to Project Emerald Mind

Thank you for helping improve **Project Emerald Mind**! Because this is an open-source fan project built for **Monika After Story (MAS)**, please follow these essential rules before opening a Pull Request:

## 1. Strict Repository Hygiene & IP Rules
* **No official DDLC or MAS files:** Never commit `.rpa` archives (`audio.rpa`, `images.rpa`, `scripts.rpa`, `fonts.rpa`), `DDLC.exe`, or base MAS scripts/assets.
* **BYO-Voice Policy:** Never commit voice reference samples (`.wav`, `.mp3`, `.ogg`) of DDLC characters.
* **No personal data or secrets:** Never commit `.env`, `backend/config.yaml`, `memory.db`, `memory_diary/`, private LAN IPs (`192.168.*`), or personal tokens. Use `backend/config.example.yaml` for new config defaults.
* **Clean-Room & License Purity:** Do not copy code or prompts from closed or `source-available` projects, and do not introduce `GPL`/`AGPL`/`CC-BY-NC-SA` dependencies into `backend/requirements.txt` or `package.json`.

## 2. Ren'Py Client Compatibility (`clients/emerald_mind_submod/`)
* All `.rpy` files MUST remain strictly **Python 2.7.10** compatible (`u"..."` strings, no f-strings, no type hints, no `pathlib`, no `async/await`) and saved as **UTF-8 without BOM**.

## 3. Pre-Release Verification
Before submitting a PR, run the automated pre-release linter and test suite:

```bash
python scripts/pre_release_lint.py --strict
pytest backend/tests/ -q
```
