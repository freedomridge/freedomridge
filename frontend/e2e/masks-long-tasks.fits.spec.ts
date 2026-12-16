// No long task on the main thread while masks load (contract g13: rule 9.9 for the sample view, pull request (a);
// rule 5.4 with 11.6 for the grid, pull request (b)). A bar on main-thread tasks measures the machine as much as the
// page, so these run in the suite's one-worker project, after the default project, one file at a time (a spec is in
// it by its name ending in `.fits.spec.ts`), and against the production build only. Written from the contract, not
// from the code; helpers in masks-list-helpers.ts and masks-grid-helpers.ts.
import { test, expect } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import {
    LARGE, PRODUCTION_BUILD, byId, expectColors, image, letGoOfHeld, longTasksSince, manyMasks, masksCanvas,
    openSampleView, routeMedia, showField, watchLongTasks, withDataset,
} from './masks-list-helpers';
import {
    PAIR_FILES as TWO_FILES, PAIR_SIZE as FULL, allDrawn, cellsOnScreen, frames, gridScroller, letGoOfGrid, openGrid,
    overlayOn, routeGrid, smallestCells, twoMasks, withTwoMasksGrid as withGrid, type GridMedia,
} from './masks-grid-helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

// Only where FRIDGE_E2E_QUIET_MACHINE=1 says nothing else runs on the machine meanwhile (scripts/ci_local.sh sets it):
// on a shared CI runner the bar would measure the runner's neighbours.
const QUIET_MACHINE = process.env.FRIDGE_E2E_QUIET_MACHINE === '1';
test.skip(!QUIET_MACHINE, 'times the page: runs only on a quiet machine (FRIDGE_E2E_QUIET_MACHINE=1)');

test.afterEach(async ({ page }) => {
    await letGoOfGrid();
    await letGoOfHeld();
    await page.unrouteAll({ behavior: 'wait' });
});

// --- The sample view (9.9) ---

test('100 masks make no task over 200 ms on the main thread, from the first answer to the last mask drawn', async ({ page }) => {
    // 9.9: the bar kept by the test (the design aims at 50 ms; the builder's report gives the measured figure), against
    // the production build only, which the setting names.
    test.skip(!PRODUCTION_BUILD, 'runs against the production build only (FRIDGE_E2E_PRODUCTION_BUILD=1)');
    test.setTimeout(120_000);
    const { metadata, files, expected, colors } = manyMasks(100);
    await watchLongTasks(page);
    await withDataset('long-tasks', [{ filepath: '/e2e-masks/a.png', metadata }], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(LARGE), files });
        let since = Infinity;
        media.onFirstMask = async () => { since = await page.evaluate(() => performance.now()); };
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), LARGE, expected, 60_000);
        const until = await page.evaluate(() => performance.now());
        const tasks = (await longTasksSince(page, since)).filter(task => task.start <= until);
        expect(tasks.filter(task => task.duration > 200)).toEqual([]);
    }, { colors });
});

// --- The grid (5.4, 11.6) ---

test('a page\'s masks make no task over 200 ms on the main thread while it loads and while it is scrolled', async ({ page }) => {
    // 5.4 asks no long task over 50 ms; as 9.9 does for the sample view, the kept test's bar is wider (200 ms) so that
    // a busy machine cannot fail it by chance, and it runs against the production build only (11.6). Its window is
    // 9.9's: from the first mask's answer to the screen's masks all drawn, then twelve steps of scrolling; the page's
    // own start is not in it.
    test.skip(!PRODUCTION_BUILD, 'runs against the production build only (FRIDGE_E2E_PRODUCTION_BUILD=1)');
    test.setTimeout(180_000);
    const metadata = twoMasks(300);
    await watchLongTasks(page);
    await withGrid('long-tasks', metadata, async ({ datasetId, ids }) => {
        const media: GridMedia = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), files: TWO_FILES });
        let since = Infinity;
        media.onFirstAnswer = async () => { since = await page.evaluate(() => performance.now()); };
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'masks');
        const { on } = await cellsOnScreen(page);
        await expect.poll(() => allDrawn(page, [...on]), { timeout: 60_000 }).toBe(true);
        const loaded = await page.evaluate(() => performance.now());
        const loading = (await longTasksSince(page, since)).filter(task => task.start <= loaded);
        expect(loading.filter(task => task.duration > 200), 'while loading').toEqual([]);
        // Scrolled, a step and a frame at a time, while further cells load and draw their masks.
        const box = (await gridScroller(page).boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        const scrolling = await page.evaluate(() => performance.now());
        for (let step = 0; step < 12; step++) {
            await page.mouse.wheel(0, 300);
            await frames(page);
        }
        const shown = [...(await cellsOnScreen(page)).on];
        await expect.poll(() => allDrawn(page, shown), { timeout: 60_000 }).toBe(true);
        const scrolled = (await longTasksSince(page, scrolling)).filter(task => task.duration > 200);
        expect(scrolled, 'while scrolled').toEqual([]);
    });
});
