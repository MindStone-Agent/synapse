/* Fleet activity layer (synapse#31 scope change): what each agent and its
 * subagents are running and saying. Summaries arrive live over /v1/fleet/ws;
 * the full input and output of a call (or a long reply) is fetched only when
 * a row is expanded, and the server audits every such read. */

import { useQuery, type QueryClient } from '@tanstack/react-query'
import { api } from './api'
import { parseTimestamp } from './format'

export interface SubagentNode {
  agent_id: string
  session_id: string
  agent_type: string | null
  description: string | null
  parent_agent_id: string | null
  parent_tool_use_id: string | null
  running: boolean
  started_at: string | null
  stopped_at: string | null
}

export interface CallItem {
  kind: 'call'
  id: string
  session_id: string
  tool_use_id: string
  agent_id: string | null
  tool_name: string | null
  input_head: string | null
  has_output: boolean
  status: 'running' | 'ok' | 'error'
  /** The failure's first line only ("Exit code 1"); the rest is in the
   * audited detail. */
  error_line: string | null
  duration_ms: number | null
  started_at: string | null
  finished_at: string | null
  at: string
}

export interface MessageItem {
  kind: 'message'
  id: string
  session_id: string
  agent_id: string | null
  text_head: string | null
  long: boolean
  at: string
}

export type TimelineItem = CallItem | MessageItem

export interface CallDetail extends CallItem {
  error: string | null
  input: string | null
  input_truncated: boolean
  output: string | null
  output_truncated: boolean
}

export interface AgentPanelMeta {
  handle: string
  display_name: string
  current: { id: string; session_id: string }
  subagents?: SubagentNode[]
}

export interface AgentsMeta {
  agents: AgentPanelMeta[]
  activity: boolean
  /** For a viewer on the plain listener: where activity is (reads are TLS-only). */
  activity_note?: string | null
}

/** Activity access ended (the socket's hello says so, after a 4003 close and
 * the reconnect): drop the subagent trees and every cached timeline, call and
 * message, so nothing already fetched stays on screen. */
export function dropActivity(qc: QueryClient) {
  const meta = qc.getQueryData<AgentsMeta>(['fleet', 'agents'])
  for (const k of ['timeline', 'call', 'message']) qc.removeQueries({ queryKey: ['fleet', k] })
  if (!meta?.activity) return
  qc.setQueryData<AgentsMeta>(['fleet', 'agents'], {
    ...meta,
    activity: false,
    agents: meta.agents.map((a) => ({ ...a, subagents: undefined })),
  })
  void qc.invalidateQueries({ queryKey: ['fleet', 'agents'] })
}

/** Which agent's calls a timeline shows: everything, the main agent, or one subagent. */
export type AgentFilter = 'all' | 'main' | string

const POLL_MS = 30_000
const ms = (iso: string | null) => (iso ? parseTimestamp(iso).getTime() : 0)
const newestFirst = (a: TimelineItem, b: TimelineItem) => ms(b.at) - ms(a.at)

export function useAgentsMeta() {
  return useQuery({
    queryKey: ['fleet', 'agents'] as const,
    queryFn: ({ signal }) => api<AgentsMeta>('/v1/fleet/agents', { signal }),
    refetchInterval: POLL_MS,
    refetchOnWindowFocus: true,
  })
}

const timelineKey = (handle: string, sessionId: string, filter: AgentFilter) =>
  ['fleet', 'timeline', handle, sessionId, filter] as const

export function useTimeline(
  handle: string,
  sessionId: string,
  rowId: string,
  filter: AgentFilter,
  enabled: boolean,
) {
  return useQuery({
    queryKey: timelineKey(handle, sessionId, filter),
    queryFn: async ({ signal }) => {
      const q = filter === 'all' ? '' : `&agent_id=${encodeURIComponent(filter)}`
      const r = await api<{ items: TimelineItem[] }>(
        `/v1/fleet/sessions/${rowId}/timeline?limit=200${q}`,
        { signal },
      )
      return r.items
    },
    enabled,
    refetchInterval: POLL_MS,
  })
}

/** The full call, fetched (and audited server-side) only when expanded.
 * `finishedAt` is in the key, so a running call's detail is fetched again
 * when its output lands. */
