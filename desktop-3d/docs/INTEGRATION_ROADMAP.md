# ReconX 3D Arena — Integration Roadmap

1. **Land `reconx_arena` + `event_sink_factory` on `main`**: Bring `reconx_arena/` and the `src/reconx/runner.py` / `arms.py` event-emission hooks into `YMA0G0/reconx` so `desktop-3d` can auto-spawn the backend from any clean checkout.
2. **Add Run Cancellation**: Implement `POST /api/runs/{run_id}/cancel` in `reconx_arena/api.py` and wire `cancelRun` in `ReconXBackend`.
3. **Verify Packaged Electron Builds**: Test `npm start` (desktop Electron window) and `npm run dist:win` (Windows NSIS/portable) in CI.
4. **Optional Live LLM Smoke Run**: Validate `Real LLM (config)` end-to-end with an authorized provider key.
