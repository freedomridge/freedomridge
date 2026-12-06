// Pictures are asked again as a plain grid tile is today (contract g18, rule 5, with rule 7): 3 more times after 0.8,
// 2 and 5 seconds, retry=N on the address, then their error state; after the last try they ask for a session check;
// the duplicate and concept thumbnails then show the grid's own tile for media that could not be loaded. A mask file
// whose body fails in mid-read is asked again (rule 6). Written from the contract, not from the code. Its section 2's
// tests 5 and 9.
//
// Each picture is made to load by a control after the page has opened (a click on a tile, a panel opened, the grid's
// Size slider), so that its counts are exact under `next dev` too: an <img> element loads its address once. Every
// other picture of the page is answered with a small one.
//
// Two of these wait for the masks' grid (the masks contract's pull request (b), which merges before this piece is
// built): an annotated tile keeps RetryImg's retries there (so here it is a pin: asked exactly as often as a plain
// tile), and the read of a mask file's body is inside its request's guard there (so test 9 is a pin with it). On a base
// without it both fail, for that reason and not this piece's.
import { test, expect, type Locator, type Page, type Request } from '@playwright/test';
import { AUTH_STATE, expectTotal, gotoDataset } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait, readState } from './api';
import {
    centre, elementRow, expectColors, image, markOf, maskFile, masksCanvas, openSampleView, showField, withDataset,
    type Rect, type Size,
} from './masks-list-helpers';
import {
    Asks, BodyCutter, FOURTH_ASK_TIMEOUT, NO_FURTHER_ASK_MS, PRODUCTION_BUILD, SECOND_ASK_TIMEOUT, changeTileSize, cutUntilAKeptRead,
    endRoutes, expectBodiesCut, expectConsoleSilent, expectCutReachedAKeptRead, expectEachAsked, expectNothingShown, firstShownAt,
    ignore, pictureLoaded, routePictures, untilEachAsked, watchCuts, watchPage, type PageWatch, type PictureRoute,
} from './read-again-helpers';

test.use({ storageState: AUTH_STATE });

let cookie = '';
let cutter: BodyCutter;
let watch: PageWatch;
/** A dataset of two images, each with a box in the box field `vehicles` (for the annotated tiles). */
let boxes = 0;

test.beforeAll(async () => {
    test.setTimeout(120_000);
    cookie = await adminLogin();
    cutter = await BodyCutter.start();
    const dataset = await apiFetch(cookie, '/datasets', {
        method: 'POST', body: JSON.stringify({ name: `e2e-read-again-boxes-${Date.now()}` }),
    });
    boxes = dataset.id;
    await apiFetch(cookie, `/datasets/${boxes}/field-stats`);  // discovery warmed first, as e2e/overlay-any-field.spec.ts
    await apiFetch(cookie, `/datasets/${boxes}/samples`, {
        method: 'POST',
        body: JSON.stringify({
            samples: [0, 1].map(i => ({
                filepath: `/e2e-read-again/box-${i}.png`,
                metadata: { vehicles: [{ label: 'car', bbox: [0.1, 0.1, 0.5, 0.5] }] },
            })),
        }),
    });
    await expect.poll(async () => ((await apiFetch(cookie, `/datasets/${boxes}/field-stats`)) as { name: string; type: string }[])
        .some(field => field.name === 'vehicles' && field.type === 'detections'), { timeout: 60_000 }).toBe(true);
});

test.afterAll(async () => {
    test.setTimeout(120_000);
    await cutter?.stop();
    if (boxes) await deleteDatasetAndWait(cookie, boxes, 90_000);
});

test.beforeEach(async ({ page }) => {
    watch = await watchPage(page);
});

test.afterEach(async ({ page }) => {
    await endRoutes(page);
});

/** Waits until the session check was asked for, from `since` (rule 5: after the last try, as RetryImg's users do). */
async function untilSessionChecked(since: number) {
    await expect.poll(async () => (await watch.sessionChecks()).filter(at => at >= since).length,
        { timeout: 10_000, message: 'a session check asked for after the last try' }).toBeGreaterThan(0);
}

/** Checks that no error state was shown before a picture's last try: the first one comes after the earliest fourth ask. */
async function expectErrorAfterLastTries(pictures: PictureRoute, since: number) {
    const earliestLastTry = Math.min(...pictures.asks.keys().map(key => pictures.asks.at(key, 4)));
    expect(await firstShownAt(watch, 'media-unavailable', since), 'the error state shows only once the last try failed')
        .toBeGreaterThanOrEqual(earliestLastTry);
}

