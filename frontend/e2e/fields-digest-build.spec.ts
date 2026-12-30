import { test, expect, type Page, type Request, type Response } from '@playwright/test';
import { AUTH_STATE, asLargeDataset, expandField, expectTotal, fieldToggle } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';

// An open page follows a field's kind (the builder's own tests): the jobs poll carries the dataset's fields digest,
// and when it differs from the digest the sidebar's fields came with (X-Fields-Digest), the page asks for its fields
// again by itself, without a reload; while nothing changes it asks for nothing.
test.use({ storageState: AUTH_STATE });
test.describe.configure({ mode: 'parallel' });

type Field = { name: string; type: string };

function samples(stamp: number, prefix: string, extra: Record<string, unknown> = {}) {
    return ['a', 'b'].map((letter, index) => ({
        filepath: `g26-build-${prefix}-${letter}-${stamp}.jpg`,
        tags: ['seed'],
        metadata: {
            weeds: { type: 'class_probabilities', probPath: `g26-build-probs-${letter}-${stamp}.png`, classes: 2 },
            boxes: [{ label: 'car', bbox: [0.1, 0.1, 0.3, 0.3] }],
            segs: [{ label: 'leaf', maskPath: `g26-build-mask-${letter}-${stamp}.png` }],
            note: letter === 'a' ? 'alpha' : 'beta',
            score: index + 1,
        },
        ...extra,
    }));
}

async function write(cookie: string, id: number, body: Record<string, unknown>) {
    await apiFetch(cookie, `/datasets/${id}/samples`, { method: 'POST', body: JSON.stringify(body) });
}

// The page's own requests for its sidebar's fields (not an opened section's facets).
function sidebarFields(id: number) {
    return (request: Request) => request.method() === 'POST'
        && new URL(request.url()).pathname === `/api/datasets/${id}/field-stats`
        && !(request.postData() ?? '').includes('"fields"');
}

// The kinds each of the page's sidebar answers gave `name`, in order.
function answersFor(page: Page, id: number, name: string): string[][] {
    const answers: string[][] = [];
    page.on('response', async (response: Response) => {
        if (!sidebarFields(id)(response.request()) || !response.ok()) return;
        // An answer whose page goes (the test ends) before its body is read is left alone.
        const fields: Field[] | null = await response.json().catch(() => null);
        if (fields) answers.push(fields.filter(field => field.name === name).map(field => field.type).sort());
    });
    return answers;
}

// Until no statistics job of the dataset is queued or running and one created since `since` has succeeded.
async function statisticsEnded(cookie: string, id: number, since: number) {
    await expect.poll(async () => {
        const history = await apiFetch(cookie, `/datasets/${id}/jobs?include_system_statistics=true&limit=50`);
        const runs = (history.items as { kind: string; state: string; created_at: string }[])
            .filter(item => item.kind === 'statistics' && Date.parse(item.created_at) >= since);
        const active = await apiFetch(cookie, `/datasets/${id}/jobs/active`);
        const busy = [...active.running, ...active.resuming, ...active.waiting].some((item: { kind: string }) => item.kind === 'statistics');
        return !busy && runs.some(item => item.state === 'succeeded') && runs.every(item => item.state !== 'queued' && item.state !== 'running');
    }, { timeout: 60_000, intervals: [250] }).toBe(true);
}

async function dataset(cookie: string, name: string): Promise<number> {
    return (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name }) })).id;
}

