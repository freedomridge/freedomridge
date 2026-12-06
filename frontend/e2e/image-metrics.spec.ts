// Image metrics computed by a job on the server (contract g14, first pull request, section 4), as the page meets it:
// Dataset Settings, the tab "Image metrics", its counts (rule 1.2), Start, "compute again for all" with its warning,
// the run's progress in place of Start while it is unfinished, the Jobs indicator naming the job "Image metrics" with
// its progress and Cancel, the sidebar showing the new fields when the run ends, and what the page says of the
// samples the run left alone. Written from the contract, not from the code.
//
// The dataset of each test is the spec's own: four small PNG images whose files the test writes into the server's
// data root (FRIDGE_DATA_ROOT, which scripts/ci_local.sh exports; else <repository>/data, where the backend of ci.yml's
// e2e job looks, it being started at the repository's root), an image whose file is missing, a video and an audio
// file (no files: a run never reads them). So five samples are of a run's kinds and two are video or audio; a run
// computes four and leaves one, which could not be read. The files are removed and the dataset deleted afterwards.
//
// Two tests start their run through the API as the page's own user, not by the tab's Start, and open the tab while
// it is unfinished: the tab follows a run it did not start, and shows its end when it ends (contract 10.8, P2), a
// cancelled run's too. For a cancelled run no wording is pinned: the tab is asked to say "cancelled" (or "canceled").
//
// The tab's line for a run waiting for memory (contract 10.17, C) is asked with the job's record stood in: a running job
// whose message waits for memory for a sample, then one whose message does not.
//
// 4.3's words for samples short of memory (contract 10.6: "not enough free memory") are asked with a stubbed result:
// the run's end, where the page reads it (the run's request answered with its end, and GET /api/jobs/{id}), is given one
// sample short of memory, since a real wait for memory cannot be made from the browser.
//
// To see a run unfinished for as long as the test needs, one image's row is held (SELECT ... FOR UPDATE) by a
// transaction of the backend's own Python on the e2e database, as stored-values.ts writes to it: a unit of the run
// waits for that row when it writes, so the run stays unfinished until the test lets the row go. The command checks
// first that its database is the one the e2e API serves, and touches only the spec's own dataset.
//
// The page's fixed points are contract 9.9's: the tab is named "Image metrics"; the button's name begins "Start"; the
// option is a checkbox labelled "compute again for all", whose warning contains "overwrite" (shown beside it at all
// times, 10.5); progress shows as "N / total" or "N of total", the total known from the request on (9.2); 4.3's
// message is in the tab and contains each count that is not zero and, where that count is not zero, "could not be
// read". Whoever can open Dataset Settings sees the tab and its counts; Start and the option need edit level. The
// run's lane is labelled "Background" in the Jobs indicator (9.10); a run whose unit waits on the held row shows
// "Running" or "Waiting to retry" there (10.5). The counts themselves have no wording: they are asked of the tab as
// the numbers it shows.
import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import zlib from 'node:zlib';
import { test, expect, type Locator, type Page, type Request } from '@playwright/test';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { createUser, openSettings, share, signIn, stamp } from './access-helpers';
import { AUTH_STATE, expectTotal } from './helpers';
import { ROOT, backendPython, e2eDatabaseUrl } from './regions-fixture';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

// A route's own fetch that is still on its way when its test ends rejects ("Test ended"), and Playwright counts that
// against whichever test is running by then. So every test ends its routes itself.
test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

const IMAGES = ['img-0.png', 'img-1.png', 'img-2.png', 'img-3.png'];
const COLOURS: Array<[number, number, number]> = [[200, 100, 50], [30, 60, 90], [120, 120, 120], [10, 220, 140]];
const OF_RUN_KINDS = 5;
const METRICS = ['brightness', 'blurriness', 'contrast', 'entropy', 'salt_and_pepper', 'saturation', 'pct_underexposed', 'pct_overexposed'];

// --- Files ---

const CRC_TABLE = Array.from({ length: 256 }, (_, n) => {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    return c >>> 0;
});

