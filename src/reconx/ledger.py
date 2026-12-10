"""SQLite Evidence Ledger.

Enforced invariants (see tests/test_ledger.py):
- statuses are exactly {Unknown, Supported, Refuted}; "Proved" is rejected.
- Supported requires >=1 traceable supporting observation and NO contradicting
  observation; it means only that the cited finite evidence supports the claim
  within the stated scope.
- Refuted requires >=1 traceable contradicting observation (concrete
  contradictory observation).
- Claims whose evidence ids are unknown to the ledger are rejected (a claim
  without traceable supporting evidence must remain Unknown).
- Counterexamples are append/update only: they are never deleted, and their
  oracle/candidate payloads are immutable.
- Every status change appends a revision row (history is preserved).
- All writes use transactions and stable ids.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Self

from . import CLAIM_STATUSES
from .prompts import PLANNER_ACTIONS
from .tool_agents import TOOL_NAMES

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    target_id     TEXT NOT NULL,
    arm           TEXT NOT NULL,
    rep           INTEGER NOT NULL,
    model_id      TEXT NOT NULL,
    seed          INTEGER NOT NULL,
    prompt_version TEXT NOT NULL,
    experimental  INTEGER NOT NULL DEFAULT 1,
    started_at    TEXT NOT NULL,
    ended_at      TEXT,
    status        TEXT NOT NULL,
    config_json   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS observations (
    obs_id      TEXT PRIMARY KEY,
    run_id      TEXT,
    target_id   TEXT NOT NULL,
    input_hex   TEXT NOT NULL,
    stdout_hex  TEXT NOT NULL,
    stderr_hex  TEXT NOT NULL,
    exit_code   INTEGER NOT NULL,
    timed_out   INTEGER NOT NULL DEFAULT 0,
    output_limit INTEGER NOT NULL DEFAULT 0,
    source      TEXT NOT NULL,
    test_set    TEXT NOT NULL,
    round       INTEGER NOT NULL DEFAULT 0,
    seq         INTEGER NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    claim_id    TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    target_id   TEXT NOT NULL,
    claim_text  TEXT NOT NULL,
    scope       TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('Unknown','Supported','Refuted')),
    revision    INTEGER NOT NULL,
    sup_evidence TEXT NOT NULL,
    con_evidence TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claim_revisions (
    claim_id    TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    claim_text  TEXT NOT NULL,
    scope       TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('Unknown','Supported','Refuted')),
    sup_evidence TEXT NOT NULL,
    con_evidence TEXT NOT NULL,
    note        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (claim_id, revision)
);

CREATE TABLE IF NOT EXISTS counterexamples (
    cex_id      TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    target_id   TEXT NOT NULL,
    round       INTEGER NOT NULL,
    input_hex   TEXT NOT NULL,
    oracle_stdout_hex TEXT NOT NULL,
    oracle_stderr_hex TEXT NOT NULL,
    oracle_exit INTEGER NOT NULL,
    cand_stdout_hex TEXT NOT NULL,
    cand_stderr_hex TEXT NOT NULL,
    cand_exit   INTEGER NOT NULL,
    fields      TEXT NOT NULL,
    disclosed   INTEGER NOT NULL DEFAULT 0,
    disclosed_round INTEGER,
    recurrence  INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_calls (
    call_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    role        TEXT NOT NULL,
    round       INTEGER NOT NULL,
    prompt_path TEXT,
    model_id    TEXT,
    seed        INTEGER,
    usage_available INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    http_attempts INTEGER,
    latency_ms  INTEGER,
    status      TEXT NOT NULL,
    error       TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS compile_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    round       INTEGER NOT NULL,
    candidate_id TEXT,
    spec_version INTEGER,
    spec_sha256 TEXT,
    compiler_exit INTEGER,
    repair_attempt INTEGER,
    previous_valid_candidate_available INTEGER NOT NULL DEFAULT 0,
    diagnostic  TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_invocations (
    tool_call_id TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    step         INTEGER NOT NULL,
    round        INTEGER NOT NULL,
    tool_name    TEXT NOT NULL,
    status       TEXT NOT NULL,
    oracle_execs INTEGER NOT NULL DEFAULT 0,
    cand_execs   INTEGER NOT NULL DEFAULT 0,
    evidence_ids TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS planner_decisions (
    decision_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          TEXT NOT NULL,
    step            INTEGER NOT NULL,
    round           INTEGER NOT NULL,
    action          TEXT NOT NULL,
    source          TEXT NOT NULL,
    tournament_k    INTEGER NOT NULL DEFAULT 1,
    probe_k         INTEGER NOT NULL DEFAULT 0,
    confidence      REAL NOT NULL DEFAULT 0.0,
    calls_remaining INTEGER NOT NULL DEFAULT 0,
    rationale       TEXT NOT NULL,
    evidence_ids    TEXT NOT NULL,
    state_json      TEXT NOT NULL,
    action_ref      TEXT,
    proposal_id     TEXT,
    proposal_disposition TEXT NOT NULL DEFAULT 'NO_PROPOSAL',
    authorization_adjustments TEXT NOT NULL DEFAULT '[]',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tournament_evaluations (
    tournament_id   TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL,
    step            INTEGER NOT NULL,
    round           INTEGER NOT NULL,
    k_candidates    INTEGER NOT NULL,
    winner_index    INTEGER,
    winner_strategy TEXT,
    winner_compiles INTEGER NOT NULL DEFAULT 0,
    winner_passes   INTEGER NOT NULL DEFAULT 0,
    eval_inputs     INTEGER NOT NULL DEFAULT 0,
    oracle_execs    INTEGER NOT NULL DEFAULT 0,
    cand_execs      INTEGER NOT NULL DEFAULT 0,
    evidence_ids    TEXT NOT NULL,
    rankings_json   TEXT NOT NULL,
    summary_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS action_instances (
    action_ref      TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL,
    creator_agent_id TEXT NOT NULL,
    action_type     TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    context_json    TEXT NOT NULL,
    generated_at_step INTEGER NOT NULL,
    state_version   TEXT NOT NULL,
    validity_policy TEXT NOT NULL,
    parent_action_ref TEXT,
    evidence_ids    TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    creator_active_at_publish INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_action_proposals (
    proposal_id     TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL,
    step            INTEGER NOT NULL,
    agent_id        TEXT NOT NULL,
    creator_agent_id TEXT NOT NULL,
    source          TEXT NOT NULL,
    action_ref      TEXT NOT NULL,
    action_type     TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    planner_payload_json TEXT NOT NULL,
    evidence_ids    TEXT NOT NULL,
    criteria_json   TEXT NOT NULL,
    disposition     TEXT NOT NULL,
    planner_decision_id INTEGER,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS action_reuse (
    reuse_id        TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL,
    step            INTEGER NOT NULL,
    proposal_id     TEXT NOT NULL,
    action_ref      TEXT NOT NULL,
    creator_agent_id TEXT NOT NULL,
    adopter_agent_id TEXT NOT NULL,
    action_type     TEXT NOT NULL,
    planner_decision_ref TEXT,
    planner_decision_id INTEGER,
    executed        INTEGER NOT NULL DEFAULT 0,
    outcome_json    TEXT NOT NULL DEFAULT '{}',
    evidence_ids    TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_llm_calls (
    agent_call_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          TEXT NOT NULL,
    step            INTEGER NOT NULL,
    round           INTEGER NOT NULL,
    agent_id        TEXT NOT NULL,
    call_kind       TEXT NOT NULL,
    prompt_path     TEXT,
    model_id        TEXT,
    seed            INTEGER,
    usage_available INTEGER NOT NULL DEFAULT 0,
    prompt_tokens   INTEGER,
    completion_tokens INTEGER,
    accepted_tokens INTEGER NOT NULL DEFAULT 0,
    raw_tokens      INTEGER NOT NULL DEFAULT 0,
    http_attempts   INTEGER NOT NULL DEFAULT 1,
    latency_ms      INTEGER,
    status          TEXT NOT NULL,
    fallback_reason TEXT,
    error           TEXT,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_obs_run ON observations(run_id, test_set);
CREATE INDEX IF NOT EXISTS idx_cex_run ON counterexamples(run_id, round);
CREATE INDEX IF NOT EXISTS idx_tool_run ON tool_invocations(run_id, step);
CREATE INDEX IF NOT EXISTS idx_plan_run ON planner_decisions(run_id, step);
CREATE INDEX IF NOT EXISTS idx_tourn_run ON tournament_evaluations(run_id, round);
CREATE INDEX IF NOT EXISTS idx_action_inst_run ON action_instances(run_id, generated_at_step);
CREATE INDEX IF NOT EXISTS idx_ctap_prop_run ON agent_action_proposals(run_id, step);
CREATE INDEX IF NOT EXISTS idx_ctap_reuse_run ON action_reuse(run_id, step);
"""


