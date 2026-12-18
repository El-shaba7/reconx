import type { AclMessage, ArenaEvent, RichAclPerformative } from '../types/arena';

export const PERFORMATIVE_COLORS: Record<RichAclPerformative, string> = {
  cfp: '#38bdf8',
  request: '#0ea5e9',
  propose: '#f59e0b',
  accept_proposal: '#10b981',
  reject_proposal: '#f43f5e',
  inform: '#2dd4bf',
  failure: '#ef4444',
};

export const PERFORMATIVE_LABELS: Record<RichAclPerformative, string> = {
  cfp: 'CFP',
  request: 'REQUEST',
  propose: 'PROPOSE',
  accept_proposal: 'ACCEPT_PROPOSAL',
  reject_proposal: 'REJECT_PROPOSAL',
  inform: 'INFORM',
  failure: 'FAILURE',
};

export interface RichAclInfo {
  performative: RichAclPerformative;
  summary: string;
}

export function mapEventToRichAcl(
  eventType: string,
  payload: Record<string, unknown>,
  round: number | null,
  fallbackSummary?: string
): RichAclInfo {
  switch (eventType) {
    case 'run.started':
      return {
        performative: 'request',
        summary: `Start task: ${String(payload.target ?? 'target')}`,
      };
    case 'oracle.initial_observations':
      return {
        performative: 'inform',
        summary: `Observations ready (${String(payload.count ?? 0)})`,
      };
    case 'model.call.requested':
      return {
        performative: 'cfp',
        summary: `Call for proposal (r${round ?? payload.round ?? 0})`,
      };
    case 'model.call.completed':
      return payload.ok
        ? { performative: 'propose', summary: 'Model proposal ready' }
        : { performative: 'failure', summary: 'Model call failed' };
    case 'model.call.failed':
      return { performative: 'failure', summary: 'Model call failed' };
    case 'candidate.saved':
      return {
        performative: 'propose',
        summary: `Propose candidate r${round ?? payload.round ?? 0}.c`,
      };
    case 'candidate.compiled':
      return payload.ok
        ? { performative: 'accept_proposal', summary: 'Compile OK (exit 0)' }
        : { performative: 'reject_proposal', summary: 'Compile rejected' };
    case 'differential_test.completed': {
      const cex = Number(payload.counterexamples ?? 0);
      return cex === 0
        ? { performative: 'accept_proposal', summary: 'All tests passed' }
        : { performative: 'inform', summary: `Diff test: ${cex} mismatch` };
    }
    case 'counterexample.recorded':
      return {
        performative: 'reject_proposal',
        summary: `Reject: mismatch #${String(payload.cex_id ?? '?').slice(-4)}`,
      };
    case 'counterexample.disclosed':
      return {
        performative: 'cfp',
        summary: 'Revise for counterexample',
      };
    case 'refinement.round.started':
      return {
        performative: 'request',
        summary: `Begin round ${round ?? payload.round ?? 0}`,
      };
    case 'refinement.round.completed':
      return {
        performative: 'inform',
        summary: `Round ${round ?? payload.round ?? 0} complete`,
      };
    case 'run.finished': {
      const ok = Boolean(payload.final_candidate_compiles) || payload.status === 'ok';
      return ok
        ? { performative: 'accept_proposal', summary: 'Accepted & done!' }
        : { performative: 'failure', summary: 'Run failed' };
    }
    default:
      return {
        performative: 'inform',
        summary: fallbackSummary || eventType,
      };
  }
}

export function enrichAclMessage(msg: AclMessage): RichAclInfo {
  return mapEventToRichAcl(
    msg.source_event_type,
    msg.content.payload ?? {},
    msg.round,
    msg.content.summary
  );
}

export function enrichEvent(event: ArenaEvent): RichAclInfo {
  return mapEventToRichAcl(event.type, event.payload ?? {}, event.round);
}
