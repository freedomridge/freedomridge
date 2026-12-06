import { randomUUID } from 'node:crypto';
import { test, expect, type Browser, type Page, type Response } from '@playwright/test';
import { adminLogin, apiFetch, API, readState } from './api';
import { AUTH_STATE } from './helpers';

// A dataset the user may not open (403), or one that doesn't exist (404), refuses every panel's request as it refuses
// its own record. A panel whose refusal arrived first drew it for a moment (the grid's "unavailable" panel with the
// server's words, a line about a job and a Retry; the histogram's and the map's Retry; the duplicates' "retry"; the
// top bar's "Count unavailable"), until the page's one message replaced everything. Here the record's answer is held
// until every panel's request has failed, so the order is the test's: until the record answers, each panel shows its
// loading state, and nothing of the kind is ever added to the page. A panel's failure on a dataset the user can open
// still shows, once the record has answered.
test.use({ storageState: AUTH_STATE });

const LAYOUT_KEY = 'fridge-panel-layout-v2';
const leaf = (id: string, panelType: string) => ({ id, type: 'leaf', data: { panelType } });
const row = (id: string, children: object[]) => ({ id, type: 'group', direction: 'horizontal', children });
// Every panel but the map, which waits for its style from Mapbox and has a test of its own below.
const PANELS_LAYOUT = {
    id: 'root', type: 'group', direction: 'vertical', children: [
        row('top', [leaf('filters', 'filters'), leaf('grid', 'grid'), leaf('histogram', 'histogram')]),
        row('bottom', [
            leaf('embeddings', 'embeddings'), leaf('duplicates', 'duplicates'), leaf('concepts', 'concepts'),
            leaf('sparse', 'sparse-sample'),
        ]),
    ],
};
const MAP_LAYOUT = row('root', [leaf('grid', 'grid'), leaf('map', 'map')]);
const HISTOGRAM_LAYOUT = row('root', [leaf('grid', 'grid'), leaf('histogram', 'histogram')]);

// What a panel showed of a refusal: the server's words, the grid's line about a job, a Retry, a failure, a toast.
const REFUSAL_SHOWN = [
    /Access denied for this dataset/, /Dataset not found/, /when the job finishes/,
    /retry/i, /failed/i, /unavailable/i, /couldn.t/i,
];

const OBJECT_PROBE = JSON.stringify({ logic: 'AND', filters: [{ field: 'media_type', operator: '=', value: 'object' }] });
const path = (response: Response) => new URL(response.url()).pathname;

async function useLayout(page: Page, layout: object) {
    await page.addInitScript(([key, value]) => localStorage.setItem(key, value), [LAYOUT_KEY, JSON.stringify(layout)] as const);
}

/** The page's requests for `datasetId` that a panel of PANELS_LAYOUT makes as it opens, each once it has failed. */
function panelsRefused(page: Page, datasetId: number) {
    const at = `/api/datasets/${datasetId}`;
    const failed = (match: (response: Response) => boolean) =>
        page.waitForResponse(response => response.status() >= 400 && match(response)).then(response => response.finished());
    const query = (response: Response, limit: number) => {
        if (path(response) !== `${at}/samples/query`) return false;
        const body = response.request().postDataJSON() as { limit?: number; filters?: unknown };
        return body.limit === limit && JSON.stringify(body.filters) !== OBJECT_PROBE;
    };
    return Promise.all([
        failed(response => query(response, 0)),  // the count, the top bar's and the grid's
        failed(response => query(response, 200)),  // the grid's first page
        failed(response => path(response) === `${at}/histogram`),
        failed(response => path(response) === `${at}/hashes/stats`),
        failed(response => path(response) === `${at}/concepts`),
        failed(response => path(response) === `${at}/sparse-sample/available-fields`),
        failed(response => path(response) === `${at}/embeddings/fields`),
    ]);
}

