export type ReconxEventType =
  | 'run.started'
  | 'oracle.initial_observations'
  | 'model.call.requested'
  | 'model.call.completed'
  | 'model.call.failed'
  | 'candidate.saved'
  | 'candidate.compiled'
  | 'differential_test.completed'
  | 'counterexample.recorded'
  | 'counterexample.disclosed'
  | 'refinement.round.started'
  | 'refinement.round.completed'
  | 'run.finished';

export type AclPerformative = 'inform' | 'request' | 'failure';

export type RichAclPerformative =
  | 'cfp'
  | 'request'
  | 'propose'
  | 'accept_proposal'
  | 'reject_proposal'
  | 'inform'
  | 'failure';

export type RunStatus =
  | 'queued'
  | 'running'
  | 'completed'
  | 'failed'
  | 'interrupted';

export interface HealthResponse {
  ok: boolean;
  service: string;
  version: string;
}

export interface TargetInfo {
  id: string;
  label: string;
}

export interface Participant {
  id: string;
  name: string;
  kind: 'coordinator' | 'model' | 'process' | 'toolchain' | string;
  llm: boolean;
  description: string;
}

export const DEFAULT_PARTICIPANTS: Participant[] = [
  {
    id: 'orchestrator',
    name: 'Orchestrator',
    kind: 'coordinator',
    llm: false,
    description: 'Runs the fixed ReconX Baseline B schedule and discloses selected evidence.',
  },
  {
    id: 'implementer',
    name: 'Implementer',
    kind: 'model',
    llm: true,
    description: 'The only LLM role: proposes C source from examples and disclosed feedback.',
  },
  {
    id: 'oracle',
    name: 'Oracle',
    kind: 'process',
    llm: false,
    description: 'Executes the reference binary on inputs and returns observations.',
  },
  {
    id: 'differential_tester',
    name: 'Differential Tester',
    kind: 'process',
    llm: false,
    description: 'Compares oracle and candidate observations and records counterexamples.',
  },
  {
    id: 'compiler_runtime',
    name: 'Compiler / Runtime',
    kind: 'toolchain',
    llm: false,
    description: 'Compiles candidate C and reports compiler exit status and diagnostics.',
  },
];

export const ARENA_4_ROSTER: Participant[] = [
  {
    id: 'orchestrator',
    name: 'Orchestrator',
    kind: 'coordinator',
    llm: false,
    description: 'Master / Task Giver: assigns tasks, coordinates, discloses counterexamples, declares final result.',
  },
  {
    id: 'implementer',
    name: 'Implementer',
    kind: 'model',
    llm: true,
    description: 'Agent 1 — LLM Coder: writes and refines candidate C code from the task and disclosed feedback.',
  },
  {
    id: 'oracle',
    name: 'Oracle',
    kind: 'process',
    llm: false,
    description: 'Agent 2 — Analyzer / Oracle: inspects behavior, probes reference binary, gathers observations.',
  },
  {
    id: 'compiler_tester',
    name: 'Compiler & Tester',
    kind: 'toolchain',
    llm: false,
    description: 'Agent 3 — Compiler & Tester: compiles candidate C, runs differential comparison against oracle observations, and reports pass/mismatch.',
  },
];

export function mapToArenaParticipantId(rawId: string): string {
  if (rawId === 'compiler_runtime' || rawId === 'differential_tester') {
    return 'compiler_tester';
  }
  return rawId;
}

export interface ArenaEvent {
  schema_version: 'reconx-event-v1' | string;
  event_id: string;
  seq: number;
  run_id: string;
  timestamp: string;
  type: ReconxEventType | string;
  round: number | null;
  actor: string;
  correlation_id: string;
  parent_event_id: string | null;
  payload: Record<string, unknown>;
}

export interface AclMessage {
  schema_version: 'reconx-acl-v1' | string;
  message_id: string;
  conversation_id: string;
  source_event_id: string;
  source_seq: number;
  source_event_type: string;
  timestamp: string;
  round: number | null;
  performative: AclPerformative;
  sender: string;
  receiver: string;
  reply_to: string | null;
  content: {
    summary: string;
    payload: Record<string, unknown>;
  };
  provenance: {
    run_id: string;
    event_id: string;
    event_seq: number;
    event_type: string;
    event_actor: string;
    correlation_id: string;
    parent_event_id: string | null;
    recorded_at: string;
  };
}

export interface JournalMeta {
  schema_version: string;
  run_id: string;
  journal: string;
  status: 'complete' | 'incomplete' | string;
  reason: string | null;
  error: string | null;
  event_count: number;
  first_seq: number | null;
  last_seq: number | null;
  last_event_type: string | null;
  started_at: string;
  closed_at: string;
  journal_sha256: string | null;
}

export interface JournalInfo {
  path: string;
  run_id: string | null;
  complete: boolean;
  event_count: number;
  last_seq: number;
  errors: string[];
  warnings: string[];
  meta: JournalMeta | null;
}

