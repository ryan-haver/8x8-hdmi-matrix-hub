// The "All matrices" page against three simulated matrices (tools/multi_matrix_stack.py).
//   npx playwright test -c tests/e2e/multi-matrix/playwright.config.ts
// MULTI_MATRIX_PORT moves the seven ports it uses, so that two runs do not meet.
import { defineConfig, devices } from '@playwright/test';
import { HUB_URL } from './support';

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
});
