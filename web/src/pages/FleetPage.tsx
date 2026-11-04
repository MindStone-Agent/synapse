import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { ago, shownState, useFleet, type FleetCard, type FleetState, type StaleRules } from '../lib/fleet'
import {
  duration,
  elapsed,
  useAgentsMeta,
  useCallDetail,
  subagentTree,
  useMessageDetail,
  useTimeline,
  type AgentFilter,
  type AgentPanelMeta,
  type CallItem,
  type MessageItem,
  type SubagentNode,
  type TimelineItem,
} from '../lib/fleetActivity'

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

/** A session's name: its working directory, else (a reporter installed
 * mid-session never saw session.started) the agent and machine, else the
 * agent and a short id. */
function sessionLabel(c: FleetCard): string {
  if (c.cwd_name) return c.cwd_name
  if (c.machine) return `@${c.handle} on ${c.machine}`
  return `@${c.handle} · ${c.session_id.slice(0, 8)}`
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

function StatusHeader({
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
  const where = [c.machine, c.harness, c.cwd_name].filter(Boolean).join(' · ')
  return (
    <header className="flex flex-col gap-3" data-testid="fleet-card" data-session={c.session_id}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="truncate font-mono text-sm" style={{ color: 'var(--text-strong)' }}>
            @{c.handle}
            <span style={{ color: 'var(--muted)' }}> · {c.display_name}</span>
          </h2>
          <p className="truncate font-mono text-[11px]" style={{ color: 'var(--muted)' }}>
            {where || 'unknown machine'}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <DmLink handle={c.handle} dm={dm} />
          <StateChip state={state} />
        </div>
      </div>
      {state === 'needs_you' && (
        <p className="font-mono text-xs" style={{ color: 'var(--accent-text)' }}>
          {needsLabel(c)} · since {ago(c.waiting_since, now)}
        </p>
      )}
      {state === 'stale' && c.stored_state === 'needs_you' && (
        <p className="font-mono text-xs" style={{ color: 'var(--muted)' }}>
          no events for {Math.round(rules.needsYouStaleAfterMs / 3_600_000)}+ hours; was waiting on
          you since {ago(c.waiting_since, now)}
        </p>
      )}
      <div className="grid grid-cols-2 gap-x-6 gap-y-1 font-mono text-[11px] sm:grid-cols-4">
        <div className="col-span-2 sm:col-span-4">
          <ContextBar pct={c.context_pct} />
        </div>
        <span style={{ color: 'var(--muted)' }}>
          model <span style={{ color: 'var(--text-strong)' }}>{c.model ?? '—'}</span>
        </span>
        <span style={{ color: 'var(--muted)' }}>
          <span title="The session's total cost at API prices, as Claude Code reports it; not money spent on a subscription">
            API-equiv. cost
          </span>{' '}
          <span style={{ color: 'var(--text-strong)' }}>{money(c.cost_usd)}</span>
        </span>
        <span style={{ color: 'var(--muted)' }}>
          mode <span style={{ color: 'var(--text-strong)' }}>{c.permission_mode ?? '—'}</span>
        </span>
        <span style={{ color: 'var(--muted)' }}>
          seen <span style={{ color: 'var(--text-strong)' }}>{ago(c.last_event_at, now)}</span>
        </span>
      </div>
      {c.open_tasks.length > 0 && (
        <ul className="flex flex-col gap-0.5 font-mono text-[11px]" style={{ color: 'var(--text)' }}>
          {c.open_tasks.slice(-3).map((t) => (
            <li key={t.task_id} className="truncate">▸ {t.subject ?? t.task_id}</li>
          ))}
          {c.open_tasks.length > 3 && (
            <li style={{ color: 'var(--muted)' }}>+{c.open_tasks.length - 3} more tasks</li>
          )}
        </ul>
      )}
    </header>
  )
}

const pre: React.CSSProperties = {
  background: 'var(--bg)',
  border: '1px solid var(--border-soft)',
  borderRadius: 'var(--radius-input)',
  color: 'var(--text-strong)',
  maxHeight: '22rem',
  overflow: 'auto',
  whiteSpace: 'pre-wrap',
  wordBreak: 'break-word',
}

function CallBody({ item, via }: { item: CallItem; via: 'click' | 'follow' }) {
  const detail = useCallDetail(item.id, item.finished_at, true, via)
  if (detail.isLoading) return <p className="font-mono text-[11px]" style={{ color: 'var(--muted)' }}>loading…</p>
  if (detail.isError)
    return (
      <p className="font-mono text-[11px]" style={{ color: 'var(--error)' }}>
        {(detail.error as Error).message}
      </p>
    )
  const d = detail.data
  if (!d) return null
  return (
    <div className="flex flex-col gap-2" data-testid="call-detail">
      <p className="font-mono text-[10px] uppercase tracking-[0.16em]" style={{ color: 'var(--muted)' }}>
        input{d.input_truncated ? ' · truncated' : ''}
      </p>
      <pre className="p-2 font-mono text-[11px]" style={pre}>{d.input ?? '—'}</pre>
      {d.error && (
        <>
          <p className="font-mono text-[10px] uppercase tracking-[0.16em]" style={{ color: 'var(--error)' }}>
            failure
          </p>
          <pre className="p-2 font-mono text-[11px]" style={{ ...pre, color: 'var(--error)' }}>{d.error}</pre>
        </>
      )}
      <p className="font-mono text-[10px] uppercase tracking-[0.16em]" style={{ color: 'var(--muted)' }}>
        output{d.output_truncated ? ' · truncated' : ''}
      </p>
      <pre className="p-2 font-mono text-[11px]" style={pre}>
        {d.output ?? (d.status === 'running' ? 'still running…' : '—')}
      </pre>
    </div>
  )
}

function MessageBody({ item }: { item: MessageItem }) {
  const detail = useMessageDetail(item.id, true)
  if (detail.isError)
    return (
      <p className="font-mono text-[11px]" style={{ color: 'var(--error)' }}>
        {(detail.error as Error).message}
      </p>
    )
  return (
    <pre className="p-2 font-mono text-[11px]" style={pre}>
      {detail.data?.text ?? 'loading…'}
    </pre>
  )
}

/** A per-second clock for a running call, so its elapsed time moves. */
function useSecondTick(active: boolean): number {
  const [t, setT] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const id = setInterval(() => setT(Date.now()), 1000)
    return () => clearInterval(id)
  }, [active])
  return t
}

