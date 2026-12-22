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

  /** The seed again: every matrix answers, output n shows input n, and only the given setup and scenes exist. */
  async reset(saved: Saved) {
    for (const name of MATRICES) {
      await this.http.delete(`${this.control(name)}/faults`);
      const outputs = Object.fromEntries(Array.from({ length: 8 }, (_, n) => [n, { source: n + 1 }]));
      expect((await this.http.patch(`${this.control(name)}/state`, { data: { outputs } })).ok()).toBeTruthy();
    }
    for (const { revision, trigger } of await this.api('get', '/triggers')) {
      await this.api('delete', `/triggers/${trigger.trigger_id}?revision=${revision}`);
    }
    let left = await this.api('get', '/scenes');
    left = left.filter(({ scene }: any) => !saved.scenes.some((kept) => kept.scene.scene_id === scene.scene_id));
    // A scene can go only when no other one runs it.
    left.sort((a: any, b: any) => Number(runs(b.scene, a.scene.scene_id)) - Number(runs(a.scene, b.scene.scene_id)));
    for (const { revision, scene } of left) await this.api('delete', `/scenes/${scene.scene_id}?revision=${revision}`);
    for (const { device_id, fences } of await this.api('get', '/devices')) {
      for (const fence of fences) {
        const said = { reason: 'test reset', command_cannot_arrive: true };
        await this.api('post', `/devices/${device_id}/release`, { ...fence, ...said });
      }
    }
    const now = await this.api('get', '/setup');
    if (JSON.stringify(now.setup) !== JSON.stringify(saved.setup.setup)) {
      await this.api('put', '/setup', { revision: now.revision, setup: saved.setup.setup });
    }
    const scenes = await this.api('get', '/scenes');
    for (const { revision, scene } of saved.scenes) {
      const known = scenes.find((item: any) => item.scene.scene_id === scene.scene_id);
      if (known?.revision !== revision) {
        await this.api('put', `/scenes/${scene.scene_id}`, { revision: known?.revision ?? null, scene });
      }
    }
    await expect
      .poll(async () => (await this.api('get', '/devices')).map((device: any) => device.state), { timeout: 20_000 })
      .toEqual(['ready', 'ready', 'ready']);
  }

  async saved(): Promise<Saved> {
    return { setup: await this.api('get', '/setup'), scenes: await this.api('get', '/scenes') };
  }

  private control(name: MatrixName) {
    return `http://127.0.0.1:${PORT + 4 + MATRICES.indexOf(name)}/_sim`;
  }
}

const runs = (scene: any, sceneId: string) => scene.steps.some((step: any) => step.scene_id === sceneId);

type Saved = { setup: { revision: string; setup: any }; scenes: Array<{ revision: string; scene: any }> };
let seed: Saved | undefined;
let address = 0;

/** Every test starts from the example installation and with a request limit of its own. */
export const test = base.extend<{ bench: Bench }>({
  extraHTTPHeaders: async ({}, use) => {
    address += 1;
    await use({ 'X-Forwarded-For': `10.0.${address >> 8}.${address & 255}` });
  },
  bench: [
    async ({ request }, use) => {
      const bench = new Bench(request);
      seed ??= await bench.saved();
      await bench.reset(seed);
      await use(bench);
      await bench.reset(seed); // a failed test starts a new worker, which takes what it finds as its seed
    },
    { auto: true },
  ],
});
export { expect };
