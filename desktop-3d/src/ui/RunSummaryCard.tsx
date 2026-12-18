import { Code2, Play, X } from 'lucide-react';
import type { ArtifactsPayload, ReplayCounters, RunRecord } from '../types/arena';

interface RunSummaryCardProps {
  runId: string;
  runRecord: RunRecord | null;
  artifacts: ArtifactsPayload | null;
  counters: ReplayCounters;
  evaluating: boolean;
  onEvaluate: () => void;
  onViewCode: () => void;
  onClose: () => void;
}

export function RunSummaryCard({
  runId,
  runRecord,
  artifacts,
  counters,
  evaluating,
  onEvaluate,
  onViewCode,
  onClose,
}: RunSummaryCardProps) {
  const target = artifacts?.target ?? runRecord?.target ?? 'target';
  const opStatus =
    artifacts?.operational.status ?? runRecord?.run_result_status ?? runRecord?.status ?? 'done';
  const compiles = artifacts?.compilation.final_candidate_compiles;
  const rounds =
    artifacts?.operational.rounds_used ??
    (counters.refinement_rounds_completed || counters.refinement_rounds_started);
  const cexCount =
    artifacts?.differential.counterexamples_recorded ?? counters.counterexamples_recorded;
  const heldOut = artifacts?.held_out_behavioral_agreement ?? null;
  const isErrorStatus =
    opStatus === 'error' || opStatus === 'failed' || opStatus === 'interrupted';
  const isOk = !isErrorStatus && (opStatus === 'ok' || opStatus === 'completed');
  const isLiveLlm = runRecord?.backend_mode === 'config';
  const rr = artifacts?.run_result as Record<string, unknown> | null | undefined;
  const requestedModel = typeof rr?.model === 'string' ? rr.model : null;
  const actualModel = typeof rr?.response_model === 'string' ? rr.response_model : requestedModel;
  const modelChanged = Boolean(requestedModel && actualModel && requestedModel !== actualModel);

  return (
    <section
      className={`run-summary-card ${isOk ? 'ok' : 'fail'}`}
      aria-label="Run completion summary"
    >
      <div className="summary-header">
        <div className="summary-title-group">
          <span className={`summary-dot ${isOk ? 'ok' : 'fail'}`} />
          <span className="summary-title">
            {isOk ? 'RUN COMPLETE' : 'RUN FAILED'} — {target}
          </span>
          <span className={`mode-indicator ${isLiveLlm ? 'llm' : 'mock'}`}>
            {isLiveLlm ? 'LIVE LLM' : 'MOCK'}
          </span>
        </div>
        <button
          type="button"
          className="term-btn"
          onClick={onClose}
          title="Dismiss summary"
        >
          <X size={13} />
        </button>
      </div>

      <div className="summary-run-id">
        {runId}
        {actualModel ? (
          <span style={{ marginLeft: 8, opacity: 0.85 }}>
            · {modelChanged ? `Requested: ${requestedModel} → Actual: ${actualModel}` : `Model: ${actualModel}`}
          </span>
        ) : null}
      </div>

      <div className="summary-grid summary-grid-6">
        <div className="summary-cell">
          <span className="cell-label">Target</span>
          <code>{target}</code>
        </div>
        <div className="summary-cell">
          <span className="cell-label">Status</span>
          <code className={isOk ? 'val-ok' : 'val-fail'}>{String(opStatus)}</code>
        </div>
        <div className="summary-cell">
          <span className="cell-label">Compiles</span>
          <code>
            {compiles === undefined || compiles === null
              ? '—'
              : compiles
                ? 'Yes'
                : 'No'}
          </code>
        </div>
        <div className="summary-cell">
          <span className="cell-label">Rounds</span>
          <code>{rounds}</code>
        </div>
        <div className="summary-cell">
          <span className="cell-label">Counterex</span>
          <code>{cexCount}</code>
        </div>
        <div className="summary-cell">
          <span className="cell-label">Accuracy</span>
          {heldOut?.final?.agreement !== undefined ? (
            <code className={heldOut.final.agreement === 100 ? 'val-ok' : ''}>
              {heldOut.final.agreement}%
            </code>
          ) : (
            <button
              type="button"
              className="btn-eval-mini"
              disabled={evaluating}
              onClick={onEvaluate}
            >
              <Play size={10} />
              <span>{evaluating ? 'Eval…' : 'Evaluate'}</span>
            </button>
          )}
        </div>
      </div>

      <div className="summary-actions">
        <button type="button" className="btn primary" onClick={onViewCode}>
          <Code2 size={14} />
          <span>View Code</span>
        </button>
        <button type="button" className="btn secondary" onClick={onClose}>
          Close
        </button>
      </div>
    </section>
  );
}
