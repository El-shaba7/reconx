import { useCallback, useReducer, useRef } from 'react';
import {
  ARENA_4_ROSTER,
  mapToArenaParticipantId,
  type AclMessage,
  type AclPerformative,
  type ArenaEvent,
  type ArtifactsPayload,
  type FlyingCapsule,
  type ReplayCounters,
  type RobotSpeechBubble,
  type RoverVisualState,
  type RunStatus,
  type TargetDocState,
} from '../types/arena';
import { enrichEvent } from './aclMapper';

export interface LiveArenaState {
  runId: string | null;
  runStatus: RunStatus | null;
  currentRound: number | null;
  lastSeq: number;
  allEvents: ArenaEvent[];
  replayIndex: number;
  journalComplete: boolean;
  isOffline: boolean;
  offlineFilePath: string | null;
  events: ArenaEvent[];
  aclMessages: AclMessage[];
  roverStates: Record<string, RoverVisualState>;
  batteries: Record<string, number>;
  chargingAgentId: string | null;
  targetDoc: TargetDocState | null;
  counters: ReplayCounters;
  artifacts: ArtifactsPayload | null;
  speechBubbles: Record<string, RobotSpeechBubble | null>;
  capsules: FlyingCapsule[];
  streaming: boolean;
  streamError: string | null;
}

const ACL_MAPPING: Record<string, [string, string, AclPerformative]> = {
  'run.started': ['orchestrator', 'all', 'inform'],
  'oracle.initial_observations': ['oracle', 'orchestrator', 'inform'],
  'model.call.requested': ['orchestrator', 'implementer', 'request'],
  'model.call.completed': ['implementer', 'orchestrator', 'inform'],
  'model.call.failed': ['implementer', 'orchestrator', 'failure'],
  'candidate.saved': ['implementer', 'orchestrator', 'inform'],
  'candidate.compiled': ['compiler_runtime', 'orchestrator', 'inform'],
  'differential_test.completed': ['differential_tester', 'orchestrator', 'inform'],
  'counterexample.recorded': ['differential_tester', 'orchestrator', 'inform'],
  'counterexample.disclosed': ['orchestrator', 'implementer', 'inform'],
  'refinement.round.started': ['orchestrator', 'implementer', 'inform'],
  'refinement.round.completed': ['orchestrator', 'all', 'inform'],
  'run.finished': ['orchestrator', 'all', 'inform'],
};

function aclSummaryForEvent(eventType: string, payload: Record<string, unknown>): string {
  switch (eventType) {
    case 'run.started':
      return `Baseline B run started for target ${payload.target ?? '?'} (model ${payload.model ?? '?'}, round limit ${payload.rounds_max ?? '?'}).`;
    case 'oracle.initial_observations':
      return `Oracle recorded ${payload.count ?? 0} initial observations.`;
    case 'model.call.requested':
      return `Implementer call ${payload.call_seq ?? '?'} requested in round ${payload.round ?? '?'} (${payload.prompt_chars ?? '?'} prompt chars).`;
    case 'model.call.completed':
      return `Implementer call ${payload.call_seq ?? '?'} completed: ok=${String(payload.ok)}, response_chars=${payload.response_chars ?? '?'}.`;
    case 'model.call.failed':
      return `Implementer call ${payload.call_seq ?? '?'} failed: ${payload.error ?? 'error'}.`;
    case 'candidate.saved':
      return `Candidate ${payload.path ?? '?'} saved for round ${payload.round ?? '?'}.`;
    case 'candidate.compiled':
      return `Compilation attempt ${payload.attempt ?? '?'} in round ${payload.round ?? '?'}: ok=${String(payload.ok)} (exit ${payload.compiler_exit ?? '?'}).`;
    case 'differential_test.completed':
      if (!payload.executed) {
        return `Differential test in round ${payload.round ?? '?'} skipped: ${payload.reason ?? '?'}.`;
      }
      return `Differential test in round ${payload.round ?? '?'} executed on ${payload.inputs ?? 0} inputs (${payload.counterexamples ?? 0} counterexamples).`;
    case 'counterexample.recorded':
      return `Counterexample ${payload.cex_id ?? '?'} recorded in round ${payload.round ?? '?'}.`;
    case 'counterexample.disclosed':
      return `Counterexample ${payload.cex_id ?? '?'} disclosed to Implementer in round ${payload.round ?? '?'}.`;
    case 'refinement.round.started':
      return `Refinement round ${payload.round ?? '?'} started with ${payload.selected_counterexamples ?? 0} selected counterexample(s).`;
    case 'refinement.round.completed':
      return `Refinement round ${payload.round ?? '?'} completed (${payload.reason ?? '?'}).`;
    case 'run.finished':
      return `Run finished: status=${payload.status ?? '?'}, outcome=${payload.outcome ?? '?'} (${payload.rounds_used ?? 0} round(s)).`;
    default:
      return eventType;
  }
}

