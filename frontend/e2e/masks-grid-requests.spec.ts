// The grid's mask requests (contract g13, pull request (b), rule 5.4, with 5.3's "a cell that goes" and 5.6's mirror):
// at most 16 at once across a page's cells, the rows on the screen first, asking again (429 and 503 after the wait
// named, brought into 1 to 300 s by 10.12; a network error once; a request the page gave up, never), a file that failed
// for good marked in its cell, a cell that goes dropping what it had waiting, a mirror's cell of more than 150 files,
// and an open sample going first (11.9), its hold following its eyes (12.10). (No long task, 5.4, is
// masks-long-tasks.fits.spec.ts's.) Written from the contract, not from the code; helpers in masks-grid-helpers.ts.
//
// Mask answers are held where a test counts requests in flight: a request counts from the moment it reaches the route
// until the test answers it. Routing turns the browser's cache off, so every read reaches the route. Counts are exact
// under the production build (FRIDGE_E2E_PRODUCTION_BUILD=1); under `next dev`, whose Strict Mode may mount a cell
// twice, they count distinct (sample, element) pairs (9.9).
import { test, expect, type Locator } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import {
    PRODUCTION_BUILD, centre, expectColors, fieldEye, image, maskFile, masksCanvas, plantDataset, removeDataset, showField,
    type Metadata, type Rect, type Size,
} from './masks-list-helpers';
import {
    asksOf, cellCanvas, cellMark, cellOf, cellsOnScreen, expectAskedTimes, expectMark, frames, gridScroller, heldNow, letGo, letGoOfGrid, letImagesGo, mostInFlight, mountedSamples, openGrid, overlayOn, releaseUntil, routeGrid, smallestCells,
    undrawn, type ImageAnswer,
    allDrawn, PAIR_DRAWN as DRAWN, PAIR_FILES as TWO_FILES, PAIR_LEFT as LEFT, PAIR_SIZE as FULL, twoMasks,
    withTwoMasksGrid as withGrid,
} from './masks-grid-helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    await letGoOfGrid();
    await page.unrouteAll({ behavior: 'wait' });
});

const RED = '#ff0000', GREEN = '#00ff00', MAGENTA = '#ff00ff';

function maskOf(id: unknown, label: string, path: string, more: Metadata = {}): Metadata {
    return { maskPath: path, label, id, ...more };
}

function byId(ids: number[], metadata: Metadata[]): Record<number, Metadata> {
    return Object.fromEntries(ids.map((id, i) => [id, metadata[i]]));
}


// --- 16 at once ---

test('a page asks for at most 16 mask files at once across its cells, and keeps 16 asked while more wait', async ({ page }) => {
    test.setTimeout(180_000);
    const metadata = twoMasks(120);
    await withGrid('sixteen', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), files: TWO_FILES, hold: true });
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'masks');
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(16);
        const { on } = await cellsOnScreen(page);
        expect(on.size * 2, 'more files on the screen than 16').toBeGreaterThan(16);
        // 11.3: masks on their way or waiting their turn mark no cell.
        await frames(page);
        await expect(page.getByTestId('cell-mask-missing')).toHaveCount(0);
        await releaseUntil(media, () => allDrawn(page, [...on]), 30_000);
        expect(mostInFlight(media), 'mask requests in flight at once').toBe(16);
    });
});

// --- The rows on the screen first ---