function crc32(bytes: Buffer): number {
    let c = 0xffffffff;
    for (const byte of bytes) c = CRC_TABLE[(c ^ byte) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
}

function pngChunk(type: string, data: Buffer): Buffer {
    const length = Buffer.alloc(4);
    length.writeUInt32BE(data.length);
    const body = Buffer.concat([Buffer.from(type, 'ascii'), data]);
    const crc = Buffer.alloc(4);
    crc.writeUInt32BE(crc32(body));
    return Buffer.concat([length, body, crc]);
}

/** A PNG of one flat colour, width x height. */
function flatPng(width: number, height: number, [r, g, b]: [number, number, number]): Buffer {
    const header = Buffer.alloc(13);
    header.writeUInt32BE(width, 0);
    header.writeUInt32BE(height, 4);
    header.writeUInt8(8, 8); // bit depth
    header.writeUInt8(2, 9); // colour type: RGB
    const row = Buffer.alloc(1 + width * 3);
    for (let x = 0; x < width; x++) row.set([r, g, b], 1 + x * 3);
    const raw = Buffer.concat(Array.from({ length: height }, () => row));
    const signature = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    return Buffer.concat([signature, pngChunk('IHDR', header), pngChunk('IDAT', zlib.deflateSync(raw)), pngChunk('IEND', Buffer.alloc(0))]);
}

/** The server's data root, as the e2e backend has it. */
function dataRoot(): string {
    return process.env.FRIDGE_DATA_ROOT || path.join(ROOT, 'data');
}

// --- The spec's own dataset ---

type Fixture = { cookie: string; datasetId: number; ids: Record<string, number>; folder: string };

async function withDataset(run: (fixture: Fixture) => Promise<void>) {
    const cookie = await adminLogin();
    const folder = path.join(dataRoot(), `e2e-image-metrics-${randomUUID()}`);
    fs.mkdirSync(folder, { recursive: true });
    IMAGES.forEach((name, k) => fs.writeFileSync(path.join(folder, name), flatPng(16, 12, COLOURS[k])));
    const names = [...IMAGES, 'lost.png', 'clip.mp4', 'voice.wav'];
    const dataset = await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-image-metrics-${stamp()}` }) });
    try {
        const added = await apiFetch(cookie, `/datasets/${dataset.id}/samples`, {
            method: 'POST',
            body: JSON.stringify({ samples: names.map(name => ({ filepath: path.join(folder, name), metadata: {} })) }),
        });
        const ids = Object.fromEntries(names.map((name, k) => [name, added.ids[k] as number]));
        await run({ cookie, datasetId: dataset.id, ids, folder });
    } finally {
        await deleteDatasetAndWait(cookie, dataset.id, 120_000);
        for (const name of IMAGES) fs.rmSync(path.join(folder, name), { force: true });
        fs.rmdirSync(folder);
    }
}

// Holds one sample's row (SELECT ... FOR UPDATE) in a transaction until its stdin closes. argv[1]: {"dataset": id,
// "name": its name, "sample": id}. Prints "held" once the row is held.
const HOLD = `
import asyncio, json, sys
import asyncpg
from backend.database import DATABASE_URL

async def main():
    request = json.loads(sys.argv[1])
    connection = await asyncpg.connect(DATABASE_URL, timeout=5)
    try:
        async with connection.transaction():
            if await connection.fetchval('SELECT id FROM datasets WHERE name = $1', request['name']) != request['dataset']:
                sys.exit("The backend command's database is not the one the e2e API serves: set DATABASE_URL to it")
            held = await connection.fetchval(
                'SELECT id FROM samples WHERE dataset_id = $1 AND id = $2 FOR UPDATE', request['dataset'], request['sample'])
            if held is None:
                sys.exit('The sample is not the dataset\\'s')
            print('held', flush=True)
            await asyncio.get_running_loop().run_in_executor(None, sys.stdin.read)
    finally:
        await connection.close()

asyncio.run(main())
`;

/** Holds the sample's row until `release()`. */
async function holdRow(fixture: Fixture, sampleId: number): Promise<{ release: () => Promise<void> }> {
    const { name } = await apiFetch(fixture.cookie, `/datasets/${fixture.datasetId}`);
    const python = backendPython();
    if (!python) throw new Error('No Python environment with the backend found (VIRTUAL_ENV, .venv-e2e or .venv at the repository root)');
    const databaseUrl = e2eDatabaseUrl();
    const child: ChildProcessWithoutNullStreams = spawn(
        python,
        ['-c', HOLD, JSON.stringify({ dataset: fixture.datasetId, name, sample: sampleId })],
        { cwd: ROOT, env: databaseUrl ? { ...process.env, DATABASE_URL: databaseUrl } : process.env, stdio: 'pipe' },
    );
    let stderr = '';
    child.stderr.on('data', chunk => { stderr += String(chunk); });
    const exited = new Promise<void>(resolve => child.on('exit', () => resolve()));
    await new Promise<void>((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`The row was not held within 30 s: ${stderr}`)), 30_000);
        child.stdout.on('data', chunk => {
            if (String(chunk).includes('held')) { clearTimeout(timer); resolve(); }
        });
        child.on('exit', code => { clearTimeout(timer); reject(new Error(`Holding the row ended (${code}): ${stderr}`)); });
    });
    return {
        release: async () => {
            child.stdin.end();
            const timer = setTimeout(() => child.kill('SIGKILL'), 30_000);
            await exited;
            clearTimeout(timer);
        },
    };
}

// --- The page ---

async function openImageMetrics(page: Page, datasetId: number): Promise<Locator> {
    await page.goto(`/datasets/${datasetId}`);
    await expectTotal(page, IMAGES.length + 3);
    const dialog = await openSettings(page);
    const tab = dialog.getByRole('button', { name: 'Image metrics', exact: true });
    await expect(tab).toBeVisible();
    await tab.click();
    return dialog;
}

function startButton(scope: Page | Locator): Locator {
    return scope.getByRole('button', { name: /^Start/ });
}

function recomputeOption(scope: Page | Locator): Locator {
    return scope.getByRole('checkbox', { name: /compute again for all/i });
}

function isRunRequestUrl(datasetId: number) {
    return (url: URL) => url.pathname.endsWith(`/datasets/${datasetId}/image-metrics`);
}

function isRunRequest(datasetId: number) {
    return (request: Request) => request.method() === 'POST' && new URL(request.url()).pathname.endsWith(`/datasets/${datasetId}/image-metrics`);
}

function isCountsRequest(datasetId: number) {
    return (request: Request) => request.method() === 'GET' && new URL(request.url()).pathname.endsWith(`/datasets/${datasetId}/image-metrics`);
}

async function expectNumbers(scope: Locator, ...numbers: number[]) {
    for (const n of numbers) await expect(scope).toContainText(new RegExp(`(^|\\D)${n}(\\D|$)`), { timeout: 60_000 });
}

async function runsOf(cookie: string, datasetId: number): Promise<Array<{ id: string; kind: string; state: string }>> {
    const page = await apiFetch(cookie, `/datasets/${datasetId}/jobs?limit=50`);
    return page.items.filter((job: { kind: string }) => job.kind === 'image_metrics');
}

async function runEnded(cookie: string, datasetId: number, timeout = 120_000) {
    await expect.poll(async () => (await runsOf(cookie, datasetId)).map(job => job.state), { timeout })
        .toEqual([expect.stringMatching(/^(succeeded|failed|cancelled)$/)]);
}

/** A run asked for through the API, as the page's user, not by the tab's Start; its job id. */
async function startThroughApi(fixture: Fixture): Promise<string> {
    const answer = await apiFetch(fixture.cookie, `/datasets/${fixture.datasetId}/image-metrics`, {
        method: 'POST', body: JSON.stringify({ recompute: false }),
    });
    return String(answer.job_id);
}

/** The progress of a run of the spec's five samples, as 9.9 has it in the tab. */
const PROGRESS = new RegExp(`\\d+\\s*(/|of)\\s*${OF_RUN_KINDS}`);

// --- 4.1 to 4.3 ---

test('an editor sees the counts, starts a run, and when it ends the page shows the new fields and what it left alone', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        const dialog = await openImageMetrics(page, fixture.datasetId);
        // 1.2: five of a run's kinds, none with the numbers, five lacking them, two video or audio.
        await expectNumbers(dialog, OF_RUN_KINDS, 0, 2);
        await expect(startButton(dialog)).toBeVisible();
        const asked = page.waitForRequest(isRunRequest(fixture.datasetId));
        await startButton(dialog).click();
        expect((await asked).postDataJSON()).toEqual({ recompute: false });
        await runEnded(fixture.cookie, fixture.datasetId);
        expect((await runsOf(fixture.cookie, fixture.datasetId))[0].state).toBe('succeeded');
        // 1.2 asked again when the run ends: four have the numbers, one lacks them.
        await expectNumbers(dialog, IMAGES.length, 1);
        await expect(startButton(dialog)).toBeVisible({ timeout: 60_000 });
        // 4.3 (9.9): in the tab, each count that is not zero (computed 4, could not be read 1, video or audio 2), and why.
        await expect(dialog).toContainText('could not be read', { timeout: 60_000 });
        await expectNumbers(dialog, IMAGES.length, 1, 2);
        // 4.2: the sidebar shows the new fields, with their ranges, without a reload.
        await page.keyboard.press('Escape');
        for (const name of METRICS) {
            const section = page.getByTestId(`field-section-${name}`);
            await expect(section).toBeVisible({ timeout: 60_000 });
            await expect(section.getByTestId('pending-field')).toHaveCount(0, { timeout: 60_000 });
        }
    });
});

test('while a run is unfinished the tab shows its progress in place of Start, the Jobs indicator names it with Cancel, and Cancel stops it', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        const hold = await holdRow(fixture, fixture.ids[IMAGES[0]]);
        try {
            const dialog = await openImageMetrics(page, fixture.datasetId);
            const asked = page.waitForRequest(isRunRequest(fixture.datasetId));
            await startButton(dialog).click();
            await asked;
            // 4.1: progress in place of the button, the run's five samples as its total.
            await expect(dialog).toContainText(PROGRESS, { timeout: 60_000 });
            await expect(startButton(dialog)).toHaveCount(0);
            await page.keyboard.press('Escape');
            // 4.2: the Jobs indicator names the job, shows its progress and Cancel.
            const indicator = page.getByTestId('dataset-jobs');
            await expect(indicator).toContainText('Image metrics', { timeout: 60_000 });
            await indicator.locator('summary').click();
            const row = indicator.getByTestId('dataset-job').filter({ hasText: 'Image metrics' });
            // 10.5: its unit's write waits on the held row and is tried again, so either word.
            await expect(row).toContainText(/Running|Waiting to retry/, { timeout: 60_000 });
            await expect(row).toContainText(new RegExp(`\\d+ / ${OF_RUN_KINDS}`));
            await expect(row).toContainText('Background'); // 9.10: the lane's label
            await row.getByRole('button', { name: 'Cancel', exact: true }).click();
            await row.getByRole('button', { name: 'Cancel job' }).click();
            await expect.poll(async () => (await runsOf(fixture.cookie, fixture.datasetId))[0]?.state, { timeout: 120_000 })
                .toBe('cancelled');
        } finally {
            await hold.release();
        }
        await runEnded(fixture.cookie, fixture.datasetId);
        // Ended: Start is back in the tab.
        const dialog = await openSettings(page);
        await dialog.getByRole('button', { name: 'Image metrics', exact: true }).click();
        await expect(startButton(dialog)).toBeVisible({ timeout: 60_000 });
    });
});

test('"compute again for all" warns that values are overwritten before it starts, and asks for recompute', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        const dialog = await openImageMetrics(page, fixture.datasetId);
        await recomputeOption(dialog).check();
        // 0.2, 9.9, 10.5: before the run is asked for the page says that values, computed and typed alike, are
        // overwritten (the words are beside the option at all times; not asked absent before the tick).
        await expect(dialog).toContainText(/overwrite/i);
        const asked = page.waitForRequest(isRunRequest(fixture.datasetId));
        await startButton(dialog).click();
        expect((await asked).postDataJSON()).toEqual({ recompute: true });
        await runEnded(fixture.cookie, fixture.datasetId);
    });
});

test('the counts are asked when the tab opens and when a run ends, never on a timer', async ({ page }) => {
    test.setTimeout(120_000);
    await withDataset(async fixture => {
        let asked = 0;
        page.on('request', request => { if (isCountsRequest(fixture.datasetId)(request)) asked += 1; });
        await openImageMetrics(page, fixture.datasetId);
        await expect.poll(() => asked).toBeGreaterThan(0);
        const opened = asked;
        // Two polls of the Jobs indicator (every five seconds) go by with the tab open and no run ending.
        const isPoll = (request: Request) => new URL(request.url()).pathname.endsWith(`/datasets/${fixture.datasetId}/jobs/active`);
        await page.waitForRequest(isPoll, { timeout: 30_000 });
        await page.waitForRequest(isPoll, { timeout: 30_000 });
        expect(asked).toBe(opened);
    });
});

test('a viewer sees the tab and its counts, and no Start button nor "compute again for all"', async ({ browser }) => {
    test.setTimeout(120_000);
    await withDataset(async fixture => {
        const viewer = await createUser(fixture.cookie, `e2e-metrics-viewer-${stamp()}`);
        await share(fixture.cookie, fixture.datasetId, { user_id: viewer.id }, 'view');
        const { context, page } = await signIn(browser, viewer);
        try {
            await page.goto(`/datasets/${fixture.datasetId}`);
            await expectTotal(page, IMAGES.length + 3);
            const dialog = await openSettings(page);
            const tab = dialog.getByRole('button', { name: 'Image metrics', exact: true });
            await expect(tab).toBeVisible();
            await tab.click();
            await expectNumbers(dialog, OF_RUN_KINDS, 0, 2);
            await expect(startButton(dialog)).toHaveCount(0);
            await expect(recomputeOption(dialog)).toHaveCount(0);
        } finally {
            await context.close();
            await apiFetch(fixture.cookie, `/users/${viewer.id}`, { method: 'DELETE' });
        }
    });
});

// --- 10.6: short of memory in 4.3's message ---

/** The run's result, as if one sample had been short of memory (10.6): its count and its named entry. */
function withShortOfMemory(result: Record<string, unknown>): Record<string, unknown> {
    const named = (result.named as Record<string, unknown> | undefined) ?? {};
    return {
        ...result,
        short_of_memory: 1,
        named: {
            ...named,
            short_of_memory: [{ id: 1, filepath: 'stand-in.png', needed: 200_000_000, free: 60_000_000, pixels: 5_000_000 }],
        },
    };
}

test('when a run ends with a sample short of memory, the tab says there was not enough free memory', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        // The result is stubbed where the page can read a run's end: the run's request answered with its end, and the
        // job's status (GET /api/jobs/{id}). A real wait for memory cannot be made from the browser.
        await page.route(isRunRequestUrl(fixture.datasetId), async route => {
            if (route.request().method() !== 'POST') return route.continue();
            const response = await route.fetch();
            const body = await response.json().catch(() => null);
            if (response.status() !== 200 || !body || typeof body.computed !== 'number') return route.fulfill({ response });
            return route.fulfill({ response, json: withShortOfMemory(body) });
        });
        await page.route(/\/api\/jobs\/[0-9a-f-]{36}$/, async route => {
            if (route.request().method() !== 'GET') return route.continue();
            const response = await route.fetch();
            const body = await response.json().catch(() => null);
            if (!body || body.kind !== 'image_metrics' || !body.result) return route.fulfill({ response });
            return route.fulfill({ response, json: { ...body, result: withShortOfMemory(body.result) } });
        });
        const dialog = await openImageMetrics(page, fixture.datasetId);
        await startButton(dialog).click();
        await runEnded(fixture.cookie, fixture.datasetId);
        await expect(dialog).toContainText('not enough free memory', { timeout: 60_000 });
    });
});

// --- 10.17 (C): the tab shows the run's wait for memory ---

test('while the run it follows waits for memory the tab says so with the sample, and the line goes when the wait ends', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        const hold = await holdRow(fixture, fixture.ids[IMAGES[0]]);
        let held = true;
        const release = async () => { if (held) { held = false; await hold.release(); } };
        try {
            const jobId = await startThroughApi(fixture);
            // The job's record stood in: running, 2 of 5 samples examined, its message waiting for memory or not.
            const sample = 987_654;
            const waiting = `Image metrics: 2 of ${OF_RUN_KINDS} samples examined; waiting for memory for sample ${sample}: `
                + 'it needs 300 MiB; 120 MiB were free when it began to wait';
            const plain = `Image metrics: 2 of ${OF_RUN_KINDS} samples examined`;
            let message = waiting;
            await page.route(new RegExp(`/api/jobs/${jobId}$`), async route => {
                if (route.request().method() !== 'GET') return route.continue();
                const response = await route.fetch();
                const body = await response.json();
                return route.fulfill({
                    response,
                    json: { ...body, state: 'running', progress: { done: 2, total: OF_RUN_KINDS, message } },
                });
            });
            // The same record where the page lists the dataset's unfinished jobs.
            await page.route(new RegExp(`/api/datasets/${fixture.datasetId}/jobs/active`), async route => {
                const response = await route.fetch();
                const body = await response.json();
                const standIn = (job: { id: string }) => (job.id === jobId
                    ? { ...job, state: 'running', progress: { done: 2, total: OF_RUN_KINDS, message } }
                    : job);
                const lists = Object.fromEntries(['running', 'resuming', 'waiting']
                    .map(key => [key, (body[key] ?? []).map(standIn)]));
                return route.fulfill({ response, json: { ...body, ...lists } });
            });
            const dialog = await openImageMetrics(page, fixture.datasetId);
            await expect(dialog).toContainText(PROGRESS, { timeout: 60_000 });
            await expect(dialog).toContainText(/waiting for memory/i, { timeout: 60_000 });
            await expect(dialog).toContainText(String(sample));
            message = plain;
            await expect(dialog).not.toContainText(/waiting for memory/i, { timeout: 60_000 });
            await expect(dialog).toContainText(PROGRESS);
        } finally {
            await release();
        }
        await runEnded(fixture.cookie, fixture.datasetId);
    });
});

// --- 10.8 (P2): the tab follows a run it did not start ---

test('the tab follows a run started elsewhere and shows its end message when it ends, without being opened again', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        const hold = await holdRow(fixture, fixture.ids[IMAGES[0]]);
        let held = true;
        const release = async () => { if (held) { held = false; await hold.release(); } };
        try {
            await startThroughApi(fixture);
            const dialog = await openImageMetrics(page, fixture.datasetId);
            await expect(dialog).toContainText(PROGRESS, { timeout: 60_000 });
            await expect(startButton(dialog)).toHaveCount(0);
            await release();
            await runEnded(fixture.cookie, fixture.datasetId);
            expect((await runsOf(fixture.cookie, fixture.datasetId))[0].state).toBe('succeeded');
            // 4.3 and 9.9, in the same open tab: lost.png could not be read.
            await expect(dialog).toContainText('could not be read', { timeout: 60_000 });
            await expect(startButton(dialog)).toBeVisible({ timeout: 60_000 });
        } finally {
            await release();
        }
    });
});

test('the tab follows a run started elsewhere and, when it is cancelled, says so', async ({ page }) => {
    test.setTimeout(240_000);
    await withDataset(async fixture => {
        const hold = await holdRow(fixture, fixture.ids[IMAGES[0]]);
        let held = true;
        const release = async () => { if (held) { held = false; await hold.release(); } };
        try {
            const jobId = await startThroughApi(fixture);
            const dialog = await openImageMetrics(page, fixture.datasetId);
            await expect(dialog).toContainText(PROGRESS, { timeout: 60_000 });
            await apiFetch(fixture.cookie, `/jobs/${jobId}/cancel`, { method: 'POST' });
            await expect.poll(async () => (await runsOf(fixture.cookie, fixture.datasetId))[0]?.state, { timeout: 120_000 })
                .toBe('cancelled');
            await release();
            // Not back to Start in silence: the tab says the run was cancelled.
            await expect(dialog).toContainText(/cancelled|canceled/i, { timeout: 60_000 });
            await expect(startButton(dialog)).toBeVisible({ timeout: 60_000 });
        } finally {
            await release();
        }
    });
});
