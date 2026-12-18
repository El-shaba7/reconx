# ReconX Installation & Developer Guide

This guide covers portable installation, first-launch setup, provider configuration, running experiments, and building/packaging ReconX (`reconx`, `reconx_arena`, and `desktop-3d`) across Linux, Windows, and macOS.

---

## 1. System Requirements & Supported Platforms

| Platform | Status | Prerequisites |
| --- | --- | --- |
| **Linux (Arch Linux, Ubuntu/Debian x64)** | Tested locally & on CI (`ubuntu-latest`) | Python `>=3.11`, `gcc` + `binutils` (`strip`, `objdump`), Node.js `>=20` |
| **Windows 10/11 x64** | Validated on CI (`windows-latest`) | Python `>=3.11`, MinGW-w64 (`gcc.exe` + `strip.exe`), Node.js `>=20` |
| **macOS (Apple Silicon & Intel)** | Configured on CI (`macos-latest`, not locally tested on Apple hardware) | Python `>=3.11`, Xcode Command Line Tools (`clang`/`strip`), Node.js `>=20` |

*Optional RE tools (Arm D `--deep-re`):* `objdump` (standard), `rizin`/`r2`, and `ghidra` (`GHIDRA_HOME` or `analyzeHeadless` on `PATH`). When `rizin` and `ghidra` are absent, `run_deep_re_preanalysis` falls back gracefully to `objdump` (`status: "fallback_only"`).

---

## 2. Installation by Platform

### Linux — Arch Linux
```bash
sudo pacman -S --needed python python-pip gcc binutils nodejs npm
git clone https://github.com/YMA0G0/reconx.git
cd reconx
python -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e . pytest
PYTHONPATH=src:. python -m reconx build
cd desktop-3d && npm ci && npm run build
```

### Linux — Ubuntu / Debian
```bash
sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip gcc binutils nodejs npm
git clone https://github.com/YMA0G0/reconx.git
cd reconx
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e . pytest
PYTHONPATH=src:. python -m reconx build
cd desktop-3d && npm ci && npm run build
```

### Windows 10 / 11 (x64, PowerShell)
```powershell
# Ensure Python 3.11+, Node.js 20+, and MinGW-w64 (gcc.exe + strip.exe) are on PATH
git clone https://github.com/YMA0G0/reconx.git
cd reconx
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install --upgrade pip
pip install -e . pytest
$env:PYTHONPATH = "src;."
python -m reconx build
cd desktop-3d; npm ci; npm run build
```

### macOS (Apple Silicon & Intel)
```bash
xcode-select --install   # provides clang / strip
git clone https://github.com/YMA0G0/reconx.git
cd reconx
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e . pytest
PYTHONPATH=src:. python -m reconx build
cd desktop-3d && npm ci && npm run build
```

---

## 3. Starting & Stopping ReconX

### Option A: Desktop 3D Arena (`desktop-3d`)
Electron automatically discovers `reconx_arena` (from the repo root or packaged `resources/backend`), resolves `.venv` Python, picks an available `127.0.0.1` port, and shuts down the backend cleanly when the window closes:
```bash
cd desktop-3d
npm start
```
In development with hot reload:
```bash
cd desktop-3d
npm run dev
```

### Option B: Standalone Backend + Browser
```bash
PYTHONPATH=src:. python -m reconx_arena serve --host 127.0.0.1 --port 8765 --config config/smoke.json
cd desktop-3d && npm run dev:vite
# Open http://127.0.0.1:5173/?apiBase=http://127.0.0.1:8765
```

---

## 4. Provider & Credential Setup

1. **Mock Mode (Offline UI & Integration Verification):** Select **`Mock (safe)`** in the TopBar and click **`Launch`**. Mock runs are clearly labeled `MOCK` and `NON-EXPERIMENTAL`.
2. **Real Model Providers (Provider-Agnostic):** Copy `config/providers.example.json` or use `config/pilot.json` with environment variables (never commit keys):
   - **OpenAI-compatible (`kind: "openai_compat"`):** Set `RECON_BASE_URL`, `RECON_MODEL`, and `RECON_API_KEY` (optional for local Ollama/vLLM).
   - **Gemini (`kind: "gemini"`):** Set `GEMINI_API_KEY` and optional `RECONX_GEMINI_MODEL`.
   - **Pi CLI (`kind: "pi"`):** Install `pi` on `PATH` and set `backend.model`.
   - Pass `--config <path>` or `RECONX_CONFIG=<path>` when starting ReconX, then select **`Real LLM (config)`** in the UI.
   - If an upstream router fails over to a different model, `RunSummaryCard` displays both the requested and actual model (`Requested: X → Actual: Y`).

---

## 5. Logs, Data Directories, Security & Packaging

- **Platform Data Directories (Electron):** Run artifacts, registry metadata, and redacted backend logs (`logs/backend.log`) are stored in Electron's `app.getPath('userData')` (e.g. `~/.config/ReconX 3D Arena/` on Linux, `%APPDATA%\ReconX 3D Arena\` on Windows, `~/Library/Application Support/ReconX 3D Arena/` on macOS), or `RECONX_DATA_DIR` when overridden.
- **Security Model:**
  - `reconx_arena` binds to `127.0.0.1` by default and restricts CORS to `localhost` / `127.0.0.1` / `null` (Electron) / `RECONX_ALLOWED_ORIGINS`.
  - Electron uses `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`, and blocks external navigation.
  - Credentials are redacted from logs and error payloads.
- **Packaging Installers:**
  ```bash
  cd desktop-3d
  npm run dist:linux   # AppImage + tar.gz (x64)
  npm run dist:win     # portable + NSIS installer (x64)
  npm run dist:mac     # dmg + zip (x64 + arm64)
  ```
- **Running Tests:**
  ```bash
  PYTHONPATH=src:. python -m pytest tests/ -q
  cd desktop-3d && npm test && npm run build
  ```
- **Troubleshooting:** See [`desktop-3d/docs/KNOWN_ISSUES.md`](../desktop-3d/docs/KNOWN_ISSUES.md) and [`docs/PI_BACKEND.md`](./PI_BACKEND.md).