test('the rows on the screen are asked for first: cells mounted beyond the screen wait their turn', async ({ page }) => {
    test.setTimeout(180_000);
    const count = 240;
    const metadata = Array.from({ length: count }, () => ({ masks: [maskOf('l', 'cake', 'm/left.png')] }));
    await withGrid('screen-first', metadata, async ({ datasetId, ids }) => {
        // Every image is held until the test lets it go, so the test decides which cells can ask, and when.
        const images: Record<number, ImageAnswer[]> = Object.fromEntries(ids.map(id => [id, ['hold']]));
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), images, files: TWO_FILES, hold: true });
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'masks');
        const { on, beyond } = await cellsOnScreen(page);
        await expect.poll(() => [...on].every(id => media.heldImages.some(ask => ask.sampleId === id)), { timeout: 30_000 }).toBe(true);
        // The browser may ask for the images beyond the screen after those on it.
        const askedBeyond = () => new Set(media.heldImages.map(ask => ask.sampleId).filter(id => beyond.has(id)));
        await expect.poll(() => askedBeyond().size, {
            timeout: 30_000, message: 'cells beyond the screen whose images were asked for (more than 16, to wait)',
        }).toBeGreaterThan(16);
        const beyondAsked = askedBeyond();

        // The cells beyond the screen load first, and take the 16 places.
        await letImagesGo(media, beyondAsked);
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(16);
        expect(media.held.every(ask => beyond.has(ask.sampleId))).toBe(true);
        // Then the cells on the screen load: their masks wait beside the rest of those beyond.
        await letImagesGo(media, on);
        await expect.poll(() => page.getByTestId('grid-cell').evaluateAll((cells, wanted) => cells.every(cell => {
            const img = cell.querySelector('img[src*="/api/samples/"]') as HTMLImageElement | null;
            const id = Number(img?.getAttribute('src')?.match(/\/api\/samples\/(\d+)\/media/)?.[1]);
            return !wanted.includes(id) || (img !== null && img.complete && img.naturalWidth > 0);
        }), [...on]), { timeout: 30_000 }).toBe(true);
        await frames(page);
        const from = media.masks.length;
        await releaseUntil(media, async () => (await undrawn(page, [...on], 'masks', FULL, [[...centre(LEFT), RED]])).length === 0, 30_000);
        // Every cell on the screen was asked for before any further cell beyond it.
        const order = media.masks.slice(from).map(ask => ask.sampleId);
        const lastOn = Math.max(...order.map((id, k) => (on.has(id) ? k : -1)));
        const early = order.slice(0, lastOn).filter(id => beyond.has(id));
        expect(early, 'cells beyond the screen asked before the last cell on it').toEqual([]);
    });
});

// --- A cell that goes ---

test('a cell that goes drops what it had waiting: none of its masks is asked for after it has gone', async ({ page }) => {
    test.setTimeout(180_000);
    const metadata = Array.from({ length: 480 }, () => ({ masks: [maskOf('l', 'cake', 'm/left.png')] }));
    await withGrid('cell-goes', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), files: TWO_FILES, hold: true });
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'masks');
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(16);
        const before = await mountedSamples(page);
        const { on } = await cellsOnScreen(page);
        const from = media.masks.length;
        await gridScroller(page).evaluate(node => node.scrollTo({ top: node.scrollHeight }));
        const first = [...on][0];
        await expect.poll(async () => (await mountedSamples(page)).has(first), { timeout: 30_000 }).toBe(false);
        const after = await mountedSamples(page);
        const gone = new Set([...before].filter(id => !after.has(id)));
        const waiting = [...gone].filter(id => !media.masks.slice(0, from).some(ask => ask.sampleId === id));
        expect(waiting.length, 'cells that went with masks still waiting').toBeGreaterThan(0);
        const shown = [...(await cellsOnScreen(page)).on];
        await releaseUntil(media, async () => (await undrawn(page, shown, 'masks', FULL, [[...centre(LEFT), RED]])).length === 0, 30_000);
        const late = media.masks.slice(from).filter(ask => gone.has(ask.sampleId)).map(ask => `${ask.sampleId} ${ask.element}`);
        expect(late, 'asked for a cell that had gone (a waiting request, or one it gave up)').toEqual([]);
    });
});

// --- Asking again, and a file that failed for good ---

test('in a cell, a mask answered 429 or 503 is asked for again after its wait, one whose request failed once is asked again, and all are drawn', async ({ page }) => {
    test.setTimeout(120_000);
    const rects: Rect[] = [0, 16, 32, 48].map(x => ({ x, y: 8, w: 14, h: 32 }));
    const metadata = [{ masks: [maskOf('ok', 'cake', 'm/ok.png'), maskOf('busy', 'cake', 'm/busy.png'), maskOf('down', 'cake', 'm/down.png'), maskOf('cut', 'cake', 'm/cut.png')] }];
    await withGrid('asked-again', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, metadata), picture: () => image(FULL),
            files: {
                'm/ok.png': maskFile(FULL, rects[0]),
                'm/busy.png': [429, 429, 429, maskFile(FULL, rects[1])],
                'm/down.png': [503, maskFile(FULL, rects[2])],
                'm/cut.png': ['network error', maskFile(FULL, rects[3])],
            },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        await expectColors(cellCanvas(cell, 'masks'), FULL, rects.map(rect => [...centre(rect), RED] as [number, number, string]), 60_000);
        await expect(cellMark(cell)).toHaveCount(0);
        expectAskedTimes(media, ids[0], 'busy', 4);
        expectAskedTimes(media, ids[0], 'down', 2);
        expectAskedTimes(media, ids[0], 'cut', 2);
        expectAskedTimes(media, ids[0], 'ok', 1);
    });
});

