# UAT checks for the web UI

Playwright checks that run the real web build (Caddy + static React) and API against a throwaway local stack, at phone width (iPhone 13 viewport 390×664 with touch, in Chromium) and desktop width (1280×800).

Each check is written from an issue's "what done looks like" before the fix exists. It has to fail on `main` first, for the reason the issue describes, and pass once the fix lands. A check that has never been seen failing doesn't prove anything, so each one has also been run against a throwaway prototype fix and against deliberately broken variants of it (see "How these were proven").

| Spec | Issue | What it checks |
|---|---|---|
| `scrollback.spec.ts` | #15 | Paging back reaches the first of 450 messages with no gaps, repeats or out-of-order pages. Older messages load without moving the message at the top, checked every frame. A new message arriving while you read history doesn't move the view, also checked every frame. A "jump to latest" control appears and works. |
| `sidebar.spec.ts` | #16 | At phone width, the toggle opens and closes the sidebar, tapping outside closes it (skipped if the drawer is full width), and choosing a channel navigates and closes it. At desktop width, the sidebar sits beside the messages, stays open when you choose a channel or click the messages, and the toggle hides and shows it with the choice surviving a reload. |

## Run

Requires Docker with Compose 2.24.4 or newer, and pnpm.

```bash
cd tests/uat
pnpm install
pnpm exec playwright install chromium
pnpm test            # build, seed, run, tear down
pnpm test:keep       # leave the stack up afterwards
pnpm typecheck
```

`global-setup.ts` brings up a fresh stack as its own compose project and seeds it. It creates a human reader, an agent poster, and channels `uat-a` and `uat-b`, then posts `uat-msg-000`..`uat-msg-449` to `uat-a`. That is more than two pages at the API's largest page size, so no first page can hold the whole channel. `global-teardown.ts` removes the stack and its volume. Neither touches a dev stack on :8080.

| Variable | Default | Use |
|---|---|---|
| `SYNAPSE_UAT_PROJECT` | `synapse-uat` | Compose project name. Set it (with a port) to run two stacks at once. |
| `SYNAPSE_UAT_PORT` | `18080` | Host port, bound to 127.0.0.1. |
| `SYNAPSE_UAT_KEEP` | unset | `1` leaves the stack up after the run. |
| `SYNAPSE_UAT_API_DELAY_MS` | unset | Adds latency to message-list requests, to stress a fix's loading states. |

## What the checks assume, and what they don't

- **Messages are found by their text and ordered by where they sit on screen**, not by DOM order. The pane is the nearest scrollable ancestor of a message. This is designed to tolerate different markup, list virtualisation and `column-reverse` layouts. Of those, only a plain list has been run, so treat the other two as untested until a fix uses them.
- **"Older messages loaded" means the oldest rendered message number went down**, not that more rows exist.
- **A "load older" control is pressed only when a person could tap it: on screen, not covered, and enabled** (a busy "Loading…" state is left alone). The check and the click happen in one step inside the page, so the click can't land after a load has moved the control. It is also pressed once per load. It can sit in the list, above it, or in the header. Clicking an off-screen control would scroll it back into view, and the checks would blame that jump on the fix. Paging back presses it about every 600 ms while it stays tappable. A fix that starts a second load before the first finishes will load a page twice and fail the order check, as it would for a person tapping twice. Controls are matched as buttons or links; an `<input type="button">` isn't matched.
- **Message arrival is detected on the WebSocket**, not in the DOM.
- **"Open" means a person can see and tap the channel link:** it's on screen and nothing covers it. A closed slide-out or faded drawer counts as closed.
- **Controls are matched by role (button or link) and accessible name:**
  - load older: `/older|earlier|previous|load more|history/i`
  - jump to latest: `/latest|newest|bottom|new messages?|jump/i`
  - sidebar toggle: `/sidebar|menu|navigation|channels/i`

  The prototype proof used three loading paths: scrolling to the top, a "Load older messages" button in the list, and the same button above the list.
- **Structural locators:** the login form's submit button, the `main` element, and the sidebar's `aside`/`nav`/`role="dialog"` container (only used for measuring).
- **Tolerance:** a message that should stay put may move less than 40 px in any frame.

## How these were proven

- **On `main`,** every #15 check and every phone #16 check fails with its ticket's message, and the desktop check passes.
- **Against a throwaway prototype,** all checks pass, repeated and with 800 ms of added API latency. That holds with older messages loading on scroll and, separately, through a button. The prototype is backward paging through the API, a jump-to-latest button, and a slide-in drawer, and was never committed.
- **Against four broken variants of that prototype,** the right check fails for each:
  - no scroll anchoring
  - anchoring applied after paint
  - scroll to the bottom when a message arrives
  - older page prepended in reverse order
