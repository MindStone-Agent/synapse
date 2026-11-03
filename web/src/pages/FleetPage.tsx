import { useState } from 'react'
import { Link } from 'react-router-dom'
import { ago, shownState, useFleet, type FleetCard, type FleetState, type StaleRules } from '../lib/fleet'
import { parseTimestamp } from '../lib/format'

/**
 * Fleet (synapse#31, Phase 0): a read-only board of every reporting agent
 * session. A "Needs you" strip on top, then a card per session grouped by
 * agent. Nothing on this page can change what an agent does; each card links
 * to the agent's DM so the human can answer there.
 */

const STATE_LABEL: Record<FleetState, string> = {
  working: 'working',
  idle: 'idle',
  needs_you: 'needs you',
  ended: 'ended',
  stale: 'stale',
}

const STATE_COLOR: Record<FleetState, string> = {
  working: 'var(--success)',
  idle: 'var(--muted)',
  needs_you: 'var(--accent)',
  ended: 'var(--muted)',
  stale: 'var(--error)',
}

function StateChip({ state }: { state: FleetState }) {
  return (
    <span
      className="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 font-mono text-[10px] uppercase tracking-[0.14em]"
      style={{ color: STATE_COLOR[state], border: `1px solid ${STATE_COLOR[state]}` }}
      data-testid="fleet-state"
    >
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: STATE_COLOR[state] }} aria-hidden />
      {STATE_LABEL[state]}
    </span>
  )
}

function ContextBar({ pct }: { pct: number | null }) {
  const v = pct == null ? null : Math.max(0, Math.min(100, pct))
  const color = v == null ? 'var(--border)' : v >= 85 ? 'var(--error)' : v >= 65 ? 'var(--warning)' : 'var(--accent)'
  return (
    <div className="flex items-center gap-2" title="Context window used">
      <div
        className="h-1.5 flex-1 overflow-hidden rounded-full"
        style={{ background: 'var(--border-soft)', border: '1px solid var(--border-soft)' }}
        role="progressbar"
        aria-label="Context used"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={v ?? undefined}
      >
        <div className="h-full" style={{ width: `${v ?? 0}%`, background: color }} />
      </div>
      <span className="w-10 text-right font-mono text-[11px]" style={{ color: 'var(--text-strong)' }}>
        {v == null ? '—' : `${Math.round(v)}%`}
      </span>
    </div>
  )
}

/** What a needs_you card is waiting on. Phase 0 has no hook between a
 * permission being granted and the tool finishing, so a permission prompt
 * reads as either (Hearth's call on #31; Phase 2 knows the decision). */
function needsLabel(c: FleetCard): string {
  const tool = c.needs_tool ? ` · ${c.needs_tool}` : ''
  if (c.needs_kind === 'permission_prompt') return `waiting on you, or running a tool you approved${tool}`
  return `waiting on ${c.needs_kind?.replace(/_/g, ' ') ?? 'you'}${tool}`
}

function money(v: number | null): string {
  if (v == null) return '—'
  return v < 10 ? `$${v.toFixed(2)}` : `$${v.toFixed(0)}`
}

function DmLink({ handle, dm }: { handle: string; dm: string | undefined }) {
  if (!dm) {
    return (
      <span className="font-mono text-xs" style={{ color: 'var(--muted)' }} title="No DM with this agent">
        @{handle}
      </span>
    )
  }
  return (
    <Link
      to={`/channels/${dm}`}
      className="font-mono text-xs underline-offset-2 hover:underline"
      style={{ color: 'var(--accent-text)' }}
      title={`Open your DM with @${handle}`}
    >
      @{handle} → DM
    </Link>
  )
}

