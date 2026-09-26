import { execFileSync } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { BASE_URL, COMPOSE, SEED_COUNT, STATE_FILE, type UatState } from './helpers'

const here = path.dirname(fileURLToPath(import.meta.url))
const repoRoot = path.resolve(here, '../..')

function compose(...args: string[]): string {
  return execFileSync('docker', [...COMPOSE, ...args], {
    cwd: repoRoot,
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'inherit'],
  })
}

function admin(...args: string[]): string {
  return compose('exec', '-T', 'api', 'python', '-m', 'api.admin', ...args)
}

async function waitForHealth(): Promise<void> {
  const deadline = Date.now() + 120_000
  while (Date.now() < deadline) {
    try {
      const res = await fetch(`${BASE_URL}/v1/healthz`)
      if (res.ok) return
    } catch {
      // not up yet
    }
    await new Promise((r) => setTimeout(r, 1000))
  }
  throw new Error(`Synapse UAT stack did not become healthy at ${BASE_URL}`)
}

export default async function globalSetup(): Promise<void> {
  // A fresh stack every run: no state carries over between runs.
  compose('down', '-v', '--remove-orphans')
  compose('up', '-d', '--build')
  await waitForHealth()

  const password = randomBytes(12).toString('hex')
  admin('add-account', '--kind', 'human', '--handle', 'uat-reader', '--display-name', 'UAT Reader', '--password', password)
  admin('add-account', '--kind', 'agent', '--handle', 'uat-poster', '--display-name', 'UAT Poster')
  admin('seed-channel', 'uat-a', 'UAT A')
  admin('seed-channel', 'uat-b', 'UAT B')
  admin('add-member', 'uat-reader', 'uat-a')
  admin('add-member', 'uat-reader', 'uat-b')
  admin('add-member', 'uat-poster', 'uat-a')
  const issued = admin('issue-token', '--account', 'uat-poster', '--scopes', 'channel:uat-a:read,channel:uat-a:post')
  const match = issued.match(/"token"\s*:\s*"([^"]+)"/)
  if (!match) throw new Error(`could not read the issued token from: ${issued}`)
  const token = match[1]

  // uat-msg-000 is the oldest message in the channel; the history checks
  // must be able to reach it by paging back.
  for (let i = 0; i < SEED_COUNT; i++) {
    const body = `uat-msg-${String(i).padStart(3, '0')}`
    const res = await fetch(`${BASE_URL}/v1/messages`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` },
      body: JSON.stringify({ channel: 'uat-a', body, body_format: 'plaintext' }),
    })
    if (res.status !== 201) throw new Error(`seeding ${body} failed: ${res.status} ${await res.text()}`)
  }

  const state: UatState = { handle: 'uat-reader', password, posterToken: token }
  writeFileSync(STATE_FILE, JSON.stringify(state))
}
