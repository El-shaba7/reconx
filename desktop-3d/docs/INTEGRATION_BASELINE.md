# ReconX 3D Arena — Integration Baseline (Phase 1)

**Date**: 2026-12-18  
**Worktree**: `/home/grothyous/reconx-pr9`  
**Primary Repository**: `https://github.com/YMA0G0/reconx`

---

## 1. Verified Repository and PR Identity

| Field | Value | Evidence Status |
|---|---|---|
| PR Number | `#9` | **VERIFIED** (`gh pr list -R YMA0G0/reconx`) |
| PR Title | `feat(desktop-3d): add ReconX 3D Arena (PC-1/2/3, charger, FIPA-ACL te…` | **VERIFIED** |
| PR URL | `https://github.com/YMA0G0/reconx/pull/9` | **VERIFIED** |
| Source Branch | `feature/desktop-3d-arena` | **VERIFIED** |
| Target Branch | `main` | **VERIFIED** |
| Head Commit | `b2807f0f0560d0a940d95bdf1b66480693b5c6a5` | **VERIFIED** |
| Base Commit | `27eb632d7a39d1abff80e075c1e6e2efccb66b06` | **VERIFIED** |
| CI Status | `POSIX (Ubuntu / Python 3.12 / GCC)`: SUCCESS; `Windows (MinGW-w64 GCC / Python 3.12)`: SUCCESS | **VERIFIED** |
| Review Comments | None (`comments: []`, `reviews: []`) | **VERIFIED** |

---

## 2. Current Frontend Architecture (`desktop-3d/`)

- **Stack**: Electron 33.4.11 + React 18.3.1 + Vite 6.0.0 + Three.js 0.169.0 (`@react-three/fiber`, `@react-three/drei`) + `lucide-react` + TypeScript 5.6.3. (**VERIFIED**, `desktop-3d/package.json`)
- **State Store**: Custom React hook store in `desktop-3d/src/state/useArenaStore.ts` (note: not Zustand; uses `useState` + `useRef` + `useCallback`). (**VERIFIED**)
- **API & Streaming**:
  - `desktop-3d/src/api/arenaClient.ts`: REST client hardcoded to `DEFAULT_API_BASE = 'http://127.0.0.1:8765'`. (**VERIFIED**)
  - `desktop-3d/src/api/sseClient.ts`: `EventSource` wrapper subscribing to `/api/runs/{runId}/events?after={after}&stream=1`, listening for `reconx-event` and `stream.end`, with exponential backoff reconnection up to 4000 ms. (**VERIFIED**)
- **ACL Mapping**:
  - `desktop-3d/src/state/aclMapper.ts`: `mapEventToRichAcl` maps 13 `ReconxEventType` values into 7 visual performatives (`cfp`, `request`, `propose`, `accept_proposal`, `reject_proposal`, `inform`, `failure`). (**VERIFIED**)
  - `desktop-3d/src/state/useArenaStore.ts`: `projectEventToAcl` projects events into `AclMessage` using 3 performatives (`request`, `inform`, `failure`) for `aclMessages`, while `enrichEvent` uses `aclMapper.ts` for speech bubbles and flying capsules. (**VERIFIED**)
- **3D Scene (`desktop-3d/src/scene/`)**:
  - `ArenaScene.tsx`, `StageSlots.tsx`, `CommandDeck.tsx`, `Workstation.tsx` (PC-1, PC-2, PC-3), `ChargingStation.tsx`, `RoverBot.tsx` (Coder, Oracle, Tester, Master), `AclCapsule.tsx`, `TargetDocument.tsx`, `TaskDesk.tsx`. (**VERIFIED**)
- **UI Panels (`desktop-3d/src/ui/`)**:
  - `TopBar.tsx`, `LeftCommsPanel.tsx` (`fipa-acl.log`), `SidePanel.tsx` (`ACL`, `Agents`, `Evidence` tabs), `RunSummaryCard.tsx`, `OutputModal.tsx`, `BottomDock.tsx`. (**VERIFIED**)
- **Electron (`desktop-3d/electron/`)**:
  - `main.ts`: Creates `BrowserWindow` (`1440x900`, `contextIsolation: true`, `nodeIntegration: false`), exposes IPC `desktop:checkBackend`, `desktop:startBackend`, `desktop:openJournalFile`. (**VERIFIED**)
  - `preload.ts`: Exposes `window.reconxDesktop` via `contextBridge`. (**VERIFIED**)

---

## 3. Current Mock & Preview Execution Paths

1. **Frontend Visual Preview (`App.tsx:330-499`, `SidePanel.tsx:316-350`)**: **VERIFIED**
   - Available when `!live.runId && !live.isOffline`.
   - Buttons (`idle`, `simulate_round`, `victory`, `error`) run scripted `window.setTimeout` sequences with fabricated ACL bubbles and rover states.
