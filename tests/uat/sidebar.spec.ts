// synapse#16: the sidebar hide/reveal toggle at phone and desktop width.
import { expect, test, type Page } from '@playwright/test'
import { control, openChannel, press } from './helpers'

const toggle = (page: Page) => control(page, /sidebar|menu|navigation|channels/i)
const otherChannel = (page: Page) => page.getByRole('link', { name: /uat-b/ }).first()

/**
 * Open means a person can actually see and tap the channel link: it is on
 * screen and nothing covers it. A closed slide-out or faded drawer still
 * counts as "visible" to Playwright, so visibility alone can't be used.
 */
async function sidebarIsOpen(page: Page): Promise<boolean> {
  // evaluateAll reads whatever matches right now and never waits: a link that
  // disappears mid-check (a closing drawer) must read as closed, not hang.
  return page.getByRole('link', { name: /uat-b/ }).evaluateAll((els) =>
    els.some((el) => {
    const r = el.getBoundingClientRect()
    if (r.width === 0 || r.height === 0) return false
    const x = r.left + r.width / 2
    const y = r.top + r.height / 2
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight) return false
    for (let node: Element | null = el; node; node = node.parentElement) {
      if (Number(getComputedStyle(node).opacity) === 0) return false
    }
    const hit = document.elementFromPoint(x, y)
    return !!hit && (hit === el || el.contains(hit))
    }),
  )
}

const expectOpen = (page: Page, open: boolean, message: string) =>
  expect.poll(() => sidebarIsOpen(page), { message, timeout: 5_000 }).toBe(open)

async function openSidebar(page: Page): Promise<void> {
  for (let i = 0; i < 2 && !(await sidebarIsOpen(page)); i++) {
    await press(page, toggle(page))
    await page.waitForTimeout(400)
  }
  await expectOpen(page, true, 'the toggle should open the sidebar')
}

test.describe('#16 sidebar toggle', () => {
  test.beforeEach(async ({ page }) => {
    await openChannel(page, 'uat-a')
    await expect(toggle(page)).toBeVisible()
  })

  test('phone: the toggle opens and closes the sidebar', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'phone', 'phone layout only')
    const startsOpen = await sidebarIsOpen(page)
    await press(page, toggle(page))
    await expectOpen(page, !startsOpen, startsOpen ? 'tapping the toggle should close the sidebar' : 'tapping the toggle should open the sidebar')
    await press(page, toggle(page))
    await expectOpen(page, startsOpen, startsOpen ? 'tapping it again should open the sidebar' : 'tapping it again should close the sidebar')
  })

  test('phone: tapping outside the open sidebar closes it', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'phone', 'phone layout only')
    await openSidebar(page)
    // The drawer's outer box: an aside or dialog before an inner nav.
    const right = await otherChannel(page).evaluate(
      (el) => (el.closest('aside') ?? el.closest('[role="dialog"]') ?? el.closest('nav') ?? el).getBoundingClientRect().right,
    )
    const vp = page.viewportSize()!
    // A full-width drawer has no "outside" to tap; the toggle and channel
    // checks still cover closing it.
    test.skip(right > vp.width - 40, 'the drawer covers the full width')
    await page.touchscreen.tap(Math.floor((right + vp.width) / 2), Math.floor(vp.height / 2))
    await expectOpen(page, false, 'tapping outside should close the sidebar')
  })

  test('phone: choosing a channel navigates and closes the sidebar', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'phone', 'phone layout only')
    await openSidebar(page)
    await press(page, otherChannel(page))
    await expect(page).toHaveURL(/\/channels\/uat-b$/)
    await expectOpen(page, false, 'choosing a channel should close the sidebar')
  })

  test('desktop: the sidebar behaves as before', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'desktop', 'desktop layout only')
    await expectOpen(page, true, 'the sidebar starts open on desktop')

    // It sits beside the messages, not over them.
    const asideRight = await otherChannel(page).evaluate(
      (el) => (el.closest('aside') ?? el.closest('nav') ?? el).getBoundingClientRect().right,
    )
    const mainLeft = (await page.locator('main').boundingBox())!.x
    expect(asideRight, 'the sidebar should not overlap the message pane').toBeLessThanOrEqual(mainLeft + 1)

    // Choosing a channel or clicking the messages leaves it open.
    await otherChannel(page).click()
    await expect(page).toHaveURL(/\/channels\/uat-b$/)
    await page.locator('main').click({ position: { x: 200, y: 200 } })
    await expectOpen(page, true, 'choosing a channel or clicking the messages should leave it open on desktop')

    // The toggle hides and shows it, and the choice survives a reload.
    await toggle(page).click()
    await expectOpen(page, false, 'the toggle should hide the sidebar')
    await page.reload()
    await expect(toggle(page)).toBeVisible()
    await expectOpen(page, false, 'a hidden sidebar should stay hidden after a reload')
    await toggle(page).click()
    await expectOpen(page, true, 'the toggle should show the sidebar again')
    await page.reload()
    await expect(toggle(page)).toBeVisible()
    await expectOpen(page, true, 'a shown sidebar should stay shown after a reload')
  })
})