export function projectEventToAcl(
  event: ArenaEvent,
  prevMessages: AclMessage[]
): AclMessage | null {
  const mapping = ACL_MAPPING[event.type];
  if (!mapping) return null;
  let [sender, receiver, performative] = mapping;
  const payload = event.payload ?? {};
  if (event.type === 'model.call.completed' && !payload.ok) {
    performative = 'failure';
  }
  const eventId = event.event_id || `${event.run_id}:${String(event.seq).padStart(6, '0')}`;
  const parentId = event.parent_event_id;
  const replyTo = parentId
    ? prevMessages.find((m) => m.source_event_id === parentId)?.message_id ?? null
    : null;

  return {
    schema_version: 'reconx-acl-v1',
    message_id: `acl:${eventId}`,
    conversation_id: event.run_id,
    source_event_id: eventId,
    source_seq: event.seq,
    source_event_type: event.type,
    timestamp: event.timestamp,
    round: event.round,
    performative,
    sender,
    receiver,
    reply_to: replyTo,
    content: {
      summary: aclSummaryForEvent(event.type, payload),
      payload,
    },
    provenance: {
      run_id: event.run_id,
      event_id: eventId,
      event_seq: event.seq,
      event_type: event.type,
      event_actor: event.actor,
      correlation_id: event.correlation_id,
      parent_event_id: event.parent_event_id,
      recorded_at: event.timestamp,
    },
  };
}

export function emptyCounters(): ReplayCounters {
  return {
    model_calls_requested: 0,
    model_calls_completed: 0,
    model_call_failures: 0,
    candidates_saved: 0,
    compilations: 0,
    compile_failures: 0,
    differential_tests: 0,
    counterexamples_recorded: 0,
    counterexamples_disclosed: 0,
    refinement_rounds_started: 0,
    refinement_rounds_completed: 0,
  };
}

export function idleRoverStates(): Record<string, RoverVisualState> {
  const out: Record<string, RoverVisualState> = {};
  for (const p of ARENA_4_ROSTER) out[p.id] = 'idle';
  return out;
}

export function initialBatteries(): Record<string, number> {
  return {
    implementer: 90,
    oracle: 70,
    compiler_tester: 80,
  };
}

function initialLiveState(): LiveArenaState {
  return {
    runId: null,
    runStatus: null,
    currentRound: null,
    lastSeq: 0,
    allEvents: [],
    replayIndex: 0,
    journalComplete: true,
    isOffline: false,
    offlineFilePath: null,
    events: [],
    aclMessages: [],
    roverStates: idleRoverStates(),
    batteries: initialBatteries(),
    chargingAgentId: 'oracle',
    targetDoc: {
      fromParticipantId: 'orchestrator',
      toParticipantId: 'task_desk',
      status: 'queued',
      label: 'target_spec',
      flightKey: 1,
    },
    counters: emptyCounters(),
    artifacts: null,
    speechBubbles: {},
    capsules: [],
    streaming: false,
    streamError: null,
  };
}