test('a mask file that fails for good leaves its cell with the masks that arrived and a mark, and the cell does not ask for it again', async ({ page }) => {
    test.setTimeout(120_000);
    const ok: Rect = { x: 4, y: 4, w: 20, h: 20 };
    const names = ['busy', 'down', 'cut', 'gone', 'broken'];
    const metadata = [{ masks: [maskOf('ok', 'cake', 'm/ok.png'), ...names.map(name => maskOf(name, 'cup', `m/${name}.png`))] }];
    await withGrid('failed', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, metadata), picture: () => image(FULL),
            files: { 'm/ok.png': maskFile(FULL, ok), 'm/busy.png': 429, 'm/down.png': 503, 'm/cut.png': 'network error', 'm/gone.png': 404, 'm/broken.png': 500 },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        await expectColors(cellCanvas(cell, 'masks'), FULL, [[...centre(ok), RED]], 30_000);
        // 11.3: one mark, saying five masks could not be loaded.
        await expectMark(cell, { loaded: 5 }, 60_000);
        // Asked again only as 5.4 says, then counted failed: 429 and 503 four times, a network error twice, others once.
        const counts: [string, number][] = [['busy', 4], ['down', 4], ['cut', 2], ['gone', 1], ['broken', 1]];
        await expect.poll(() => counts.every(([name, times]) => asksOf(media, ids[0]).filter(ask => ask.element === name).length >= times), { timeout: 60_000 }).toBe(true);
        // And no more of its own afterwards.
        await frames(page);
        for (const [name, times] of counts) expectAskedTimes(media, ids[0], name, times);
        await expectColors(cellCanvas(cell, 'masks'), FULL, [[...centre(ok), RED]]);
    });
});

test('in a cell, a 429 or 503 is asked again after its Retry-After brought to at least a second: 0 and none are a second, 2 is two', async ({ page }) => {
    test.setTimeout(120_000);
    // 10.12 in a cell. Each file is refused for the first 300 ms after its first request (React's Strict Mode under
    // `next dev` may ask twice at once), then answered; margins as in the sample view's test: at least 0.9 s (1.9 s),
    // at most 8 s (10 s). The cap of 300 seconds cannot be waited for in a test.
    const rects: Rect[] = [0, 22, 44].map(x => ({ x, y: 8, w: 18, h: 32 }));
    const waits: [string, { status: number; retryAfter: string | null }, number, number][] = [
        ['zero', { status: 429, retryAfter: '0' }, 900, 8_000],
        ['none', { status: 503, retryAfter: null }, 900, 8_000],
        ['two', { status: 429, retryAfter: '2' }, 1_900, 10_000],
    ];
    const metadata = [{ masks: waits.map(([name]) => maskOf(name, 'cake', `m/${name}.png`)) }];
    const files = Object.fromEntries(waits.map(([name, refusal], k) => {
        const picture = maskFile(FULL, rects[k]);
        return [`m/${name}.png`, (sinceFirst: number) => (sinceFirst < 300 ? refusal : picture)];
    }));
    await withGrid('retry-after', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), files });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        await expectColors(cellCanvas(cellOf(page, ids[0]), 'masks'), FULL, rects.map(rect => [...centre(rect), RED] as [number, number, string]), 30_000);
        for (const [name, , least, most] of waits) {
            const times = asksOf(media, ids[0]).filter(ask => ask.element === name).map(ask => ask.at).sort((a, b) => a - b);
            const again = times.find(at => at - times[0] >= 300);
            expect(again, `${name} asked again`).toBeDefined();
            const waited = (again ?? times[0]) - times[0];
            expect(waited >= least && waited <= most, `${name} asked again after ${waited} ms`).toBe(true);
        }
    });
});

