# Video Verification: Arm D + Deep RE (`pktdec`)

**Focused Video:** [arm-d-deep-re-focused.mp4](./arm-d-deep-re-focused.mp4)  
**Experiment Record:** [ARM_D_DEEP_RE_PKTDEC.md](../../../docs/experiments/ARM_D_DEEP_RE_PKTDEC.md)  
**Run ID:** `arena-20261218-033534-pktdec-77ab72`

> [!CAUTION]
> **Model Attribution & Scope Caveats**
> - **Actual Upstream Model:** `subq-savant-1.4-free` (`zen` upstream). The requested `bansosr/nemotron-3.5-super-vl-free` was rejected with `HTTP 429` by `zen` and `bansosd` automatically failed over to `subq-savant-1.4-free`. **Do not attribute this run to Nemotron 3.5.**
> - **Target Scope:** The `100%` (`200/200`) held-out accuracy applies **only to `pktdec`**, not all ReconX targets.
> - **RE Tools:** `objdump` and bounded string extraction ran in `fallback_only` mode. Ghidra, radare2, and Rizin were **not** installed or executed.

---

## 1. What the Video Demonstrates

[arm-d-deep-re-focused.mp4](./arm-d-deep-re-focused.mp4) is a `77.00s` chronological highlight cut of a continuous `990.23s` native Hyprland Wayland desktop recording (`wf-recorder` on `eDP-1`) showing:

1. Launching the **Arm D + Deep RE (`deep_re=True`)** `pktdec` experiment from the ReconX 3D Arena GUI.
2. Live `20` initial `TargetOracle` observations and Deep RE static pre-analysis (`objdump` + `strings`).
3. Round 0 synthesis and differential testing (`68%` / `136/200` initial held-out agreement, `42` counterexamples recorded).
4. Round 1 Analyst specification update and Implementer refinement (`round1_spec.c` compiled cleanly).
5. Explicit held-out evaluation (`200` cases, `pktdec` only) reaching **`100%` (`200/200`)** and inspecting `round1_spec.c` in `OutputModal`.

---

## 2. Experiment Configuration

- **Condition:** Exploratory **Arm D** (`armD_rep0`, `deep_re=True`, `ctap_enabled=False`)
- **Backend:** `pi` (`xhigh` thinking, `max_tokens=16384`, `timeout_s=300.0`)
- **Splits:** `20` initial / `100` refinement / `200` held-out (`generator_seed=20261015`, `model_seed=777`)

---

## 3. Chronological Stages in the Highlight Cut

| Edited Time | Source Time | Stage |
| --- | --- | --- |
| `0:00 – 0:14` | `42.0s – 56.0s` | Launch GUI, select `pktdec` + `Real LLM (config)`, `20` initial oracle observations |
| `0:14 – 0:20` | `152.0s – 158.0s` | Deep RE (`objdump` + `strings`) & Round 0 Analyst complete |
| `0:20 – 0:29` | `513.0s – 522.0s` | Round 0 complete (`68%` / `136/200`), `42` counterexamples recorded → Round 1 |
| `0:29 – 0:35` | `562.0s – 568.0s` | Round 1 Analyst complete (`subq-savant-1.4-free` via `bansos` `429` failover) |
| `0:35 – 0:41` | `675.0s – 681.0s` | Round 1 Implementer refinement |
| `0:41 – 0:50` | `889.0s – 898.0s` | Round 1 complete (`round1_spec.c` saved & accepted, `62/62` events) |
| `0:50 – 0:55` | `940.0s – 945.0s` | Held-out evaluation triggered (`200` cases, `pktdec` only) |
| `0:55 – 1:17` | `966.0s – 988.0s` | Final result **`100%` (`200/200`)** displayed in `RunSummaryCard` & `View Code` modal |

---

## 4. Video Metadata (`ffprobe`)

- **File:** [arm-d-deep-re-focused.mp4](./arm-d-deep-re-focused.mp4)
- **Size:** `7,535,435` bytes (~`7.2 MiB`)
- **Duration:** `77.000000s` (`1m 17s`)
- **Video Stream:** `h264`, `1920x1080`, `30/1` fps (`avg_frame_rate=30/1`), `2,310` frames
- **Audio Stream:** None (`nb_streams=1`, video-only)
- **Source Recording:** `990.23s` continuous native Wayland capture (`wf-recorder -o eDP-1 -r 30 -c libx264`, kept local and untouched)
