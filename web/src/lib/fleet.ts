/* Fleet board (synapse#31, Phase 0): read-only status of every reporting
 * agent session. REST for the initial load and a safety-net poll; the
 * humans-only /v1/fleet/ws socket pushes card updates in between. */

import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query'
import { api } from './api'
import { parseTimestamp } from './format'
import { applyActivityFrame, dropActivity, type ActivityFrame, type AgentsMeta } from './fleetActivity'
import { useSocket, type StreamStatus } from './realtime'

export type FleetState = 'working' | 'idle' | 'needs_you' | 'ended' | 'stale'

export interface FleetTask {
  task_id: string
  subject: string | null
}

export interface FleetCard {
  id: string
  handle: string
  display_name: string
  session_id: string
  machine: string | null
  harness: string | null
  cwd_name: string | null
  model: string | null
  state: FleetState
  stored_state: Exclude<FleetState, 'stale'>
  waiting_since: string | null
  needs_kind: string | null
  needs_tool: string | null
  context_pct: number | null
  cost_usd: number | null
  rate_5h_pct: number | null
  permission_mode: string | null
  last_tool: string | null
  subagents_open: number
  open_tasks: FleetTask[]
  started_at: string | null
  last_event_at: string | null
}

export interface FleetBoard {
  sessions: FleetCard[]
  dm_slugs: Record<string, string>
  now: string
  stale_after_s: number
  needs_you_stale_after_s: number
}

const POLL_MS = 30_000
const STALE_AFTER_MS = 15 * 60 * 1000
// A wait at a prompt sends nothing, so needs_you has a longer fuse (#31).
const NEEDS_YOU_STALE_AFTER_MS = 4 * 60 * 60 * 1000

export interface StaleRules {
  staleAfterMs: number
  needsYouStaleAfterMs: number
}
const DEFAULT_RULES: StaleRules = {
  staleAfterMs: STALE_AFTER_MS,
  needsYouStaleAfterMs: NEEDS_YOU_STALE_AFTER_MS,
}

function ms(iso: string | null): number {
  return iso ? parseTimestamp(iso).getTime() : 0
}

/** The state to show now: a card goes stale client-side too, so the board
 * doesn't wait for the next poll to notice a silent session. `now` is server
 * time (see useFleet), so a viewer's wrong clock doesn't move the line. */
export function shownState(c: FleetCard, now: number, rules: StaleRules = DEFAULT_RULES): FleetState {
  if (c.stored_state === 'ended') return 'ended'
  const fuse = c.stored_state === 'needs_you' ? rules.needsYouStaleAfterMs : rules.staleAfterMs
  return now - ms(c.last_event_at) > fuse ? 'stale' : c.stored_state
}

const newestFirst = (a: FleetCard, b: FleetCard) => ms(b.last_event_at) - ms(a.last_event_at)

/** A socket update, remembered with when it arrived (this browser's clock). */
interface Seen {
  card: FleetCard
  removed: boolean
  at: number
}

/** A poll that left before a socket update and lands after it must not undo
 * it: replay every socket update that arrived after the poll was sent, on top
 * of the poll's answer. That covers a card it changed, one it added, and one
 * it took off the board. */
function replaySince(fresh: FleetCard[], seen: Map<string, Seen>, sentAt: number): FleetCard[] {
  const byId = new Map(fresh.map((c) => [c.id, c]))
  for (const [id, s] of seen) {
    if (s.at < sentAt) continue
    const polled = byId.get(id)
    // The poll may already hold a newer copy than this socket update.
    if (polled && ms(polled.last_event_at) > ms(s.card.last_event_at)) continue
    if (s.removed) byId.delete(id)
    else byId.set(id, s.card)
  }
  return [...byId.values()].sort(newestFirst)
}

interface FleetSessionEvent {
  type: 'fleet.session'
  session: FleetCard
}

type FleetStreamEvent =
  | FleetSessionEvent
  | ActivityFrame
  | { type: 'hello'; channel: string; activity?: boolean }

