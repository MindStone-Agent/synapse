import { useEffect, useState, type MouseEvent as ReactMouseEvent } from 'react'
import { Link, NavLink, Outlet, useLocation } from 'react-router-dom'
import { useMe, useLogout } from '../lib/auth'
import { useMyChannels } from '../lib/messages'
import { ThemeToggle } from './ThemeToggle'
import { Wordmark } from './Wordmark'

/**
 * Two-column shell:
 *   - Header (slim, dotted-rule beneath): wordmark left, nav middle, user chip + theme right.
 *   - Sidebar (channel list — sparse for v1 with one channel).
 *   - Main outlet.
 *
 * Below the md breakpoint the sidebar is an overlay drawer with its own
 * open state (closed by default, not persisted, so the desktop preference
 * never opens a drawer over the messages on a phone). It closes on a tap
 * outside, on Escape, and when a channel is chosen (synapse#16). The drawer
 * and its backdrop sit below the sticky header (z-20), so the toggle stays
 * tappable while the drawer is open.
 */

const MOBILE_QUERY = '(max-width: 767px)'

function useIsMobile(): boolean {
  const [mobile, setMobile] = useState<boolean>(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia(MOBILE_QUERY).matches
      : false,
  )
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return
    const mq = window.matchMedia(MOBILE_QUERY)
    const onChange = () => setMobile(mq.matches)
    onChange()
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])
  return mobile
}
export function AppLayout() {
  const { data: me } = useMe()
  const logout = useLogout()
  const channelsQuery = useMyChannels()

  // Sidebar collapse — persisted across sessions, default open.
  const [sidebarOpen, setSidebarOpen] = useState<boolean>(() => {
    try {
      return localStorage.getItem('synapse:sidebar') !== 'closed'
    } catch {
      return true
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('synapse:sidebar', sidebarOpen ? 'open' : 'closed')
    } catch {
      // ignore — private mode / storage disabled
    }
  }, [sidebarOpen])

  // Phone drawer — separate from the desktop preference above.
  const isMobile = useIsMobile()
  const [mobileOpen, setMobileOpen] = useState(false)
  const location = useLocation()
  // Close the drawer when the route changes (a channel was chosen) or the
  // layout leaves phone width. Adjusted during render, not in an effect.
  const drawerKey = `${location.pathname}|${isMobile}`
  const [lastDrawerKey, setLastDrawerKey] = useState(drawerKey)
  if (drawerKey !== lastDrawerKey) {
    setLastDrawerKey(drawerKey)
    setMobileOpen(false)
  }
  useEffect(() => {
    if (!mobileOpen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMobileOpen(false)
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [mobileOpen])
  const open = isMobile ? mobileOpen : sidebarOpen

  // Sidebar width — draggable resize, persisted, clamped 180–480px.
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => {
    try {
      const v = parseInt(localStorage.getItem('synapse:sidebar-width') || '', 10)
      return Number.isFinite(v) && v >= 180 && v <= 480 ? v : 240
    } catch {
      return 240
    }
  })
  useEffect(() => {
    try {
      localStorage.setItem('synapse:sidebar-width', String(sidebarWidth))
    } catch {
      // ignore
    }
  }, [sidebarWidth])

  function startResize(e: ReactMouseEvent) {
    e.preventDefault()
    const startX = e.clientX
    const startW = sidebarWidth
    const onMove = (ev: MouseEvent) => {
      setSidebarWidth(Math.min(480, Math.max(180, startW + (ev.clientX - startX))))
    }
    const onUp = () => {
      document.removeEventListener('mousemove', onMove)
      document.removeEventListener('mouseup', onUp)
      document.body.style.userSelect = ''
      document.body.style.cursor = ''
    }
    document.body.style.userSelect = 'none'
    document.body.style.cursor = 'col-resize'
    document.addEventListener('mousemove', onMove)
    document.addEventListener('mouseup', onUp)
  }

  return (
    <div className="relative z-10 min-h-screen flex flex-col" style={{ color: 'var(--text)' }}>
      <header
        className="flex items-center justify-between px-6 py-3 sticky top-0 z-20 backdrop-blur"
        style={{
          background: 'color-mix(in srgb, var(--bg) 85%, transparent)',
          borderBottom: '1px solid var(--divider)',
        }}
      >
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() =>
              isMobile ? setMobileOpen((o) => !o) : setSidebarOpen((o) => !o)
            }
            aria-label={open ? 'Hide sidebar' : 'Show sidebar'}
            aria-pressed={open}
            aria-expanded={open}
            aria-controls="channel-sidebar"
            title={open ? 'Hide sidebar' : 'Show sidebar'}
            className="inline-flex items-center justify-center rounded-md p-1.5 transition-colors"
            style={{ color: 'var(--muted)', border: '1px solid var(--border-soft)' }}
          >
            <svg
              width="16"
              height="16"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden
            >
              <rect x="3" y="4" width="18" height="16" rx="2" />
              <line x1="9" y1="4" x2="9" y2="20" />
            </svg>
          </button>
          <Link to="/" className="inline-flex items-center gap-3">
            <Wordmark size="md" />
          </Link>
        </div>

        <div className="flex items-center gap-1">
          <ThemeToggle />
          {me && (
            <button
              type="button"
              onClick={() => logout.mutate()}
              className="ml-3 inline-flex items-center gap-2 rounded-full px-3 py-1.5 text-xs transition-colors"
              style={{
                color: 'var(--text)',
                background: 'transparent',
                border: '1px solid var(--border-soft)',
              }}
            >
              <span
                className="inline-block h-1.5 w-1.5 rounded-full"
                style={{ background: 'var(--accent)' }}
                aria-hidden
              />
              <span>{me.display_name}</span>
              <span style={{ color: 'var(--muted)' }}>·</span>
              <span style={{ color: 'var(--muted)' }}>sign out</span>
            </button>
          )}
        </div>
      </header>

      <div className="flex flex-1">
        {isMobile && mobileOpen && (
          <div
            aria-hidden
            onClick={() => setMobileOpen(false)}
            className="fixed inset-0 z-10 md:hidden"
            style={{ background: 'color-mix(in srgb, var(--bg) 40%, rgba(0,0,0,0.45))' }}
          />
        )}
        <aside
          id="channel-sidebar"
          className={`shrink-0 overflow-y-auto px-5 py-6 ${
            isMobile
              ? mobileOpen
                ? 'fixed inset-y-0 left-0 z-[15] block w-72 max-w-[85vw] pt-20 shadow-xl'
                : 'hidden'
              : sidebarOpen
                ? 'hidden md:block'
                : 'hidden'
          }`}
          style={
            isMobile
              ? { background: 'var(--bg)', borderRight: '1px solid var(--divider)' }
              : { width: sidebarOpen ? sidebarWidth : undefined }
          }
        >
          <nav className="flex flex-col gap-0.5 mb-6">
            <SidebarLink to="/fleet" label="Fleet" />
          </nav>
          <p
            className="text-[10px] uppercase tracking-[0.2em] mb-3"
            style={{ color: 'var(--muted)' }}
          >
            Channels
          </p>
          <nav className="flex flex-col gap-0.5">
            {channelsQuery.isLoading && (
              <span
                className="px-3 py-1.5 font-mono text-xs"
                style={{ color: 'var(--muted)' }}
              >
                loading…
              </span>
            )}
            {channelsQuery.isError && (
              // Fallback: API unreachable, keep team-ops link visible so
              // operator can always navigate to the default channel.
              <ChannelLink slug="team-ops" label="team-ops" />
            )}
            {channelsQuery.data?.channels
              ?.slice()
              .sort((a, b) => a.slug.localeCompare(b.slug))
              .map((ch) => <ChannelLink key={ch.slug} slug={ch.slug} label={ch.slug} />)}
            {channelsQuery.data && channelsQuery.data.channels.length === 0 && (
              <span
                className="px-3 py-1.5 font-mono text-xs"
                style={{ color: 'var(--muted)' }}
              >
                no channels
              </span>
            )}
          </nav>

          {me?.is_admin && (
            <>
              <p
                className="text-[10px] uppercase tracking-[0.2em] mt-8 mb-3"
                style={{ color: 'var(--muted)' }}
              >
                Admin
              </p>
              <nav className="flex flex-col gap-0.5">
                <SidebarLink to="/admin/accounts" label="Accounts" />
                <SidebarLink to="/admin/channels" label="Channels" />
                <SidebarLink to="/admin/tokens" label="Tokens" />
              </nav>
            </>
          )}
        </aside>

        {sidebarOpen && (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize channel sidebar"
            title="Drag to resize"
            onMouseDown={startResize}
            className="resize-handle hidden md:block shrink-0 cursor-col-resize"
          />
        )}

        <main className="flex-1 min-w-0">
          <Outlet />
        </main>
      </div>
    </div>
  )
}

