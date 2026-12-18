# ReconX Developer Guide

This guide covers local setup, build/test commands, repository conventions, and troubleshooting for both the Python `reconx` core/arena backend and the `desktop-3d` frontend.

---

## 1. Prerequisites & Dependencies

### Python Core (`reconx` & `reconx_arena`)
- **Python:** `>= 3.11`
- **C Toolchain:** `gcc` or `clang` + `strip` (required to compile `targets/*.c` and candidate C11 programs)
- **Runtime Dependency (`pyproject.toml`):** `requests`
- **Test Dependency:** `pytest`
- **Optional RE Tools (Arm D `--deep-re`):** `objdump` (standard `binutils`), `rizin`/`r2`, and `ghidra` (`GHIDRA_HOME` or `analyzeHeadless` on `PATH`). Missing `rizin`/`ghidra` falls back gracefully to `objdump` (`status: "fallback_only"`).

### Desktop 3D Arena (`desktop-3d/`)
- **Node.js:** `>= 20` (tested with Node 22) + `npm`
- **Packages (`desktop-3d/package.json`):** Electron `33.4.11`, React `18.3.1`, Three.js `0.169.0`, `@react-three/fiber`, `@react-three/drei`, Vite `6.0.0`, TypeScript `5.6.3`

---

## 2. Build & Test Commands

```bash
# 1. Build and strip the 5 C reference targets
PYTHONPATH=src python -m reconx build

# 2. Run Python unit + pipeline + leakage tests
python -m pytest tests/ -q

# 3. Run offline NON-EXPERIMENTAL smoke check (MockBackend)
PYTHONPATH=src python -m reconx smoke

# 4. Build & test Desktop 3D Arena
cd desktop-3d
npm test          # runs tests/adapter.test.ts (7 tests)
npm run build     # tsc -p tsconfig.electron.json && tsc && vite build
```

---

## 3. Repository Conventions

- **Never leak reference sources or held-out splits:** `targets/*.c` and `*.heldout.hex` must never enter any prompt, spec, claim, or tool output. Enforced by `tests/`.
- **Confirmatory vs. Exploratory Separation:** Arms `A`, `B`, and `C` under `config/pilot.json` are the frozen confirmatory protocol. Exploratory **Arm D** (`--deep-re`, CTAP) and `MockBackend` runs must never be conflated with confirmatory A/B/C results.
- **No Secrets in Git:** API keys (`RECON_API_KEY`, `GEMINI_API_KEY`) must only be supplied via environment variables or untracked local files.
- **Mandatory Evaluation Gate:** `status=ok` in `run_result.json` only means execution succeeded; behavioral accuracy comes exclusively from `eval.json` (`reconx eval` / `reconx verify`).

---

## 4. Troubleshooting & Known Issues

- **Generation Truncation (`finish_reason='length'`):** ReconX fails closed on truncated responses. Raise `RECON_MAX_TOKENS` (e.g., `16384`) or adjust reasoning effort via `RECON_EXTRA_BODY` before starting a run.
- **Pi Backend (`--backend pi`):** If `pi` hangs on unrelated local extensions, wrap `pi` with `--no-extensions --no-skills` (and `--no-tools` for black-box Arm B). See [docs/PI_BACKEND.md](./PI_BACKEND.md).
- **Upstream Router Failover (e.g. `bansosd`):** Local routers may silently fail over on `HTTP 429`. Always check router logs (`~/.bansos/logs/bansosd.log`) before attributing benchmark scores to a specific model.
- **Missing Ghidra / Rizin:** `run_deep_re_preanalysis` records `status: "fallback_only"` using `objdump` when `ghidra` and `rizin` are unavailable.
- **Desktop 3D Known Issues:** See [desktop-3d/docs/KNOWN_ISSUES.md](../desktop-3d/docs/KNOWN_ISSUES.md).
