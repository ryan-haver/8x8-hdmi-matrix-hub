// The "All matrices" page against three simulated matrices (tools/multi_matrix_stack.py).
//   npx playwright test -c tests/e2e/multi-matrix/playwright.config.ts
// MULTI_MATRIX_PORT moves the seven ports it uses, so that two runs do not meet.
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig, devices } from '@playwright/test';
import { HUB_URL, PORT } from './support';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '..', '..', '..');
const python = process.env.E2E_PYTHON ?? (process.platform === 'win32' ? '.venv/Scripts/python.exe' : 'python3');

export default defineConfig({
  testDir: '.',
  outputDir: '../../../test-results/multi-matrix',
  workers: 1, // one hub with one set of matrices
  forbidOnly: !!process.env.CI,
  timeout: 30_000,
  expect: { timeout: 10_000 },
  reporter: [['list']],
  use: {
    ...devices['Desktop Chrome'],
    baseURL: HUB_URL,
    locale: 'en-US',
    timezoneId: 'UTC',
    colorScheme: 'dark',
    trace: 'retain-on-failure',
    serviceWorkers: 'block',
  },
  webServer: {
    command: `"${python}" tools/multi_matrix_stack.py --port ${PORT}`,
    cwd: ROOT,
    url: `${HUB_URL}/api/health`,
    timeout: 60_000,
    reuseExistingServer: false,
  },
});
