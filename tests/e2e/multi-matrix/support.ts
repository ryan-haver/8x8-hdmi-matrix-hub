import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { fileURLToPath } from 'node:url';
import { type APIRequestContext, expect, test as base } from '@playwright/test';

export const PORT = Number(process.env.MULTI_MATRIX_PORT ?? 18100);
export const HUB_URL = `http://127.0.0.1:${PORT}`;
export const MATRICES = ['bk-console', 'bk-pc', 'bk-rooms'] as const;
export type MatrixName = (typeof MATRICES)[number];

/** The hub's multi-matrix API and the simulated matrices, from the side of the test. */
export class Bench {
  constructor(private readonly http: APIRequestContext) {}

  async api(method: 'get' | 'put' | 'post' | 'delete', path: string, data?: unknown) {
    const answer = await this.http[method](`${HUB_URL}/api/multi-matrix${path}`, { data });
    expect(answer.ok(), await answer.text()).toBeTruthy();
    return (await answer.json()).data;
  }

  /** The input shown on each output of a matrix, as the matrix itself has it. */
  async routes(name: MatrixName): Promise<number[]> {
    const answer = await this.http.get(`${this.control(name)}/state`);
    const body = await answer.json();
    return (body.state ?? body).outputs.map((output: { source: number }) => output.source);
  }

  async faults(name: MatrixName, faults: Record<string, unknown>) {
    expect((await this.http.post(`${this.control(name)}/faults`, { data: faults })).ok()).toBeTruthy();
  }

  /** Switch an output at the matrix itself, as somebody at its front panel would. */
  async show(name: MatrixName, output: number, input: number) {
    const data = { outputs: { [output - 1]: { source: input } } };
    expect((await this.http.patch(`${this.control(name)}/state`, { data })).ok()).toBeTruthy();
  }

  private control(name: MatrixName) {
    return `http://127.0.0.1:${PORT + 4 + MATRICES.indexOf(name)}/_sim`;
  }
}

const root = fileURLToPath(new URL('../../../', import.meta.url));
const python = process.env.E2E_PYTHON ?? (process.platform === 'win32' ? '.venv/Scripts/python.exe' : 'python3');

/** A fresh installation per test. Deleting the seed devices permanently retires their IDs. */
export const test = base.extend<{ bench: Bench }>({
  bench: [
    async ({ request }, use) => {
      const hub = spawn(python, ['tools/multi_matrix_stack.py', '--port', String(PORT), '--until-eof'], {
        cwd: root, stdio: ['pipe', 'pipe', 'inherit'], windowsHide: true,
      });
      const ended = once(hub, 'close');
      try {
        let output = '';
        hub.stdout.setEncoding('utf8').on('data', (chunk) => { output += chunk; });
        await expect.poll(() => {
          if (hub.exitCode !== null) throw new Error('Simulator stack ended during startup');
          return output;
        }, { timeout: 30_000 }).toContain('[multi-matrix] ready:');
        const bench = new Bench(request);
        await expect.poll(async () => (await bench.api('get', '/devices')).map((d: { state: string }) => d.state),
          { timeout: 20_000 }).toEqual(['ready', 'ready', 'ready']);
        await use(bench);
      } finally {
        hub.stdin.end();
        expect((await ended)[0]).toBe(0);
      }
    },
    { auto: true, timeout: 60_000 },
  ],
});
export { expect };
