import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, type Locator, type Page } from '@playwright/test'

const here = path.dirname(fileURLToPath(import.meta.url))

// Override both to run two stacks side by side.
export const PROJECT = process.env.SYNAPSE_UAT_PROJECT ?? 'synapse-uat'
export const PORT = process.env.SYNAPSE_UAT_PORT ?? '18080'
export const BASE_URL = `http://127.0.0.1:${PORT}`
export const STATE_FILE = path.join(here, `.uat-state.${PROJECT}.json`)
// More than two full pages at the API's largest page size (limit ≤ 200), so
// no first page can hold the whole channel.
export const SEED_COUNT = 450
export const COMPOSE = ['compose', '-p', PROJECT, '-f', 'docker-compose.yml', '-f', 'tests/uat/compose.uat.yml']

export interface PageUat {
  seeds: () => number[]
  centerOn: (n: number) => boolean
  farFromTop: () => boolean
  tappable: (x: number, y: number, label: string) => boolean
  toTop: () => { text: string; y: number } | null
  up: (px: number) => void
  middle: () => { text: string; y: number } | null
  farFromLatest: (newest: number) => boolean
  startSample: (text: string, y0: number) => void
  stopSample: () => { max: number; missing: number; frames: number } | null
}

declare global {
  interface Window {
    __uat: PageUat
  }
}

export interface UatState {
  handle: string
  password: string
  posterToken: string
}

export function uatState(): UatState {
  return JSON.parse(readFileSync(STATE_FILE, 'utf8')) as UatState
}

/**
 * In-page helpers, installed before the app loads. They find messages by their
 * text and the pane by walking up to the nearest scrollable ancestor, so they
 * don't depend on the fix's markup, list virtualisation, or scroll direction.
 */
function installPageHelpers(): void {
  const SEED = /^uat-msg-(\d{3})$/
  type Seed = { el: Element; n: number; text: string }
  const seeds = (): Seed[] => {
    const out: Seed[] = []
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = node.textContent?.trim() ?? ''
      const m = text.match(SEED)
      if (m && node.parentElement && node.parentElement.getBoundingClientRect().height > 0) {
        out.push({ el: node.parentElement, n: Number(m[1]), text })
      }
    }
    // The order the reader sees, top to bottom, whatever the DOM order is
    // (a column-reverse list puts the newest message first in the DOM).
    return out.sort((a, b) => a.el.getBoundingClientRect().top - b.el.getBoundingClientRect().top)
  }
  const scroller = (): Element | null => {
    let el: Element | null = seeds()[0]?.el ?? null
    while (el && el !== document.documentElement) {
      const oy = getComputedStyle(el).overflowY
      if ((oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight) return el
      el = el.parentElement
    }
    return null
  }
  const topOf = (text: string): number | null => {
    const s = seeds().find((x) => x.text === text)
    return s ? s.el.getBoundingClientRect().top : null
  }
  const fullyVisible = (s: Seed, box: DOMRect) => {
    const r = s.el.getBoundingClientRect()
    return r.top >= box.top - 1 && r.bottom <= box.bottom + 1 && r.height > 0
  }
  let sample: { text: string; y0: number; max: number; missing: number; frames: number; stop: boolean } | null = null
  window.__uat = {
    /** Seed numbers in on-screen order, top to bottom, repeats kept. */
    seeds: () => seeds().map((s) => s.n),
    /** Scroll to the top in one step (works for column-reverse too) and report the first fully visible message. */
    toTop: () => {
      const sc = scroller()
      if (!sc) return null
      sc.scrollBy({ top: -sc.scrollHeight, behavior: 'instant' })
      const box = sc.getBoundingClientRect()
      const hit = seeds().find((s) => fullyVisible(s, box))
      return hit ? { text: hit.text, y: hit.el.getBoundingClientRect().top } : null
    },
    /** Scroll up by px in one step. */
    up: (px: number) => scroller()?.scrollBy({ top: -px, behavior: 'instant' }),
    /** Put a message in the middle of the pane without passing through the top. */
    centerOn: (n: number) => {
      const s = seeds().find((x) => x.n === n)
      if (!s) return false
      s.el.scrollIntoView({ block: 'center', behavior: 'instant' })
      return true
    },
    /** True when the oldest rendered message is at least half a pane above the view. */
    farFromTop: () => {
      const sc = scroller()
      const first = seeds()[0]
      if (!sc || !first) return false
      return sc.getBoundingClientRect().top - first.el.getBoundingClientRect().bottom > sc.clientHeight / 2
    },
    /** True when the point is on screen and the topmost element there carries `label` (the control itself, not something covering it). */
    tappable: (x: number, y: number, label: string) => {
      if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return false
      const hit = document.elementFromPoint(x, y)
      const control = hit?.closest('button, a, [role="button"], [role="link"]')
      if (!control) return false
      const name = (control.getAttribute('aria-label') ?? control.textContent ?? '').trim()
      return name === label
    },
    /** The fully visible message nearest the vertical middle of the pane. */
    middle: () => {
      const sc = scroller()
      if (!sc) return null
      const box = sc.getBoundingClientRect()
      const mid = box.top + box.height / 2
      let best: Seed | null = null
      let bestDist = Infinity
      for (const s of seeds()) {
        if (!fullyVisible(s, box)) continue
        const r = s.el.getBoundingClientRect()
        const d = Math.abs((r.top + r.bottom) / 2 - mid)
        if (d < bestDist) [best, bestDist] = [s, d]
      }
      return best ? { text: best.text, y: best.el.getBoundingClientRect().top } : null
    },
    /** True when the newest seed is at least half a pane below the view (or not rendered at all). */
    farFromLatest: (newest: number) => {
      const sc = scroller()
      if (!sc) return false
      const s = seeds().find((x) => x.n === newest)
      if (!s) return true
      return s.el.getBoundingClientRect().top - sc.getBoundingClientRect().bottom > sc.clientHeight / 2
    },
    /** Record the largest on-screen movement of `text` from y0, every frame, until stopped. */
    startSample: (text: string, y0: number) => {
      sample = { text, y0, max: 0, missing: 0, frames: 0, stop: false }
      const s = sample
      const tick = () => {
        if (s.stop) return
        const y = topOf(text)
        s.frames++
        if (y === null) s.missing++
        else s.max = Math.max(s.max, Math.abs(y - s.y0))
        requestAnimationFrame(tick)
      }
      requestAnimationFrame(tick)
    },
    stopSample: () => {
      if (!sample) return null
      sample.stop = true
      const { max, missing, frames } = sample
      return { max, missing, frames }
    },
  }
}