/** Holds the answer to `datasetId`'s record until the returned function is called. */
async function holdRecord(page: Page, datasetId: number) {
    let release = () => {};
    const released = new Promise<void>(resolve => { release = resolve; });
    await page.route(url => url.pathname === `/api/datasets/${datasetId}`, async route => {
        if (route.request().method() === 'GET') await released;
        await route.continue();
    });
    return release;
}

/** Records every text the page adds or changes from its start, so a refusal shown for a moment still counts. */
async function recordTexts(page: Page) {
    await page.addInitScript(() => {
        const seen: string[] = [];
        (window as unknown as { __seen: string[] }).__seen = seen;
        new MutationObserver(records => records.forEach(record => {
            if (record.type === 'characterData') seen.push(record.target.textContent ?? '');
            record.addedNodes.forEach(node => seen.push(node.textContent ?? ''));
        })).observe(document, { childList: true, subtree: true, characterData: true });
    });
    return async () => {
        const seen = await page.evaluate(() => (window as unknown as { __seen: string[] }).__seen);
        return seen.filter(text => REFUSAL_SHOWN.some(shown => shown.test(text)));
    };
}

/** Waits until none of the page's requests for `datasetId` is still on its way. */
function trackRequests(page: Page, datasetId: number) {
    const open = new Set<unknown>();
    const mine = (url: string) => new URL(url).pathname.startsWith(`/api/datasets/${datasetId}`);
    page.on('request', request => { if (mine(request.url())) open.add(request); });
    page.on('requestfinished', request => open.delete(request));
    page.on('requestfailed', request => open.delete(request));
    return () => expect.poll(() => open.size, { timeout: 15_000 }).toBe(0);
}

/** Lets the page take in what it has been answered: its query notifications run on a timer, then React renders. */
const settle = (page: Page) => page.evaluate(() => new Promise(resolve => {
    setTimeout(() => requestAnimationFrame(() => requestAnimationFrame(resolve)), 0);
}));