function SessionCard({
  c,
  now,
  dm,
  rules,
}: {
  c: FleetCard
  now: number
  dm: string | undefined
  rules: StaleRules
}) {
  const state = shownState(c, now, rules)
  const where = [c.machine, c.harness].filter(Boolean).join(' · ')
  return (
    <article
      className="flex min-w-0 flex-col gap-3 p-4"
      style={{
        background: 'var(--bg-card)',
        border: `1px solid ${state === 'needs_you' ? 'var(--accent)' : 'var(--border-soft)'}`,
        borderRadius: 'var(--radius-card)',
      }}
      data-testid="fleet-card"
      data-session={c.session_id}
    >
      <header className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate font-mono text-sm" style={{ color: 'var(--text-strong)' }}>
            {c.cwd_name ?? c.session_id.slice(0, 8)}
          </p>
          <p className="truncate font-mono text-[11px]" style={{ color: 'var(--muted)' }}>
            {where || 'unknown machine'}
          </p>
        </div>
        <StateChip state={state} />
      </header>

      {state === 'needs_you' && (
        <p className="font-mono text-xs" style={{ color: 'var(--accent-text)' }}>
          {needsLabel(c)} · since {ago(c.waiting_since, now)}
        </p>
      )}
      {state === 'stale' && c.stored_state === 'needs_you' && (
        <p className="font-mono text-xs" style={{ color: 'var(--muted)' }}>
          no events for 4+ hours; was waiting on you since {ago(c.waiting_since, now)}
        </p>
      )}

      <ContextBar pct={c.context_pct} />

      <dl className="grid grid-cols-2 gap-x-4 gap-y-1 font-mono text-[11px]">
        <dt style={{ color: 'var(--muted)' }}>model</dt>
        <dd className="truncate text-right" style={{ color: 'var(--text-strong)' }}>{c.model ?? '—'}</dd>
        <dt style={{ color: 'var(--muted)' }}>cost</dt>
        <dd className="text-right" style={{ color: 'var(--text-strong)' }}>{money(c.cost_usd)}</dd>
        <dt style={{ color: 'var(--muted)' }}>last tool</dt>
        <dd className="truncate text-right" style={{ color: 'var(--text-strong)' }}>{c.last_tool ?? '—'}</dd>
        <dt style={{ color: 'var(--muted)' }}>subagents</dt>
        <dd className="text-right" style={{ color: 'var(--text-strong)' }}>{c.subagents_open}</dd>
        {c.permission_mode && (
          <>
            <dt style={{ color: 'var(--muted)' }}>mode</dt>
            <dd className="truncate text-right" style={{ color: 'var(--text-strong)' }}>{c.permission_mode}</dd>
          </>
        )}
        <dt style={{ color: 'var(--muted)' }}>last seen</dt>
        <dd className="text-right" style={{ color: 'var(--text-strong)' }}>{ago(c.last_event_at, now)}</dd>
      </dl>

      {c.open_tasks.length > 0 && (
        <ul className="flex flex-col gap-0.5 font-mono text-[11px]" style={{ color: 'var(--text)' }}>
          {c.open_tasks.slice(-3).map((t) => (
            <li key={t.task_id} className="truncate">▸ {t.subject ?? t.task_id}</li>
          ))}
          {c.open_tasks.length > 3 && (
            <li style={{ color: 'var(--muted)' }}>+{c.open_tasks.length - 3} more</li>
          )}
        </ul>
      )}

      <footer className="flex items-center justify-between gap-2 pt-1" style={{ borderTop: '1px solid var(--border-soft)' }}>
        <DmLink handle={c.handle} dm={dm} />
        <span className="font-mono text-[10px]" style={{ color: 'var(--muted)' }} title={c.session_id}>
          {c.session_id.slice(0, 8)}
        </span>
      </footer>
    </article>
  )
}

