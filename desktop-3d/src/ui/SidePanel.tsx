import { ChevronLeft, ChevronRight, Code2, Cpu, FileCode2, MessageSquare, Play } from 'lucide-react';
import { useMemo, useState } from 'react';
import { enrichAclMessage, PERFORMATIVE_COLORS, PERFORMATIVE_LABELS } from '../state/aclMapper';
import {
  mapToArenaParticipantId,
  type AclMessage,
  type ArtifactsPayload,
  type Participant,
  type ReplayCounters,
  type RichAclPerformative,
  type RoverVisualState,
  type RunRecord,
  type VisualPreviewMode,
} from '../types/arena';

type TabKey = 'acl' | 'agents' | 'evidence';

const FILTER_CHIPS: Array<{ key: '' | RichAclPerformative; label: string }> = [
  { key: '', label: 'ALL' },
  { key: 'cfp', label: 'CFP' },
  { key: 'propose', label: 'PROPOSE' },
  { key: 'accept_proposal', label: 'ACCEPT' },
  { key: 'reject_proposal', label: 'REJECT' },
  { key: 'inform', label: 'INFORM' },
  { key: 'failure', label: 'FAIL' },
];

const AGENT_COLORS: Record<string, string> = {
  orchestrator: '#38bdf8',
  implementer: '#f59e0b',
  oracle: '#a78bfa',
  compiler_tester: '#34d399',
};

const AGENT_SHORT_NAMES: Record<string, string> = {
  orchestrator: 'Master',
  implementer: 'Coder',
  oracle: 'Oracle',
  compiler_tester: 'Tester',
};

function agentPillLabel(state: RoverVisualState): { label: string; cls: string } {
  switch (state) {
    case 'idle':
      return { label: 'ROAMING', cls: 'roaming' };
    case 'thinking':
    case 'scanning':
    case 'sending':
      return { label: 'AT DESK', cls: 'desk' };
    case 'working':
      return { label: 'WORKING', cls: 'working' };
    case 'success':
    case 'victory':
      return { label: 'DONE', cls: 'done' };
    case 'failed':
      return { label: 'ERROR', cls: 'error' };
  }
}

interface SidePanelProps {
  participants: Participant[];
  roverStates: Record<string, RoverVisualState>;
  batteries: Record<string, number>;
  chargingAgentId: string | null;
  selectedParticipantId: string | null;
  onSelectParticipant: (id: string) => void;
  runs: RunRecord[];
  selectedRunId: string | null;
  aclMessages: AclMessage[];
  counters: ReplayCounters;
  artifacts: ArtifactsPayload | null;
  evaluating: boolean;
  onEvaluate: () => void;
  onOpenSummaryModal: () => void;
  offlineJournalInfo: { filePath: string; eventCount: number; complete: boolean | null } | null;
  previewMode: VisualPreviewMode;
  onTriggerPreview: (mode: VisualPreviewMode) => void;
}

