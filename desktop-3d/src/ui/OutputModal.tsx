import { Copy, X } from 'lucide-react';
import { useEffect, useState } from 'react';
import { reconxBackend } from '../api/backendAdapter';
import type { ArtifactsPayload, ReplayCounters, RunRecord } from '../types/arena';

interface OutputModalProps {
  open: boolean;
  runId: string;
  runRecord: RunRecord | null;
  artifacts: ArtifactsPayload | null;
  counters: ReplayCounters;
  onClose: () => void;
}

export function OutputModal({
  open,
  runId,
  runRecord,
  artifacts,
  counters,
  onClose,
}: OutputModalProps) {
  const [tab, setTab] = useState<'code' | 'diagnostics' | 'json'>('code');
  const [copied, setCopied] = useState(false);

  const candidates = artifacts?.candidates ?? [];
  const [selectedCandidateName, setSelectedCandidateName] = useState<string>('');
  const [candidateSource, setCandidateSource] = useState<string | null>(null);
  const [loadingCode, setLoadingCode] = useState(false);
  const [codeError, setCodeError] = useState<string | null>(null);

  useEffect(() => {
    if (candidates.length > 0) {
      setSelectedCandidateName((prev) =>
        candidates.some((c) => c.name === prev)
          ? prev
          : candidates[candidates.length - 1].name
      );
    } else {
      setSelectedCandidateName('');
      setCandidateSource(null);
    }
  }, [candidates]);

  useEffect(() => {
    if (!open || !runId || !selectedCandidateName) return;
    let cancelled = false;
    setLoadingCode(true);
    setCodeError(null);
    void reconxBackend
      .getCandidateSource(runId, selectedCandidateName)
      .then((res) => {
        if (!cancelled) {
          setCandidateSource(res.source);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setCandidateSource(null);
          setCodeError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingCode(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, runId, selectedCandidateName]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, open]);

  if (!open) return null;

  const rawPayload = JSON.stringify(
    {
      run_id: runId,
      run_record: runRecord,
      artifacts,
    },
    null,
    2
  );

  const handleCopy = (text: string) => {
    void navigator.clipboard?.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    });
  };

  const heldOut = artifacts?.held_out_behavioral_agreement ?? null;
  const selectedCandMeta = candidates.find((c) => c.name === selectedCandidateName) ?? null;

  return (
    <div className="modal-backdrop" onClick={onClose} role="dialog" aria-modal="true">
      <div className="output-modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="terminal-dots" aria-hidden="true">
            <span className="dot red" />
            <span className="dot yellow" />
            <span className="dot green" />
          </div>
          <span className="modal-title">code-and-output — {runId}</span>
          <button type="button" className="term-btn" onClick={onClose} title="Close (Esc)">
            <X size={15} />
          </button>
        </div>

        <div className="modal-tabs">
          <button
            type="button"
            className={`modal-tab ${tab === 'code' ? 'active' : ''}`}
            onClick={() => setTab('code')}
          >
            Candidate Code
          </button>
          <button
            type="button"
            className={`modal-tab ${tab === 'diagnostics' ? 'active' : ''}`}
            onClick={() => setTab('diagnostics')}
          >
            Diagnostics
          </button>
          <button
            type="button"
            className={`modal-tab ${tab === 'json' ? 'active' : ''}`}
            onClick={() => setTab('json')}
          >
            Raw JSON
          </button>
          {tab === 'code' && candidateSource && (
            <button
              type="button"
              className="btn secondary modal-copy"
              onClick={() => handleCopy(candidateSource)}
            >
              <Copy size={12} />
              <span>{copied ? 'Copied!' : 'Copy Code'}</span>
            </button>
          )}
          {tab === 'json' && (
            <button
              type="button"
              className="btn secondary modal-copy"
              onClick={() => handleCopy(rawPayload)}
            >
              <Copy size={12} />
              <span>{copied ? 'Copied!' : 'Copy JSON'}</span>
            </button>
          )}
        </div>

        <div className="modal-body">
          {tab === 'code' && (
            <div className="code-tab-wrap">
              {candidates.length > 0 && (
                <div className="code-toolbar">
                  <label className="select-wrap">
                    <span className="select-label">Candidate</span>
                    <select
                      value={selectedCandidateName}
                      onChange={(e) => setSelectedCandidateName(e.target.value)}
                    >
                      {candidates.map((c) => (
                        <option key={c.name} value={c.name}>
                          {c.name} (round {c.round ?? '?'})
                        </option>
                      ))}
                    </select>
                  </label>
                  {selectedCandMeta && (
                    <span className="code-meta">
                      {selectedCandMeta.size} bytes · sha256:{' '}
                      <code>{selectedCandMeta.sha256?.slice(0, 12) ?? '—'}</code>
                    </span>
                  )}
                </div>
              )}

              {loadingCode ? (
                <div className="empty-card">Loading candidate C source…</div>
              ) : candidateSource !== null ? (
                <div className="code-lines-box">
                  {candidateSource.split('\n').map((line, idx) => (
                    <div key={idx} className="code-line-row">
                      <span className="line-no">{idx + 1}</span>
                      <span className="line-txt">{line || ' '}</span>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="empty-card">
                  {codeError
                    ? `Could not fetch candidate source: ${codeError}`
                    : 'No candidate C file was returned by the API.'}
                  {selectedCandMeta?.path && (
                    <div style={{ marginTop: 6 }}>
                      Expected file path: <code>{artifacts?.cell_dir}/{selectedCandMeta.path}</code>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {tab === 'diagnostics' && (
            <div className="modal-summary-grid">
              <div className="detail-card">
                <div className="detail-title">Operational &amp; Compile Status</div>
                <div className="kv-row">
                  <span>Target</span>
                  <code>{artifacts?.target ?? runRecord?.target ?? '—'}</code>
                </div>
                <div className="kv-row">
                  <span>Operational Status</span>
                  <code>{artifacts?.operational.status ?? runRecord?.run_result_status ?? '—'}</code>
                </div>
                <div className="kv-row">
                  <span>Final Candidate Compiles</span>
                  <code>
                    {artifacts?.compilation.final_candidate_compiles === undefined ||
                    artifacts?.compilation.final_candidate_compiles === null
                      ? '—'
                      : String(artifacts.compilation.final_candidate_compiles)}
                  </code>
                </div>
                <div className="kv-row">
                  <span>Compile Attempts (Fail)</span>
                  <code>
                    {artifacts?.compilation.compile_attempts ?? counters.compilations} (
                    {artifacts?.compilation.compile_failures ?? counters.compile_failures})
                  </code>
                </div>
                <div className="kv-row">
                  <span>Oracle / Candidate Execs</span>
                  <code>
                    {artifacts?.operational.oracle_execs ?? '—'} /{' '}
                    {artifacts?.operational.candidate_execs ?? '—'}
                  </code>
                </div>
              </div>

              <div className="detail-card">
                <div className="detail-title">Differential Test &amp; Counterexamples</div>
                <div className="kv-row">
                  <span>Counterexamples Recorded</span>
                  <code>
                    {artifacts?.differential.counterexamples_recorded ??
                      counters.counterexamples_recorded}
                  </code>
                </div>
                <div className="kv-row">
                  <span>Counterexamples Disclosed</span>
                  <code>
                    {artifacts?.differential.counterexamples_disclosed ??
                      counters.counterexamples_disclosed}
                  </code>
                </div>
                <div className="kv-row">
                  <span>Rounds Used</span>
                  <code>{artifacts?.operational.rounds_used ?? counters.refinement_rounds_completed}</code>
                </div>
                <div className="kv-row">
                  <span>Model Calls</span>
                  <code>
                    {artifacts?.operational.model_calls ?? counters.model_calls_completed}
                  </code>
                </div>
              </div>

              {(artifacts?.counterexamples?.length ?? 0) > 0 && (
                <div className="detail-card" style={{ gridColumn: '1 / -1' }}>
                  <div className="detail-title">
                    Recorded Counterexamples ({artifacts!.counterexamples.length})
                  </div>
                  <div className="cex-list">
                    {artifacts!.counterexamples.slice(0, 12).map((cx) => (
                      <div key={cx.cex_id} className="cex-row">
                        <code>{cx.cex_id}</code>
                        <span>R{cx.round ?? '?'}</span>
                        <span>{cx.disclosed ? 'disclosed' : 'recorded'}</span>
                        <code>{cx.fields.join(', ') || '—'}</code>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div className="detail-card" style={{ gridColumn: '1 / -1' }}>
                <div className="detail-title">Held-Out Behavioral Agreement</div>
                {heldOut ? (
                  <div className="modal-heldout-row">
                    <div className="kv-row">
                      <span>Result</span>
                      <code>{String(heldOut.result ?? '—')}</code>
                    </div>
                    <div className="kv-row">
                      <span>Held-Out N</span>
                      <code>{String(heldOut.heldout_n ?? heldOut.final?.n ?? '—')}</code>
                    </div>
                    <div className="kv-row">
                      <span>Matches</span>
                      <code>{String(heldOut.final?.matches ?? '—')}</code>
                    </div>
                    <div className="kv-row">
                      <span>Agreement</span>
                      <code>
                        {heldOut.final?.agreement !== undefined
                          ? `${heldOut.final.agreement}%`
                          : '—'}
                      </code>
                    </div>
                  </div>
                ) : (
                  <p className="muted" style={{ margin: 0 }}>
                    <code>held_out_behavioral_agreement</code> is <code>null</code> (click{' '}
                    <strong>Evaluate</strong> on the summary card or Evidence tab).
                  </p>
                )}
              </div>
            </div>
          )}

          {tab === 'json' && <pre className="modal-json">{rawPayload}</pre>}
        </div>
      </div>
    </div>
  );
}