export function useFleet(includeEnded: boolean): {
  board: UseQueryResult<FleetBoard>
  /** The Needs-you strip, from /v1/fleet/needs-you (its own per-agent cap and
   * oldest-first order), kept current by the same socket. */
  waiting: FleetCard[]
  live: StreamStatus
  now: number
  rules: StaleRules
  /** Server clock minus this browser's clock, in ms. */
  skew: number
} {
  const qc = useQueryClient()
  const key = ['fleet', includeEnded ? 'with-ended' : 'live'] as const
  const [skew, setSkew] = useState(0) // server clock minus this browser's clock
  const seen = useRef(new Map<string, Seen>())
  const board = useQuery({
    queryKey: key,
    queryFn: async ({ signal }) => {
      const sentAt = Date.now()
      const fresh = await api<FleetBoard>(
        `/v1/fleet/sessions${includeEnded ? '?include=ended' : ''}`,
        { signal },
      )
      setSkew(ms(fresh.now) - Date.now())
      // Forget socket updates the next poll can't race with.
      for (const [id, s] of seen.current) if (s.at < sentAt - 60_000) seen.current.delete(id)
      return { ...fresh, sessions: replaySince(fresh.sessions, seen.current, sentAt) }
    },
    refetchInterval: POLL_MS,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  })

  const onEvent = useCallback(
    (ev: FleetStreamEvent) => {
      if (ev.type === 'hello') {
        if (!ev.activity) dropActivity(qc)
        return
      }
      if (ev.type === 'fleet.call' || ev.type === 'fleet.message' || ev.type === 'fleet.subagent') {
        applyActivityFrame(qc, ev)
        return
      }
      if (ev.type !== 'fleet.session') return
      const incoming = ev.session
      const removed = incoming.stored_state === 'ended' && !includeEnded
      seen.current.set(incoming.id, { card: incoming, removed, at: Date.now() })
      qc.setQueryData<FleetCard[]>(['fleet', 'needs-you'], (prev) => {
        if (!prev) return prev
        const rest = prev.filter((s) => s.id !== incoming.id)
        return incoming.stored_state === 'needs_you' ? [...rest, incoming] : rest
      })
      qc.setQueryData<FleetBoard>(key, (prev) => {
        if (!prev) return prev
        const rest = prev.sessions.filter((s) => s.id !== incoming.id)
        if (removed) return { ...prev, sessions: rest }
        return { ...prev, sessions: [incoming, ...rest].sort(newestFirst) }
      })
      // A session the panels don't know yet (a /clear or a restart): reload them.
      const meta = qc.getQueryData<AgentsMeta>(['fleet', 'agents'])
      if (meta && !meta.agents.some((a) => a.current.id === incoming.id)) {
        void qc.invalidateQueries({ queryKey: ['fleet', 'agents'] })
      }
    },
    // key is derived from includeEnded
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [qc, includeEnded],
  )
  const live = useSocket<FleetStreamEvent>('/v1/fleet/ws', { onEvent })
  // A final close (1008: the session ended) or giving up: nothing confirms
  // activity access any more, so what was fetched under it goes.
  useEffect(() => {
    if (live === 'closed') dropActivity(qc)
  }, [live, qc])

  const needsYou = useQuery({
    queryKey: ['fleet', 'needs-you'] as const,
    queryFn: async ({ signal }) => {
      const sentAt = Date.now()
      const fresh = await api<{ sessions: FleetCard[] }>('/v1/fleet/needs-you', { signal })
      const replayed = replaySince(fresh.sessions, seen.current, sentAt)
      return replayed.filter((c) => c.stored_state === 'needs_you')
    },
    refetchInterval: POLL_MS,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  })

  // Tick so "last seen" and stale states move without new data.
  const [tick, setTick] = useState(() => Date.now())
  useEffect(() => {
    const t = setInterval(() => setTick(Date.now()), 15_000)
    return () => clearInterval(t)
  }, [])

  const rules: StaleRules = {
    staleAfterMs: (board.data?.stale_after_s ?? STALE_AFTER_MS / 1000) * 1000,
    needsYouStaleAfterMs:
      (board.data?.needs_you_stale_after_s ?? NEEDS_YOU_STALE_AFTER_MS / 1000) * 1000,
  }
  const now = tick + skew
  const waiting = (needsYou.data ?? [])
    .filter((c) => shownState(c, now, rules) === 'needs_you')
    .sort((a, b) => ms(a.waiting_since) - ms(b.waiting_since))
  return { board, waiting, live, now, rules, skew }
}

export function ago(iso: string | null, now: number): string {
  if (!iso) return '—'
  const s = Math.max(0, Math.round((now - parseTimestamp(iso).getTime()) / 1000))
  if (s < 60) return `${s}s ago`
  const m = Math.round(s / 60)
  if (m < 60) return `${m}m ago`
  const h = Math.round(m / 60)
  return h < 48 ? `${h}h ago` : `${Math.round(h / 24)}d ago`
}
