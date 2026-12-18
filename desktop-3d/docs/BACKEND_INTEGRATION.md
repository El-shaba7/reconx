# ReconX 3D Arena — Backend Integration Architecture

**Date**: 2026-12-18  
**Branch**: `feature/desktop-3d-arena` (PR #9)

---

## 1. Data Flow

```text
User Action (TopBar / SidePanel / RunSummaryCard / OutputModal)
   |
   v
desktop-3d/src/App.tsx
   |
   v
desktop-3d/src/api/backendAdapter.ts (ReconXBackend / HttpReconXBackend)
   |---> REST: desktop-3d/src/api/arenaClient.ts (15s timeout, ArenaApiError)
   |---> SSE:  desktop-3d/src/api/sseClient.ts (seq dedup, reconnect backoff)
   v
ReconX Arena Backend (reconx_arena.api:ArenaHTTPServer, default http://127.0.0.1:8765)
   |
   v
reconx_arena.run_manager.RunManager -> reconx_arena.adapter.ReconXAdapter
   |
   v
reconx.runner.run_experiment (Arm B, target, rep=1)
   |---> Implementer (_model_call -> BackendBase.chat)
   |---> Reference Oracle (TargetOracle.observe -> native binary)
   |---> Compiler / Runtime (gcc -O1 -std=c11 + candidate binary)
   |---> Differential Tester (diff_test + evaluate_experiment)
   v
Events (reconx-event-v1) + Artifacts (candidates, counterexamples, eval.json)
   |
   v
useArenaStore (pacer queue + whenPacerDrained + ACL projection) -> 3D Scene & HUD
```

---

## 2. Key Integration Components

1. **`desktop-3d/src/api/backendAdapter.ts`**:
   - `ReconXBackend` interface + `HttpReconXBackend` implementation.
   - `resolveApiBase()`: resolves `VITE_RECONX_API_BASE` -> `window.reconxDesktop?.getApiBase?.()` -> `?apiBase=` -> `http://127.0.0.1:8765`.
   - `normalizeBackendMode()`: enforces explicit `'mock' | 'config'` with no silent fallback.
2. **`desktop-3d/src/api/arenaClient.ts`**:
   - Wraps `fetch` with a 15s `AbortController` timeout and maps HTTP/network/timeout errors into `ArenaApiError(message, status, code)`.
3. **`desktop-3d/src/api/sseClient.ts`**:
   - Tracks `highestSeenSeq` across reconnects to drop duplicate or out-of-order `reconx-event` frames, honors `stream.end`, and reconnects with exponential backoff up to 4000 ms.
4. **`desktop-3d/src/state/useArenaStore.ts`**:
   - `applyEventTransition`: maps `run.finished` with `payload.status === 'error' | 'failed'` to `runStatus = 'failed'`.
   - `whenPacerDrained(cb)`: synchronizes `stream.end` artifact/ACL fetches and `RunSummaryCard` display with the live pacer queue so summaries never pop up mid-animation.
5. **`desktop-3d/electron/main.ts` & `preload.ts`**:
   - Supports `RECONX_API_BASE`, `RECONX_BACKEND_HOST`, `RECONX_BACKEND_PORT`, `RECONX_REPO_ROOT`, `RECONX_PYTHON`.
   - Checks `/api/health` before spawning; if `reconx_arena` is absent from the checkout, returns an explicit error instead of spawning a failing process.