// --- The sample view's picture ---

/** Opens the shared fixture, its tiles answered, then the sample view of its first tile, whose picture (its address
 * without w=) loses its n-th ask when `fails(n)`. */
async function openSampleViewPicture(page: Page, fails: (turn: number) => boolean) {
    let watching = false;
    const pictures = await routePictures(page, url => watching && !url.searchParams.has('w'), fails);
    await gotoDataset(page);
    await expectTotal(page, 12);
    const tiles = page.getByTestId('panel-grid').getByTestId('grid-cell');
    await expect(tiles).toHaveCount(12, { timeout: 15_000 });
    watching = true;
    const since = Date.now();
    await tiles.first().click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: /^Sample \d+$/ })).toBeVisible({ timeout: 15_000 });
    return { pictures, since, dialog };
}

test("the sample view's picture, lost once, is asked again and shown, with nothing of the failure shown", async ({ page }) => {
    // Test 5, rule 5 (the sample view's picture) and rule 7.
    const { pictures, since, dialog } = await openSampleViewPicture(page, turn => turn === 1);
    await untilEachAsked(pictures, 1, 2, SECOND_ASK_TIMEOUT);
    await expect.poll(() => pictureLoaded(dialog.locator('img[alt="Sample"]')), { timeout: 10_000 }).toBe(true);
    expectEachAsked(pictures, 1, 2);
    await expectNothingShown(watch, since);
    expectConsoleSilent(watch, since);
});

test("the sample view's picture, lost every time, is asked 4 times, then shows its error state and asks for a session check", async ({ page }) => {
    // Test 5, rule 5: after the last try its error state (as today) and a session check.
    const { pictures, since, dialog } = await openSampleViewPicture(page, () => true);
    await untilEachAsked(pictures, 1, 4, FOURTH_ASK_TIMEOUT);
    await expect(dialog.getByTestId('media-unavailable')).toContainText("This sample's media could not be loaded", { timeout: 10_000 });
    await expectErrorAfterLastTries(pictures, since);
    await untilSessionChecked(since);
    await page.waitForTimeout(NO_FURTHER_ASK_MS);
    expectEachAsked(pictures, 1, 4);
});

// --- A tile drawn with annotations (a pin once the masks' grid is in), and a plain tile beside it ---

function gridCells(page: Page) {
    return page.getByTestId('panel-grid').getByTestId('grid-cell');
}

test('a tile drawn with annotations, its picture lost once, is asked again and shown: as often as a plain tile', async ({ page }) => {
    // Test 5, rule 5 (review 4): a pin, waits for the masks' grid. A plain tile is asked twice (test 7, read-again-covered).
    const { pictures, since } = await changeTileSize(page, boxes, 2, turn => turn === 1, 'vehicles');
    await untilEachAsked(pictures, 2, 2, SECOND_ASK_TIMEOUT);
    for (const cell of await gridCells(page).all()) {
        await expect.poll(() => pictureLoaded(cell.locator('img')), { timeout: 10_000 }).toBe(true);
    }
    expectEachAsked(pictures, 2, 2);
    await expectNothingShown(watch, since);
    expectConsoleSilent(watch, since);
});

test('a tile drawn with annotations, its picture lost every time, is asked 4 times and then shows its error state: as a plain tile', async ({ page }) => {
    // Test 5, rule 5 (review 4): a pin, waits for the masks' grid. A plain tile is asked 4 times (test 7).
    const { pictures, since } = await changeTileSize(page, boxes, 2, () => true, 'vehicles');
    await untilEachAsked(pictures, 2, 4, FOURTH_ASK_TIMEOUT);
    await expect(gridCells(page).getByTestId('media-unavailable')).toHaveCount(2, { timeout: 10_000 });
    await expectErrorAfterLastTries(pictures, since);
    await page.waitForTimeout(NO_FURTHER_ASK_MS);
    expectEachAsked(pictures, 2, 4);
});

// --- The duplicate and concept thumbnails ---

/** Two samples of the shared fixture, by id. */
async function twoSampleIds(page: Page): Promise<number[]> {
    const answer = await page.request.post(`/api/datasets/${readState().datasetId}/samples/query`, { data: { limit: 2, offset: 0 } });
    expect(answer.ok()).toBeTruthy();
    return ((await answer.json()).items as { id: number }[]).map(sample => sample.id);
}

