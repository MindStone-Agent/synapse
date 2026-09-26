import { execFileSync } from 'node:child_process'
import { rmSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { COMPOSE, STATE_FILE } from './helpers'

const here = path.dirname(fileURLToPath(import.meta.url))

export default async function globalTeardown(): Promise<void> {
  // SYNAPSE_UAT_KEEP=1 leaves the stack up for poking at a failure.
  if (process.env.SYNAPSE_UAT_KEEP === '1') return
  execFileSync('docker', [...COMPOSE, 'down', '-v', '--remove-orphans'], {
    cwd: path.resolve(here, '../..'),
    stdio: 'inherit',
  })
  rmSync(STATE_FILE, { force: true })
}