// --- 5.6: a mirror's cell of more than 150 files ---

test('a cell of more than 150 files draws all of them, refusals passed on as a mirror passes its primary\'s included', async ({ page }) => {
    test.setTimeout(180_000);
    // 160 masks, each a file of its own; past the 150th, each file is first refused with a 429 and a wait of a second,
    // as a mirror passes on its primary's refusal (contract g16, which holds the server's side): the cell asks again
    // and draws all 160. The page cannot tell a mirror's dataset from another, so the refusals stand in at the route.
    const WIDE: Size = { width: 320, height: 200 };
    const rects: Rect[] = Array.from({ length: 160 }, (_, k) => ({ x: (k % 16) * 20 + 2, y: Math.floor(k / 16) * 20 + 2, w: 16, h: 16 }));
    const metadata = [{ masks: rects.map((_, k) => maskOf(`m${k}`, 'cake', `m/${k}.png`)) }];
    const files = Object.fromEntries(rects.map((rect, k) => {
        const picture = maskFile(WIDE, rect);
        return [`m/${k}.png`, k < 150 ? picture : (sinceFirst: number) => (sinceFirst < 300 ? { status: 429, retryAfter: '1' } : picture)];
    }));
    await withGrid('many-files', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(WIDE), files });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        await expectColors(cellCanvas(cell, 'masks'), WIDE, rects.map(rect => [...centre(rect), RED] as [number, number, string]), 90_000);
        await expect(cellMark(cell)).toHaveCount(0);
        expect(new Set(asksOf(media, ids[0]).map(ask => ask.element)).size).toBe(160);
    });
});

// --- 11.9: an open sample goes first ---

test('an open sample goes first: its mask requests go out before any further request of the grid, which goes on once they are done or the sample is closed', async ({ page }) => {
    // Which request is whose: the sample opened is one on the screen whose masks the grid has not asked for yet.
    // While its masks hold the grid, a request for it is the sample view's and a request for any other sample the
    // grid's (a grid request for that same sample would look like the sample view's; under the production build each
    // of its two masks is then asked exactly once, so a second request would show). Once its masks are drawn, or it
    // is closed, the sample view asks nothing more, and the grid may ask for the opened sample's own cell at the same
    // address (13.7: the route keeps the browser from serving it from what it kept): from then any new mask request
    // is the grid's going on.
    test.setTimeout(180_000);
    const metadata = twoMasks(160);
    await withGrid('open-first', metadata, async ({ datasetId, ids }) => {
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), files: TWO_FILES, hold: true });
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'masks');
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(16);

        const gridSince = (from: number, sample: number) => media.masks.slice(from).filter(ask => ask.sampleId !== sample)
            .map(ask => `${ask.sampleId} ${ask.element}`);
        const open = async () => {
            const asked = new Set(media.masks.map(ask => ask.sampleId));
            const chosen = [...(await cellsOnScreen(page)).on].find(id => !asked.has(id));
            expect(chosen, 'a sample on the screen whose masks the grid has not asked for').toBeDefined();
            const sample = chosen!;
            const from = media.masks.length;
            await cellOf(page, sample).click();
            const dialog = page.getByRole('dialog');
            await expect(dialog.getByRole('heading', { name: `Sample ${sample}` })).toBeVisible({ timeout: 20_000 });
            await showField(dialog, 'masks');
            // Its masks go out while the grid's sixteen are on their way (the sample view's limiter is its own).
            await expect.poll(() => new Set(media.masks.slice(from).filter(ask => ask.sampleId === sample).map(ask => ask.element)).size,
                { timeout: 30_000 }).toBe(2);
            // Up to two of the grid's samples whose two masks are both on their way finish meanwhile: the grid starts
            // nothing in the places they free.
            const both = (id: number) => ['l', 'r'].every(element => media.held.some(ask => ask.sampleId === id && ask.element === element));
            const finishing = [...new Set(media.held.map(ask => ask.sampleId))].filter(id => id !== sample && both(id)).slice(0, 2);
            expect(finishing.length, 'a grid sample with both masks on their way').toBeGreaterThan(0);
            await letGo(media, ask => finishing.includes(ask.sampleId));
            await expect.poll(async () => (await undrawn(page, finishing, 'masks', FULL, DRAWN)).length, { timeout: 30_000 }).toBe(0);
            await frames(page);
            expect(gridSince(from, sample), 'the grid asked while the open sample\'s masks were on their way').toEqual([]);
            if (PRODUCTION_BUILD) {
                for (const element of ['l', 'r']) {
                    expect(media.masks.slice(from).filter(ask => ask.sampleId === sample && ask.element === element).length).toBe(1);
                }
            }
            return { sample, from, dialog };
        };

        // Drawn: the open sample's masks answered and drawn, the grid goes on.
        const first = await open();
        const released = media.masks.length;
        await letGo(media, ask => ask.sampleId === first.sample);
        await expectColors(masksCanvas(first.dialog, 'masks'), FULL, DRAWN, 30_000);
        await expect.poll(() => media.masks.length, { timeout: 30_000, message: 'the grid went on' }).toBeGreaterThan(released);

        // Closed: a second sample opened over the grid's sixteen again, closed before its masks are answered.
        await page.keyboard.press('Escape');
        await expect(page.getByRole('dialog')).toBeHidden({ timeout: 20_000 });
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(16);
        await open();
        const closed = media.masks.length;
        await page.keyboard.press('Escape');
        await expect(page.getByRole('dialog')).toBeHidden({ timeout: 20_000 });
        await expect.poll(() => media.masks.length, { timeout: 30_000, message: 'the grid went on' }).toBeGreaterThan(closed);
    });
});