class LedgerInvariantError(ValueError):
    pass


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class Claim:
    claim_id: str
    run_id: str
    target_id: str
    claim_text: str
    scope: str
    status: str
    revision: int
    sup_evidence: list[str]
    con_evidence: list[str]


class Ledger:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate_phase3_columns()
        self.conn.commit()

    def _migrate_phase3_columns(self) -> None:
        cols = {
            str(row[1])
            for row in self.conn.execute("PRAGMA table_info(planner_decisions)")
        }
        additions = {
            "action_ref": "TEXT",
            "proposal_id": "TEXT",
            "proposal_disposition": "TEXT NOT NULL DEFAULT 'NO_PROPOSAL'",
            "authorization_adjustments": "TEXT NOT NULL DEFAULT '[]'",
        }
        for name, decl in additions.items():
            if name not in cols:
                self.conn.execute(f"ALTER TABLE planner_decisions ADD COLUMN {name} {decl}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ runs
    def start_run(self, run_id: str, target_id: str, arm: str, rep: int,
                  model_id: str, seed: int, prompt_version: str,
                  config: dict, experimental: bool = True) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO runs(run_id,target_id,arm,rep,model_id,seed,prompt_version,"
                "experimental,started_at,status,config_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, target_id, arm, rep, model_id, seed, prompt_version,
                 1 if experimental else 0, _now(), "running",
                 json.dumps(config, sort_keys=True)),
            )

    def finish_run(self, run_id: str, status: str, ended_at: str | None = None,
                   result_json: str | None = None) -> None:
        if status not in ("completed", "failed", "budget_exhausted", "error",
                          "candidate_broken"):
            raise LedgerInvariantError(f"invalid run status: {status}")
        try:
            self.conn.execute("ALTER TABLE runs ADD COLUMN result_json TEXT")
        except sqlite3.OperationalError:
            pass  # column already exists
        with self.conn:
            if result_json is not None:
                self.conn.execute(
                    "UPDATE runs SET ended_at=?, status=?, result_json=? WHERE run_id=?",
                    (ended_at or _now(), status, result_json, run_id))
            else:
                self.conn.execute("UPDATE runs SET ended_at=?, status=? WHERE run_id=?",
                                  (ended_at or _now(), status, run_id))

    # ---------------------------------------------------------- observations
    def add_observation(self, *, run_id: str | None, target_id: str, input_bytes: bytes,
                        obs, source: str, test_set: str, round_no: int = 0,
                        seq: int = 0, obs_id: str | None = None) -> str:
        """obs: any object with stdout/stderr/exit_code/timed_out/output_limit."""
        if source not in ("oracle", "candidate", "heldout_oracle"):
            raise LedgerInvariantError(f"bad observation source: {source}")
        if test_set not in ("initial", "refinement", "heldout"):
            raise LedgerInvariantError(f"bad test set: {test_set}")
        oid = obs_id or _new_id("obs")
        with self.conn:
            self.conn.execute(
                "INSERT INTO observations(obs_id,run_id,target_id,input_hex,stdout_hex,"
                "stderr_hex,exit_code,timed_out,output_limit,source,test_set,round,seq,"
                "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (oid, run_id, target_id, input_bytes.hex(), obs.stdout.hex(),
                 obs.stderr.hex(), obs.exit_code, int(obs.timed_out),
                 int(obs.output_limit), source, test_set, round_no, seq, _now()),
            )
        return oid

    def observation_ids(self, run_id: str, test_sets: Sequence[str]) -> list[str]:
        placeholders = ",".join("?" * len(test_sets))
        q = f"SELECT obs_id FROM observations WHERE run_id=? AND test_set IN ({placeholders}) ORDER BY seq"
        return [r["obs_id"] for r in self.conn.execute(q, (run_id, *test_sets))]

    def get_observation(self, obs_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM observations WHERE obs_id=?", (obs_id,)).fetchone()
        return dict(row) if row else None

    # ---------------------------------------------------------------- claims
    @staticmethod
    def _normalize_evidence_id(eid: str) -> str:
        """Strip label artifacts models sometimes include when copying ids
        (e.g. 'obs_id: run#obs0001' -> 'run#obs0001'). The id content itself
        is never rewritten - only the prompt label prefix is removed."""
        eid = str(eid).strip()
        for prefix in ("obs_id:", "observation_id:", "cex_id:"):
            if eid.startswith(prefix):
                eid = eid[len(prefix):].strip()
        return eid

    @staticmethod
    def _validate_claims_input(status: str, sup: Sequence[str], con: Sequence[str]) -> None:
        if status not in CLAIM_STATUSES:
            raise LedgerInvariantError(
                f"claim status must be one of {CLAIM_STATUSES}; 'Proved' is never permitted"
            )
        if status == "Supported":
            if not sup:
                raise LedgerInvariantError(
                    "Supported requires at least one traceable supporting evidence id; "
                    "a claim without traceable supporting evidence must remain Unknown"
                )
            if con:
                raise LedgerInvariantError(
                    "a claim with contradicting evidence cannot be Supported; mark it "
                    "Refuted or revise it into explicitly scoped claims"
                )
        if status == "Refuted" and not con:
            raise LedgerInvariantError(
                "Refuted requires a concrete contradictory observation (evidence id)"
            )

    def upsert_claim(self, *, run_id: str, target_id: str, claim_id: str | None,
                     claim_text: str, scope: str, status: str,
                     sup_evidence: Sequence[str], con_evidence: Sequence[str],
                     note: str = "", author: str = "analyst") -> tuple[str, int]:
        """Insert or revise a claim. Returns (claim_id, revision).

        Revisions preserve prior text/status (history is never overwritten).
        """
        sup = [self._normalize_evidence_id(x) for x in sup_evidence]
        con = [self._normalize_evidence_id(x) for x in con_evidence]
        sup = list(dict.fromkeys(sup))
        con = list(dict.fromkeys(con))
        self._validate_claims_input(status, sup, con)
        # Traceability: evidence ids must reference immutable ledger records -
        # observation rows or counterexample rows (either is concrete,
        # unmutable evidence in this ledger).
        known = {r["obs_id"] for r in self.conn.execute("SELECT obs_id FROM observations")}
        known |= {r["cex_id"] for r in self.conn.execute("SELECT cex_id FROM counterexamples")}
        # Run-scoped disambiguation: analysts sometimes drop the run prefix
        # ('obs0003' for '<run_id>#obs0003'). Resolved ONLY when exactly one
        # id of THIS run ends with the cited token; never fuzzy-matched
        # across runs, never invented.
        run_known = {
            r["obs_id"] for r in self.conn.execute(
                "SELECT obs_id FROM observations WHERE run_id=?", (run_id,))
        }
        run_known |= {
            r["cex_id"] for r in self.conn.execute(
                "SELECT cex_id FROM counterexamples WHERE run_id=?", (run_id,))
        }

        def _resolve(eid: str) -> str:
            if eid in known:
                return eid
            cands = [k for k in run_known if k.endswith(eid)]
            return cands[0] if len(cands) == 1 else eid

        sup = [_resolve(e) for e in sup]
        con = [_resolve(e) for e in con]
        missing = [e for e in sup + con if e not in known]
        if missing:
            raise LedgerInvariantError(
                f"evidence ids not traceable in ledger: {missing}; "
                "a claim without traceable supporting evidence must remain Unknown"
            )
        now = _now()
        with self.conn:
            if claim_id is None:
                claim_id = _new_id("clm")
                rev = 1
                self.conn.execute(
                    "INSERT INTO claims(claim_id,run_id,target_id,claim_text,scope,status,"
                    "revision,sup_evidence,con_evidence,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (claim_id, run_id, target_id, claim_text, scope, status, rev,
                     json.dumps(sup), json.dumps(con), now, now),
                )
            else:
                row = self.conn.execute("SELECT * FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
                if row is None:
                    raise LedgerInvariantError(f"unknown claim id: {claim_id}")
                if row["run_id"] != run_id:
                    raise LedgerInvariantError("claim belongs to another run")
                rev = int(row["revision"]) + 1
                self.conn.execute(
                    "UPDATE claims SET claim_text=?, scope=?, status=?, revision=?, "
                    "sup_evidence=?, con_evidence=?, updated_at=? WHERE claim_id=?",
                    (claim_text, scope, status, rev, json.dumps(sup), json.dumps(con),
                     now, claim_id),
                )
            self.conn.execute(
                "INSERT INTO claim_revisions(claim_id,revision,claim_text,scope,status,"
                "sup_evidence,con_evidence,note,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (claim_id, rev, claim_text, scope, status, json.dumps(sup),
                 json.dumps(con), f"{author}: {note}" if note else author, now),
            )
        return claim_id, rev

    def list_claims(self, run_id: str) -> list[Claim]:
        rows = self.conn.execute(
            "SELECT * FROM claims WHERE run_id=? ORDER BY claim_id", (run_id,)).fetchall()
        return [Claim(r["claim_id"], r["run_id"], r["target_id"], r["claim_text"],
                      r["scope"], r["status"], r["revision"],
                      json.loads(r["sup_evidence"]), json.loads(r["con_evidence"]))
                for r in rows]

    def claim_history(self, claim_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM claim_revisions WHERE claim_id=? ORDER BY revision",
            (claim_id,)).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------- counterexamples
    def add_counterexample(self, *, run_id: str, target_id: str, round_no: int,
                           input_bytes: bytes, oracle_obs, cand_obs,
                           fields: Sequence[str], cex_id: str | None = None) -> str:
        cid = cex_id or _new_id("cex")
        with self.conn:
            self.conn.execute(
                "INSERT INTO counterexamples(cex_id,run_id,target_id,round,input_hex,"
                "oracle_stdout_hex,oracle_stderr_hex,oracle_exit,cand_stdout_hex,"
                "cand_stderr_hex,cand_exit,fields,disclosed,recurrence,status,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,0,?,?)",
                (cid, run_id, target_id, round_no, input_bytes.hex(),
                 oracle_obs.stdout.hex(), oracle_obs.stderr.hex(), oracle_obs.exit_code,
                 cand_obs.stdout.hex(), cand_obs.stderr.hex(), cand_obs.exit_code,
                 json.dumps(list(fields)), "open", _now()),
            )
        return cid

    def disclose_counterexample(self, cex_id: str, round_no: int) -> None:
        with self.conn:
            cur = self.conn.execute(
                "UPDATE counterexamples SET disclosed=1, disclosed_round=?, "
                "status='disclosed' WHERE cex_id=?", (round_no, cex_id))
            if cur.rowcount != 1:
                raise LedgerInvariantError(f"unknown counterexample id: {cex_id}")

    def bump_recurrence(self, cex_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE counterexamples SET recurrence = recurrence + 1 WHERE cex_id=?",
                (cex_id,))

    def resolve_counterexample(self, cex_id: str, status: str = "resolved") -> None:
        if status not in ("resolved", "open", "disclosed", "stale"):
            raise LedgerInvariantError(f"bad counterexample status: {status}")
        with self.conn:
            cur = self.conn.execute(
                "UPDATE counterexamples SET status=? WHERE cex_id=?", (status, cex_id))
            if cur.rowcount != 1:
                raise LedgerInvariantError(f"unknown counterexample id: {cex_id}")

    def counterexamples(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM counterexamples WHERE run_id=? ORDER BY created_at, cex_id",
            (run_id,)).fetchall()
        return [dict(r) for r in rows]

    def delete_counterexample(self, cex_id: str) -> None:  # pragma: no cover
        raise LedgerInvariantError("counterexamples must never be silently deleted")

    # ----------------------------------------------------------- model calls
    def record_model_call(self, *, run_id: str, role: str, round_no: int,
                          prompt_path: str | None, model_id: str | None, seed: int | None,
                          usage_available: bool, prompt_tokens: int | None,
                          completion_tokens: int | None, http_attempts: int | None,
                          latency_ms: int | None, status: str, error: str | None = None) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO model_calls(run_id,role,round,prompt_path,model_id,seed,"
                "usage_available,prompt_tokens,completion_tokens,http_attempts,latency_ms,"
                "status,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, role, round_no, prompt_path, model_id, seed,
                 int(usage_available), prompt_tokens, completion_tokens, http_attempts,
                 latency_ms, status, error, _now()),
            )
            return int(cur.lastrowid)

    # ------------------------------------------------------- compile events
    def add_compile_event(self, *, run_id: str, event_type: str, round_no: int,
                          candidate_id: str | None, spec_version: int | None,
                          spec_sha256: str | None, compiler_exit: int | None,
                          repair_attempt: int | None,
                          previous_valid_candidate_available: bool,
                          diagnostic: str | None) -> int:
        """Record a compilation failure as a first-class, non-behavioural event.

        A compile event is explicitly NOT oracle evidence: the candidate could
        not be executed, so no behavioural mismatch may be inferred from it.
        """
        if event_type != "compile_failure":
            raise LedgerInvariantError(
                f"unsupported event_type {event_type!r} (only 'compile_failure')")
        with self.conn:
            params: list[Any] = [
                run_id, event_type, round_no, candidate_id, spec_version,
                spec_sha256, compiler_exit, repair_attempt,
                int(previous_valid_candidate_available), diagnostic, _now()]
            cur = self.conn.execute(
                "INSERT INTO compile_events(run_id,event_type,round,candidate_id,"
                "spec_version,spec_sha256,compiler_exit,repair_attempt,"
                "previous_valid_candidate_available,diagnostic,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)", params)
            return int(cur.lastrowid or 0)

    def list_compile_events(self, run_id: str) -> list[dict]:
        cur = self.conn.execute(
            "SELECT event_id,run_id,event_type,round,candidate_id,spec_version,"
            "spec_sha256,compiler_exit,repair_attempt,"
            "previous_valid_candidate_available,diagnostic,created_at "
            "FROM compile_events WHERE run_id=? ORDER BY event_id", (run_id,))
        return [dict(r) for r in cur.fetchall()]

    # ---------------------------------------------- Phase 2 multi-agent audit
    def record_tool_invocation(
        self,
        *,
        tool_call_id: str,
        run_id: str,
        step: int,
        round_no: int,
        tool_name: str,
        status: str,
        oracle_execs: int,
        cand_execs: int,
        evidence_ids: Sequence[str],
        summary: dict[str, Any],
    ) -> str:
        if tool_name not in TOOL_NAMES:
            raise LedgerInvariantError(f"unknown tool_name: {tool_name!r}")
        if status not in ("ok", "error", "budget_capped"):
            raise LedgerInvariantError(f"invalid tool invocation status: {status!r}")
        ev_list = [str(e) for e in evidence_ids]
        with self.conn:
            self.conn.execute(
                "INSERT INTO tool_invocations(tool_call_id,run_id,step,round,tool_name,"
                "status,oracle_execs,cand_execs,evidence_ids,summary_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tool_call_id,
                    run_id,
                    int(step),
                    int(round_no),
                    tool_name,
                    status,
                    int(oracle_execs),
                    int(cand_execs),
                    json.dumps(ev_list),
                    json.dumps(summary, sort_keys=True),
                    _now(),
                ),
            )
        return tool_call_id

    def list_tool_invocations(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tool_invocations WHERE run_id=? ORDER BY step, tool_call_id",
            (run_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["evidence_ids"] = json.loads(d["evidence_ids"])
            d["summary"] = json.loads(d["summary_json"])
            out.append(d)
        return out

    def record_planner_decision(
        self,
        *,
        run_id: str,
        step: int,
        round_no: int,
        action: str,
        source: str,
        tournament_k: int,
        probe_k: int,
        confidence: float,
        calls_remaining: int,
        rationale: str,
        evidence_ids: Sequence[str],
        state: dict[str, Any],
        action_ref: str | None = None,
        proposal_id: str | None = None,
        proposal_disposition: str = "NO_PROPOSAL",
        authorization_adjustments: Sequence[str] = (),
    ) -> int:
        if action not in PLANNER_ACTIONS:
            raise LedgerInvariantError(f"unknown planner action: {action!r}")
        if not rationale or not str(rationale).strip():
            raise LedgerInvariantError("planner decision requires a non-empty rationale")
        ev_list = [str(e) for e in evidence_ids]
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO planner_decisions(run_id,step,round,action,source,"
                "tournament_k,probe_k,confidence,calls_remaining,rationale,"
                "evidence_ids,state_json,action_ref,proposal_id,proposal_disposition,"
                "authorization_adjustments,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    int(step),
                    int(round_no),
                    action,
                    str(source),
                    int(tournament_k),
                    int(probe_k),
                    float(confidence),
                    int(calls_remaining),
                    str(rationale),
                    json.dumps(ev_list),
                    json.dumps(state, sort_keys=True),
                    action_ref,
                    proposal_id,
                    str(proposal_disposition),
                    json.dumps(list(authorization_adjustments)),
                    _now(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_planner_decisions(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM planner_decisions WHERE run_id=? ORDER BY step, decision_id",
            (run_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["evidence_ids"] = json.loads(d["evidence_ids"])
            d["state"] = json.loads(d["state_json"])
            d["authorization_adjustments"] = json.loads(
                d.get("authorization_adjustments") or "[]"
            )
            out.append(d)
        return out

    # ----------------------------------- Phase 3 CTAP runtime persistence
    def record_action_instance(self, instance: Any) -> str:
        action_ref = str(instance.action_ref)
        if str(instance.action_type) == "TERMINATE":
            raise LedgerInvariantError("TERMINATE is not a transferable CTAP action")
        if str(instance.action_type) not in PLANNER_ACTIONS:
            raise LedgerInvariantError(f"unknown CTAP action_type: {instance.action_type!r}")
        existing = self.conn.execute(
            "SELECT action_ref FROM action_instances WHERE action_ref=?", (action_ref,)
        ).fetchone()
        if existing is not None:
            return action_ref
        with self.conn:
            self.conn.execute(
                "INSERT INTO action_instances(action_ref,run_id,creator_agent_id,action_type,"
                "definition_json,context_json,generated_at_step,state_version,validity_policy,"
                "parent_action_ref,evidence_ids,provenance_json,creator_active_at_publish,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    action_ref,
                    str(instance.run_id),
                    str(instance.creator_agent_id),
                    str(instance.action_type),
                    json.dumps(dict(instance.definition), sort_keys=True),
                    json.dumps(dict(instance.context), sort_keys=True),
                    int(instance.generated_at_step),
                    str(instance.state_version),
                    str(instance.validity_policy),
                    instance.parent_action_ref,
                    json.dumps(list(instance.evidence_ids)),
                    json.dumps(dict(instance.provenance), sort_keys=True),
                    int(bool(instance.creator_active_at_publish)),
                    _now(),
                ),
            )
        return action_ref

    def list_action_instances(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM action_instances WHERE run_id=? ORDER BY generated_at_step, action_ref",
            (run_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["definition"] = json.loads(d.pop("definition_json"))
            d["context"] = json.loads(d.pop("context_json"))
            d["evidence_ids"] = json.loads(d.pop("evidence_ids"))
            d["provenance"] = json.loads(d.pop("provenance_json"))
            out.append(d)
        return out

    def record_agent_proposal(
        self,
        proposal: Any,
        *,
        run_id: str,
        disposition: str,
        planner_decision_id: int | None = None,
    ) -> str:
        proposal_id = str(proposal.proposal_id)
        existing = self.conn.execute(
            "SELECT proposal_id FROM agent_action_proposals WHERE proposal_id=?", (proposal_id,)
        ).fetchone()
        source_value = getattr(proposal, "source", None)
        if source_value is None:
            inst = self.conn.execute(
                "SELECT creator_agent_id FROM action_instances WHERE action_ref=?",
                (proposal.action_ref,),
            ).fetchone()
            source_value = (
                "own" if inst is not None and inst[0] == proposal.agent_id else "cross_agent"
            )
        if existing is not None:
            self.update_agent_proposal_disposition(
                proposal_id, disposition, planner_decision_id=planner_decision_id
            )
            return proposal_id
        with self.conn:
            self.conn.execute(
                "INSERT INTO agent_action_proposals(proposal_id,run_id,step,agent_id,creator_agent_id,"
                "source,action_ref,action_type,definition_json,planner_payload_json,evidence_ids,"
                "criteria_json,disposition,planner_decision_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    proposal_id,
                    str(run_id),
                    int(proposal.step),
                    str(proposal.agent_id),
                    str(proposal.creator_agent_id),
                    str(source_value),
                    str(proposal.action_ref),
                    str(proposal.action_type),
                    json.dumps(dict(proposal.definition), sort_keys=True),
                    json.dumps(dict(proposal.planner_payload), sort_keys=True),
                    json.dumps(list(proposal.evidence_ids)),
                    json.dumps(dict(getattr(proposal, "criteria", {}) or {}), sort_keys=True),
                    str(disposition),
                    int(planner_decision_id) if planner_decision_id is not None else None,
                    _now(),
                ),
            )
        return proposal_id

    def update_agent_proposal_disposition(
        self,
        proposal_id: str,
        disposition: str,
        planner_decision_id: int | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE agent_action_proposals SET disposition=?, planner_decision_id=? WHERE proposal_id=?",
                (str(disposition), planner_decision_id, proposal_id),
            )

    def list_agent_proposals(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM agent_action_proposals WHERE run_id=? ORDER BY step, proposal_id",
            (run_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["definition"] = json.loads(d.pop("definition_json"))
            d["planner_payload"] = json.loads(d.pop("planner_payload_json"))
            d["evidence_ids"] = json.loads(d.pop("evidence_ids"))
            d["criteria"] = json.loads(d.pop("criteria_json"))
            out.append(d)
        return out

    def record_authorized_reuse(
        self,
        reuse: Any,
        *,
        run_id: str,
        planner_decision_id: int | None = None,
    ) -> str:
        reuse_id = str(reuse.reuse_id)
        existing = self.conn.execute(
            "SELECT reuse_id FROM action_reuse WHERE reuse_id=?", (reuse_id,)
        ).fetchone()
        if existing is not None:
            return reuse_id
        with self.conn:
            self.conn.execute(
                "INSERT INTO action_reuse(reuse_id,run_id,step,proposal_id,action_ref,creator_agent_id,"
                "adopter_agent_id,action_type,planner_decision_ref,planner_decision_id,executed,"
                "outcome_json,evidence_ids,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    reuse_id,
                    str(run_id),
                    int(reuse.step),
                    str(reuse.proposal_id),
                    str(reuse.action_ref),
                    str(reuse.creator_agent_id),
                    str(reuse.adopter_agent_id),
                    str(reuse.action_type),
                    getattr(reuse, "planner_decision_ref", None),
                    int(planner_decision_id) if planner_decision_id is not None else None,
                    0,
                    "{}",
                    json.dumps(list(reuse.evidence_ids)),
                    _now(),
                ),
            )
        return reuse_id

    def record_execution(self, execution: Any) -> str:
        reuse_id = str(execution.reuse_id)
        row = self.conn.execute(
            "SELECT reuse_id FROM action_reuse WHERE reuse_id=?", (reuse_id,)
        ).fetchone()
        if row is None:
            raise LedgerInvariantError(f"execution references unknown reuse_id: {reuse_id}")
        outcome = dict(getattr(execution, "outcome", {}) or {})
        outcome["execution_id"] = str(execution.execution_id)
        outcome["execution_status"] = str(execution.status)
        outcome["execution_evidence_ids"] = list(execution.evidence_ids)
        with self.conn:
            self.conn.execute(
                "UPDATE action_reuse SET executed=1, outcome_json=? WHERE reuse_id=?",
                (json.dumps(outcome, sort_keys=True), reuse_id),
            )
        return str(execution.execution_id)

    def list_action_reuses(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM action_reuse WHERE run_id=? ORDER BY step, reuse_id",
            (run_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["outcome"] = json.loads(d.pop("outcome_json"))
            d["evidence_ids"] = json.loads(d.pop("evidence_ids"))
            out.append(d)
        return out

    def record_tournament(
        self,
        *,
        tournament_id: str,
        run_id: str,
        step: int,
        round_no: int,
        k_candidates: int,
        winner_index: int | None,
        winner_strategy: str | None,
        winner_compiles: bool,
        winner_passes: int,
        eval_inputs: int,
        oracle_execs: int,
        cand_execs: int,
        evidence_ids: Sequence[str],
        rankings: Sequence[int],
        summary: dict[str, Any],
    ) -> str:
        if k_candidates < 1:
            raise LedgerInvariantError(f"k_candidates must be >= 1, got {k_candidates}")
        ev_list = [str(e) for e in evidence_ids]
        rk_list = [int(i) for i in rankings]
        with self.conn:
            self.conn.execute(
                "INSERT INTO tournament_evaluations(tournament_id,run_id,step,round,"
                "k_candidates,winner_index,winner_strategy,winner_compiles,winner_passes,"
                "eval_inputs,oracle_execs,cand_execs,evidence_ids,rankings_json,"
                "summary_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    tournament_id,
                    run_id,
                    int(step),
                    int(round_no),
                    int(k_candidates),
                    winner_index,
                    winner_strategy,
                    int(bool(winner_compiles)),
                    int(winner_passes),
                    int(eval_inputs),
                    int(oracle_execs),
                    int(cand_execs),
                    json.dumps(ev_list),
                    json.dumps(rk_list),
                    json.dumps(summary, sort_keys=True),
                    _now(),
                ),
            )
        return tournament_id

    def list_tournaments(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tournament_evaluations WHERE run_id=? ORDER BY step, tournament_id",
            (run_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["evidence_ids"] = json.loads(d["evidence_ids"])
            d["rankings"] = json.loads(d["rankings_json"])
            d["summary"] = json.loads(d["summary_json"])
            out.append(d)
        return out

    def record_agent_llm_call(
        self,
        *,
        run_id: str,
        step: int,
        round_no: int,
        agent_id: str,
        call_kind: str,
        prompt_path: str | None,
        model_id: str | None,
        seed: int | None,
        usage_available: bool,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        accepted_tokens: int,
        raw_tokens: int,
        http_attempts: int,
        latency_ms: int | None,
        status: str,
        fallback_reason: str | None = None,
        error: str | None = None,
    ) -> int:
        if call_kind not in ("generate", "evaluate"):
            raise LedgerInvariantError(f"unknown agent LLM call_kind: {call_kind!r}")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO agent_llm_calls(run_id,step,round,agent_id,call_kind,"
                "prompt_path,model_id,seed,usage_available,prompt_tokens,"
                "completion_tokens,accepted_tokens,raw_tokens,http_attempts,"
                "latency_ms,status,fallback_reason,error,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(run_id),
                    int(step),
                    int(round_no),
                    str(agent_id),
                    str(call_kind),
                    prompt_path,
                    model_id,
                    int(seed) if seed is not None else None,
                    int(bool(usage_available)),
                    prompt_tokens,
                    completion_tokens,
                    int(accepted_tokens),
                    int(raw_tokens),
                    int(http_attempts),
                    latency_ms,
                    str(status),
                    fallback_reason,
                    error,
                    _now(),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_agent_llm_calls(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM agent_llm_calls WHERE run_id=? ORDER BY step, agent_call_id",
            (run_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- views
    def claims_view(self, run_id: str) -> list[dict]:
        """Dict view of current claims (for analyst prompts and reporting)."""
        return [
            {
                "claim_id": c.claim_id,
                "text": c.claim_text,
                "claim_text": c.claim_text,
                "scope": c.scope,
                "status": c.status,
                "supporting_evidence": list(c.sup_evidence),
                "contradicting_evidence": list(c.con_evidence),
                "revision": c.revision,
            }
            for c in self.list_claims(run_id)
        ]

    def disclosed_counterexample_ids(self, run_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT cex_id FROM counterexamples WHERE run_id=? AND disclosed=1 "
            "ORDER BY cex_id", (run_id,)).fetchall()
        return [r["cex_id"] for r in rows]

    def counterexample_input_hex(self, cex_id: str) -> str:
        row = self.conn.execute(
            "SELECT input_hex FROM counterexamples WHERE cex_id=?", (cex_id,)).fetchone()
        if row is None:
            raise LedgerInvariantError(f"unknown counterexample id: {cex_id}")
        return row["input_hex"]

    def set_counterexample_status(self, cex_id: str, status: str) -> None:
        self.resolve_counterexample(cex_id, status)

    def analyst_observation_view(self, run_id: str) -> list[dict]:
        """Observations the Analyst may see: initial + disclosed refinement only.

        NEVER includes held-out rows (enforced here and by tests).
        """
        rows = self.conn.execute(
            "SELECT o.* FROM observations o WHERE o.run_id=? AND "
            "(o.test_set='initial' OR (o.test_set='refinement' AND o.round>0)) "
            "ORDER BY o.seq, o.obs_id", (run_id,)).fetchall()
        return [dict(r) for r in rows]

    def stats(self, run_id: str) -> dict:
        def one(q: str) -> int:
            return int(self.conn.execute(q, (run_id,)).fetchone()[0])
        return {
            "observations": one("SELECT COUNT(*) FROM observations WHERE run_id=?"),
            "claims": one("SELECT COUNT(*) FROM claims WHERE run_id=?"),
            "claim_revisions": one(
                "SELECT COUNT(*) FROM claim_revisions WHERE claim_id IN "
                "(SELECT claim_id FROM claims WHERE run_id=?)"),
            "counterexamples": one("SELECT COUNT(*) FROM counterexamples WHERE run_id=?"),
            "disclosed_counterexamples": one(
                "SELECT COUNT(*) FROM counterexamples WHERE run_id=? AND disclosed=1"),
            "model_calls": one("SELECT COUNT(*) FROM model_calls WHERE run_id=?"),
        }
