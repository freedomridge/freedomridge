// A read that is already asked again stays exactly as it is (contract g18, rule 1: one mechanism a read, never two
// stacked). Written from the contract, not from the code. Its section 2's test 7: a query of the query library and a
// plain grid tile, failing, are asked exactly as often as today. All pass today: pins.
//
// "Failing once" alone cannot tell a second mechanism stacked inside the first (both would ask twice): failing every
// time can (4 asks today; a helper inside the library's query would make 16). Both are here.
// e2e/grid-thumbnail-retry.spec.ts, the plain tile's spec, is left exactly as it is and runs beside this one.
import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE, expandField, expectTotal, gotoDataset } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait, readState } from './api';
import {
    Asks, FOURTH_ASK_TIMEOUT, NO_FURTHER_ASK_MS, SECOND_ASK_TIMEOUT, changeTileSize, endRoutes, expectEachAsked,
    expectNothingShown, ignore, pictureLoaded, routePictures, untilEachAsked, watchPage, type PageWatch,
} from './read-again-helpers';

test.use({ storageState: AUTH_STATE });

let cookie = '';
let watch: PageWatch;
/** A dataset of two plain images (for the tiles). */
let plain = 0;

test.beforeAll(async () => {
    cookie = await adminLogin();
    plain = (await apiFetch(cookie, '/datasets', {
        method: 'POST', body: JSON.stringify({ name: `e2e-read-again-tiles-${Date.now()}` }),
    })).id;
    await apiFetch(cookie, `/datasets/${plain}/samples`, {
        method: 'POST',
        body: JSON.stringify({ samples: [0, 1].map(i => ({ filepath: `/e2e-read-again/tile-${i}.png`, metadata: { idx: i } })) }),
    });
});

test.afterAll(async () => {
    test.setTimeout(120_000);
    if (plain) await deleteDatasetAndWait(cookie, plain, 90_000);
});

test.beforeEach(async ({ page }) => {
    watch = await watchPage(page);
});

test.afterEach(async ({ page }) => {
    await endRoutes(page);
});

// --- A query of the query library: the grid's count ---

/** Routes the shared fixture's samples/query: the grid's count of split = train (limit 0) is counted by its body and
 * lost on the network when `fails(n)` for its n-th ask; everything else goes to the server. */
async function routeCount(page: Page, fails: (turn: number) => boolean): Promise<Asks> {
    const asks = new Asks();
    await page.route(`**/api/datasets/${readState().datasetId}/samples/query`, route => {
        const body = route.request().postDataJSON() ?? {};
        if (body.limit !== 0 || !JSON.stringify(body.filters ?? null).includes('"train"')) return route.continue().catch(ignore);
        const turn = asks.note(route.request().postData() ?? '');
        return (fails(turn) ? route.abort('failed') : route.continue()).catch(ignore);
    });
    return asks;
}

/** Opens the shared fixture, its pictures answered, and ticks split = train: the grid previews it, with its own count
 * (a query of the query library) and page read. */
async function openAndTickTrain(page: Page) {
    await routePictures(page, () => false, () => false);
    await gotoDataset(page);
    await expectTotal(page, 12);
    const since = Date.now();
    await expandField(page, 'split');
    await page.getByTestId('panel-filters').getByRole('checkbox', { name: 'train' }).check();
    return since;
}

function counts(asks: Asks): number[] {
    return asks.keys().map(key => asks.count(key));
}

test("the grid's count (a query of the query library), lost once, is asked exactly twice, as today", async ({ page }) => {
    // Test 7, rule 1.
    const asks = await routeCount(page, turn => turn === 1);
    const since = await openAndTickTrain(page);
    await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'the count is asked again' }).toBeGreaterThanOrEqual(2);
    await expect(page.getByTestId('panel-grid').getByTestId('grid-cell')).toHaveCount(6, { timeout: 10_000 });
    await page.waitForTimeout(NO_FURTHER_ASK_MS);  // a third ask, if one came, would have come by now
    expect(counts(asks), 'the count, asked twice').toEqual([2]);
    await expectNothingShown(watch, since);
});

test("the grid's count, lost every time, is asked exactly 4 times, then says it couldn't count, as today", async ({ page }) => {
    // Test 7, rule 1: never a second mechanism stacked on the query library's.
    const asks = await routeCount(page, () => true);
    await openAndTickTrain(page);
    await expect.poll(() => asks.all.length, { timeout: FOURTH_ASK_TIMEOUT, message: 'the count is asked 4 times' }).toBeGreaterThanOrEqual(4);
    await expect(page.getByTestId('panel-grid').getByTestId('grid-count-failed'))
        .toContainText("Couldn't count this view: Failed to fetch", { timeout: 10_000 });
    await page.waitForTimeout(NO_FURTHER_ASK_MS);
    expect(counts(asks), 'the count, asked 4 times').toEqual([4]);
});

// --- A plain grid tile ---

function gridCells(page: Page) {
    return page.getByTestId('panel-grid').getByTestId('grid-cell');
}

test('a plain grid tile, its picture lost once, is asked exactly twice (retry=1) and shown, as today', async ({ page }) => {
    // Test 7, rule 1 (RetryImg).
    const { pictures, since } = await changeTileSize(page, plain, 2, turn => turn === 1);
    await untilEachAsked(pictures, 2, 2, SECOND_ASK_TIMEOUT);
    for (const cell of await gridCells(page).all()) {
        await expect.poll(() => pictureLoaded(cell.locator('img')), { timeout: 10_000 }).toBe(true);
    }
    await page.waitForTimeout(NO_FURTHER_ASK_MS);
    expectEachAsked(pictures, 2, 2);
    await expectNothingShown(watch, since);
});

test('a plain grid tile, its picture lost every time, is asked exactly 4 times, then "Unavailable" and one session check, as today', async ({ page }) => {
    // Test 7, rule 1 (RetryImg: 3 more tries after 0.8, 2 and 5 s, then its tile and one session check a tile).
    const { pictures, since } = await changeTileSize(page, plain, 2, () => true);
    await untilEachAsked(pictures, 2, 4, FOURTH_ASK_TIMEOUT);
    await expect(gridCells(page).getByTestId('media-unavailable')).toHaveCount(2, { timeout: 10_000 });
    await page.waitForTimeout(NO_FURTHER_ASK_MS);
    expectEachAsked(pictures, 2, 4);
    expect((await watch.sessionChecks()).filter(at => at >= since).length, 'one session check a tile').toBe(2);
});
