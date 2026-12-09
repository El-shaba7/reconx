# Pi backend for ReconX — integration note

ReconX now supports two optional model backends, selected through the existing
configuration/CLI conventions. No new interface is imposed and the Kilo backend
is unchanged.

## Architecture

```
ReconX orchestrator → [kilo | pi] backend → model → response → ReconX
```

ReconX keeps full ownership of arm selection, prompts, Analyst/Implementer
roles, candidate creation/compilation, test execution, oracle comparison,
counterexample delivery, round limits, evaluation, scoring and termination.
The backend is strictly the model-invocation layer.

## Backend selection

Set `backend.kind` in the experiment config JSON:

- `kilo` (existing, default): `kind = "openai_compat"`, invokes the
  OpenAI-compatible `/chat/completions` endpoint at `RECON_BASE_URL` with
  model `RECON_MODEL` (HTTP, bounded retries, usage when the provider returns
  it). Preserves the existing request path and behavior exactly.
- `pi` (new): `kind = "pi"`, invokes the locally installed Pi CLI as a
  noninteractive subprocess:

  ```
  pi --print --no-session --model <backend.model> --thinking <thinking>
     [--system-prompt <system>] --mode text -- <user prompt>
  ```

  stdout = model response (exit 0); stderr + nonzero exit = failure.
  Captures stdout, stderr, exit status and elapsed time separately. Never
  falls back to Kilo; never reinterprets a failure as success.

## CLI

```
PYTHONPATH=src python -m reconx run --config <cfg> --backend pi   # Pi backend
PYTHONPATH=src python -m reconx run --config <cfg> --backend mock  # NON-EXPERIMENTAL mock
```

`--backend pi` sets `cfg.backend.kind = "pi"` before the run; `--backend mock`
forces the non-experimental mock backend (existing behavior). The default (no
`--backend`) uses `backend.kind` from the config file.

## Config fields for the Pi backend

| field | meaning | default |
|---|---|---|
| `backend.kind` | `"pi"` | — |
| `backend.model` | Pi model/provider id, e.g. `opencode/space-bunny-free` | required |
| `backend.thinking` | Pi thinking level (`off|minimal|low|medium|high|xhigh|max`) | `xhigh` |
| `backend.timeout_s` | per-call subprocess timeout (s) | 180 |

`backend.base_url`, `backend.extra_body` etc. are not used by the Pi backend.

## Verifying the configured Space Bunny model before running

The Pi model catalog is queried with the installed Pi CLI:

```
pi --list-models space-bunny
```

and provider/auth readiness is checked (no credentials are printed):

```
pi auth check --model <model-id> --json --no-refresh
```

A minimal invocation smoke test:

```
pi --print --no-session --model <model-id> --thinking xhigh --mode text -- \
  "Reply with exactly the word PONG and nothing else."
```

Confirm exit code 0 and that the model/provider in the catalog entry matches
the intended Space Bunny model. Do **not** run the experiment if the call does
not return exit 0 with a plain-text answer.

## Status of the Space Bunny experiment (blocker)

The intended selection was `space-bunny:xhigh` (thinking level `xhigh`)
and the previously-used alias `freeflow/space-bunny:xhigh`. Neither exists in
the installed Pi model catalog. The three Space Bunny entries that DO exist
were each attempted:

| catalog entry | provider | invocation result |
|---|---|---|
| `opencode/space-bunny-free` | opencode | 403 — OpenCode free tier usable only from within OpenCode |
| `opencode-acp/opencode/space-bunny-free` | opencode-acp | 503 — provider authentication required |
| `openrouter/stealth/space-bunny-alpha` | openrouter | 404 — no endpoints found for this model |

Pi CLI version: 1.0.1 (`<pi-on-PATH>`).

Auth was confirmed *ready* for `opencode-acp/opencode/space-bunny-free` and
`openrouter/stealth/space-bunny-alpha` via `pi auth check --no-refresh`, but
the actual invocations still failed (503 / 404). Pi CLI invocation works in
this environment for other authenticated providers (real HTTP requests are
made; errors arrive on stderr with nonzero exit), so the adapter's
stdout/stderr handling is exercised — but Space Bunny specifically cannot be
reached.

**Consequence:** the controlled B/C experiment using Pi/Space Bunny could not
be run. The adapter and its mocked unit tests are complete and green
(327 passed, ruff clean, pyright at baseline), but no live model calls were
made and no experiment run directory was produced. To run it, resolve an
authenticatable Space Bunny model id first, then use:

```
PYTHONPATH=src python -m reconx run --config config/pilot-bc-pi.json \
  --runs-root runs/reconx-bc-pi-space-bunny-<timestamp> --backend pi \
  --arms B,C
```

## Files changed

- `src/reconx/pi_backend.py` (new) — `PiBackend(BackendBase)` adapter
- `src/reconx/config.py` — allow `kind="pi"`; do not force it to `mock`; validate kind
- `src/reconx/runner.py` — `make_backend` builds `PiBackend` for kind `"pi"`
- `src/reconx/__main__.py` — `--backend` accepts `pi`
- `tests/test_pi_backend.py` (new) — 17 mocked tests, no live calls

## Verification

```
PYTHONPATH=src python -m pytest tests/ -o addopts=""
PYTHONPATH=src python -m py_compile src/reconx/*.py tests/*.py
ruff check src tests
pyright src/reconx
```