function StatusBadge({ item, skew }: { item: CallItem; skew: number }) {
  const tick = useSecondTick(item.status === 'running')
  if (item.status === 'running')
    return (
      <span className="font-mono text-[10px]" style={{ color: 'var(--accent-text)' }}>
        <span className="fleet-spin" aria-hidden>◐</span> {elapsed(item.started_at, tick + skew)}
      </span>
    )
  return (
    <span
      className="font-mono text-[10px]"
      style={{ color: item.status === 'ok' ? 'var(--success)' : 'var(--error)' }}
    >
      {item.status === 'ok' ? '✓' : '✗'} {duration(item.duration_ms)}
    </span>
  )
}

function TimelineRow({
  item,
  open,
  followed,
  onToggle,
  now,
  skew,
  who,
  showWho,
}: {
  item: TimelineItem
  open: boolean
  followed: boolean
  onToggle: () => void
  now: number
  skew: number
  who: string
  showWho: boolean
}) {
  const canOpen = item.kind === 'call' || item.long
  return (
    <li
      className="flex flex-col gap-2 px-3 py-2"
      style={{ borderTop: '1px solid var(--border-soft)' }}
      data-testid="timeline-row"
      data-kind={item.kind}
    >
      <button
        type="button"
        onClick={canOpen ? onToggle : undefined}
        aria-expanded={canOpen ? open : undefined}
        className="flex w-full min-w-0 items-baseline gap-3 text-left"
        style={{ cursor: canOpen ? 'pointer' : 'default' }}
      >
        <span className="w-14 shrink-0 font-mono text-[10px]" style={{ color: 'var(--muted)' }}>
          {ago(item.at, now).replace(' ago', '')}
        </span>
        {item.kind === 'call' ? (
          <>
            {showWho && (
              <span className="hidden shrink-0 font-mono text-[10px] sm:inline" style={{ color: 'var(--muted)' }}>
                {who}
              </span>
            )}
            <span className="shrink-0 font-mono text-[11px]" style={{ color: 'var(--accent-text)' }}>
              {item.tool_name ?? 'tool'}
            </span>
            <span className="min-w-0 flex-1 truncate font-mono text-[11px]" style={{ color: 'var(--text-strong)' }}>
              {item.input_head ?? ''}
            </span>
            {item.error_line && item.status === 'error' && (
              <span className="hidden max-w-[12rem] truncate font-mono text-[10px] md:inline" style={{ color: 'var(--error)' }}>
                {item.error_line}
              </span>
            )}
            <StatusBadge item={item} skew={skew} />
          </>
        ) : (
          <span className="min-w-0 flex-1 font-mono text-[11px]" style={{ color: 'var(--text)' }}>
            <span style={{ color: 'var(--muted)' }}>{who} says </span>
            {open ? '' : item.text_head}
          </span>
        )}
      </button>
      {open && item.kind === 'call' && <CallBody item={item} via={followed ? 'follow' : 'click'} />}
      {open && item.kind === 'message' && <MessageBody item={item} />}
    </li>
  )
}