export function useCallDetail(
  id: string,
  finishedAt: string | null,
  enabled: boolean,
  via: 'click' | 'follow' = 'click',
) {
  return useQuery({
    queryKey: ['fleet', 'call', id, finishedAt ?? 'running'] as const,
    // `via` lands in the audit row, so the log tells a person's click from
    // follow mode keeping the newest call open.
    queryFn: ({ signal }) => api<CallDetail>(`/v1/fleet/calls/${id}?via=${via}`, { signal }),
    enabled,
    staleTime: Infinity,
    // Gone as soon as nothing shows it: a later reader fetches (and is
    // audited) for themselves, not from this cache.
    gcTime: 0,
  })
}

export function useMessageDetail(id: string, enabled: boolean) {
  return useQuery({
    queryKey: ['fleet', 'message', id] as const,
    queryFn: ({ signal }) => api<{ text: string }>(`/v1/fleet/messages/${id}`, { signal }),
    enabled,
    staleTime: Infinity,
    // Gone as soon as nothing shows it: a later reader fetches (and is
    // audited) for themselves, not from this cache.
    gcTime: 0,
  })
}

export type ActivityFrame =
  | { type: 'fleet.call'; handle: string; call: Omit<CallItem, 'kind'> }
  | { type: 'fleet.message'; handle: string; message: Omit<MessageItem, 'kind'> }
  | { type: 'fleet.subagent'; handle: string; subagent: SubagentNode }

function matches(filter: AgentFilter, agentId: string | null): boolean {
  if (filter === 'all') return true
  if (filter === 'main') return agentId === null
  return agentId === filter
}

/** Fold a live summary into whatever timelines and trees are loaded. */
export function applyActivityFrame(qc: QueryClient, frame: ActivityFrame): void {
  if (frame.type === 'fleet.subagent') {
    const sub = frame.subagent
    qc.setQueryData<AgentsMeta>(['fleet', 'agents'], (prev) => {
      if (!prev) return prev
      return {
        ...prev,
        agents: prev.agents.map((a) => {
          if (a.handle !== frame.handle || a.current.session_id !== sub.session_id) return a
          const rest = (a.subagents ?? []).filter((s) => s.agent_id !== sub.agent_id)
          return { ...a, subagents: [sub, ...rest] }
        }),
      }
    })
    return
  }
  const item: TimelineItem =
    frame.type === 'fleet.call'
      ? { kind: 'call', ...frame.call }
      : { kind: 'message', ...frame.message }
  for (const [key, data] of qc.getQueriesData<TimelineItem[]>({
    queryKey: ['fleet', 'timeline', frame.handle, item.session_id],
  })) {
    const filter = key[4] as AgentFilter
    if (!data || !matches(filter, item.agent_id)) continue
    const rest = data.filter((x) => x.id !== item.id)
    qc.setQueryData<TimelineItem[]>(key, [item, ...rest].sort(newestFirst))
  }
}

export function duration(msValue: number | null): string {
  if (msValue == null) return ''
  if (msValue < 1000) return `${msValue} ms`
  const s = msValue / 1000
  return s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`
}

/** A tree of subagents: each under the agent that launched it. */
export interface TreeNode {
  sub: SubagentNode
  depth: number
}

export function subagentTree(subs: SubagentNode[]): TreeNode[] {
  const ids = new Set(subs.map((s) => s.agent_id))
  const children = new Map<string | null, SubagentNode[]>()
  for (const s of subs) {
    const parent = s.parent_agent_id && ids.has(s.parent_agent_id) ? s.parent_agent_id : null
    children.set(parent, [...(children.get(parent) ?? []), s])
  }
  const out: TreeNode[] = []
  const walk = (parent: string | null, depth: number) => {
    for (const s of children.get(parent) ?? []) {
      out.push({ sub: s, depth })
      if (depth < 8) walk(s.agent_id, depth + 1)
    }
  }
  walk(null, 0)
  return out
}

export function elapsed(startedAt: string | null, now: number): string {
  return startedAt ? duration(Math.max(0, now - ms(startedAt))) : ''
}