type Action =
  | { type: 'SELECT_RUN'; runId: string | null; status: RunStatus | null }
  | { type: 'SET_STREAMING'; streaming: boolean; error?: string | null }
  | { type: 'SET_JOURNAL_COMPLETE'; complete: boolean }
  | { type: 'APPLY_EVENT'; event: ArenaEvent }
  | {
      type: 'LOAD_OFFLINE_JOURNAL';
      filePath: string;
      runId: string | null;
      events: ArenaEvent[];
      complete: boolean;
    }
  | { type: 'SEEK_REPLAY'; index: number; emitEffects: boolean }
  | { type: 'SET_ACL'; messages: AclMessage[] }
  | { type: 'SET_ARTIFACTS'; artifacts: ArtifactsPayload | null }
  | { type: 'EXPIRE_BUBBLE'; participantId: string; bubbleId: string }
  | { type: 'REMOVE_CAPSULE'; capsuleId: string }
  | { type: 'TICK_BATTERY'; isArenaIdle: boolean }
  | { type: 'RETURN_TO_IDLE' };

function applyEventTransition(
  state: LiveArenaState,
  event: ArenaEvent,
  emitEffects: boolean,
  appendToAll: boolean
): LiveArenaState {
  if (appendToAll && event.seq <= state.lastSeq) return state;

  const payload = event.payload ?? {};
  const counters = { ...state.counters };
  const roverStates = { ...state.roverStates };
  let targetDoc = state.targetDoc;
  const currentRound = typeof event.round === 'number' ? event.round : state.currentRound;
  let runStatus = state.runStatus;
  let journalComplete = state.journalComplete;

  switch (event.type) {
    case 'run.started':
      runStatus = state.isOffline ? state.runStatus : 'running';
      roverStates.orchestrator = 'sending';
      roverStates.implementer = 'idle';
      roverStates.oracle = 'idle';
      roverStates.compiler_tester = 'idle';
      targetDoc = {
        fromParticipantId: 'orchestrator',
        toParticipantId: 'task_desk',
        status: 'queued',
        label: String(payload.target ?? 'target_spec'),
        flightKey: (targetDoc?.flightKey ?? 0) + 1,
      };
      break;
    case 'oracle.initial_observations':
      roverStates.oracle = 'scanning';
      break;
    case 'model.call.requested':
      counters.model_calls_requested += 1;
      roverStates.orchestrator = 'sending';
      roverStates.implementer = 'thinking';
      targetDoc = {
        fromParticipantId: 'orchestrator',
        toParticipantId: 'task_desk',
        status: 'in_progress',
        label: `round_${event.round ?? 0}`,
        flightKey: (targetDoc?.flightKey ?? 0) + 1,
      };
      break;
    case 'model.call.completed':
      counters.model_calls_completed += 1;
      if (payload.ok) {
        roverStates.implementer = 'working';
      } else {
        roverStates.implementer = 'failed';
        targetDoc = {
          fromParticipantId: 'implementer',
          toParticipantId: 'task_desk',
          status: 'error',
          label: 'model_error',
          flightKey: (targetDoc?.flightKey ?? 0) + 1,
        };
      }
      break;
    case 'model.call.failed':
      counters.model_call_failures += 1;
      roverStates.implementer = 'failed';
      targetDoc = {
        fromParticipantId: 'implementer',
        toParticipantId: 'task_desk',
        status: 'error',
        label: 'model_failed',
        flightKey: (targetDoc?.flightKey ?? 0) + 1,
      };
      break;
    case 'candidate.saved':
      counters.candidates_saved += 1;
      roverStates.implementer = 'sending';
      break;
    case 'candidate.compiled':
      counters.compilations += 1;
      if (!payload.ok || (typeof payload.compiler_exit === 'number' && payload.compiler_exit !== 0)) {
        counters.compile_failures += 1;
        roverStates.compiler_tester = 'failed';
      } else {
        roverStates.compiler_tester = 'working';
      }
      break;
    case 'differential_test.completed':
      if (payload.executed) counters.differential_tests += 1;
      roverStates.compiler_tester = 'scanning';
      break;
    case 'counterexample.recorded':
      counters.counterexamples_recorded += 1;
      roverStates.compiler_tester = 'sending';
      targetDoc = {
        fromParticipantId: 'compiler_tester',
        toParticipantId: 'task_desk',
        status: 'error',
        label: String(payload.cex_id ?? 'counterexample'),
        flightKey: (targetDoc?.flightKey ?? 0) + 1,
      };
      break;
    case 'counterexample.disclosed':
      counters.counterexamples_disclosed += 1;
      roverStates.orchestrator = 'sending';
      roverStates.implementer = 'thinking';
      targetDoc = {
        fromParticipantId: 'orchestrator',
        toParticipantId: 'task_desk',
        status: 'in_progress',
        label: 'refine',
        flightKey: (targetDoc?.flightKey ?? 0) + 1,
      };
      break;
    case 'refinement.round.started':
      counters.refinement_rounds_started += 1;
      roverStates.orchestrator = 'working';
      roverStates.implementer = 'thinking';
      break;
    case 'refinement.round.completed':
      counters.refinement_rounds_completed += 1;
      break;
    case 'run.finished': {
      const hasErrorStatus = payload.status === 'error' || payload.status === 'failed';
      runStatus = hasErrorStatus ? 'failed' : 'completed';
      journalComplete = true;
      const ok = !hasErrorStatus && (payload.status === 'ok' || Boolean(payload.final_candidate_compiles));
      const finalState: RoverVisualState = ok ? 'success' : 'failed';
      for (const p of ARENA_4_ROSTER) {
        roverStates[p.id] = finalState;
      }
      targetDoc = {
        fromParticipantId: 'orchestrator',
        toParticipantId: 'task_desk',
        status: ok ? 'verified' : 'error',
        label: String(payload.outcome ?? 'finished'),
        flightKey: (targetDoc?.flightKey ?? 0) + 1,
      };
      break;
    }
  }

  const aclMsg = projectEventToAcl(event, state.aclMessages);
  const nextAcl = aclMsg ? [...state.aclMessages, aclMsg] : state.aclMessages;
  // Keep at most 1 active robot speech bubble at a time for clean readability
  const nextBubbles: Record<string, RobotSpeechBubble | null> = {};
  let nextCapsules = state.capsules;
  const nextBatteries = { ...state.batteries };

  if (aclMsg && emitEffects) {
    const rich = enrichEvent(event);
    const mappedSender = mapToArenaParticipantId(aclMsg.sender);
    const mappedReceiver =
      aclMsg.receiver === 'all' ? 'all' : mapToArenaParticipantId(aclMsg.receiver);

    // Visual-only drain (-3% per FIPA-ACL action, clamped at 10%)
    if (nextBatteries[mappedSender] !== undefined) {
      nextBatteries[mappedSender] = Math.max(10, nextBatteries[mappedSender] - 3);
    }

    nextBubbles[mappedSender] = {
      id: aclMsg.message_id,
      performative: rich.performative,
      text: rich.summary,
      createdAt: Date.now(),
    };

    const targets =
      mappedReceiver === 'all'
        ? ARENA_4_ROSTER.filter((p) => p.id !== mappedSender).map((p) => p.id)
        : mappedReceiver === mappedSender
          ? []
          : [mappedReceiver];

    const spawned: FlyingCapsule[] = targets.slice(0, 2).map((toId, idx) => ({
      id: `${aclMsg.message_id}-${idx}`,
      fromParticipantId: mappedSender,
      toParticipantId: toId,
      performative: rich.performative,
      createdAt: Date.now(),
    }));
    if (spawned.length > 0) {
      nextCapsules = [...nextCapsules.slice(-1), ...spawned].slice(-2);
    }
  }

  const nextAll = appendToAll ? [...state.allEvents, event] : state.allEvents;
  const nextEvents = [...state.events, event];

  return {
    ...state,
    runStatus,
    currentRound,
    journalComplete,
    lastSeq: event.seq,
    allEvents: nextAll,
    replayIndex: nextEvents.length,
    events: nextEvents,
    aclMessages: nextAcl,
    roverStates,
    batteries: nextBatteries,
    chargingAgentId: emitEffects ? null : state.chargingAgentId,
    targetDoc,
    counters,
    speechBubbles: nextBubbles,
    capsules: nextCapsules,
  };
}