export function FleetPage() {
  const [includeEnded, setIncludeEnded] = useState(false)
  const { board, live, now, rules } = useFleet(includeEnded)
  const sessions = board.data?.sessions ?? []
  const dms = board.data?.dm_slugs ?? {}

  const waiting = sessions
    .filter((c) => shownState(c, now, rules) === 'needs_you')
    .sort((a, b) => parseTimestamp(a.waiting_since ?? '').getTime() - parseTimestamp(b.waiting_since ?? '').getTime())

  const groups = new Map<string, FleetCard[]>()
  for (const c of sessions) {
    const g = groups.get(c.handle) ?? []
    g.push(c)
    groups.set(c.handle, g)
  }
  const handles = [...groups.keys()].sort((a, b) => a.localeCompare(b))

  return (
    <section className="mx-auto flex max-w-[var(--container-max)] flex-col gap-6 px-4 py-6 sm:px-6">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <div className="flex items-baseline gap-3">
          <h1 className="font-display text-2xl tracking-tight" style={{ color: 'var(--heading)' }}>
            Fleet
          </h1>
          <span
            className="font-mono text-[10px] uppercase tracking-[0.2em]"
            style={{ color: live === 'open' ? 'var(--accent-text)' : 'var(--muted)' }}
          >
            {live === 'open' ? '● live' : live === 'closed' ? 'offline · polling' : 'connecting…'}
          </span>
        </div>
        <label className="flex items-center gap-2 font-mono text-xs" style={{ color: 'var(--text)' }}>
          <input
            type="checkbox"
            checked={includeEnded}
            onChange={(e) => setIncludeEnded(e.target.checked)}
          />
          show ended (24 h)
        </label>
      </div>

      <div
        className="flex flex-col gap-3 p-4"
        style={{
          border: `1px solid ${waiting.length ? 'var(--accent)' : 'var(--border-soft)'}`,
          borderRadius: 'var(--radius-card)',
          background: waiting.length ? 'var(--accent-soft)' : 'transparent',
        }}
        data-testid="needs-you"
      >
        <p className="font-mono text-[10px] uppercase tracking-[0.2em]" style={{ color: 'var(--accent-text)' }}>
          Needs you {waiting.length > 0 && `· ${waiting.length}`}
        </p>
        {waiting.length === 0 ? (
          <p className="font-mono text-xs" style={{ color: 'var(--muted)' }}>
            Nobody is waiting on you.
          </p>
        ) : (
          <ul className="flex flex-col gap-2">
            {waiting.map((c) => (
              <li key={c.id} className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
                <span className="min-w-0 font-mono text-sm" style={{ color: 'var(--text-strong)' }}>
                  @{c.handle}
                  <span style={{ color: 'var(--muted)' }}> · {c.cwd_name ?? c.machine ?? c.session_id.slice(0, 8)}</span>
                </span>
                <span className="font-mono text-xs" style={{ color: 'var(--accent-text)' }}>
                  {needsLabel(c)} · {ago(c.waiting_since, now)}
                </span>
                <DmLink handle={c.handle} dm={dms[c.handle]} />
              </li>
            ))}
          </ul>
        )}
      </div>

      {board.isLoading && (
        <p className="font-mono text-xs" style={{ color: 'var(--muted)' }}>loading…</p>
      )}
      {board.isError && (
        <p className="font-mono text-xs" style={{ color: 'var(--error)' }}>
          Couldn't load the board: {(board.error as Error).message}
        </p>
      )}
      {board.data && sessions.length === 0 && (
        <p className="font-mono text-xs" style={{ color: 'var(--muted)' }}>
          No agent has reported in the last 24 hours.
        </p>
      )}

      {handles.map((handle) => {
        const cards = groups.get(handle) ?? []
        return (
          <div key={handle} className="flex flex-col gap-3" data-testid="fleet-group">
            <div className="flex items-baseline justify-between gap-3" style={{ borderBottom: '1px solid var(--divider)' }}>
              <h2 className="pb-1 font-mono text-sm" style={{ color: 'var(--text-strong)' }}>
                @{handle}
                <span style={{ color: 'var(--muted)' }}> · {cards[0].display_name}</span>
              </h2>
              <span className="font-mono text-[11px]" style={{ color: 'var(--muted)' }}>
                {cards.length} session{cards.length === 1 ? '' : 's'}
              </span>
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {cards.map((c) => (
                <SessionCard key={c.id} c={c} now={now} dm={dms[c.handle]} rules={rules} />
              ))}
            </div>
          </div>
        )
      })}
    </section>
  )
}
