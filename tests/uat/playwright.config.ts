import { defineConfig, devices } from '@playwright/test'
import { BASE_URL } from './helpers'

// UAT checks for the web UI, run against a throwaway local stack that
// global-setup builds and seeds (see README.md). Tests share one seeded
// channel, so they run one at a time.
export default defineConfig({
  testDir: '.',
  testMatch: '*.spec.ts',
  globalSetup: './global-setup.ts',
  globalTeardown: './global-teardown.ts',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: [['list']],
  use: {
    baseURL: BASE_URL,
    trace: 'retain-on-failure',
  },
  projects: [
    {
      // iPhone 13 viewport (390×664), touch and user agent, run in Chromium.
      name: 'phone',
      use: { ...devices['iPhone 13'], browserName: 'chromium' },
    },
    {
      name: 'desktop',
      use: { browserName: 'chromium', viewport: { width: 1280, height: 800 } },
    },
  ],
})
