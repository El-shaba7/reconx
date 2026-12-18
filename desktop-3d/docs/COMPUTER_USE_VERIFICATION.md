# ReconX 3D Arena — Computer Use E2E Verification

**Date**: 2026-12-18  
**Frontend**: `http://127.0.0.1:5173` (`desktop-3d` Vite dev server)  
**Backend**: `http://127.0.0.1:8765` (`reconx_arena` serving `config/smoke.json`)

---

## 1. Executed User Flow

1. Opened `http://127.0.0.1:5173` and verified `Connected` status, target dropdown (`pktdec`, `binint`, `rld`, `cksum`, `kvparse`), and 3D Arena scene (`Master`, `Coder`, `Oracle`, `Tester`, `PC-1/2/3`, `CHARGER`).
2. **Real LLM Mode Rejection Check (AC-16)**: With `Mode = Real LLM (config)`, clicked `Launch`. Backend returned `400 launch_rejected` (`BackendNotConfiguredError` on `smoke.json`), and the UI displayed the error banner without falling back to Mock (`e2e-real-mode-rejected.png`).
3. **Real Backend Execution (`Mock (safe)` mode)**: Dismissed banner, selected `Mode = Mock (safe)`, selected `Target = binint`, and clicked `Launch`.
4. **Live SSE Streaming**: Observed `.terminal-line` entries streaming into `fipa-acl.log` and 3D workstation/rover activity (`e2e-run-in-progress.png`).
5. **Run Completion (`RunSummaryCard`)**: Captured `RUN COMPLETE — binint` for run ID `arena-20261218-013620-binint-127ec3` (`Status: ok`, `Compiles: Yes`, `Rounds: 2`, `Counterex: 12`, `ACL (38)`) (`e2e-run-summary.png`).
6. **Artifact Verification (`OutputModal`)**: Clicked `View Code`, verified `round2_patched.c` (`185 bytes · sha256: 08138ba965bd`) rendered from `/api/runs/arena-20261218-013620-binint-127ec3/candidates/...` (`e2e-output-modal.png`).
7. **Held-Out Evaluation**: Closed modal and clicked `Evaluate` in `RunSummaryCard`; backend `POST /api/runs/arena-20261218-013620-binint-127ec3/evaluate` completed and displayed `Accuracy: 0%` (`e2e-evaluated.png`).

---

## 2. Event Trace (`arena-20261218-013620-binint-127ec3`)

Verified against `GET /api/runs/arena-20261218-013620-binint-127ec3/events?after=0` (`last_seq: 38`, `count: 38`):

| Seq | Backend Event | Source Component | GUI Reaction | Evidence |
|---|---|---|---|---|
| 1 | `run.started` | `orchestrator` | `orchestrator` sending, `targetDoc -> queued (binint)`, `[R-] orchestrator -> all REQUEST Start task: binint` | `e2e-run-summary.png` |
| 2 | `oracle.initial_observations` | `oracle` | `oracle` scanning, `[R0] oracle -> orchestrator INFORM Observations ready (5)` | `e2e-run-summary.png` |
| 3 | `model.call.requested` | `orchestrator` | `implementer` thinking, `[R0] orchestrator -> implementer CFP Call for proposal (r0)` | `e2e-run-summary.png` |
| 4 | `model.call.completed` | `implementer` | `implementer` working, `[R0] implementer -> orchestrator PROPOSE Model proposal ready` | `e2e-run-summary.png` |
| 5 | `candidate.saved` | `implementer` | `implementer` sending, `[R0] implementer -> orchestrator PROPOSE Propose candidate r0.c` | `e2e-run-summary.png` |
| 6 | `candidate.compiled` | `compiler_runtime` | `compiler_tester` working, `[R0] compiler_tester -> orchestrator ACCEPT_PROPOSAL Compile OK (exit 0)` | `e2e-run-summary.png` |
| 7 | `differential_test.completed` | `differential_tester` | `compiler_tester` scanning, `[R0] compiler_tester -> orchestrator INFORM Diff test: 12 mismatch` | `e2e-run-summary.png` |
| 8–19 | `counterexample.recorded` (×12) | `differential_tester` | Counterexamples `#x000`–`#x011` logged | `e2e-run-summary.png` |
| 20–37 | Round 1 & Round 2 events | `orchestrator` / `implementer` / `compiler_runtime` / `differential_tester` | `r1.c` and `r2.c` compiled & tested | `e2e-run-summary.png` |
| 38 | `run.finished` | `orchestrator` | `RunSummaryCard` (`RUN COMPLETE — binint`), `R2 · 38 / 38` | `e2e-run-summary.png`, `e2e-output-modal.png` |

---

## 3. Visual Baseline Comparison

- Scene geometry (`Master`, `PC-1`, `PC-2`, `PC-3`, `CHARGER`), rover models (`Coder`, `Oracle`, `Tester`), lighting, camera, Left terminal (`fipa-acl.log`), Right SidePanel (`ACL`, `Agents`, `Evidence`), and BottomDock are **unchanged** compared to `baseline-initial.png`.