/** The thumbnails' addresses: the media of `ids` without w= (a thumbnail asks for its sample's own picture). */
function thumbnailsOf(ids: number[]) {
    const paths = new Set(ids.map(id => `/api/samples/${id}/media`));
    return (url: URL) => paths.has(url.pathname) && !url.searchParams.has('w');
}

/** The Duplicates panel showing one group of two samples of the fixture (the fixture has no hashes: the panel's
 * answers are given); answers its thumbnails' container. */
async function openDuplicates(page: Page, twins: number[]): Promise<Locator> {
    const { datasetId } = readState();
    await page.route(url => url.pathname === `/api/datasets/${datasetId}/hashes/stats`, route => route.fulfill({ json: {
        total_samples: 12, fields: { phash: { samples_with_hashes: 12, exact_duplicate_groups: 1, exact_duplicate_samples: 2 } },
    } }).catch(ignore));
    await page.route(url => url.pathname === `/api/datasets/${datasetId}/hashes/duplicates`, route => route.fulfill({
        json: { groups: [{ sample_ids: twins, size: 2 }], total_groups: 1, total_duplicate_samples: 2 },
    }).catch(ignore));
    await page.getByTestId('panel-filters').getByTestId('panel-type-select').selectOption('duplicates');
    return page.getByTestId('panel-duplicates');
}

const CONCEPT_ID = 990_001;

/** The Concepts panel showing one concept whose cut has two of the fixture's samples beside it (its answers are given,
 * no concept is made); answers the concept's card. */
async function openConcepts(page: Page, near: number[]): Promise<Locator> {
    const { datasetId } = readState();
    const concepts = `/api/datasets/${datasetId}/concepts`;
    await page.route(url => url.pathname === concepts, route => route.fulfill({ json: [{
        id: CONCEPT_ID, name: 'e2e read again', embedding_field: 'e2e_clip', kind: 'seed', bias: 0, threshold: 0.5,
        scored_count: 12, auto_rescore: false, score_min: 0, score_max: 1, spec: { seed_ids: [near[0]] }, scores_ready: true,
        score_job: null, created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z',
    }] }).catch(ignore));
    await page.route(url => url.pathname === `${concepts}/${CONCEPT_ID}/preview`, route => route.fulfill({
        json: { concept_id: CONCEPT_ID, op: '>', threshold: 0.5, matched: 6, total: 12 },
    }).catch(ignore));
    await page.route(url => url.pathname === `${concepts}/${CONCEPT_ID}/boundary`, route => route.fulfill({
        json: [{ sample_id: near[0], score: 0.55, cut: true }, { sample_id: near[1], score: 0.45, cut: false }],
    }).catch(ignore));
    await page.getByTestId('panel-filters').getByTestId('panel-type-select').selectOption('concepts');
    return page.getByTestId('concept-card');
}

const THUMBNAILS = [
    { name: 'a duplicate group', open: openDuplicates, thumbnails: (area: Locator) => area.locator('div.aspect-square.cursor-pointer') },
    { name: "a concept's samples at its cut", open: openConcepts, thumbnails: (area: Locator) => area.getByTestId('concept-boundary-item') },
];

for (const kind of THUMBNAILS) {
    test.describe(`the thumbnails of ${kind.name}`, () => {
        async function openThumbnails(page: Page, fails: (turn: number) => boolean) {
            const ids = await twoSampleIds(page);
            const pictures = await routePictures(page, thumbnailsOf(ids), fails);
            await gotoDataset(page);
            await expectTotal(page, 12);
            const since = Date.now();
            const area = await kind.open(page, ids);
            const thumbnails = kind.thumbnails(area);
            await expect(thumbnails).toHaveCount(2, { timeout: 15_000 });
            return { pictures, since, thumbnails };
        }

        test('lost once, each is asked again and shown, with nothing of the failure shown', async ({ page }) => {
            // Test 5, rule 5 (the duplicate and concept thumbnails) and rule 7.
            const { pictures, since, thumbnails } = await openThumbnails(page, turn => turn === 1);
            await untilEachAsked(pictures, 2, 2, SECOND_ASK_TIMEOUT);
            for (const thumbnail of await thumbnails.all()) {
                await expect.poll(() => pictureLoaded(thumbnail.locator('img')), { timeout: 10_000 }).toBe(true);
            }
            expectEachAsked(pictures, 2, 2);
            await expectNothingShown(watch, since);
            expectConsoleSilent(watch, since);
        });

        test("lost every time, each is asked 4 times, then shows the grid's tile for media that could not be loaded", async ({ page }) => {
            // Test 5, rule 5 (review 3): after the last try the grid's own "Unavailable" tile, and a session check.
            const { pictures, since, thumbnails } = await openThumbnails(page, () => true);
            await untilEachAsked(pictures, 2, 4, FOURTH_ASK_TIMEOUT);
            const unavailable = thumbnails.getByTestId('media-unavailable');
            await expect(unavailable).toHaveCount(2, { timeout: 10_000 });
            for (const tile of await unavailable.all()) await expect(tile).toHaveText('Unavailable');
            await expectErrorAfterLastTries(pictures, since);
            await untilSessionChecked(since);
            await page.waitForTimeout(NO_FURTHER_ASK_MS);
            expectEachAsked(pictures, 2, 4);
        });
    });
}