test('fields written from elsewhere reach an open page within a poll, without a reload', async ({ page }) => {
    test.setTimeout(120_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await dataset(cookie, `g26-build-written-${stamp}`);
    try {
        const opened = page.waitForResponse(response => sidebarFields(id)(response.request()));
        await page.goto(`/datasets/${id}`);
        // The digest reaches the page with its fields, through the server the page is served by (same origin, /api).
        expect((await opened).headers()['x-fields-digest']).toMatch(/^[0-9a-f]{32}$/);
        await expect(page.getByTestId('panel-filters')).toBeVisible();

        const followed = page.waitForResponse(response => sidebarFields(id)(response.request()), { timeout: 15_000 });
        await write(cookie, id, { samples: samples(stamp, 'written') });
        const written = Date.now();
        const kinds = Object.fromEntries(((await (await followed).json()) as Field[]).map(field => [field.name, field.type]));
        test.info().annotations.push({ type: 'asked again after the write', description: `${Date.now() - written} ms` });
        expect([kinds.weeds, kinds.boxes, kinds.segs]).toEqual(['class_probabilities', 'detections', 'masks']);
        for (const name of ['weeds', 'boxes', 'segs']) await expect(page.getByTestId(`overlay-toggle-${name}`)).toBeVisible();
        for (const name of ['note', 'score']) await expect(page.getByTestId(`field-section-${name}`)).toBeVisible();
        // An open page does not follow samples written elsewhere (not this piece's): recorded, not asserted.
        test.info().annotations.push({ type: 'grid cells after following', description: String(await page.getByTestId('grid-cell').count()) });
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('a kind the statistics take away reaches an open page within a poll of the run, without a reload', async ({ page }) => {
    test.setTimeout(120_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await dataset(cookie, `g26-build-taken-${stamp}`);
    try {
        const written = samples(stamp, 'taken');
        await write(cookie, id, { samples: written });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        const weeds = answersFor(page, id, 'weeds');
        await page.goto(`/datasets/${id}`);
        await expect(page.getByTestId('overlay-toggle-weeds')).toBeVisible();
        // The page can draw an answer before this test's own listener has read it.
        await expect.poll(() => weeds.at(-1)).toEqual(['class_probabilities']);

        const since = Date.now() - 1000;
        const classified = written.map(sample => ({ ...sample, metadata: { ...sample.metadata, weeds: { label: 'weed' } } }));
        await write(cookie, id, { samples: classified, on_duplicate: 'update' });
        // The server says so once a statistics run has taken it out of the class probabilities' record.
        await expect.poll(async () => ((await apiFetch(cookie, `/datasets/${id}/field-stats`, { method: 'POST', body: '{}' })) as Field[])
            .filter(field => field.name === 'weeds').map(field => field.type), { timeout: 60_000, intervals: [250] }).toEqual(['classification']);
        await statisticsEnded(cookie, id, since);
        // The page's own answer says it within one poll (5 s) and its answer.
        await expect.poll(() => weeds.at(-1), { timeout: 7_000, intervals: [100] }).toEqual(['classification']);
        await expect(page.getByTestId('overlay-toggle-weeds')).toBeVisible();
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('writes of values, an update-mode write and statistics runs make an open page ask for no fields', async ({ page }) => {
    test.setTimeout(150_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await dataset(cookie, `g26-build-quiet-${stamp}`);
    try {
        await apiFetch(cookie, `/datasets/${id}/array-fields`, { method: 'POST', body: JSON.stringify({ field_name: 'pests' }) });
        await write(cookie, id, { samples: samples(stamp, 'quiet', { array_fields: { pests: ['aphid'] } }) });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        const opened = page.waitForResponse(response => sidebarFields(id)(response.request()));
        await page.goto(`/datasets/${id}`);
        await opened;
        await expect(page.getByTestId('overlay-toggle-weeds')).toBeVisible();

        const asked: string[] = [];
        page.on('request', request => {
            if (request.method() === 'POST' && new URL(request.url()).pathname === `/api/datasets/${id}/field-stats`) {
                asked.push(`${new Date().toISOString()} ${request.postData()}`);
            }
        });
        let since = Date.now() - 1000;
        await write(cookie, id, { samples: samples(stamp, 'more', { array_fields: { pests: ['mite'] } }) });
        await statisticsEnded(cookie, id, since);
        since = Date.now() - 1000;
        await write(cookie, id, {
            samples: samples(stamp, 'quiet', { tags: ['replaced'], array_fields: { pests: ['beetle'] } }),
            on_duplicate: 'update',
            replace_tags: true,
        });
        await statisticsEnded(cookie, id, since);
        await page.waitForTimeout(20_000);  // the one place a fixed wait is the assertion
        expect(asked).toEqual([]);
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});

test('what the person has open stays when the page follows: an opened section and the filter', async ({ page, context }) => {
    test.setTimeout(120_000);
    const cookie = await adminLogin();
    const stamp = Date.now();
    const id = await dataset(cookie, `g26-build-kept-${stamp}`);
    try {
        await write(cookie, id, { samples: samples(stamp, 'kept') });
        await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
        await asLargeDataset(context, id);  // sections start collapsed, so an opened one is the person's
        await page.goto(`/datasets/${id}?q=${encodeURIComponent('score >= 2')}`);
        await expectTotal(page, 1);
        await expandField(page, 'note');

        const followed = page.waitForRequest(sidebarFields(id), { timeout: 15_000 });
        await write(cookie, id, { samples: [{ filepath: `g26-build-kept-c-${stamp}.jpg`, metadata: { kind: { label: 'x' }, score: 0 } }] });
        await followed;
        await expect(page.getByTestId('overlay-toggle-kind')).toBeVisible();
        await expect(fieldToggle(page, 'note')).toHaveAttribute('aria-expanded', 'true');
        await expectTotal(page, 1);
    } finally {
        await deleteDatasetAndWait(cookie, id, 60_000);
    }
});
