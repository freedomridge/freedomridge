// Reads made outside the query library are asked again after a network error, a body cut in mid-read and a 5xx, as
// the query library asks (contract g18, rule 3, with rule 7): up to 3 more times, after 1, 2 and 4 seconds; a 4xx is
// an answer. Written from the contract, not from the code. Its section 2's tests 1, 2, 3, 8 and 10.
//
// The reads: the grid's page read (POST samples/query, made outside the query library), a text search (POST
// /api/search), and the map's points (POST map_points): the map's view read and its read for a selection. Today the
// map's view read is made by the query library (map-panel.tsx), not outside it as the contract's background says: its
// tests pass today and hold that it stays exactly as it is (rule 1); the map's read for a selection (it fits the map to
// the samples selected) is made outside the library. The map's tests only fail and answer requests: they assert
// nothing about how the map behaves beyond its data showing (docs/MAP_REQUIREMENTS.md).
//
// How the reads are made to happen once, so that counts are exact under `next dev` (Strict Mode) too: each is started
// by a control after the page has opened (ticking a value in the sidebar, which the grid previews; a search; opening
// the map; a selection), never by the page's opening.
//
// The grid's count is held unanswered while its page read fails: with the count known the grid would ask for its first
// page again by itself as the count arrives, whatever this piece does, and show nothing of the failure.
import { test, expect, type Page, type Route } from '@playwright/test';
import { AUTH_STATE, expandField, expectTotal, gotoDataset } from './helpers';
import { readState } from './api';
import {
    Asks, BodyCutter, FOURTH_ASK_TIMEOUT, Gate, NO_FURTHER_ASK_MS, SECOND_ASK_TIMEOUT, endRoutes, expectBodiesCut,
    expectConsoleSilent, expectNothingShown, firstShownAt, ignore, routePictures, watchCuts, watchPage, type PageWatch,
} from './read-again-helpers';

test.use({ storageState: AUTH_STATE });

let cutter: BodyCutter;
let watch: PageWatch;

test.beforeAll(async () => {
    cutter = await BodyCutter.start();
});

test.afterAll(async () => {
    await cutter?.stop();
});

test.beforeEach(async ({ page }) => {
    watch = await watchPage(page);
    // Every picture answered: the fixture's files are not on any storage, and a tile's failure is not this spec's.
    await routePictures(page, () => false, () => false);
});

test.afterEach(async ({ page }) => {
    await endRoutes(page);
});

/** The shared fixture (12 samples, 6 of them split=train), opened, its grid filled. */
async function openFixture(page: Page) {
    await gotoDataset(page);
    await expectTotal(page, 12);
    await expect(cells(page)).toHaveCount(12, { timeout: 15_000 });
}

function cells(page: Page) {
    return page.getByTestId('panel-grid').getByTestId('grid-cell');
}

/** The checkbox of a value of split in the sidebar. */
function splitValue(page: Page, value: 'train' | 'val') {
    return page.getByTestId('field-section-split').getByRole('checkbox', { name: value, exact: true });
}

/** Ticks split = train in the sidebar: the grid previews it at once (6 samples), with its own count and page read. */
async function tickTrain(page: Page) {
    await expandField(page, 'split');
    await splitValue(page, 'train').check();
}

// --- The grid's page read (a POST outside the query library) ---

const PAGE_SIZE = 200;

interface GridRoute { pages: Asks; counts: Gate }

/**
 * Routes the shared fixture's samples/query: a read with split = train that is the grid's page read (limit 200 from
 * offset 0) is counted by its body and answered by `answer`; the grid's count of it (limit 0) is held until the test
 * opens `counts` (unless `holdCount` is false); everything else goes to the server.
 */
async function routeGrid(page: Page, answer: (route: Route, turn: number, key: string) => Promise<unknown>, holdCount = true): Promise<GridRoute> {
    const grid: GridRoute = { pages: new Asks(), counts: new Gate() };
    await page.route(`**/api/datasets/${readState().datasetId}/samples/query`, async route => {
        const body = route.request().postDataJSON() ?? {};
        if (!JSON.stringify(body.filters ?? null).includes('"train"')) return route.continue().catch(ignore);
        if (body.limit === 0 && holdCount) {
            await grid.counts.wait();
            return route.continue().catch(ignore);
        }
        if (body.limit === PAGE_SIZE && body.offset === 0 && body.skip_count === true && !body.slim) {
            const key = route.request().postData() ?? '';
            return answer(route, grid.pages.note(key), key);
        }
        return route.continue().catch(ignore);
    });
    return grid;
}

function askCounts(asks: Asks): number[] {
    return asks.keys().map(key => asks.count(key));
}