// --- A mask file whose body is cut in mid-read (waits for the masks' grid) ---

test('a mask file whose body is cut in mid-read once is asked again and drawn', async ({ page }) => {
    // Test 9, rule 6: a body that fails in mid-read counts as the mask's network error, asked again once. A pin once
    // the masks' grid is in; on a base without it the body's read is outside the request's guard and the mask is marked
    // failed. Exactly twice under the production build; under `next dev` a mount may ask twice over (masks-list specs).
    // Under `next dev` the page's first mount may give up its read before the answer comes, which proves nothing: the
    // body is cut until a cut reaches a read the page keeps, and the file must be asked again after that one.
    test.setTimeout(90_000);
    const size: Size = { width: 120, height: 80 };
    const rect: Rect = { x: 20, y: 20, w: 40, h: 30 };
    const metadata = { masks: [{ maskPath: 'm/cut.png', label: 'cake', id: 'm1' }] };
    await withDataset('read-again-cut', [{ filepath: '/e2e-masks/read-again-cut.png', metadata }], async ({ datasetId, ids }) => {
        const cuts = watchCuts(page, cutter);
        const asks = new Asks();
        const turnOf = new Map<Request, number>();
        await page.route('**/api/samples/*/media**', async route => {
            const url = new URL(route.request().url());
            const field = url.searchParams.get('field');
            if (!field || field === 'filepath') return route.fulfill({ contentType: 'image/png', body: image(size) }).catch(ignore);
            const turn = asks.note(`${field} ${url.searchParams.get('element')}`);
            if (PRODUCTION_BUILD ? turn === 1 : await cutUntilAKeptRead(cuts)) {
                turnOf.set(route.request(), turn);
                return cutter.send(route, { contentType: 'image/png', body: maskFile(size, rect) });
            }
            return route.fulfill({ contentType: 'image/png', body: maskFile(size, rect) }).catch(ignore);
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        const since = Date.now();
        await showField(dialog, 'masks');
        if (PRODUCTION_BUILD) {
            await expectBodiesCut(cuts, 1);  // the first answer reached the page with its headers, then its body failed
            await expect.poll(() => asks.count('masks.maskPath m1'), { timeout: SECOND_ASK_TIMEOUT, message: 'the mask file is asked again' })
                .toBeGreaterThanOrEqual(2);
        } else {
            // A cut answer reached a read the page kept, its headers then its body failed; then the file is asked again.
            const kept = turnOf.get(await expectCutReachedAKeptRead(cuts)) ?? Infinity;
            await expect.poll(() => asks.count('masks.maskPath m1'), {
                timeout: SECOND_ASK_TIMEOUT,
                message: `the mask file is asked again after its ask ${kept}, the cut one the page kept`,
            }).toBeGreaterThan(kept);
        }
        await expectColors(masksCanvas(dialog, 'masks'), size, [[...centre(rect), '#ff0000']], 20_000);
        await expect(markOf(elementRow(dialog, 'masks', 0)), 'no mark of a failed file').toHaveCount(0);
        const asked = asks.count('masks.maskPath m1');
        if (PRODUCTION_BUILD) expect(asked, 'the mask file, asked twice').toBe(2);
        else expect(asked >= 2 && asked <= 4, `the mask file asked ${asked} times, 2 wanted (4 at most under next dev)`).toBe(true);
        expectConsoleSilent(watch, since);
    }, { colors: { masks: { cake: '#ff0000' } } });
});