export interface RunRecord {
  run_id: string;
  target: string;
  status: RunStatus;
  backend_mode: 'mock' | 'config' | string;
  config_path: string;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  runs_root: string;
  run_dir: string;
  journal: string | JournalInfo;
  client_request_id: string | null;
  error: string | null;
  run_result_status: string | null;
  outcome: string | null;
  result: Record<string, unknown> | null;
  meta: JournalMeta | null;
  active: boolean;
  terminal: boolean;
}

export interface ReplayCounters {
  model_calls_requested: number;
  model_calls_completed: number;
  model_call_failures: number;
  candidates_saved: number;
  compilations: number;
  compile_failures: number;
  differential_tests: number;
  counterexamples_recorded: number;
  counterexamples_disclosed: number;
  refinement_rounds_started: number;
  refinement_rounds_completed: number;
}

export interface ReplayParticipantState {
  id: string;
  name: string;
  kind: string;
  llm: boolean;
  state: string;
  x: number;
  y: number;
  last_event_seq: number;
  last_event_type: string | null;
}

export interface ReplayTimelineItem {
  seq: number;
  event_id: string;
  type: string;
  round: number | null;
  timestamp: string;
  actor: string;
  summary: string;
}

export interface ReplayState {
  run_id: string | null;
  journal: string;
  complete: boolean;
  errors: string[];
  warnings: string[];
  index: number;
  total_events: number;
  last_seq: number;
  playing: boolean;
  speed: number;
  current_round: number | null;
  participants: ReplayParticipantState[];
  counters: ReplayCounters;
  timeline: ReplayTimelineItem[];
  acl: AclMessage[];
  candidate_lifecycle: Array<Record<string, unknown>>;
  terminal: {
    seq: number;
    status: string | null;
    outcome: string | null;
    terminal_candidate: unknown;
    rounds_used: number | null;
    counters: Record<string, unknown>;
  } | null;
}

export interface CandidateArtifact {
  name: string;
  round: number | null;
  tag: string;
  size: number;
  sha256: string | null;
  path: string;
}

export interface CounterexampleArtifact {
  cex_id: string;
  round: number | null;
  fields: unknown[];
  input_hex: string | null;
  oracle: unknown;
  candidate: unknown;
  recurring: boolean;
  disclosed: boolean;
  disclosed_round: number | null;
  recurrence: number;
  status: string | null;
  artifact: string;
}

export interface ArtifactsPayload {
  run_dir: string;
  cell_dir: string;
  target: string;
  arm: string;
  rep: number;
  run_result: Record<string, unknown> | null;
  experiment_config: Record<string, unknown> | null;
  experiment_summary: Record<string, unknown> | null;
  candidates: CandidateArtifact[];
  counterexamples: CounterexampleArtifact[];
  held_out?: Record<string, unknown> | null;
  held_out_behavioral_agreement: {
    result: unknown;
    scoring: unknown;
    heldout_n: number | null;
    final: {
      compiles: boolean;
      n: number;
      matches: number;
      agreement: number;
      mismatch_examples: unknown[];
    } | null;
    terminal_candidate: unknown;
    rounds: unknown;
    oracle_execs: unknown;
    candidate_execs: unknown;
  } | null;
  operational: {
    artifact_present: boolean;
    status: string | null;
    outcome: string | null;
    rounds_used: number | null;
    model_calls: number | null;
    oracle_execs: number | null;
    candidate_execs: number | null;
  };
  compilation: {
    final_candidate_compiles: boolean | null;
    compile_attempts: number | null;
    compile_failures: number | null;
    diagnostics: unknown;
  };
  differential: {
    counterexamples_recorded: number | null;
    counterexamples_disclosed: number | null;
    recorded: number;
    disclosed: number;
  };
  disclosure: {
    note: string;
    held_out_evaluated: boolean;
    held_out_exposed_to_implementer: boolean;
  };
}

export type RoverVisualState =
  | 'idle'
  | 'thinking'
  | 'scanning'
  | 'working'
  | 'sending'
  | 'success'
  | 'victory'
  | 'failed';

export type TargetDocStatus = 'queued' | 'in_progress' | 'verified' | 'error';

export interface TargetDocState {
  fromParticipantId: string;
  toParticipantId: string;
  status: TargetDocStatus;
  label: string;
  flightKey: number;
}

export type VisualPreviewMode = 'idle' | 'simulate_round' | 'victory' | 'error';

export interface RobotSpeechBubble {
  id: string;
  performative: RichAclPerformative;
  text: string;
  createdAt: number;
}

export interface CommsFeedItem {
  id: string;
  sender: string;
  receiver: string;
  performative: RichAclPerformative;
  rawPerformative?: AclPerformative;
  text: string;
  round: number | null;
  isPreview?: boolean;
  classification?: 'BACKEND_EVENT_PROJECTION' | 'FRONTEND_SYNTHETIC';
  timestamp: string;
}

export interface FlyingCapsule {
  id: string;
  fromParticipantId: string;
  toParticipantId: string;
  performative: RichAclPerformative;
  createdAt: number;
}