function seekStateToIndex(
  state: LiveArenaState,
  targetIndex: number,
  emitEffects: boolean
): LiveArenaState {
  const clamped = Math.max(0, Math.min(state.allEvents.length, targetIndex));
  if (clamped === state.replayIndex) return state;

  // Incremental +1 step preserves flying capsules and speech bubble animations
  if (clamped === state.replayIndex + 1 && emitEffects) {
    const nextEvent = state.allEvents[clamped - 1];
    return applyEventTransition(state, nextEvent, true, false);
  }

  // Deterministic rebuild from 0..clamped
  let rebuilt: LiveArenaState = {
    ...initialLiveState(),
    batteries: state.batteries,
    chargingAgentId: state.chargingAgentId,
    runId: state.runId,
    runStatus: state.runStatus,
    allEvents: state.allEvents,
    journalComplete: state.journalComplete,
    isOffline: state.isOffline,
    offlineFilePath: state.offlineFilePath,
    artifacts: state.artifacts,
    streaming: state.streaming,
    streamError: state.streamError,
  };
  for (let i = 0; i < clamped; i++) {
    rebuilt = applyEventTransition(rebuilt, state.allEvents[i], false, false);
  }
  return rebuilt;
}

function reducer(state: LiveArenaState, action: Action): LiveArenaState {
  switch (action.type) {
    case 'SELECT_RUN':
      return {
        ...initialLiveState(),
        batteries: state.batteries,
        chargingAgentId: action.runId ? null : state.chargingAgentId,
        runId: action.runId,
        runStatus: action.status,
        journalComplete: action.status === 'completed',
      };
    case 'SET_STREAMING':
      return {
        ...state,
        streaming: action.streaming,
        streamError: action.error !== undefined ? action.error : state.streamError,
      };
    case 'SET_JOURNAL_COMPLETE':
      return { ...state, journalComplete: action.complete };
    case 'APPLY_EVENT':
      return applyEventTransition(state, action.event, true, true);
    case 'LOAD_OFFLINE_JOURNAL': {
      return {
        ...initialLiveState(),
        batteries: state.batteries,
        chargingAgentId: null,
        runId: action.runId,
        runStatus: action.complete ? 'completed' : 'interrupted',
        allEvents: action.events,
        replayIndex: 0,
        journalComplete: action.complete,
        isOffline: true,
        offlineFilePath: action.filePath,
      };
    }
    case 'SEEK_REPLAY':
      return seekStateToIndex(state, action.index, action.emitEffects);
    case 'SET_ACL':
      return { ...state, aclMessages: action.messages };
    case 'SET_ARTIFACTS':
      return { ...state, artifacts: action.artifacts };
    case 'EXPIRE_BUBBLE':
      if (state.speechBubbles[action.participantId]?.id !== action.bubbleId) return state;
      return {
        ...state,
        speechBubbles: { ...state.speechBubbles, [action.participantId]: null },
      };
    case 'REMOVE_CAPSULE':
      return {
        ...state,
        capsules: state.capsules.filter((c) => c.id !== action.capsuleId),
      };
    case 'TICK_BATTERY': {
      if (!action.isArenaIdle) {
        return state.chargingAgentId ? { ...state, chargingAgentId: null } : state;
      }
      const workers = ['implementer', 'oracle', 'compiler_tester'];
      const batteries = { ...state.batteries };
      let chargingId = state.chargingAgentId;

      if (chargingId && workers.includes(chargingId)) {
        batteries[chargingId] = Math.min(100, +(batteries[chargingId] + 1.25).toFixed(2));
        const currentVal = batteries[chargingId];
        if (currentVal >= 100) {
          chargingId = null;
        } else if (currentVal >= 50) {
          // Cooperative < 50% critical-preemption: only interrupt if another worker is strictly < 50%
          const critical = workers
            .filter((w) => w !== chargingId && batteries[w] < 50)
            .sort((a, b) => batteries[a] - batteries[b])[0];
          if (critical) {
            chargingId = critical;
          }
        }
      }

      if (!chargingId) {
        const lowest = [...workers].sort((a, b) => batteries[a] - batteries[b])[0];
        if (lowest && batteries[lowest] < 98) {
          chargingId = lowest;
        }
      }

      const batteriesChanged = workers.some((w) => batteries[w] !== state.batteries[w]);
      if (!batteriesChanged && chargingId === state.chargingAgentId) {
        return state;
      }

      return { ...state, batteries, chargingAgentId: chargingId };
    }
    case 'RETURN_TO_IDLE':
      return {
        ...state,
        roverStates: idleRoverStates(),
      };
  }
}