function ChannelLink({ slug, label }: { slug: string; label: string }) {
  return (
    <NavLink
      to={`/channels/${slug}`}
      className={({ isActive }) =>
        `group relative flex items-center justify-between rounded-md px-3 py-1.5 text-sm transition-colors ${
          isActive ? 'font-medium' : ''
        }`
      }
      style={({ isActive }) =>
        ({
          color: isActive ? 'var(--text-strong)' : 'var(--text)',
          background: isActive ? 'var(--accent-soft)' : 'transparent',
        }) as React.CSSProperties
      }
    >
      <span className="font-mono">
        <span style={{ color: 'var(--accent-text)' }}>#</span>
        {label}
      </span>
    </NavLink>
  )
}

function SidebarLink({ to, label }: { to: string; label: string }) {
  return (
    <NavLink
      to={to}
      className={({ isActive }) =>
        `relative flex items-center rounded-md px-3 py-1.5 text-sm transition-colors ${
          isActive ? 'font-medium' : ''
        }`
      }
      style={({ isActive }) =>
        ({
          color: isActive ? 'var(--text-strong)' : 'var(--text)',
          background: isActive ? 'var(--accent-soft)' : 'transparent',
        }) as React.CSSProperties
      }
    >
      {label}
    </NavLink>
  )
}