function Activity({
  card,
  subagents,
  now,
  skew,
}: {
  card: FleetCard
  subagents: SubagentNode[]
  now: number
  skew: number
}) {
  const [filter, setFilter] = useState<AgentFilter>('all')
  const [follow, setFollow] = useState(true)
  const [opened, setOpened] = useState<Set<string>>(() => new Set())
  const timeline = useTimeline(card.handle, card.session_id, card.id, filter, true)
  const items = timeline.data ?? []
  // Follow mode keeps the newest call open, so you watch it run and finish,
  // and scrolls the list back to the newest entry when one arrives.
  const followId = follow ? items.find((i) => i.kind === 'call')?.id : undefined
  const listRef = useRef<HTMLUListElement>(null)
  const newest = items[0]?.id
  useEffect(() => {
    if (follow && listRef.current) listRef.current.scrollTop = 0
  }, [follow, newest])
  const names = new Map(subagents.map((s) => [s.agent_id, s.agent_type ?? 'subagent']))
  const toggle = (id: string) =>
    setOpened((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })

  const node = (
    key: AgentFilter,
    label: string,
    sub: string | null,
    running: boolean | null,
    depth = 0,
  ) => (
    <li key={key} style={{ paddingLeft: depth ? `${Math.min(depth, 6) * 0.75}rem` : undefined }}>
      <button
        type="button"
        onClick={() => setFilter(key)}
        aria-pressed={filter === key}
        className="flex w-full min-w-0 flex-col rounded-md px-2 py-1 text-left"
        style={{
          background: filter === key ? 'var(--accent-soft)' : 'transparent',
          borderLeft: depth ? '1px solid var(--border-soft)' : undefined,
        }}
      >
        <span className="flex items-center gap-2 font-mono text-[11px]" style={{ color: 'var(--text-strong)' }}>
          {running !== null && (
            <span
              className="h-1.5 w-1.5 shrink-0 rounded-full"
              style={{ background: running ? 'var(--success)' : 'var(--muted)' }}
              aria-label={running ? 'running' : 'stopped'}
            />
          )}
          <span className="truncate">{label}</span>
        </span>
        {sub && (
          <span className="truncate font-mono text-[10px]" style={{ color: 'var(--muted)' }}>{sub}</span>
        )}
      </button>
    </li>
  )

  return (
    <div className="flex flex-col gap-3 md:flex-row">
      <nav className="shrink-0 md:w-56" aria-label="Agents in this session" data-testid="agent-tree">
        <ul className="flex flex-col gap-0.5">
          {node('all', 'everything', null, null)}
          {node('main', `@${card.handle}`, 'main agent', null)}
          {subagentTree(subagents).map(({ sub: s, depth }) =>
            node(s.agent_id, s.agent_type ?? 'subagent', s.description, s.running, depth + 1),
          )}
        </ul>
      </nav>
      <div
        className="min-w-0 flex-1"
        style={{ border: '1px solid var(--border-soft)', borderRadius: 'var(--radius-card)' }}
      >
        <div className="flex items-center justify-between gap-3 px-3 py-2">
          <p className="font-mono text-[10px] uppercase tracking-[0.2em]" style={{ color: 'var(--muted)' }}>
            Activity · newest first
          </p>
          <label className="flex items-center gap-2 font-mono text-[11px]" style={{ color: 'var(--text)' }}>
            <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} />
            follow
          </label>
        </div>
        {timeline.isLoading && (
          <p className="px-3 pb-3 font-mono text-[11px]" style={{ color: 'var(--muted)' }}>loading…</p>
        )}
        {timeline.data && items.length === 0 && (
          <p className="px-3 pb-3 font-mono text-[11px]" style={{ color: 'var(--muted)' }}>
            Nothing yet. Calls and replies show here as they happen.
          </p>
        )}
        <ul ref={listRef} className="flex max-h-[32rem] flex-col overflow-y-auto" data-testid="timeline">
          {items.map((item) => (
            <TimelineRow
              key={item.id}
              item={item}
              now={now}
              skew={skew}
              followed={item.id === followId}
              open={opened.has(item.id) || item.id === followId}
              onToggle={() => {
                // Closing the row follow opened turns follow off and closes it.
                if (item.id === followId) setFollow(false)
                else toggle(item.id)
              }}
              who={item.agent_id ? (names.get(item.agent_id) ?? 'subagent') : `@${card.handle}`}
              showWho={filter === 'all'}
            />
          ))}
        </ul>
      </div>
    </div>
  )
}