test.describe("the grid's page read", () => {
    test('lost once, it is asked again: the grid shows its samples and the page never shows an error', async ({ page }) => {
        // Test 1, rule 3 (the grid's page read, a POST) and rule 7.
        const grid = await routeGrid(page, (route, turn) => (turn === 1 ? route.abort('failed') : route.continue()).catch(ignore));
        await openFixture(page);
        const since = Date.now();
        await tickTrain(page);
        await expect.poll(() => grid.pages.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the page read is asked again' })
            .toBeGreaterThanOrEqual(2);
        await expect(cells(page)).toHaveCount(6, { timeout: 10_000 });
        grid.counts.open();
        expect(askCounts(grid.pages), 'the page read, asked twice').toEqual([2]);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });

    test('lost every time, it is asked 4 times, and only then shows the error it shows today', async ({ page }) => {
        // Test 2, rule 3: up to 3 more tries; after the last the caller's error, unchanged in text ("Failed to fetch").
        const grid = await routeGrid(page, route => route.abort('failed').catch(ignore));
        await openFixture(page);
        const since = Date.now();
        await tickTrain(page);
        await expect.poll(() => grid.pages.all.length, { timeout: FOURTH_ASK_TIMEOUT, message: 'the page read is asked 4 times' })
            .toBeGreaterThanOrEqual(4);
        const unavailable = page.getByTestId('panel-grid').getByTestId('grid-unavailable');
        await expect(unavailable).toContainText('Failed to fetch', { timeout: 10_000 });
        const [key] = grid.pages.keys();
        expect(await firstShownAt(watch, 'grid-unavailable', since), 'the error shows only once the last try failed')
            .toBeGreaterThanOrEqual(grid.pages.at(key, 4));
        await page.waitForTimeout(NO_FURTHER_ASK_MS);  // a fifth ask, if one came, would have come by now
        expect(askCounts(grid.pages), 'the page read, asked 4 times').toEqual([4]);
    });

    test('its body cut in mid-read once (the headers came), it is asked again and the grid shows its samples', async ({ page }) => {
        // Test 3, rule 3 (a body that fails in mid-read is a network error) and rule 7.
        const cuts = watchCuts(page, cutter);
        const grid = await routeGrid(page, async (route, turn) => {
            if (turn !== 1) return route.continue().catch(ignore);
            try {
                const answer = await route.fetch();
                await cutter.send(route, { status: answer.status(), contentType: 'application/json', body: await answer.body() });
            } catch {
                await route.abort('failed').catch(ignore);  // the page has gone
            }
        });
        await openFixture(page);
        const since = Date.now();
        await tickTrain(page);
        await expectBodiesCut(cuts, 1);  // the first answer reached the page with its headers, then its body failed
        await expect.poll(() => grid.pages.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the page read is asked again' })
            .toBeGreaterThanOrEqual(2);
        await expect(cells(page)).toHaveCount(6, { timeout: 10_000 });
        grid.counts.open();
        expect(askCounts(grid.pages), 'the page read, asked twice').toEqual([2]);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });

    test('lost after the grid has moved on to another view (another value ticked), it is not asked again', async ({ page }) => {
        // Test 10, rule 3 (the caller's "still wanted" check): the test the grid already has for a page it no longer
        // wants is that its view changed (a filter or the sort), dataset-grid.tsx's discard of a superseded answer.
        // (The grid sorts by indexed fields only, and indexing one would start a job on the shared fixture: the view
        // changes by its filter.) Passes today: a pin (no page read is asked again today).
        const first = new Gate();
        let firstKey = '';
        let lostAt = 0;
        const grid = await routeGrid(page, async (route, turn, key) => {
            firstKey ||= key;
            if (key !== firstKey || turn !== 1) return route.continue().catch(ignore);
            await first.wait();
            await route.abort('failed').catch(ignore);
            lostAt = Date.now();
        }, false);
        await openFixture(page);
        const since = Date.now();
        await tickTrain(page);
        await expect.poll(() => firstKey, { timeout: 10_000, message: 'the page read of the ticked view' }).not.toBe('');
        await splitValue(page, 'val').check();
        await expect.poll(() => grid.pages.keys().some(key => key.includes('"val"')), { timeout: 10_000 }).toBe(true);
        await expect(cells(page)).toHaveCount(12, { timeout: 10_000 });
        first.open();
        await expect.poll(() => lostAt, { timeout: 5_000 }).toBeGreaterThan(0);
        await page.waitForTimeout(NO_FURTHER_ASK_MS);  // a second ask, if one came, would have come by now
        expect(grid.pages.count(firstKey), 'the page read of the view the grid moved on from').toBe(1);
        await expectNothingShown(watch, since);
    });
});

// --- A text search (POST /api/search) ---

const PROMPT = 'a river';

async function searchResults(page: Page): Promise<{ id: number }[]> {
    const answer = await page.request.post(`/api/datasets/${readState().datasetId}/samples/query`, { data: { limit: 3, offset: 0 } });
    expect(answer.ok()).toBeTruthy();
    return ((await answer.json()).items as { id: number }[]).map(sample => ({ id: sample.id }));
}

/** Answers every text search with `answer` (the encoders are not in CI), counting them by body: a later try is the
 * same request (rule 3), so one search is one key. */
async function routeSearch(page: Page, answer: (route: Route, turn: number) => Promise<unknown>): Promise<Asks> {
    const asks = new Asks();
    await page.route(url => url.pathname.endsWith('/api/search'), route => {
        const turn = asks.note(`POST /api/search ${route.request().postData() ?? ''}`);
        return answer(route, turn);
    });
    return asks;
}

async function searchText(page: Page) {
    await page.getByTestId('search-open').click();
    const input = page.getByTestId('semantic-search-input');
    await input.fill(PROMPT);
    await input.press('Enter');
}

function searchChip(page: Page) {
    return page.getByTestId('query-stage-chip').filter({ hasText: `Similar to “${PROMPT}”` });
}

const searchFailed = (why: string) => `❌ Text search failed: ${why}`;

test.describe('a text search', () => {
    test('lost once, it is asked again: the results show and the page never shows an error', async ({ page }) => {
        // Test 1, rule 3 (a search) and rule 7.
        const results = await searchResults(page);
        const asks = await routeSearch(page, (route, turn) => (turn === 1 ? route.abort('failed') : route.fulfill({ json: results })).catch(ignore));
        await openFixture(page);
        const since = Date.now();
        await searchText(page);
        await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the search is asked again' }).toBeGreaterThanOrEqual(2);
        await expect(searchChip(page)).toContainText('(3 found)', { timeout: 10_000 });
        await expectTotal(page, 3);
        expect(askCounts(asks), 'the search, asked twice').toEqual([2]);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });

    test('lost every time, it is asked 4 times, and only then shows the error it shows today', async ({ page }) => {
        // Test 2, rule 3.
        const asks = await routeSearch(page, route => route.abort('failed').catch(ignore));
        await openFixture(page);
        await searchText(page);
        await expect.poll(() => asks.all.length, { timeout: FOURTH_ASK_TIMEOUT, message: 'the search is asked 4 times' }).toBeGreaterThanOrEqual(4);
        await expect.poll(() => watch.dialogs.length, { timeout: 10_000 }).toBeGreaterThan(0);
        expect(watch.dialogs.map(dialog => dialog.message)).toEqual([searchFailed('Failed to fetch')]);
        expect(watch.dialogs[0].at, 'the error shows only once the last try failed').toBeGreaterThanOrEqual(asks.all[3].at);
        await page.waitForTimeout(NO_FURTHER_ASK_MS);
        expect(askCounts(asks), 'the search, asked 4 times').toEqual([4]);
    });

    test('its body cut in mid-read once (the headers came), it is asked again and the results show', async ({ page }) => {
        // Test 3, rule 3 and rule 7.
        const results = await searchResults(page);
        const cuts = watchCuts(page, cutter);
        const asks = await routeSearch(page, (route, turn) => (turn === 1
            ? cutter.send(route, { contentType: 'application/json', body: Buffer.from(JSON.stringify(results)) })
            : route.fulfill({ json: results }).catch(ignore)));
        await openFixture(page);
        const since = Date.now();
        await searchText(page);
        await expectBodiesCut(cuts, 1);  // the first answer reached the page with its headers, then its body failed
        await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the search is asked again' }).toBeGreaterThanOrEqual(2);
        await expect(searchChip(page)).toContainText('(3 found)', { timeout: 10_000 });
        expect(askCounts(asks), 'the search, asked twice').toEqual([2]);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });

    test('answered 404, it is asked once and shows the error it shows today', async ({ page }) => {
        // Test 8, rule 3: any other answer (a 4xx) is an answer, never asked again. Passes today: a pin.
        const detail = 'e2e: this field has no text encoder';
        const asks = await routeSearch(page, route => route.fulfill({ status: 404, json: { detail } }).catch(ignore));
        await openFixture(page);
        await searchText(page);
        await expect.poll(() => watch.dialogs.length, { timeout: 10_000 }).toBeGreaterThan(0);
        expect(watch.dialogs.map(dialog => dialog.message)).toEqual([searchFailed(detail)]);
        await page.waitForTimeout(NO_FURTHER_ASK_MS);
        expect(askCounts(asks), 'the search, asked once').toEqual([1]);
    });

    test('answered 503 every time, it is asked 4 times as the query library asks, then shows the error it shows today', async ({ page }) => {
        // Test 8, rule 3: a 5xx is asked again as a network error is.
        const detail = 'e2e: the server is restarting';
        const asks = await routeSearch(page, route => route.fulfill({ status: 503, json: { detail } }).catch(ignore));
        await openFixture(page);
        await searchText(page);
        await expect.poll(() => asks.all.length, { timeout: FOURTH_ASK_TIMEOUT, message: 'the search is asked 4 times' }).toBeGreaterThanOrEqual(4);
        await expect.poll(() => watch.dialogs.length, { timeout: 10_000 }).toBeGreaterThan(0);
        expect(watch.dialogs.map(dialog => dialog.message)).toEqual([searchFailed(detail)]);
        expect(watch.dialogs[0].at, 'the error shows only once the last try failed').toBeGreaterThanOrEqual(asks.all[3].at);
        await page.waitForTimeout(NO_FURTHER_ASK_MS);
        expect(askCounts(asks), 'the search, asked 4 times').toEqual([4]);
    });

    test('answered 503 once, it is asked again and the results show when the second answers', async ({ page }) => {
        // Test 8, rule 3 and rule 7.
        const results = await searchResults(page);
        const asks = await routeSearch(page, (route, turn) => (turn === 1
            ? route.fulfill({ status: 503, json: { detail: 'e2e: the server is restarting' } })
            : route.fulfill({ json: results })).catch(ignore));
        await openFixture(page);
        const since = Date.now();
        await searchText(page);
        await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the search is asked again' }).toBeGreaterThanOrEqual(2);
        await expect(searchChip(page)).toContainText('(3 found)', { timeout: 10_000 });
        expect(askCounts(asks), 'the search, asked twice').toEqual([2]);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });
});

// --- The map's points (POST map_points) ---

/** Opens the map in the embeddings panel's place; skips the test where no Mapbox token is configured. */
async function openMap(page: Page) {
    await page.getByTestId('panel-embeddings').getByTestId('panel-type-select').selectOption('map');
    const map = page.getByTestId('panel-map');
    const noToken = map.getByText(/NEXT_PUBLIC_MAPBOX_TOKEN/);
    await expect(noToken.or(map.getByRole('button', { name: 'Zoom to Data' })).first()).toBeVisible({ timeout: 20_000 });
    test.skip(await noToken.isVisible(), 'No Mapbox token configured');
    return map;
}

type MapRead = 'view' | 'selection';

/** Routes the fixture's map_points: the reads of `kind` are counted by body and answered by `answer`; others go on.
 * The view's read carries the view's box (bbox); the read for a selection asks for the selected ids' points. */
async function routeMap(page: Page, kind: MapRead, answer: (route: Route, turn: number, key: string) => Promise<unknown>): Promise<Asks> {
    const asks = new Asks();
    await page.route(`**/api/datasets/${readState().datasetId}/map_points`, async route => {
        const body = route.request().postDataJSON() ?? {};
        const read: MapRead | null = Array.isArray(body.bbox) ? 'view'
            : body.points === true && body.zoom == null && JSON.stringify(body.filters ?? null).includes('"id"') ? 'selection' : null;
        if (read !== kind) return route.continue().catch(ignore);
        const key = route.request().postData() ?? '';
        return answer(route, asks.note(key), key);
    });
    return asks;
}

/** Ticks the first grid cell's checkbox: one sample selected. */
async function selectFirstCell(page: Page) {
    const cell = cells(page).first();
    await cell.hover();
    await cell.getByTestId('cell-checkbox').click({ force: true });
    await expect(page.getByTestId('grid-selection-count')).toContainText('1 selected');
}

test.describe("the map's points", () => {
    test("the map's view read, lost once, is asked exactly twice and the map shows its data", async ({ page }) => {
        // Test 1, rule 3 ("the map's points") with rule 1: this read is the query library's today, so it is asked
        // again today, after 1 s, and must stay exactly so. Passes today: a pin.
        let first = '';
        const asks = await routeMap(page, 'view', (route, turn, key) => {
            first ||= key;
            return (key === first && turn === 1 ? route.abort('failed') : route.continue()).catch(ignore);
        });
        await openFixture(page);
        const since = Date.now();
        const map = await openMap(page);
        await expect.poll(() => asks.count(first), { timeout: SECOND_ASK_TIMEOUT, message: "the map's read is asked again" }).toBeGreaterThanOrEqual(2);
        await expect(map.getByText('Loading map data...')).toHaveCount(0, { timeout: 10_000 });
        expect(asks.count(first), "the map's read, asked twice").toBe(2);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });

    test("the map's view read, lost every time, is asked exactly 4 times, then shows the error it shows today", async ({ page }) => {
        // Test 2, rule 3 with rule 1: no second mechanism stacked on the query library's (which would ask 16 times).
        // Passes today: a pin.
        let first = '';
        const asks = await routeMap(page, 'view', (route, _turn, key) => {
            first ||= key;
            return route.abort('failed').catch(ignore);
        });
        await openFixture(page);
        const since = Date.now();
        const map = await openMap(page);
        await expect.poll(() => asks.count(first), { timeout: FOURTH_ASK_TIMEOUT, message: "the map's read is asked 4 times" }).toBeGreaterThanOrEqual(4);
        await expect(map.getByText('Failed to load map data')).toBeVisible({ timeout: 10_000 });
        const shownAt = (await watch.shown()).find(shown => shown.at >= since && shown.text.includes('Failed to load map data'))?.at ?? Infinity;
        expect(shownAt, 'the error shows only once the last try failed').toBeGreaterThanOrEqual(asks.at(first, 4));
        await page.waitForTimeout(NO_FURTHER_ASK_MS);
        expect(asks.count(first), "the map's read, asked 4 times").toBe(4);
    });

    test("the map's read for a selection, lost once, is asked again, and the page never shows an error", async ({ page }) => {
        // Test 1, rule 3 ("the map's points": the read made outside the query library when samples are selected).
        const asks = await routeMap(page, 'selection', (route, turn) => (turn === 1 ? route.abort('failed') : route.continue()).catch(ignore));
        await openFixture(page);
        const map = await openMap(page);
        await expect(map.getByText('Loading map data...')).toHaveCount(0, { timeout: 15_000 });
        const since = Date.now();
        await selectFirstCell(page);
        await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the read for the selection is asked again' })
            .toBeGreaterThanOrEqual(2);
        expect(askCounts(asks), 'the read for the selection, asked twice').toEqual([2]);
        await expectNothingShown(watch, since);
        expectConsoleSilent(watch, since);
    });

    test("the map's read for a selection, lost every time, is asked 4 times and then shows nothing, as today", async ({ page }) => {
        // Test 2, rule 3: after the last try the caller's handling as today, which for this read shows nothing.
        const asks = await routeMap(page, 'selection', route => route.abort('failed').catch(ignore));
        await openFixture(page);
        const map = await openMap(page);
        await expect(map.getByText('Loading map data...')).toHaveCount(0, { timeout: 15_000 });
        const since = Date.now();
        await selectFirstCell(page);
        await expect.poll(() => asks.all.length, { timeout: FOURTH_ASK_TIMEOUT, message: 'the read for the selection is asked 4 times' })
            .toBeGreaterThanOrEqual(4);
        await page.waitForTimeout(NO_FURTHER_ASK_MS);
        expect(askCounts(asks), 'the read for the selection, asked 4 times').toEqual([4]);
        await expectNothingShown(watch, since);
    });
});

// --- The stand-in for a body cut in mid-read, checked ---

test('the stand-in for a body cut in mid-read: the page gets the answer with its status, then reading its body fails', async ({ page }) => {
    // Not a test of the contract: a check of the tool tests 3 and 9 stand on (read-again-helpers.ts, BodyCutter). The
    // page's fetch resolves (the headers came), and only reading the body fails, as a cut connection does.
    const body = Buffer.from(JSON.stringify({ items: Array.from({ length: 50 }, (_, id) => ({ id, name: `sample ${id}` })) }));
    const cuts = watchCuts(page, cutter);
    await page.route('**/api/e2e-read-again-cut', route => cutter.send(route, { contentType: 'application/json', body }));
    await page.goto('/');
    const seen = await page.evaluate(async () => {
        const answer = await fetch('/api/e2e-read-again-cut', { method: 'POST', body: '{}', headers: { 'Content-Type': 'application/json' } });
        try {
            await answer.json();
            return { status: answer.status, body: 'read whole' };
        } catch (error) {
            return { status: answer.status, body: (error as Error).name };
        }
    });
    expect(seen).toEqual({ status: 200, body: 'TypeError' });
    expect(cuts.cut().length, 'requests cut').toBe(1);
    await expect.poll(() => cuts.outcome(cuts.cut()[0]), { timeout: 10_000 })
        .toEqual({ answered: true, failure: 'net::ERR_CONTENT_LENGTH_MISMATCH' });
});