export function SidePanel({
  participants,
  roverStates,
  batteries,
  chargingAgentId,
  selectedParticipantId,
  onSelectParticipant,
  runs,
  selectedRunId,
  aclMessages,
  counters,
  artifacts,
  evaluating,
  onEvaluate,
  onOpenSummaryModal,
  offlineJournalInfo,
  previewMode,
  onTriggerPreview,
}: SidePanelProps) {
  const [collapsed, setCollapsed] = useState(false);
  const [activeTab, setActiveTab] = useState<TabKey>('acl');
  const [chipFilter, setChipFilter] = useState<'' | RichAclPerformative>('');
  const [expandedMsgId, setExpandedMsgId] = useState<string | null>(null);

  const selectedRun = runs.find((r) => r.run_id === selectedRunId) ?? null;

  const enrichedAcl = useMemo(
    () =>
      aclMessages.map((m) => ({
        raw: m,
        rich: enrichAclMessage(m),
        mappedSender: mapToArenaParticipantId(m.sender),
        mappedReceiver: m.receiver === 'all' ? 'all' : mapToArenaParticipantId(m.receiver),
      })),
    [aclMessages]
  );

  const filteredAcl = useMemo(() => {
    if (!chipFilter) return enrichedAcl;
    return enrichedAcl.filter((item) => item.rich.performative === chipFilter);
  }, [chipFilter, enrichedAcl]);

  const lastActionByAgent = useMemo(() => {
    const map: Record<string, string> = {};
    for (const item of enrichedAcl) {
      map[item.mappedSender] = `${PERFORMATIVE_LABELS[item.rich.performative]} · ${item.rich.summary}`;
    }
    return map;
  }, [enrichedAcl]);

  const heldOut = artifacts?.held_out_behavioral_agreement ?? null;
  const agreementPct = heldOut?.final?.agreement;
  const opStatus = artifacts?.operational.status ?? selectedRun?.run_result_status ?? selectedRun?.status ?? '—';
  const compiles = artifacts?.compilation.final_candidate_compiles;
  const rounds =
    artifacts?.operational.rounds_used ??
    (counters.refinement_rounds_completed || counters.refinement_rounds_started);
  const cexCount =
    artifacts?.differential.counterexamples_recorded ?? counters.counterexamples_recorded;

  return (
    <aside className={`hud-side-panel glass-dashboard ${collapsed ? 'collapsed' : ''}`}>
      <button
        type="button"
        className="collapse-toggle"
        onClick={() => setCollapsed((c) => !c)}
        title={collapsed ? 'Expand dashboard' : 'Collapse dashboard'}
      >
        {collapsed ? <ChevronLeft size={16} /> : <ChevronRight size={16} />}
      </button>

      {!collapsed && (
        <div className="side-content">
          <nav className="side-tabs">
            <button
              type="button"
              className={`side-tab ${activeTab === 'acl' ? 'active' : ''}`}
              onClick={() => setActiveTab('acl')}
            >
              <MessageSquare size={13} />
              <span>ACL ({aclMessages.length})</span>
            </button>
            <button
              type="button"
              className={`side-tab ${activeTab === 'agents' ? 'active' : ''}`}
              onClick={() => setActiveTab('agents')}
            >
              <Cpu size={13} />
              <span>Agents</span>
            </button>
            <button
              type="button"
              className={`side-tab ${activeTab === 'evidence' ? 'active' : ''}`}
              onClick={() => setActiveTab('evidence')}
            >
              <FileCode2 size={13} />
              <span>Evidence</span>
            </button>
          </nav>

          <div className="side-body">
            {activeTab === 'acl' && (
              <div className="panel-section">
                <div className="chip-row" role="tablist" aria-label="Protocol filter">
                  {FILTER_CHIPS.map((c) => (
                    <button
                      key={c.label}
                      type="button"
                      className={`filter-chip ${chipFilter === c.key ? 'active' : ''}`}
                      onClick={() => setChipFilter(c.key)}
                    >
                      {c.label}
                    </button>
                  ))}
                </div>

                {filteredAcl.length === 0 ? (
                  <div className="empty-card">
                    No FIPA-ACL events yet. Launch a run or pick a different filter chip.
                  </div>
                ) : (
                  <div className="protocol-timeline">
                    {filteredAcl.map(({ raw, rich, mappedSender, mappedReceiver }) => {
                      const expanded = expandedMsgId === raw.message_id;
                      const color = PERFORMATIVE_COLORS[rich.performative];
                      return (
                        <div
                          key={raw.message_id}
                          className="timeline-item"
                          style={{ borderLeftColor: color }}
                        >
                          <button
                            type="button"
                            className="timeline-item-btn"
                            onClick={() => setExpandedMsgId(expanded ? null : raw.message_id)}
                          >
                            <div className="timeline-item-top">
                              <span
                                className={`acl-pill ${rich.performative}`}
                                style={{ color }}
                              >
                                {PERFORMATIVE_LABELS[rich.performative]}
                              </span>
                              <span className="timeline-route">
                                {AGENT_SHORT_NAMES[mappedSender] ?? mappedSender} →{' '}
                                {mappedReceiver === 'all'
                                  ? 'All'
                                  : AGENT_SHORT_NAMES[mappedReceiver] ?? mappedReceiver}
                              </span>
                              {raw.round !== null && (
                                <span className="round-pill">R{raw.round}</span>
                              )}
                            </div>
                            <div className="timeline-summary">{rich.summary}</div>
                          </button>

                          {expanded && (
                            <pre className="acl-json">
                              {JSON.stringify(
                                {
                                  message_id: raw.message_id,
                                  backend_performative: raw.performative,
                                  reply_to: raw.reply_to,
                                  payload: raw.content.payload,
                                  provenance: raw.provenance,
                                },
                                null,
                                2
                              )}
                            </pre>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {activeTab === 'agents' && (
              <div className="panel-section">
                <div className="agent-cards">
                  {participants.map((p) => {
                    const state = roverStates[p.id] ?? 'idle';
                    const isMaster = p.id === 'orchestrator';
                    const isCharging = !isMaster && chargingAgentId === p.id && state === 'idle';
                    const pill = isMaster && state === 'idle'
                      ? { label: 'ALWAYS ON', cls: 'always-on' }
                      : isCharging
                        ? { label: 'CHARGING', cls: 'charging' }
                        : agentPillLabel(state);
                    const color = AGENT_COLORS[p.id] ?? '#38bdf8';
                    const isSel = selectedParticipantId === p.id;
                    const bat = Math.round(batteries[p.id] ?? 100);
                    const batColor =
                      bat >= 60 ? '#10b981' : bat >= 30 ? '#f59e0b' : '#ef4444';
                    return (
                      <button
                        key={p.id}
                        type="button"
                        className={`agent-card ${isSel ? 'selected' : ''}`}
                        onClick={() => onSelectParticipant(p.id)}
                      >
                        <span className="agent-bar" style={{ background: color }} />
                        <div className="agent-card-body">
                          <div className="agent-card-top">
                            <span className="agent-short">
                              {AGENT_SHORT_NAMES[p.id] ?? p.name}
                            </span>
                            {p.llm && <span className="slot-llm">LLM</span>}
                            <span className={`agent-state-pill ${pill.cls}`}>
                              {pill.label}
                            </span>
                          </div>
                          {!isMaster && (
                            <div className="agent-bat-row">
                              <div className="agent-bat-track">
                                <div
                                  className="agent-bat-fill"
                                  style={{ width: `${bat}%`, background: batColor }}
                                />
                              </div>
                              <code className="agent-bat-pct" style={{ color: batColor }}>
                                {bat}%
                              </code>
                            </div>
                          )}
                          <div className="agent-last-action">
                            {lastActionByAgent[p.id] ?? p.description}
                          </div>
                        </div>
                      </button>
                    );
                  })}
                </div>

                {!selectedRunId && (
                  <div className="detail-card preview-card" style={{ marginTop: 10 }}>
                    <div className="detail-title">Visual Preview (No Active Run)</div>
                    <div className="preview-grid">
                      <button
                        type="button"
                        className={`btn ${previewMode === 'idle' ? 'primary' : ''}`}
                        onClick={() => onTriggerPreview('idle')}
                      >
                        Idle
                      </button>
                      <button
                        type="button"
                        className={`btn ${previewMode === 'simulate_round' ? 'primary' : ''}`}
                        onClick={() => onTriggerPreview('simulate_round')}
                      >
                        Simulate Round
                      </button>
                      <button
                        type="button"
                        className={`btn ${previewMode === 'victory' ? 'primary' : ''}`}
                        onClick={() => onTriggerPreview('victory')}
                      >
                        Victory
                      </button>
                      <button
                        type="button"
                        className={`btn ${previewMode === 'error' ? 'primary' : ''}`}
                        onClick={() => onTriggerPreview('error')}
                      >
                        Error
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            {activeTab === 'evidence' && (
              <div className="panel-section">
                <div className="kpi-grid-2x2">
                  <div className="kpi-card">
                    <span className="kpi-label">Status</span>
                    <code className="kpi-val">{String(opStatus)}</code>
                  </div>
                  <div className="kpi-card">
                    <span className="kpi-label">Compiles</span>
                    <code className="kpi-val">
                      {compiles === undefined || compiles === null
                        ? '—'
                        : compiles
                          ? 'Yes'
                          : 'No'}
                    </code>
                  </div>
                  <div className="kpi-card">
                    <span className="kpi-label">Rounds</span>
                    <code className="kpi-val">{rounds}</code>
                  </div>
                  <div className="kpi-card">
                    <span className="kpi-label">Counterexamples</span>
                    <code className="kpi-val">{cexCount}</code>
                  </div>
                </div>

                <div className="detail-card" style={{ marginTop: 10 }}>
                  <div className="gauge-header">
                    <span>Held-Out Agreement</span>
                    <code>{agreementPct !== undefined ? `${agreementPct}%` : 'Not evaluated'}</code>
                  </div>
                  <div className="gauge-track">
                    <div
                      className="gauge-fill"
                      style={{ width: `${Math.max(0, Math.min(100, agreementPct ?? 0))}%` }}
                    />
                  </div>
                  <div className="evidence-btn-row">
                    <button
                      type="button"
                      className="btn primary"
                      disabled={!selectedRunId || evaluating}
                      onClick={onEvaluate}
                    >
                      <Play size={13} />
                      <span>{evaluating ? 'Evaluating…' : 'Evaluate'}</span>
                    </button>
                    <button
                      type="button"
                      className="btn secondary"
                      disabled={!selectedRunId}
                      onClick={onOpenSummaryModal}
                    >
                      <Code2 size={13} />
                      <span>View Code</span>
                    </button>
                  </div>
                </div>

                {offlineJournalInfo && (
                  <div className="detail-card">
                    <div className="detail-title">Offline Journal</div>
                    <div className="kv-row">
                      <span>Events</span>
                      <code>{offlineJournalInfo.eventCount}</code>
                    </div>
                    <div className="kv-row">
                      <span>Complete</span>
                      <code>{String(offlineJournalInfo.complete ?? 'unknown')}</code>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </aside>
  );
}