// --- 12.10: the open sample's hold follows its eyes ---

test('the open sample\'s hold follows its eyes: a field turned on there holds the grid until drawn, one turned off no longer holds it, without the sample being closed', async ({ page }) => {
    // Five masks fields of one mask each, a file of its own each. The grid shows `fg` only (its sidebar eye), so the
    // grid asks one request a cell, `fg`'s. Which request is whose: every eighth sample has no `fg`, and the sample
    // opened is one of those, on the screen. The grid asks nothing for its cell (5.2: no mask of a field that is on;
    // 13.7's request for the opened sample's own cell cannot arise), so a request for it is the sample view's and its
    // `field` says which of `fa` to `fd`; a request for any other sample is the grid's. The sample view's eyes are its
    // own (turning one there does not change the grid's).
    test.setTimeout(240_000);
    const rects: Record<string, Rect> = {
        fg: { x: 2, y: 4, w: 10, h: 40 }, fa: { x: 14, y: 4, w: 10, h: 40 }, fb: { x: 26, y: 4, w: 10, h: 40 },
        fc: { x: 38, y: 4, w: 10, h: 40 }, fd: { x: 50, y: 4, w: 10, h: 40 },
    };
    const colours: Record<string, string> = { fg: MAGENTA, fa: RED, fb: GREEN, fc: '#0000ff', fd: '#ffff00' };
    const fields = Object.keys(rects);
    const withoutGrid = (k: number) => k % 8 === 3;
    const metadata: Metadata[] = Array.from({ length: 160 }, (_, k) => Object.fromEntries(fields
        .filter(field => field !== 'fg' || !withoutGrid(k)).map(field => [field, [maskOf(field, field, `m/${field}.png`)]])));
    const planted = await plantDataset('grid-open-eyes', metadata.map((m, k) => ({ filepath: `/e2e-grid/open-eyes-${k}.png`, metadata: m })),
        { colors: Object.fromEntries(fields.map(field => [field, { [field]: colours[field] }])) });
    try {
        const { datasetId, ids } = planted;
        const media = await routeGrid(page, {
            metadata: byId(ids, metadata), picture: () => image(FULL),
            files: Object.fromEntries(fields.map(field => [`m/${field}.png`, maskFile(FULL, rects[field])])), hold: true,
        });
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'fg');

        let sample = -1;
        const heldByGrid = () => new Set(media.held.filter(ask => ask.sampleId !== sample).map(ask => `${ask.sampleId} ${ask.element}`)).size;
        const gridSince = (from: number) => media.masks.slice(from).filter(ask => ask.sampleId !== sample).map(ask => `${ask.sampleId} ${ask.field}`);
        const sampleFieldsSince = (from: number) => new Set(media.masks.slice(from).filter(ask => ask.sampleId === sample).map(ask => ask.field));
        const drawnInView = (dialog: Locator, field: string) =>
            expectColors(masksCanvas(dialog, field), FULL, [[...centre(rects[field]), colours[field]]], 30_000);
        /** Two of the grid's samples finish (two places free): the grid must start nothing while the sample holds it. */
        const gridHeld = async (from: number) => {
            const finishing = [...new Set(media.held.filter(ask => ask.sampleId !== sample).map(ask => ask.sampleId))].slice(0, 2);
            await letGo(media, ask => finishing.includes(ask.sampleId));
            await expect.poll(async () => (await undrawn(page, finishing, 'fg', FULL, [[...centre(rects.fg), MAGENTA]])).length, { timeout: 30_000 }).toBe(0);
            await frames(page);
            expect(gridSince(from), 'the grid asked while the open sample held it').toEqual([]);
        };
        const eye = async (dialog: Locator, field: string, on: boolean) => {
            if (on) return showField(dialog, field);
            const button = fieldEye(dialog, field);
            if (await button.getAttribute('aria-pressed') === 'true') await button.click();
            await expect(button).not.toHaveAttribute('aria-pressed', 'true');
        };

        await expect.poll(heldByGrid, { timeout: 30_000 }).toBe(16);
        sample = [...(await cellsOnScreen(page)).on].find(id => withoutGrid(ids.indexOf(id))) ?? -1;
        expect(sample, 'a sample on the screen without the grid\'s field').toBeGreaterThan(0);

        // Opened with two fields on: both held until drawn, the grid starts nothing meanwhile; then it goes on.
        const opened = media.masks.length;
        await cellOf(page, sample).click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByRole('heading', { name: `Sample ${sample}` })).toBeVisible({ timeout: 20_000 });
        await eye(dialog, 'fa', true);
        await eye(dialog, 'fb', true);
        await expect.poll(() => [...sampleFieldsSince(opened)].sort(), { timeout: 30_000 }).toEqual(['fa.maskPath', 'fb.maskPath']);
        await gridHeld(opened);
        await letGo(media, ask => ask.sampleId === sample);
        await drawnInView(dialog, 'fa');
        await drawnInView(dialog, 'fb');
        await expect.poll(() => gridSince(opened).length, { timeout: 30_000 }).toBeGreaterThan(0);

        // Still open: `fa` turned off and `fc` on. `fc` holds the grid until it is drawn; then the grid goes on.
        await expect.poll(heldByGrid, { timeout: 30_000 }).toBe(16);
        const turned = media.masks.length;
        await eye(dialog, 'fa', false);
        await eye(dialog, 'fc', true);
        await expect.poll(() => sampleFieldsSince(turned).has('fc.maskPath'), { timeout: 30_000 }).toBe(true);
        await gridHeld(turned);
        await letGo(media, ask => ask.sampleId === sample);
        await drawnInView(dialog, 'fc');
        await expect.poll(() => gridSince(turned).length, { timeout: 30_000 }).toBeGreaterThan(0);
        await expect(dialog).toBeVisible();

        // Still open: `fd` turned on, and off again while its request is held: it no longer holds the grid.
        await expect.poll(heldByGrid, { timeout: 30_000 }).toBe(16);
        const shown = media.masks.length;
        await eye(dialog, 'fd', true);
        await expect.poll(() => sampleFieldsSince(shown).has('fd.maskPath'), { timeout: 30_000 }).toBe(true);
        await gridHeld(shown);
        const hidden = media.masks.length;
        await eye(dialog, 'fd', false);
        await expect.poll(() => gridSince(hidden).length, { timeout: 30_000 }).toBeGreaterThan(0);
        await expect(dialog).toBeVisible();
        // Every request for the opened sample was for a field of the sample view's.
        expect(media.masks.filter(ask => ask.sampleId === sample && !['fa', 'fb', 'fc', 'fd'].includes(ask.field.replace(/\.maskPath$/, '')))).toEqual([]);
    } finally {
        await removeDataset(planted);
    }
});