export async function login(page: Page): Promise<void> {
  const { handle, password } = uatState()
  await page.goto('/login')
  await page.getByLabel('Handle').fill(handle)
  await page.getByLabel('Password').fill(password)
  await page.locator('button[type="submit"]').click()
  await expect(page).not.toHaveURL(/\/login/)
}

/** Log in and open a channel; resolves once the channel list and first message page have loaded. */
export async function openChannel(page: Page, slug: string): Promise<void> {
  await page.addInitScript(installPageHelpers)
  const delay = Number(process.env.SYNAPSE_UAT_API_DELAY_MS ?? 0)
  if (delay > 0) {
    await page.route('**/v1/messages?**', async (route) => {
      await new Promise((r) => setTimeout(r, delay))
      await route.continue()
    })
  }
  await login(page)
  // Login navigates inside the app, so leave it entirely: the waits below must
  // only see the channel page's own requests.
  await page.goto('about:blank')
  const channels = page.waitForResponse((r) => /\/v1\/channels(\?|$)/.test(new URL(r.url()).pathname + new URL(r.url()).search) && r.ok())
  const messages = page.waitForResponse((r) => r.url().includes('/v1/messages?') && r.ok())
  await page.goto(`/channels/${slug}`)
  await Promise.all([channels, messages])
}

/** Seed numbers rendered, in DOM order. */
export async function renderedSeeds(page: Page): Promise<number[]> {
  return page.evaluate(() => window.__uat.seeds())
}

/** Rendered seeds must be strictly ascending and contiguous: no gaps, repeats, or out-of-order pages. */
export function expectOrdered(seeds: number[], what: string): void {
  for (let i = 1; i < seeds.length; i++) {
    expect(seeds[i], `${what}: message after uat-msg-${String(seeds[i - 1]).padStart(3, '0')} is out of order, repeated, or missing its predecessor`).toBe(seeds[i - 1] + 1)
  }
}

/** A control by accessible name, as a button or a link. */
export function control(page: Page, name: RegExp): Locator {
  return page.getByRole('button', { name }).or(page.getByRole('link', { name })).first()
}

/**
 * Press a control only if a person could tap it right now: on screen and not
 * covered. Playwright calls an element scrolled out of view "visible", and
 * clicking it would scroll it back into view, a jump the checks would then
 * blame on the fix. Where the control sits (in the list, above it, in the
 * header) doesn't matter.
 */
export async function pressIfTappable(page: Page, target: Locator): Promise<boolean> {
  if (!(await target.isVisible())) return false
  const box = await target.boundingBox()
  if (!box) return false
  const label = ((await target.getAttribute('aria-label')) ?? (await target.textContent()) ?? '').trim()
  const ok = await page.evaluate(([x, y, l]) => window.__uat.tappable(x as number, y as number, l as string), [
    box.x + box.width / 2,
    box.y + box.height / 2,
    label,
  ])
  if (ok) await press(page, target)
  return ok
}

/** Count message-list requests in flight. */
export function trackMessageRequests(page: Page): () => number {
  let inFlight = 0
  const isList = (url: string) => url.includes('/v1/messages?')
  page.on('request', (r) => {
    if (isList(r.url())) inFlight++
  })
  const done = (r: { url(): string }) => {
    if (isList(r.url())) inFlight = Math.max(0, inFlight - 1)
  }
  page.on('requestfinished', done)
  page.on('requestfailed', done)
  return () => inFlight
}

/** Tap on touch devices, click otherwise. */
export async function press(page: Page, target: Locator): Promise<void> {
  const touch = await page.evaluate(() => navigator.maxTouchPoints > 0)
  if (!touch) return target.click()
  const box = await target.boundingBox()
  if (!box) throw new Error('press: target has no box')
  await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
}

export async function postAsAgent(body: string): Promise<void> {
  const res = await fetch(`${BASE_URL}/v1/messages`, {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      authorization: `Bearer ${uatState().posterToken}`,
    },
    body: JSON.stringify({ channel: 'uat-a', body, body_format: 'plaintext' }),
  })
  if (res.status !== 201) throw new Error(`post failed: ${res.status} ${await res.text()}`)
}
