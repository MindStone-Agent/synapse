/* Fleet board (synapse#31, Phase 0): read-only status of every reporting
 * agent session. REST for the initial load and a safety-net poll; the
 * humans-only /v1/fleet/ws socket pushes card updates in between. */

import { useCallback, useEffect, useState } from 'react'
import { useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query'
import { api } from './api'
import { parseTimestamp } from './format'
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
}

const POLL_MS = 30_000
const STALE_AFTER_MS = 15 * 60 * 1000

function ms(iso: string | null): number {
  return iso ? parseTimestamp(iso).getTime() : 0
}

/** The state to show now: a card goes stale client-side too, so the board
 * doesn't wait for the next poll to notice a silent session. `now` is server
 * time (see useFleet), so a viewer's wrong clock doesn't move the line. */
export function shownState(c: FleetCard, now: number, staleAfterMs = STALE_AFTER_MS): FleetState {
  if (c.stored_state === 'ended') return 'ended'
  return now - ms(c.last_event_at) > staleAfterMs ? 'stale' : c.stored_state
}

const newestFirst = (a: FleetCard, b: FleetCard) => ms(b.last_event_at) - ms(a.last_event_at)

/** Keep whichever copy of a card is newer. A poll that left before a socket
 * update and lands after it would otherwise roll the card back for 30 s. */
function mergeNewer(fresh: FleetCard[], cached: FleetCard[] | undefined): FleetCard[] {
  if (!cached) return fresh
  const byId = new Map(cached.map((c) => [c.id, c]))
  return fresh
    .map((c) => {
      const mine = byId.get(c.id)
      return mine && ms(mine.last_event_at) > ms(c.last_event_at) ? mine : c
    })
    .sort(newestFirst)
}

interface FleetSessionEvent {
  type: 'fleet.session'
  session: FleetCard
}

type FleetStreamEvent = FleetSessionEvent | { type: 'hello'; channel: string }

export function useFleet(includeEnded: boolean): {
  board: UseQueryResult<FleetBoard>
  live: StreamStatus
  now: number
  staleAfterMs: number
} {
  const qc = useQueryClient()
  const key = ['fleet', includeEnded ? 'with-ended' : 'live'] as const
  const [skew, setSkew] = useState(0) // server clock minus this browser's clock
  const board = useQuery({
    queryKey: key,
    queryFn: async ({ signal }) => {
      const fresh = await api<FleetBoard>(
        `/v1/fleet/sessions${includeEnded ? '?include=ended' : ''}`,
        { signal },
      )
      setSkew(ms(fresh.now) - Date.now())
      const cached = qc.getQueryData<FleetBoard>(key)
      return { ...fresh, sessions: mergeNewer(fresh.sessions, cached?.sessions) }
    },
    refetchInterval: POLL_MS,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  })

  const onEvent = useCallback(
    (ev: FleetStreamEvent) => {
      if (ev.type !== 'fleet.session') return
      const incoming = ev.session
      qc.setQueryData<FleetBoard>(key, (prev) => {
        if (!prev) return prev
        const rest = prev.sessions.filter((s) => s.id !== incoming.id)
        if (incoming.stored_state === 'ended' && !includeEnded) {
          return { ...prev, sessions: rest }
        }
        const current = prev.sessions.find((s) => s.id === incoming.id)
        if (current && ms(current.last_event_at) > ms(incoming.last_event_at)) return prev
        return { ...prev, sessions: [incoming, ...rest].sort(newestFirst) }
      })
    },
    // key is derived from includeEnded
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [qc, includeEnded],
  )
  const live = useSocket<FleetStreamEvent>('/v1/fleet/ws', { onEvent })

  // Tick so "last seen" and stale states move without new data.
  const [tick, setTick] = useState(() => Date.now())
  useEffect(() => {
    const t = setInterval(() => setTick(Date.now()), 15_000)
    return () => clearInterval(t)
  }, [])

  return { board, live, now: tick + skew, staleAfterMs: (board.data?.stale_after_s ?? 900) * 1000 }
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