2. **Backend Mock Mode (`TopBar.tsx:109-118`, `App.tsx:203-207`)**: **VERIFIED**
   - `Mode` selector offers `Real LLM (config)` (`backend_mode: 'config'`) and `Mock (safe)` (`backend_mode: 'mock'`).
   - Sends `POST /api/runs` with `backend_mode`.
3. **Client-Side Pacing & Battery Simulation (`useArenaStore.ts:516-548, 602-671`)**: **VERIFIED**
   - `liveQueueRef` drains SSE events at `Math.max(220, Math.round(1350 / speed))` ms intervals.
   - Battery levels (`90%`, `70%`, `80%`) and charging dock behavior are purely visual client-side timers (`250ms` interval in `App.tsx:544-546`).

---

## 4. Current Backend Integration Path & Gap Analysis

- **In PR #9 (`feature/desktop-3d-arena` at `/home/grothyous/reconx-pr9`)**:
  - `src/reconx/` contains the synchronous CLI & experiment engine (`__main__.py`, `runner.py`, `arms.py`, `backend.py`, `evaluate.py`, `targets.py`, `observe.py`, `candidate.py`, `diff.py`). **VERIFIED**
  - `reconx_arena/` **does NOT exist** on branch `feature/desktop-3d-arena`, and `src/reconx/runner.py` / `arms.py` on this branch lack `event_sink_factory`. **VERIFIED** (`NOT IMPLEMENTED` on PR #9 branch)
- **In Local Sibling Worktree (`/home/grothyous/reconx`, branch `phase-6-empirical-benchmark-deep-re`)**:
  - `reconx_arena/` **does exist** (commit `11df985`) and an instance is actively running on `http://127.0.0.1:8765` (`python -m reconx_arena serve --host 127.0.0.1 --port 8765 --runs-root /tmp/arena_runs --registry-dir /tmp/arena_registry --config config/smoke.json`). **VERIFIED**

### Known Integration Gaps

1. **Missing `reconx_arena` in PR #9 Checkout**: `electron/main.ts` assumes `python -m reconx_arena serve` exists at `resolveRepoRoot()`, which fails if PR #9 is run standalone without an external `reconx_arena` server. (**VERIFIED**)
2. **Hardcoded API Base URL**: `arenaClient.ts` hardcodes `http://127.0.0.1:8765` with no `VITE_API_BASE` or runtime override. (**VERIFIED**)
3. **ACL Performative & Label Mismatch**: `reconx_arena/acl_projection.py` only emits 3 performatives (`request`, `inform`, `failure`) as deterministic 1-to-1 projections of internal events (`BACKEND_EVENT_PROJECTION`). `desktop-3d/src/state/aclMapper.ts` re-maps these into 7 FIPA-ACL performatives (`cfp`, `propose`, `accept_proposal`, `reject_proposal`, etc.) and UI labels imply FIPA-ACL traffic without noting projection provenance. (**VERIFIED**)
4. **Hardcoded 4-Agent Roster**: `App.tsx` hardcodes `ARENA_4_ROSTER` and never fetches `/api/participants` (which returns 5 participants: `orchestrator`, `implementer`, `oracle`, `differential_tester`, `compiler_runtime`). (**VERIFIED**)
5. **`run.finished` Status Handling**: `useArenaStore.ts:343-345` sets `runStatus = 'completed'` on `run.finished` regardless of `payload.status` (e.g., `'error'` or `'failed'`). (**VERIFIED**)
6. **Pacer Queue vs `stream.end` Race**: `App.tsx:146-160` immediately overwrites `aclMessages` and triggers summary state on `stream.end` even if `liveQueueRef` still has un-drained SSE events. (**VERIFIED**)
7. **Artifacts Schema Difference**: `reconx_arena/artifacts.py` returns both `held_out` and `held_out_behavioral_agreement`; `types/arena.ts` only types `held_out_behavioral_agreement`. (**VERIFIED**)
8. **Packaged Electron Path & Python Resolution**: `electron/main.ts` uses `path.resolve(__dirname, '..', '..')` which breaks inside `app.asar` and assumes bare `python` on `PATH`. (**VERIFIED**)

---

## 5. Visual Baseline Screenshots

Captured from `http://127.0.0.1:5173` (connected to `http://127.0.0.1:8765`) prior to any code edits:

- `desktop-3d/docs/screenshots/baseline-initial.png` — Initial 3D Arena view (ACL tab, Master, Coder, Oracle, Tester, PC-1/2/3, CHARGER, `fipa-acl.log`) (**VERIFIED**)
- `desktop-3d/docs/screenshots/baseline-agents-tab.png` — Right SidePanel `Agents` tab (**VERIFIED**)
- `desktop-3d/docs/screenshots/baseline-evidence-tab.png` — Right SidePanel `Evidence` tab (**VERIFIED**)
