# Experiment Record: Arm D + Deep RE (`pktdec`)

**Run ID:** `arena-20261218-033534-pktdec-77ab72`  
**Condition:** Exploratory **Arm D** (`armD_rep0`) with `deep_re=True`, `ctap_enabled=False`, `agent_mode="deterministic"`  
**Target:** `pktdec` (binary packet decoder, `build/bin/pktdec`)  
**Status:** `ok` (`SCORED`)

> [!IMPORTANT]
> **Scope & Attribution Caveats**
> 1. **Not Nemotron 3.5:** Although the configuration requested `bansosr/nemotron-3.5-super-vl-free`, the Bansos local router (`bansosd`) received `HTTP 429` from the `zen` upstream for `nemotron-3.5-super-vl-free` and automatically failed over to **`subq-savant-1.4-free`** (`zen` upstream). Do **not** attribute this run's accuracy to Nemotron 3.5.
> 2. **`pktdec` Only:** The `100.0%` (`200/200`) held-out score applies **only to `pktdec`**, not to all five ReconX targets.
> 3. **Separate from December 14 Arm B Baseline:** The earlier `98.4%` 5-target benchmark (`phase6_real_bansos_nemotron_20261214-213022/FULL/arm_b`) used black-box **Arm B** with `deep_re=False`. This run is a separate exploratory **Arm D + Deep RE** condition.

---

## 1. Configuration

- **Backend:** `pi` (`reconx.pi_backend.PiBackend`)
- **Requested Model:** `bansosr/nemotron-3.5-super-vl-free`
- **Actual Upstream Model Served:** `subq-savant-1.4-free` (`zen` upstream via `bansosd` automatic `429` failover)
- **Pi Generation Settings:** `thinking="xhigh"`, `max_tokens=16384`, `timeout_s=300.0`
- **Splits (`generator_seed=20261015`, `model_seed=777`):**
  - `n_initial`: `20`
  - `n_refinement`: `100`
  - `n_heldout`: `200`
- **Budgets:** `rounds_max=3`, `counterexamples_per_round=3`, `model_calls_max_per_run=12`, `compile_repair_attempts=1`, `wall_clock_max_s_per_run=900`, `oracle_exec_max_per_run=4000`, `candidate_exec_max_per_run=4000`
- **Process Limits:** `timeout_s=2.0`, `mem_mb=512`, `out_cap_bytes=1048576`

---

## 2. Reverse-Engineering Tools: Executed vs. Available

### Tools Actually Executed by ReconX (`deep_re=True`)

| Tool / Agent | Invocation ID | Status | Evidence / Output |
| --- | --- | --- | --- |
| `objdump` (`run_deep_re_preanalysis`) | `pktdec_armD_rep0#deepre001` / `#tool001` | `fallback_only` | ELF `x86_64`, `11` functions, `329` instructions, `54` branches, `19` calls, `25` compares |
| `objdump -f` + `extract_strings` (`static_inspector`) | `#tool003` | `ok` | Bounded binary format + redacted printable string extraction |
| `dynamic_probe` | `#tool002`, `#tool004`, `#tool006`, `#tool007` | `ok` | Black-box `TargetOracle` probe executions (`141` total oracle execs during run) |
| `diff_analyzer` | `#tool005`, `#tool008` | `ok` | Differential testing over `100` refinement inputs (`42` counterexamples recorded) |

- Pi was invoked without `--no-tools`, and `bansosd.log` recorded `toolCalls=1` during model turns.

### Tools Installed on Host vs. Not Installed

- **Installed on host, not invoked by `run_deep_re_preanalysis`:** `readelf`, `nm`, `strings`, `gdb`, `strace`.
- **Not installed on host:** `ghidra` / `ghidra_headless` / `analyzeHeadless`, `r2` / `radare2`, `rizin`. Because `rizin` and `ghidra` were absent, `run_deep_re_preanalysis` recorded `status: "fallback_only"` using `objdump`.

---

## 3. Results & Execution Metrics

| Metric | Value |
| --- | --- |
| **Round 0 Held-Out Agreement** | **68.0%** (`136 / 200` matches, `compiles: True`) |
| **Round 1 Held-Out Agreement (Final)** | **100.0%** (`200 / 200` matches, `compiles: True`) |
| **Counterexamples** | `42` recorded (`3` disclosed to Round 1) |
| **Compilation** | `4` compile attempts, `0` compile failures (`gcc -O1 -std=c11`) |
| **Wall-Clock Duration** | `844.307s` (`0` timeouts) |
| **Executions (Run / Held-Out)** | `141` oracle / `310` candidate (run); `200` oracle / `400` candidate (held-out eval) |

### Model Call Breakdown (`events.jsonl`)

| Event Seq | Round | Role | Status | Latency (ms) | Response Chars |
| ---: | ---: | --- | --- | ---: | ---: |
| `4` | `0` | `analyst` | `ok: true` | `105,864` | `8,894` |
| `6` | `0` | `implementer` | `ok: true` | `232,864` | `1,872` |
| `8` | `0` | `implementer` | `ok: true` | `128,812` | `1,955` |
| `56` | `1` | `analyst` | `ok: true` | `47,457` | `4,580` |
| `58` | `1` | `implementer` | `ok: true` | `112,706` | `2,474` |
| `60` | `1` | `implementer` | `ok: true` | `214,307` | `2,491` |

*(Token counts are not populated in `events.jsonl` because `PiBackend` sets `usage_available: false`.)*

---

## 4. Known Limitations & Threats to Validity

1. **Upstream Failover:** `bansosd` silently routed `nemotron-3.5-super-vl-free` `429` rejections to `subq-savant-1.4-free`.
2. **Single-Target, Single-Repetition:** Only `pktdec` (`rep=0`) was evaluated (`targets=1, reps=1`).
3. **Partial RE Toolchain:** Without `ghidra` or `rizin`, Deep RE pre-analysis ran in `objdump` `fallback_only` mode without decompiled pseudocode.
4. **Video Verification:** See [ARM_D_DEEP_RE_VIDEO_VERIFICATION.md](../../desktop-3d/docs/verification/ARM_D_DEEP_RE_VIDEO_VERIFICATION.md) and [arm-d-deep-re-focused.mp4](../../desktop-3d/docs/verification/arm-d-deep-re-focused.mp4).