function AgentPanel({
  cards,
  meta,
  activity,
  now,
  skew,
  rules,
  dm,
}: {
  cards: FleetCard[]
  meta: AgentPanelMeta | undefined
  activity: boolean
  now: number
  skew: number
  rules: StaleRules
  dm: string | undefined
}) {
  // The agent's current session: the newest live one, else the newest.
  const live = cards.filter((c) => !['ended', 'stale'].includes(shownState(c, now, rules)))
  const current = live[0] ?? cards[0]
  const previous = cards.filter((c) => c.id !== current.id)
  // A viewer can look back at a previous session's activity in this panel.
  const [viewing, setViewing] = useState<string | null>(null)
  const shown = previous.find((c) => c.id === viewing) ?? current
  const subagents =
    meta && meta.current.session_id === shown.session_id ? (meta.subagents ?? []) : []
  return (
    <article
      className="flex min-w-0 flex-col gap-4 p-4"
      style={{
        background: 'var(--bg-card)',
        border: `1px solid ${shownState(current, now, rules) === 'needs_you' ? 'var(--accent)' : 'var(--border-soft)'}`,
        borderRadius: 'var(--radius-card)',
      }}
      data-testid="agent-panel"
      data-handle={current.handle}
    >
      <StatusHeader c={current} now={now} dm={dm} rules={rules} />
      {activity ? (
        <>
          {shown.id !== current.id && (
            <p className="flex flex-wrap items-baseline gap-2 font-mono text-[11px]" style={{ color: 'var(--accent-text)' }}>
              showing a previous session ({sessionLabel(shown)})
              <button type="button" className="underline" onClick={() => setViewing(null)}>
                back to current
              </button>
            </p>
          )}
          <Activity key={shown.id} card={shown} subagents={subagents} now={now} skew={skew} />
        </>
      ) : (
        <p className="font-mono text-[11px]" style={{ color: 'var(--muted)' }}>
          Tool calls and replies are visible to fleet viewers only.
        </p>
      )}
      {previous.length > 0 && (
        <details>
          <summary className="cursor-pointer font-mono text-[11px]" style={{ color: 'var(--muted)' }}>
            previous sessions · {previous.length}
          </summary>
          <ul className="mt-2 flex flex-col gap-1">
            {previous.map((c) => (
              <li key={c.id} className="flex flex-wrap items-baseline gap-x-3 font-mono text-[11px]">
                <StateChip state={shownState(c, now, rules)} />
                <span style={{ color: 'var(--text-strong)' }}>{sessionLabel(c)}</span>
                <span style={{ color: 'var(--muted)' }}>{c.machine ?? ''} · last seen {ago(c.last_event_at, now)}</span>
                {activity && (
                  <button
                    type="button"
                    className="underline"
                    style={{ color: 'var(--accent-text)' }}
                    onClick={() => setViewing(c.id)}
                  >
                    view activity
                  </button>
                )}
              </li>
            ))}
          </ul>
        </details>
      )}
    </article>
  )
}

export function FleetPage() {
  // Ended sessions are loaded too: they're each panel's "previous sessions".
  const { board, waiting, live, now, rules, skew } = useFleet(true)
  const agentsMeta = useAgentsMeta()
  const sessions = board.data?.sessions ?? []
  const dms = board.data?.dm_slugs ?? {}
  const activity = agentsMeta.data?.activity ?? false
  const metaByHandle = new Map((agentsMeta.data?.agents ?? []).map((a) => [a.handle, a]))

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
        {agentsMeta.data?.activity_note && (
          <p className="font-mono text-xs" style={{ color: 'var(--muted)' }} data-testid="activity-note">
            {agentsMeta.data.activity_note}
          </p>
        )}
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

      {handles.map((handle) => (
        <AgentPanel
          key={handle}
          cards={groups.get(handle) ?? []}
          meta={metaByHandle.get(handle)}
          activity={activity}
          now={now}
          skew={skew}
          rules={rules}
          dm={dms[handle]}
        />
      ))}
    </section>
  )
}
