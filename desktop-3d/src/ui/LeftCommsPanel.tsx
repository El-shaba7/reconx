import { ChevronLeft, ChevronRight, Copy, Trash2 } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { PERFORMATIVE_COLORS, PERFORMATIVE_LABELS } from '../state/aclMapper';
import type { CommsFeedItem } from '../types/arena';

interface LeftCommsPanelProps {
  messages: CommsFeedItem[];
}

export function LeftCommsPanel({ messages }: LeftCommsPanelProps) {
  const [collapsed, setCollapsed] = useState(false);
  const [clearedOffset, setClearedOffset] = useState(0);
  const [copied, setCopied] = useState(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (messages.length < clearedOffset) {
      setClearedOffset(0);
    }
  }, [clearedOffset, messages.length]);

  const visibleMessages = messages.slice(clearedOffset);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [visibleMessages.length]);

  const formatLine = (m: CommsFeedItem): string => {
    const rnd = m.round !== null ? `[R${m.round}]` : '[R-]';
    return `${rnd} ${m.sender} -> ${m.receiver} ${PERFORMATIVE_LABELS[m.performative]} ${m.text}`;
  };

  const handleCopy = () => {
    const text = visibleMessages.map(formatLine).join('\n');
    if (!text) return;
    void navigator.clipboard?.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    });
  };

  return (
    <aside className={`hud-left-panel terminal-panel ${collapsed ? 'collapsed' : ''}`}>
      {!collapsed && (
        <div className="terminal-content">
          <div className="terminal-header">
            <div className="terminal-dots" aria-hidden="true">
              <span className="dot red" />
              <span className="dot yellow" />
              <span className="dot green" />
            </div>
            <span
              className="terminal-title"
              title="Projected from backend reconx-event-v1 execution events (reconx-acl-v1)"
            >
              fipa-acl.log
            </span>
            <div className="terminal-actions">
              <button
                type="button"
                className="term-btn"
                onClick={handleCopy}
                title={copied ? 'Copied!' : 'Copy log'}
                disabled={visibleMessages.length === 0}
              >
                <Copy size={11} />
              </button>
              <button
                type="button"
                className="term-btn"
                onClick={() => setClearedOffset(messages.length)}
                title="Clear terminal view"
                disabled={visibleMessages.length === 0}
              >
                <Trash2 size={11} />
              </button>
            </div>
          </div>

          <div ref={scrollRef} className="terminal-body">
            {visibleMessages.length === 0 ? (
              <div className="terminal-empty">
                <span className="term-prompt">$</span> awaiting reconx-acl-v1 traffic…
              </div>
            ) : (
              visibleMessages.map((m) => (
                <div
                  key={m.id}
                  className="terminal-line"
                  title={
                    m.isPreview
                      ? 'FRONTEND_SYNTHETIC (visual preview)'
                      : 'BACKEND_EVENT_PROJECTION (reconx-acl-v1)'
                  }
                >
                  <span className="term-round">[{m.round !== null ? `R${m.round}` : 'R-'}]</span>{' '}
                  <span className="term-route">
                    {m.sender} -&gt; {m.receiver}
                  </span>{' '}
                  <span
                    className={`term-perf ${m.performative}`}
                    style={{ color: PERFORMATIVE_COLORS[m.performative] }}
                  >
                    {PERFORMATIVE_LABELS[m.performative]}
                  </span>{' '}
                  {m.isPreview && <span className="term-preview">[PREVIEW]</span>}{' '}
                  <span className="term-msg">{m.text}</span>
                </div>
              ))
            )}
          </div>
        </div>
      )}

      <button
        type="button"
        className="left-collapse-toggle"
        onClick={() => setCollapsed((c) => !c)}
        title={collapsed ? 'Expand fipa-acl.log' : 'Collapse fipa-acl.log'}
      >
        {collapsed ? <ChevronRight size={15} /> : <ChevronLeft size={15} />}
      </button>
    </aside>
  );
}