test.describe('a dataset the user may not open, or one that does not exist', () => {
    const firstPassword = 'E2e-Refused-Build-Pw-2026!';
    const password = `${firstPassword}-2`;
    const username = `e2e_refused_build_${randomUUID().slice(0, 8)}`;
    let cookie = '';
    let privateId = 0;
    let userId = 0;

    test.beforeAll(async () => {
        cookie = await adminLogin();
        const name = `e2e-refused-build-${randomUUID()}`;
        privateId = (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name, is_global: false }) })).id;
        const user = { username, password: firstPassword, role: 'guest' };
        userId = (await apiFetch(cookie, '/users', { method: 'POST', body: JSON.stringify(user) })).id;
        // A new account changes its password first; until then every dataset is refused for that reason.
        const login = await fetch(`${API}/auth/login`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password: firstPassword }),
        });
        expect(login.ok).toBeTruthy();
        const session = (login.headers.get('set-cookie') ?? '').match(/session_id=[^;]+/)?.[0] ?? '';
        const change = { current_password: firstPassword, new_password: password };
        await apiFetch(session, '/auth/change-password', { method: 'POST', body: JSON.stringify(change) });
    });
    test.afterAll(async () => {
        if (userId) await apiFetch(cookie, `/users/${userId}`, { method: 'DELETE' });
        if (privateId) await apiFetch(cookie, `/datasets/${privateId}`, { method: 'DELETE' });
    });

    // A page signed in as the guest, who may open none of the admin's private datasets.
    async function guestPage(browser: Browser) {
        const context = await browser.newContext({ storageState: { cookies: [], origins: [] } });
        const page = await context.newPage();
        expect((await page.request.post('/api/auth/login', { data: { username, password } })).ok()).toBeTruthy();
        return { context, page };
    }

    for (const refusal of [
        { status: 403, message: /don't have access/, dataset: () => privateId },
        // An id past any dataset a test run makes.
        { status: 404, message: /doesn't exist/, dataset: () => 2_000_000_000 },
    ]) {
        test(`every panel shows its loading state until the record's ${refusal.status} answers, then the one message`, async ({ browser }) => {
            const { context, page } = await guestPage(browser);
            const id = refusal.dataset();
            expect((await page.request.get(`/api/datasets/${id}`)).status()).toBe(refusal.status);
            await useLayout(page, PANELS_LAYOUT);
            const shown = await recordTexts(page);
            const settled = trackRequests(page, id);
            const release = await holdRecord(page, id);
            const refused = panelsRefused(page, id);

            await page.goto(`/datasets/${id}`);
            await refused;
            await settle(page);
            // Each panel as it is while it loads.
            await expect(page.getByTestId('total-samples')).toHaveText('Counting…');
            const grid = page.getByTestId('panel-grid');
            await expect(grid.getByTestId('grid-view-count')).toHaveText('Counting…');
            await expect(grid).toContainText('Loading samples...');
            await expect(grid.getByTestId('grid-unavailable')).toHaveCount(0);
            await expect(page.getByTestId('panel-histogram')).toContainText('Loading histogram…');
            await expect(page.getByTestId('panel-duplicates')).toContainText('Loading hash data...');
            await expect(page.getByTestId('panel-concepts')).toContainText('Loading concepts…');
            await expect(page.getByTestId('panel-sparse-sample')).toContainText('Loading fields...');
            expect(await shown()).toEqual([]);

            release();
            await expect(page.getByTestId('dataset-unavailable')).toHaveText(refusal.message);
            await settled();
            expect(await shown()).toEqual([]);
            await context.close();
        });
    }

    test("the map shows its loading state until the record's refusal answers", async ({ browser }) => {
        const { context, page } = await guestPage(browser);
        await useLayout(page, MAP_LAYOUT);
        const shown = await recordTexts(page);
        const settled = trackRequests(page, privateId);
        const release = await holdRecord(page, privateId);
        // The map asks for its points once its style has loaded from Mapbox; without a token it says so instead.
        const points = `/api/datasets/${privateId}/map_points`;
        const mapAnswer = page.waitForResponse(response => path(response) === points, { timeout: 30_000 }).catch(() => null);
        const noToken = page.getByText(/NEXT_PUBLIC_MAPBOX_TOKEN/).waitFor({ timeout: 30_000 })
            .then(() => 'no token' as const, () => null);

        await page.goto(`/datasets/${privateId}`);
        const first = await Promise.race([mapAnswer, noToken]);
        if (first === 'no token') {
            await context.close();
            test.skip(true, 'No Mapbox token configured');
            return;
        }
        expect(first, 'the map asked for its points').not.toBeNull();
        expect(first!.status()).toBe(403);
        await first!.finished();
        await settle(page);
        await expect(page.getByTestId('panel-map')).toContainText('Loading map data...');
        expect(await shown()).toEqual([]);

        release();
        await expect(page.getByTestId('dataset-unavailable')).toHaveText(/don't have access/);
        await settled();
        expect(await shown()).toEqual([]);
        await context.close();
    });
});

test("on a dataset the user can open, a panel's refusal shows once the record has answered", async ({ page }) => {
    const { datasetId } = readState();
    await useLayout(page, HISTOGRAM_LAYOUT);
    const release = await holdRecord(page, datasetId);
    // A refusal is not asked again (a 4xx isn't retried), so the panel has its failure at once.
    const histogram = `/api/datasets/${datasetId}/histogram`;
    await page.route(url => url.pathname === histogram, route => route.fulfill({
        status: 403, json: { detail: 'e2e: the histogram was refused' },
    }));
    const refused = page.waitForResponse(response => path(response) === histogram).then(response => response.finished());

    await page.goto(`/datasets/${datasetId}`);
    await refused;
    await settle(page);
    const panel = page.getByTestId('panel-histogram');
    await expect(panel).toContainText('Loading histogram…');

    release();
    await expect(panel).toContainText('Failed to load histogram.');
    await expect(panel.getByRole('button', { name: 'Retry' })).toBeVisible();
    await expect(page.getByTestId('panel-grid').getByTestId('grid-view-count')).toHaveText(/^\s*12 images\s*$/);
});
