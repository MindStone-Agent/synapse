// synapse#15: easy scrollback. uat-a holds uat-msg-000..449, more than any
// first page can hold, so reaching uat-msg-000 means paging back.
import { expect, test, type Page } from '@playwright/test'
import { control, expectOrdered, openChannel, postAsAgent, press, pressIfTappable, renderedSeeds, SEED_COUNT, trackMessageRequests } from './helpers'

const NEWEST = `uat-msg-${SEED_COUNT - 1}`
const OLDER = /older|earlier|previous|load more|history/i
const LATEST = /latest|newest|bottom|new messages?|jump/i
const min = (xs: number[]) => Math.min(...xs)

/** Scroll to the top and use a "load older" control if one is in view. */
async function pageBackOnce(page: Page): Promise<void> {
  await page.evaluate(() => window.__uat.toTop())
  await pressIfTappable(page, control(page, OLDER))
  await page.waitForTimeout(600)
}

test.describe('#15 scrollback', () => {
  test.beforeEach(async ({ page }) => {
    await openChannel(page, 'uat-a')
    await expect(page.getByText(NEWEST, { exact: true })).toBeVisible()
    const first = await renderedSeeds(page)
    expect(first, 'seed more messages: the whole channel fit in the first page').not.toContain(0)
    expectOrdered(first, 'first page')
  })

  test('paging back reaches the first message in the channel, in order', async ({ page }) => {
    // Keep paging while the oldest message keeps getting older; give up after
    // a few rounds with no progress.
    let oldest = min(await renderedSeeds(page))
    for (let stalled = 0; oldest > 0 && stalled < 4; ) {
      await pageBackOnce(page)
      const seeds = await renderedSeeds(page)
      expectOrdered(seeds, 'while paging back')
      const now = min(seeds)
      stalled = now < oldest ? 0 : stalled + 1
      oldest = now
    }
    const seeds = await renderedSeeds(page)
    expect(min(seeds), 'the first message in the channel should be reachable by paging back').toBe(0)
    expectOrdered(seeds, 'after paging back')
    const first = page.getByText('uat-msg-000', { exact: true })
    await first.scrollIntoViewIfNeeded()
    await expect(first).toBeInViewport()
  })

  test('older messages load in without moving what the reader is looking at', async ({ page }) => {
    const oldest = min(await renderedSeeds(page))
    // Scroll to the top and pick the anchor in one synchronous step, before
    // the page can react, then watch the anchor every frame while older
    // messages load.
    const anchor = await page.evaluate(() => {
      const a = window.__uat.toTop()
      if (a) window.__uat.startSample(a.text, a.y)
      return a
    })
    expect(anchor, 'a message should be visible at the top').not.toBeNull()

    // Press a "load older" control at most once, and only while it can be tapped.
    let pressed = false
    await expect
      .poll(
        async () => {
          if (!pressed) pressed = await pressIfTappable(page, control(page, OLDER))
          return min(await renderedSeeds(page))
        },
        { message: 'older messages should load when the reader reaches the top', timeout: 15_000 },
      )
      .toBeLessThan(oldest)
    await page.waitForTimeout(500)

    const moved = await page.evaluate(() => window.__uat.stopSample())
    expect(moved!.missing, `${anchor!.text} should stay rendered`).toBe(0)
    expect(moved!.max, `${anchor!.text} should stay put in every frame`).toBeLessThan(40)
    expectOrdered(await renderedSeeds(page), 'after loading older messages')
  })

  test('a new message while reading history does not move the view and offers a way back to the latest', async ({
    page,
  }, testInfo) => {
    // Arrival is detected on the socket, not in the DOM: a list that doesn't
    // render off-screen rows is fine.
    const frames: string[] = []
    page.on('websocket', (ws) => ws.on('framereceived', (f) => frames.push(String(f.payload))))
    const inFlight = trackMessageRequests(page)
    await page.reload()
    await expect(page.getByText(NEWEST, { exact: true })).toBeVisible()

    // Load one older page so there's room above as well as below, then put a
    // mid-list message in the middle of the pane without passing the top
    // (which could start another load mid-sample).
    await pageBackOnce(page)
    await expect.poll(inFlight, { message: 'older-message requests should settle' }).toBe(0)
    const seeds = await renderedSeeds(page)
    expect(await page.evaluate((n) => window.__uat.centerOn(n), seeds[Math.floor(seeds.length / 2)])).toBe(true)
    await page.waitForTimeout(500)
    expect(await page.evaluate(() => window.__uat.farFromTop()), 'the reader should be at least half a screen below the oldest loaded message').toBe(true)
    expect(
      await page.evaluate((n) => window.__uat.farFromLatest(n), SEED_COUNT - 1),
      'the reader should be at least half a screen above the latest message',
    ).toBe(true)
    await expect.poll(inFlight).toBe(0)

    const reading = await page.evaluate(() => {
      const a = window.__uat.middle()
      if (a) window.__uat.startSample(a.text, a.y)
      return a
    })
    expect(reading, 'a message should be in the middle of the view').not.toBeNull()

    const live = `uat-live-${testInfo.project.name}-${Date.now()}`
    await postAsAgent(live)
    await expect
      .poll(() => frames.some((f) => f.includes(live)), { message: 'the live message should arrive', timeout: 35_000 })
      .toBe(true)
    await page.waitForTimeout(600)

    const moved = await page.evaluate(() => window.__uat.stopSample())
    expect(moved!.missing, `${reading!.text} should stay rendered`).toBe(0)
    expect(moved!.max, 'the view should not jump while reading history').toBeLessThan(40)

    const jump = control(page, LATEST)
    await expect(jump, 'a "jump to latest" control should appear').toBeVisible()
    await press(page, jump)
    await expect(page.getByText(live, { exact: true })).toBeInViewport()
  })
})
