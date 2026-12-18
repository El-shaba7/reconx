# ReconX 3D Arena — Known Issues

1. **`reconx_arena` Package Not Yet Merged into PR #9 (`feature/desktop-3d-arena`)**
   - **Impact**: `desktop-3d/electron/main.ts` can connect to an externally running `reconx_arena` server on `127.0.0.1:8765`, but clicking `Start` in a standalone PR #9 checkout without `reconx_arena` on disk or `RECONX_REPO_ROOT` returns an explicit error (`reconx_arena package not found in repository root...`).
   - **Recommended Action**: Merge or cherry-pick `reconx_arena/` and `src/reconx/` `event_sink_factory` hooks into `main` / PR #9 in a dedicated backend PR or follow-up commit.

2. **No Backend Cancellation Endpoint**
   - **Impact**: `reconx_arena/api.py` does not implement `POST /api/runs/{run_id}/cancel`, so `ReconXBackend` does not expose `cancelRun`.
   - **Recommended Action**: Add cooperative run cancellation to `RunManager` and `api.py` if mid-run abort is required.

3. **Electron Packaged App & Windows Installer Not Executed**
   - **Impact**: `npm run build:electron` (`tsc -p tsconfig.electron.json`) compiled cleanly, and `npm run build` produced `dist/` and `dist-electron/`, but launching the Electron binary headlessly / packaging `.exe` via `electron-builder --win` was not executed on this Linux host.
   - **Recommended Action**: Run `npm start` and `npm run dist:win` on a desktop/Windows CI runner.

4. **Live Paid LLM Execution Not Run**
   - **Impact**: Per non-negotiable rule 0.4, paid LLM requests were not executed. Real backend orchestration, `gcc` compilation, native oracle execution, differential testing, SSE streaming, and held-out evaluation were verified end-to-end using `backend_mode: "mock"` (`MockBackend`).
   - **Recommended Action**: Run one `Real LLM (config)` smoke test with `config/pilot.json` and valid provider credentials when authorized.

5. **Battery Levels Are Visual Simulation**
   - **Impact**: Rover battery percentages (`100%`, `-3%` per event, charging dock) are client-side visual conventions and do not represent backend CPU/token/energy metrics.