export function parseOfflineJournal(
  journalText: string,
  metaText: string | null
): { runId: string | null; events: ArenaEvent[]; complete: boolean; error?: string } {
  const lines = journalText
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);

  const events: ArenaEvent[] = [];
  for (let i = 0; i < lines.length; i++) {
    try {
      const parsed = JSON.parse(lines[i]) as ArenaEvent;
      events.push(parsed);
    } catch {
      if (i === lines.length - 1) break;
      return { runId: null, events: [], complete: false, error: `Invalid JSON on line ${i + 1}` };
    }
  }

  let metaComplete = true;
  if (metaText) {
    try {
      const meta = JSON.parse(metaText) as { status?: string };
      metaComplete = meta.status === 'complete';
    } catch {
      metaComplete = false;
    }
  } else {
    metaComplete = false;
  }

  const contiguous = events.every((e, idx) => e.seq === idx + 1);
  const hasStartAndEnd =
    events.length > 0 &&
    events[0].type === 'run.started' &&
    events[events.length - 1].type === 'run.finished';

  return {
    runId: events[0]?.run_id ?? null,
    events,
    complete: metaComplete && contiguous && hasStartAndEnd,
  };
}

export function useArenaStore(pacingSpeed: number = 1) {
  const [state, dispatch] = useReducer(reducer, undefined, initialLiveState);
  const bubbleTimersRef = useRef<number[]>([]);
  const liveQueueRef = useRef<ArenaEvent[]>([]);
  const maxQueuedSeqRef = useRef<number>(0);
  const pacerTimerRef = useRef<number | null>(null);
  const pendingDrainCbRef = useRef<(() => void) | null>(null);
  const speedRef = useRef<number>(pacingSpeed);
  speedRef.current = Math.max(0.25, pacingSpeed);

  const clearBubbleTimers = useCallback(() => {
    for (const id of bubbleTimersRef.current) window.clearTimeout(id);
    bubbleTimersRef.current = [];
  }, []);

  const clearPacer = useCallback(() => {
    if (pacerTimerRef.current !== null) {
      window.clearTimeout(pacerTimerRef.current);
      pacerTimerRef.current = null;
    }
    liveQueueRef.current = [];
    pendingDrainCbRef.current = null;
  }, []);

  const scheduleBubbleExpiry = useCallback((event: ArenaEvent) => {
    const mappedSender = mapToArenaParticipantId(event.actor);
    const bubbleId = `acl:${event.event_id || `${event.run_id}:${String(event.seq).padStart(6, '0')}`}`;
    const timer = window.setTimeout(() => {
      dispatch({ type: 'EXPIRE_BUBBLE', participantId: mappedSender, bubbleId });
    }, 1250);
    bubbleTimersRef.current.push(timer);
  }, []);

  const drainNext = useCallback(() => {
    pacerTimerRef.current = null;
    const nextEvent = liveQueueRef.current.shift();
    if (!nextEvent) return;
    dispatch({ type: 'APPLY_EVENT', event: nextEvent });
    scheduleBubbleExpiry(nextEvent);
    if (nextEvent.type === 'run.finished') {
      const idleTimer = window.setTimeout(() => {
        dispatch({ type: 'RETURN_TO_IDLE' });
      }, 4500);
      bubbleTimersRef.current.push(idleTimer);
    }
    if (liveQueueRef.current.length > 0) {
      const delayMs = Math.max(220, Math.round(1350 / speedRef.current));
      pacerTimerRef.current = window.setTimeout(drainNext, delayMs);
    } else if (pendingDrainCbRef.current) {
      const cb = pendingDrainCbRef.current;
      pendingDrainCbRef.current = null;
      cb();
    }
  }, [scheduleBubbleExpiry]);

  const whenPacerDrained = useCallback((cb: () => void) => {
    if (liveQueueRef.current.length === 0 && pacerTimerRef.current === null) {
      cb();
    } else {
      pendingDrainCbRef.current = cb;
    }
  }, []);

  const selectRun = useCallback(
    (runId: string | null, status: RunStatus | null = null) => {
      clearBubbleTimers();
      clearPacer();
      maxQueuedSeqRef.current = 0;
      dispatch({ type: 'SELECT_RUN', runId, status });
    },
    [clearBubbleTimers, clearPacer]
  );

  const applyEvent = useCallback(
    (event: ArenaEvent) => {
      if (event.seq <= maxQueuedSeqRef.current) return;
      maxQueuedSeqRef.current = event.seq;
      liveQueueRef.current.push(event);
      if (pacerTimerRef.current === null) {
        drainNext();
      }
    },
    [drainNext]
  );

  const getHighestSeq = useCallback(() => maxQueuedSeqRef.current, []);

  const loadOfflineJournal = useCallback(
    (filePath: string, journalText: string, metaText: string | null) => {
      clearBubbleTimers();
      const parsed = parseOfflineJournal(journalText, metaText);
      if (parsed.error) {
        return { ok: false as const, error: parsed.error };
      }
      dispatch({
        type: 'LOAD_OFFLINE_JOURNAL',
        filePath,
        runId: parsed.runId,
        events: parsed.events,
        complete: parsed.complete,
      });
      return { ok: true as const, count: parsed.events.length, complete: parsed.complete };
    },
    [clearBubbleTimers]
  );

  const seekReplay = useCallback(
    (index: number, emitEffects: boolean = false) => {
      dispatch({ type: 'SEEK_REPLAY', index, emitEffects });
    },
    []
  );

  const setStreaming = useCallback((streaming: boolean, error?: string | null) => {
    dispatch({ type: 'SET_STREAMING', streaming, error });
  }, []);

  const setJournalComplete = useCallback((complete: boolean) => {
    dispatch({ type: 'SET_JOURNAL_COMPLETE', complete });
  }, []);

  const setAclMessages = useCallback((messages: AclMessage[]) => {
    dispatch({ type: 'SET_ACL', messages });
  }, []);

  const setArtifacts = useCallback((artifacts: ArtifactsPayload | null) => {
    dispatch({ type: 'SET_ARTIFACTS', artifacts });
  }, []);

  const removeCapsule = useCallback((capsuleId: string) => {
    dispatch({ type: 'REMOVE_CAPSULE', capsuleId });
  }, []);

  const tickBattery = useCallback((isArenaIdle: boolean) => {
    dispatch({ type: 'TICK_BATTERY', isArenaIdle });
  }, []);

  return {
    state,
    selectRun,
    applyEvent,
    getHighestSeq,
    whenPacerDrained,
    loadOfflineJournal,
    seekReplay,
    setStreaming,
    setJournalComplete,
    setAclMessages,
    setArtifacts,
    removeCapsule,
    tickBattery,
  };
}
