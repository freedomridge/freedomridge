// The grid's masks (contract g13, pull request (b)): what a cell shows (rule 5.1), asks for (5.2) and keeps (5.3), the
// cell's image with an overlay on (5.2's mend), the grid's side of rules 4.3 and 4.4 (a cell and the sample view
// agree; section 8's "(review 6)" cases in a cell), the page's check of itself in workers (9.2, (b)), and a single
// mask in a cell as today (6.1). Written from the contract, not from the code. The datasets are made through the API
// of the running backend; every media request is answered from the test's own pictures (masks-grid-helpers.ts). The
// requests' bound, order and asking again are masks-grid-requests.spec.ts; the version page's grid is
// masks-grid-version.spec.ts.
//
// Read this way where the contract leaves it open (the spec notes list every choice):
// - A cell's canvas is data-testid="masks-canvas-<field>" inside the cell; the cell's picture is its image as the cell
//   shows it (the thumbnail the grid asks for with `w=`), whose natural size the canvas has (5.3).
// - "Lie on the cell's image as today's single mask does" (5.1): the canvas's drawn box (its box, or the box its
//   object-fit gives its picture) is the image's drawn box and the single mask's on the same cell.
// - "A cell that is not shown asks for nothing" (5.2): a cell the grid has not put in the page, or whose image has not
//   loaded (the image is lazy: 5.2's mend), asks for no mask; a cell asks only after its image's answer (5.4).
import { test, expect, type Locator, type Page } from '@playwright/test';
import { apiFetch } from './api';
import { AUTH_STATE } from './helpers';
import {
    blocks, centre, colorsAt, expectColors, image, maskFile, masksCanvas, openSampleView, plantDataset, png, removeDataset,
    rgbOf, showField, type Metadata, type Planted, type Rect, type Size,
} from './masks-list-helpers';
import {
    asksOf, cellCanvas, cellImage, cellMark, cellOf, cellsOnScreen, expectAskedTimes, expectMark, frames, gridScroller,
    heldNow, letGo, letGoOfGrid, markTextWrong, mountedSamples, NOT_DRAWN, openGrid, overlayOff, overlayOn, routeGrid,
    smallestCells, undrawn,
} from './masks-grid-helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    await letGoOfGrid();
    await page.unrouteAll({ behavior: 'wait' });
});

const RED = '#ff0000', GREEN = '#00ff00', BLUE = '#0000ff', YELLOW = '#ffff00', MAGENTA = '#ff00ff', CYAN = '#00ffff';

function maskOf(id: unknown, label: string, path: string, more: Metadata = {}): Metadata {
    return { maskPath: path, label, id, ...more };
}

function sample(name: string, metadata: Metadata) {
    return { filepath: `/e2e-grid/${name}.png`, metadata };
}

async function withGrid(name: string, samples: { filepath: string; metadata: Metadata }[], run: (planted: Planted) => Promise<void>,
    colors?: Record<string, Record<string, string>>) {
    const planted = await plantDataset(`grid-${name}`, samples, { colors });
    try {
        await run(planted);
    } finally {
        await removeDataset(planted);
    }
}

function byId(ids: number[], metadata: Metadata[]): Record<number, Metadata> {
    return Object.fromEntries(ids.map((id, i) => [id, metadata[i]]));
}

/** The RGB a cell's (first) box edge is drawn in, as hex. */
async function boxColour(cell: Locator): Promise<string> {
    const stroke = await cell.locator('svg rect[fill="none"]').first().evaluate(rect => getComputedStyle(rect).stroke);
    const [r, g, b] = (stroke.match(/\d+/g) ?? []).slice(0, 3).map(Number);
    return `#${[r, g, b].map(c => c.toString(16).padStart(2, '0')).join('')}`;
}

/** The distinct colours (r, g, b, a) a canvas holds where it holds anything. */
async function paletteOf(canvas: Locator): Promise<number[][]> {
    return canvas.evaluate((node: HTMLCanvasElement) => {
        const copy = document.createElement('canvas');
        copy.width = node.width;
        copy.height = node.height;
        const context = copy.getContext('2d')!;
        context.drawImage(node, 0, 0);
        const data = context.getImageData(0, 0, node.width, node.height).data;
        const seen = new Map<string, number[]>();
        for (let i = 0; i < data.length; i += 4) {
            if (data[i + 3] === 0) continue;
            const key = `${data[i]},${data[i + 1]},${data[i + 2]},${data[i + 3]}`;
            if (!seen.has(key)) seen.set(key, [data[i], data[i + 1], data[i + 2], data[i + 3]]);
        }
        return [...seen.values()];
    });
}

/** The box an element's picture is drawn in on the screen: its own box, or the box `object-fit: contain` gives a
 * picture of its natural size inside it. */
async function drawnBox(element: Locator): Promise<number[]> {
    return element.evaluate((node: HTMLElement) => {
        const box = node.getBoundingClientRect();
        const width = node instanceof HTMLImageElement ? node.naturalWidth : (node as HTMLCanvasElement).width;
        const height = node instanceof HTMLImageElement ? node.naturalHeight : (node as HTMLCanvasElement).height;
        if (getComputedStyle(node).objectFit !== 'contain' || !width || !height) return [box.x, box.y, box.width, box.height];
        const scale = Math.min(box.width / width, box.height / height);
        const w = width * scale, h = height * scale;
        return [box.x + (box.width - w) / 2, box.y + (box.height - h) / 2, w, h];
    });
}

// --- 5.1 and 5.3: what a cell shows and keeps ---

test('a cell shows its masks in their label colours, the smaller on top, in one canvas a field of its picture\'s size, never blended', async ({ page }) => {
    const FULL: Size = { width: 160, height: 120 }, THUMB: Size = { width: 80, height: 60 };
    const strawberry: Rect = { x: 40, y: 30, w: 30, h: 30 }, cake: Rect = { x: 10, y: 10, w: 100, h: 80 };
    const cup: Rect = { x: 120, y: 20, w: 30, h: 80 }, carMask: Rect = { x: 10, y: 96, w: 60, h: 20 };
    const metadata = {
        masks: [maskOf('s', 'strawberry', 'm/s.png'), maskOf('c', 'cake', 'm/c.png'), maskOf('u', 'cup', 'm/u.png')],
        boxes: [{ label: 'car', bbox: [10, 96, 60, 20], id: 'b1', maskPath: 'm/car.png' }],
    };
    await withGrid('draw', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: (_, thumbnail) => image(thumbnail ? THUMB : FULL),
            files: { 'm/s.png': maskFile(FULL, strawberry), 'm/c.png': maskFile(FULL, cake), 'm/u.png': maskFile(FULL, cup), 'm/car.png': maskFile(FULL, carMask) },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        await overlayOn(page, 'boxes');
        const cell = cellOf(page, ids[0]);
        const canvas = cellCanvas(cell, 'masks');
        // 4.2's colours, 4.3's order: the strawberry, listed first and smaller, lies on the cake.
        await expectColors(canvas, FULL, [[...centre(strawberry), GREEN], [15, 15, RED], [...centre(cup), BLUE], [150, 110, null], [115, 50, null]]);
        // A box field's masks in the box's colour, in a canvas of their own.
        await expectColors(cellCanvas(cell, 'boxes'), FULL, [[...centre(carMask), await boxColour(cell)]]);
        await expect(cell.locator('canvas')).toHaveCount(2);
        // 5.3: the canvas has the size of the cell's picture (the thumbnail), not the image's.
        const thumbnail = await cellImage(cell).evaluate((img: HTMLImageElement) => [img.naturalWidth, img.naturalHeight]);
        expect(thumbnail).toEqual([THUMB.width, THUMB.height]);
        expect(await canvas.evaluate((node: HTMLCanvasElement) => [node.width, node.height])).toEqual(thumbnail);
        // A mask made smaller takes the nearest pixel: only the labels' colours, at one alpha.
        const palette = await paletteOf(canvas);
        const alphas = new Set(palette.map(rgba => rgba[3]));
        expect(alphas.size, JSON.stringify(palette)).toBe(1);
        for (const rgba of palette) {
            expect([RED, GREEN, BLUE].some(hex => rgbOf(hex).every((c, i) => Math.abs(c - rgba[i]) <= 3)), `a blended pixel ${rgba}`).toBe(true);
        }
    }, { masks: { cake: RED, strawberry: GREEN, cup: BLUE } });
});

test('a cell\'s masks lie on an image that is not square as a single mask\'s do', async ({ page }) => {
    const FULL: Size = { width: 200, height: 100 }, THUMB: Size = { width: 128, height: 64 };
    const cake: Rect = { x: 20, y: 20, w: 60, h: 60 }, seg: Rect = { x: 120, y: 20, w: 60, h: 60 };
    const metadata = { masks: [maskOf('c', 'cake', 'm/c.png')], seg: { maskPath: 'm/seg.png' } };
    await withGrid('not-square', [sample('a', metadata)], async ({ cookie, datasetId, ids }) => {
        await apiFetch(cookie, `/datasets/${datasetId}`, {
            method: 'PATCH',
            body: JSON.stringify({ segmentation_config: { color_scheme: { fields: { masks: { valueColors: { cake: RED } }, seg: { idColors: { '1': GREEN } } } } } }),
        });
        await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: (_, thumbnail) => image(thumbnail ? THUMB : FULL),
            files: { 'm/c.png': maskFile(FULL, cake), 'm/seg.png': blocks(FULL, { rect: seg, value: 1 }) },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        await overlayOn(page, 'seg');
        const cell = cellOf(page, ids[0]);
        const single = cell.locator('canvas.cursor-crosshair:not([data-testid])');
        await expectColors(cellCanvas(cell, 'masks'), FULL, [[...centre(cake), RED], [...centre(seg), null]]);
        await expectColors(single, FULL, [[...centre(seg), GREEN]]);
        const [masks, mask, picture] = [await drawnBox(cellCanvas(cell, 'masks')), await drawnBox(single), await drawnBox(cellImage(cell))];
        for (let i = 0; i < 4; i++) {
            expect(Math.abs(masks[i] - picture[i]), `the masks' box ${masks} against the image's ${picture}`).toBeLessThanOrEqual(1.5);
            expect(Math.abs(masks[i] - mask[i]), `the masks' box ${masks} against the single mask's ${mask}`).toBeLessThanOrEqual(1.5);
        }
    });
});

// --- 5.2: what a cell asks for ---

test('a cell asks each file once, whole, under the first element naming it that can be drawn, as the sample view does; a cell with no mask of an active field asks nothing', async ({ page }) => {
    const FULL: Size = { width: 120, height: 80 };
    const parts: Rect[] = [5, 30, 55, 80].map(x => ({ x, y: 10, w: 20, h: 40 }));
    const own: Rect = { x: 5, y: 55, w: 110, h: 20 };
    const listed = {
        masks: [
            { maskPath: 'm/packed.png', label: 'no-id', pixel_value: 1 },
            maskOf('dup', 'twin', 'm/packed.png', { pixel_value: 1 }),
            maskOf('dup', 'twin', 'm/packed.png', { pixel_value: 2 }),
            maskOf('bad', 'zero', 'm/packed.png', { pixel_value: 0 }),
            maskOf('first', 'cup', 'm/packed.png', { pixel_value: 3 }),
            maskOf('second', 'tea', 'm/packed.png', { pixel_value: 4 }),
            maskOf('own', 'cake', 'm/own.png'),
        ],
    };
    const inactive = { other: [maskOf('o1', 'pie', 'm/own.png')] };
    const none = { note: 'no masks' };
    await withGrid('asks', [sample('a', listed), sample('b', inactive), sample('c', none)], async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, [listed, inactive, none]),
            picture: () => image(FULL),
            files: { 'm/packed.png': blocks(FULL, ...parts.map((rect, k) => ({ rect, value: k + 1 }))), 'm/own.png': maskFile(FULL, own) },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        await expectColors(cellCanvas(cell, 'masks'), FULL, [
            [...centre(parts[0]), null], [...centre(parts[1]), null], [...centre(parts[2]), GREEN], [...centre(parts[3]), BLUE], [...centre(own), RED],
        ]);
        const asked = asksOf(media, ids[0]);
        expect([...new Set(asked.map(ask => ask.element))].sort()).toEqual(['first', 'own']);
        expectAskedTimes(media, ids[0], 'first', 1);
        expectAskedTimes(media, ids[0], 'own', 1);
        for (const ask of asked) {
            expect(ask.field).toBe('masks.maskPath');
            expect(ask.w, 'a mask is asked whole').toBeNull();
            expect(ask.crop).toBeNull();
        }
        expect(asksOf(media, ids[1]), 'a cell whose masks are of a field that is not on').toEqual([]);
        expect(asksOf(media, ids[2]), 'a cell with no masks').toEqual([]);
        // 11.3: four of the cell's masks cannot be drawn (no id, the two of one id, a pixel_value of 0): one mark.
        await expectMark(cell, { drawn: 4 });
        await expect(cellMark(cellOf(page, ids[1]))).toHaveCount(0);
        await expect(cellMark(cellOf(page, ids[2]))).toHaveCount(0);
        // The sample view asks under the same addresses (4.4: so the answer the browser kept serves both).
        await cell.click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByRole('heading', { name: `Sample ${ids[0]}` })).toBeVisible({ timeout: 20_000 });
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), FULL, [[...centre(parts[2]), GREEN], [...centre(own), RED]]);
        expect([...new Set(asksOf(media, ids[0]).map(ask => ask.element))].sort()).toEqual(['first', 'own']);
    }, { masks: { cup: GREEN, tea: BLUE, cake: RED } });
});

// --- 11.3: the mark says a mask of this cell is not drawn ---

test('a cell with a mask that cannot be drawn draws the others and shows one mark saying how many are not drawn: no id, an id another element has, a pixel_value of 0', async ({ page }) => {
    const FULL: Size = { width: 120, height: 80 };
    const left: Rect = { x: 5, y: 10, w: 30, h: 60 }, middle: Rect = { x: 45, y: 10, w: 30, h: 60 }, right: Rect = { x: 85, y: 10, w: 30, h: 60 };
    const good = maskOf('g', 'cup', 'm/good.png');
    const cases: [string, Metadata, number][] = [
        ['no id', { masks: [{ maskPath: 'm/left.png', label: 'cake' }, good] }, 1],
        ['an id another element has', { masks: [maskOf('d', 'cake', 'm/left.png'), maskOf('d', 'cake', 'm/middle.png'), good] }, 2],
        ['a pixel_value of 0', { masks: [maskOf('z', 'cake', 'm/left.png', { pixel_value: 0 }), good] }, 1],
    ];
    const metadata = cases.map(([, m]) => m);
    await withGrid('mark-undrawable', metadata.map((m, k) => sample(`s${k}`, m)), async ({ datasetId, ids }) => {
        await routeGrid(page, {
            metadata: byId(ids, metadata),
            picture: () => image(FULL),
            files: { 'm/left.png': maskFile(FULL, left), 'm/middle.png': maskFile(FULL, middle), 'm/good.png': maskFile(FULL, right) },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        for (const [k, [name, , notDrawn]] of cases.entries()) {
            const cell = cellOf(page, ids[k]);
            await test.step(name, async () => {
                await expectColors(cellCanvas(cell, 'masks'), FULL, [[...centre(right), GREEN], [...centre(left), null], [...centre(middle), null]], 30_000);
                await expectMark(cell, { drawn: notDrawn });
            });
        }
    }, { masks: { cake: RED, cup: GREEN } });
});

test('with a field\'s eye off a cell shows no mark for its masks, whatever they are; with it on, the mark', async ({ page }) => {
    const FULL: Size = { width: 120, height: 80 };
    const right: Rect = { x: 85, y: 10, w: 30, h: 60 };
    const metadata = {
        masks: [maskOf('g', 'cup', 'm/good.png')],
        bad: [
            { maskPath: 'm/left.png', label: 'cake' },
            maskOf('d', 'cake', 'm/left.png'), maskOf('d', 'cake', 'm/middle.png'),
            maskOf('f', 'cake', 'm/gone.png'),
        ],
    };
    await withGrid('mark-eye-off', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: () => image(FULL),
            files: {
                'm/good.png': maskFile(FULL, right),
                'm/left.png': maskFile(FULL, { x: 5, y: 10, w: 30, h: 60 }),
                'm/middle.png': maskFile(FULL, { x: 45, y: 10, w: 30, h: 60 }),
                'm/gone.png': 404,
            },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        // The field `bad` is off: three of its masks cannot be drawn and the fourth's file is not there, and no mark.
        await expectColors(cellCanvas(cell, 'masks'), FULL, [[...centre(right), GREEN]], 30_000);
        await frames(page);
        expect(asksOf(media, ids[0]).filter(ask => ask.field === 'bad.maskPath'), 'asked for a field that is off').toEqual([]);
        await expect(cellMark(cell)).toHaveCount(0);
        // On, its four masks are not drawn: three cannot be drawn, one could not be loaded.
        await overlayOn(page, 'bad');
        await expectMark(cell, { drawn: 3, loaded: 1 });
        // Off again, no mark.
        await overlayOff(page, 'bad');
        await expect(cellMark(cell)).toHaveCount(0);
        await expectColors(cellCanvas(cell, 'masks'), FULL, [[...centre(right), GREEN]]);
    }, { masks: { cup: GREEN }, bad: { cake: RED } });
});

test('the mark is for final states only: none while a mask is on its way or waits to be asked again; a mask that cannot be drawn marks at once; a file marks after its last try', async ({ page }) => {
    test.setTimeout(120_000);
    const FULL: Size = { width: 120, height: 80 };
    const left: Rect = { x: 5, y: 10, w: 30, h: 60 }, right: Rect = { x: 85, y: 10, w: 30, h: 60 };
    // Each slow file: refused with a wait of 2 s for its first 300 ms (the doubled first request of `next dev`
    // included), then not there (404: failed at once, 11.4).
    const slow = (sinceFirst: number) => (sinceFirst < 300 ? { status: 429, retryAfter: '2' } : 404);
    const waiting = { masks: [maskOf('g', 'cup', 'm/good.png'), maskOf('s', 'cake', 'm/slow-a.png')] };
    const undrawable = { masks: [{ maskPath: 'm/good.png', label: 'cake' }, maskOf('s', 'cake', 'm/slow-b.png')] };
    await withGrid('mark-final', [sample('a', waiting), sample('b', undrawable)], async ({ datasetId, ids }) => {
        const [a, b] = ids;
        const media = await routeGrid(page, {
            metadata: byId(ids, [waiting, undrawable]),
            picture: () => image(FULL),
            files: { 'm/good.png': maskFile(FULL, right), 'm/slow-a.png': slow, 'm/slow-b.png': slow },
            hold: true,
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const [cellA, cellB] = [cellOf(page, a), cellOf(page, b)];
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(3);
        await letGo(media, ask => ask.element === 'g');
        await expectColors(cellCanvas(cellA, 'masks'), FULL, [[...centre(right), GREEN], [...centre(left), null]], 30_000);
        // On its way (held): no mark on a; b's mask without an id marks at once, and only it.
        await expectMark(cellB, { drawn: 1 });
        await expect(cellMark(cellA)).toHaveCount(0);
        // Refused, the slow files wait their turn (2 s): still no mark for them.
        const refused = Date.now();
        await letGo(media, ask => ask.element === 's');
        await frames(page);
        await expect(cellMark(cellA)).toHaveCount(0);
        expect(markTextWrong(await cellMark(cellB).getAttribute('title'), { drawn: 1 })).toEqual([]);
        // Asked again (held again, on its way after the wait): still none.
        await expect.poll(() => [a, b].every(id => asksOf(media, id).some(ask => ask.element === 's' && ask.at - refused >= 900)), { timeout: 30_000 }).toBe(true);
        await frames(page);
        await expect(cellMark(cellA)).toHaveCount(0);
        expect(markTextWrong(await cellMark(cellB).getAttribute('title'), { drawn: 1 })).toEqual([]);
        // Their last try fails: now they count.
        await letGo(media);
        await expectMark(cellA, { loaded: 1 });
        await expectMark(cellB, { loaded: 1, drawn: 1 });
        await expectColors(cellCanvas(cellA, 'masks'), FULL, [[...centre(right), GREEN]]);
    }, { masks: { cake: RED, cup: GREEN } });
});

test('a cell asks for its masks only once its image has loaded: cells far below the screen ask nothing until scrolled to', async ({ page }) => {
    test.setTimeout(180_000);
    const FULL: Size = { width: 64, height: 64 };
    const rect: Rect = { x: 8, y: 8, w: 48, h: 48 };
    const count = 320;
    const metadata = Array.from({ length: count }, (_, k) => ({ masks: [maskOf(`m${k}`, 'cake', 'm/one.png')] }));
    await withGrid('lazy-asks', metadata.map((m, k) => sample(`s${k}`, m)), async ({ datasetId, ids }) => {
        const media = await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(FULL), files: { 'm/one.png': maskFile(FULL, rect) } });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const { on } = await cellsOnScreen(page);
        const first = [...on][0];
        await expectColors(cellCanvas(cellOf(page, first), 'masks'), FULL, [[...centre(rect), RED]], 30_000);
        const mounted = await mountedSamples(page);
        const far = ids.filter(id => !mounted.has(id));
        expect(far.length, 'the dataset is taller than the cells the grid puts in the page').toBeGreaterThan(0);
        // Every mask asked was asked after its cell's image was asked for (and answered at once).
        for (const ask of media.masks) {
            const loaded = media.images.find(image => image.sampleId === ask.sampleId && image.at <= ask.at);
            expect(loaded, `sample ${ask.sampleId}: a mask asked before its image`).toBeDefined();
        }
        expect(media.masks.filter(ask => far.includes(ask.sampleId)), 'cells not in the page asked').toEqual([]);
        // Scrolled to the end, the cells there ask and are drawn.
        await gridScroller(page).evaluate(node => node.scrollTo({ top: node.scrollHeight }));
        await expect.poll(async () => far.filter(id => [...media.masks].some(ask => ask.sampleId === id)).length, { timeout: 30_000 }).toBeGreaterThan(0);
        const shown = (await cellsOnScreen(page)).on;
        const last = [...shown].find(id => far.includes(id));
        expect(last, 'a cell of the end on the screen').toBeDefined();
        await expectColors(cellCanvas(cellOf(page, last!), 'masks'), FULL, [[...centre(rect), RED]], 30_000);
    }, { masks: { cake: RED } });
});

test('a cell whose image never loads asks for no mask and shows no mark; one whose image loads on a retry asks then and is drawn', async ({ page }) => {
    test.setTimeout(120_000);
    const FULL: Size = { width: 64, height: 48 };
    const rect: Rect = { x: 8, y: 8, w: 40, h: 30 };
    const metadata = ['never', 'retry', 'plain'].map(name => ({ masks: [maskOf(name, 'cake', 'm/one.png')] }));
    // The cell whose image never loads has a mask that cannot be drawn too: 11.3 still shows no mark there.
    (metadata[0].masks as Metadata[]).push({ maskPath: 'm/one.png', label: 'cake' });
    await withGrid('image-fails', metadata.map((m, k) => sample(`s${k}`, m)), async ({ datasetId, ids }) => {
        const [never, retry, plain] = ids;
        const media = await routeGrid(page, {
            metadata: byId(ids, metadata),
            picture: () => image(FULL),
            images: { [never]: [404], [retry]: [500, 'picture'] },
            files: { 'm/one.png': maskFile(FULL, rect) },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        await expectColors(cellCanvas(cellOf(page, plain), 'masks'), FULL, [[...centre(rect), RED]], 30_000);
        // On its second try the image loads, and only then are its masks asked for.
        await expectColors(cellCanvas(cellOf(page, retry), 'masks'), FULL, [[...centre(rect), RED]], 30_000);
        const retried = media.images.filter(image => image.sampleId === retry);
        expect(retried.length, 'the image asked again').toBeGreaterThanOrEqual(2);
        expect(Math.min(...asksOf(media, retry).map(ask => ask.at))).toBeGreaterThanOrEqual(retried[1].at);
        // The image that never loads: asked again until the cell gives up (5.2's mend), and no mask asked.
        await expect(page.getByTestId('grid-cell').getByTestId('media-unavailable')).toHaveCount(1, { timeout: 30_000 });
        expect(media.images.filter(image => image.sampleId === never).length).toBeGreaterThanOrEqual(2);
        expect(asksOf(media, never)).toEqual([]);
        // 11.3: media-unavailable alone, no mark.
        const unavailable = page.getByTestId('grid-cell').filter({ has: page.getByTestId('media-unavailable') });
        await frames(page);
        await expect(cellMark(unavailable)).toHaveCount(0);
    }, { masks: { cake: RED } });
});

// --- 5.2's mend: with any overlay on, a cell's image keeps its lazy loading and its retries ---

/** The cells in the page whose top is more than 3,000 px below the grid's visible bottom (a lazy image is not asked
 * for there). */
async function farBelow(page: Page): Promise<number[]> {
    const scroller = (await gridScroller(page).boundingBox())!;
    return page.getByTestId('grid-cell').evaluateAll((cells, bottom) => cells.map(node => {
        const match = node.querySelector('img')?.getAttribute('src')?.match(/\/api\/samples\/(\d+)\/media/);
        return { id: match ? Number(match[1]) : null, top: node.getBoundingClientRect().top };
    }).filter(c => c.id !== null && c.top > bottom + 3000).map(c => c.id as number), scroller.y + scroller.height);
}

async function lazyAndRetried(page: Page, field: string, valueOf: (k: number) => unknown) {
    const FULL: Size = { width: 64, height: 48 };
    const count = 160;
    const metadata = Array.from({ length: count }, (_, k) => ({ [field]: valueOf(k) }));
    await withGrid(`mend-${field}`, metadata.map((m, k) => sample(`s${k}`, m)), async ({ datasetId, ids }) => {
        const images: Record<number, ('picture' | number)[]> = {};
        const media = await routeGrid(page, {
            metadata: byId(ids, metadata),
            picture: () => image(FULL),
            images,
            files: { 'm/one.png': maskFile(FULL, { x: 8, y: 8, w: 40, h: 30 }) },
        });
        await openGrid(page, datasetId);
        // A cell far below the screen, whose image has not been asked for yet: its first ask, with the overlay on,
        // fails once.
        const far = await farBelow(page);
        expect(far.length, 'cells in the page far below the screen').toBeGreaterThan(0);
        expect(media.images.filter(image => far.includes(image.sampleId)), 'far cells asked for their images before').toEqual([]);
        const failing = far[0];
        images[failing] = [500, 'picture'];
        await overlayOn(page, field);
        // Lazy loading: with the overlay on, the far cells still have not asked for their images.
        await frames(page);
        expect(media.images.filter(image => far.includes(image.sampleId)), 'far cells asked for their images').toEqual([]);
        // Retries: scrolled to it, the failing cell's image is asked for, fails, is asked for again, and is shown.
        const cell = cellOf(page, failing);
        await cell.scrollIntoViewIfNeeded();
        await expect.poll(() => cellImage(cell).evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0)
            .catch(() => false), { timeout: 30_000 }).toBe(true);
        expect(media.images.filter(image => image.sampleId === failing).length).toBeGreaterThanOrEqual(2);
        await expect(cell.getByTestId('media-unavailable')).toHaveCount(0);
    }, field === 'masks' ? { masks: { cake: RED } } : undefined);
}

test('with a box field\'s overlay on, a cell\'s image still loads lazily and is asked for again when it fails', async ({ page }) => {
    test.setTimeout(120_000);
    await lazyAndRetried(page, 'boxes', k => [{ label: 'car', bbox: [0.1, 0.1, 0.5, 0.5], id: `b${k}` }]);
});

test('with a masks list\'s overlay on, a cell\'s image still loads lazily and is asked for again when it fails', async ({ page }) => {
    test.setTimeout(120_000);
    await lazyAndRetried(page, 'masks', k => [maskOf(`m${k}`, 'cake', 'm/one.png')]);
});

// --- 4.3 and 4.4, the grid's side: a cell and the sample view agree ---

const FRAME: Size = { width: 384, height: 384 }, GRID: Size = { width: 256, height: 256 };

/** A square 8-bit gray picture of the given side, 255 where `inside` holds. */
function blocksOf(side: number, inside: (x: number, y: number) => boolean): Buffer {
    return png({ width: side, height: side, at: (x, y) => (inside(x, y) ? 255 : 0) });
}

function framed(inside: (x: number, y: number) => boolean): Buffer {
    return blocksOf(384, inside);
}

test('a cell and the sample view name the same mask on top at every pixel of the grid, for an image with overlaps', async ({ page }) => {
    test.setTimeout(120_000);
    // Pictures of the image's size (384): the sample view's pixel at a grid pixel's centre is the source pixel the
    // grid takes there (4.3), so the two must name the same mask. The cell's picture is 256 x 256: the grid itself.
    const shapes: [string, string, Rect][] = [
        ['a', 'apple', { x: 40, y: 40, w: 200, h: 200 }],
        ['b', 'bread', { x: 140, y: 140, w: 200, h: 200 }],   // a's size in the image; on the grid 17,956 to a's 17,689
        ['c', 'cherry', { x: 100, y: 100, w: 60, h: 200 }],
        ['e', 'egg', { x: 102, y: 100, w: 59, h: 200 }],       // nearly c's size, over most of it
        ['d', 'date', { x: 200, y: 50, w: 130, h: 70 }],
        ['f', 'fig', { x: 0, y: 300, w: 384, h: 60 }],
    ];
    const colours = [RED, GREEN, BLUE, YELLOW, MAGENTA, CYAN];
    const metadata = { masks: shapes.map(([id, label]) => maskOf(id, label, `m/${id}.png`)) };
    const files = Object.fromEntries(shapes.map(([id, , rect]) => [`m/${id}.png`, maskFile(FRAME, rect)]));
    await withGrid('agree', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeGrid(page, { metadata: byId(ids, [metadata]), picture: (_, thumbnail) => image(thumbnail ? GRID : FRAME), files });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        const cellView = cellCanvas(cell, 'masks');
        // Both pictures finished before they are compared: each mask seen where it is the one on top by 4.3's order
        // (the smaller on top, sizes counted on the grid; egg, 5,187 grid pixels, lies on cherry, 5,320), as each
        // view draws a mask when its file comes and the files come in any order. Cherry is on top only on its two
        // source columns left of egg: x 101 (the grid's column 67 takes it). The cell also says it is done (12.7).
        const everyMask: [number, number, string | null][] = [
            [60, 60, RED], [330, 250, GREEN], [101, 200, BLUE], [130, 200, YELLOW], [280, 85, MAGENTA], [20, 330, CYAN], [20, 20, null],
        ];
        await expectColors(cellView, FRAME, everyMask, 30_000);
        await expect(cellView).toHaveAttribute('data-masks', 'done', { timeout: 30_000 });
        await cell.click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByRole('heading', { name: `Sample ${ids[0]}` })).toBeVisible({ timeout: 20_000 });
        await showField(dialog, 'masks');
        const sampleView = masksCanvas(dialog, 'masks');
        await expectColors(sampleView, FRAME, everyMask, 30_000);
        const handle = await sampleView.elementHandle();
        const compared = await cellView.evaluate((small: HTMLCanvasElement, big) => {
            const read = (node: HTMLCanvasElement) => {
                const copy = document.createElement('canvas');
                copy.width = node.width;
                copy.height = node.height;
                const context = copy.getContext('2d')!;
                context.drawImage(node, 0, 0);
                return { width: node.width, height: node.height, data: context.getImageData(0, 0, node.width, node.height).data };
            };
            const grid = read(small), whole = read(big as HTMLCanvasElement);
            let differing = 0, drawn = 0;
            const examples: string[] = [];
            for (let gy = 0; gy < 256; gy++) {
                for (let gx = 0; gx < 256; gx++) {
                    const cx = Math.floor(((gx + 0.5) * grid.width) / 256), cy = Math.floor(((gy + 0.5) * grid.height) / 256);
                    const wx = Math.floor(((gx + 0.5) * whole.width) / 256), wy = Math.floor(((gy + 0.5) * whole.height) / 256);
                    const i = (cy * grid.width + cx) * 4, j = (wy * whole.width + wx) * 4;
                    const one = grid.data.slice(i, i + 4), two = whole.data.slice(j, j + 4);
                    const same = (one[3] === 0) === (two[3] === 0) && (one[3] === 0 || [0, 1, 2].every(k => Math.abs(one[k] - two[k]) <= 3));
                    if (one[3] > 0) drawn++;
                    if (!same) {
                        differing++;
                        if (examples.length < 5) examples.push(`(${gx},${gy}) ${Array.from(one)} / ${Array.from(two)}`);
                    }
                }
            }
            return { sizes: [grid.width, grid.height, whole.width, whole.height], differing, drawn, examples };
        }, handle);
        expect(compared.sizes.slice(0, 2), 'the cell\'s picture is 256 x 256').toEqual([256, 256]);
        expect(compared.drawn).toBeGreaterThan(0);
        expect(compared.differing, compared.examples.join('; ')).toBe(0);
    }, { masks: Object.fromEntries(shapes.map(([, label], k) => [label, colours[k]])) });
});

test('in a cell, of two masks that tie on the grid in pictures of two sizes the smaller share is on top, and a part in a picture of one size lies on its whole in another, whatever the order', async ({ page }) => {
    // As masks-list-order.spec.ts in the sample view (section 8, review 6), read on the cell's picture of 256 x 256,
    // which is the grid: a (384) and b (256) tie at 1,600 grid pixels, a's share the smaller; the part (384) lies in
    // the whole (64), which counts more on the grid though less on its own decode.
    const a = framed((x, y) => x >= 192 && x < 252 && y >= 192 && y < 252 && x % 3 !== 1 && y % 3 !== 1);
    const b = blocksOf(256, (x, y) => x >= 148 && x < 188 && y >= 148 && y < 188);
    const whole = blocksOf(64, (x, y) => x >= 16 && x < 48 && y >= 16 && y < 48);
    const part = framed((x, y) => x >= 168 && x < 216 && y >= 168 && y < 216);
    const list = (...items: [string, string][]) => items.map(([id, label]) => maskOf(id, label, `m/${id}.png`));
    const metadata = {
        ab: list(['a', 'tie-a'], ['b', 'tie-b']), ba: list(['b', 'tie-b'], ['a', 'tie-a']),
        whole_first: list(['whole', 'cup'], ['part', 'coffee']), part_first: list(['part', 'coffee'], ['whole', 'cup']),
    };
    const colors = { 'tie-a': RED, 'tie-b': GREEN };
    const nested = { cup: RED, coffee: GREEN };
    await withGrid('addendum', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: (_, thumbnail) => image(thumbnail ? GRID : FRAME),
            files: { 'm/a.png': a, 'm/b.png': b, 'm/whole.png': whole, 'm/part.png': part },
        });
        await openGrid(page, datasetId);
        const cell = cellOf(page, ids[0]);
        for (const field of ['ab', 'ba']) {
            await overlayOn(page, field);
            // Grid pixels: (150,150) both, a on top; (130,130) a alone; (180,180) b alone.
            await expectColors(cellCanvas(cell, field), GRID, [[150, 150, RED], [130, 130, RED], [180, 180, GREEN], [60, 60, null]], 30_000);
        }
        for (const field of ['whole_first', 'part_first']) {
            await overlayOn(page, field);
            // Grid pixels: (120,120) both, the part on top; (70,70) the whole alone.
            await expectColors(cellCanvas(cell, field), GRID, [[120, 120, GREEN], [70, 70, RED], [200, 200, null]], 30_000);
        }
    }, { ab: colors, ba: colors, whole_first: nested, part_first: nested });
});

test('the same masks as one file each and packed into pictures draw the same cell, pixel for pixel', async ({ page }) => {
    const FULL: Size = { width: 120, height: 80 };
    const rects: Record<string, Rect> = {
        a: { x: 10, y: 10, w: 60, h: 50 }, b: { x: 20, y: 20, w: 20, h: 20 }, c: { x: 80, y: 10, w: 30, h: 30 },
        d: { x: 50, y: 40, w: 40, h: 30 }, e: { x: 95, y: 50, w: 20, h: 25 },
    };
    const packing: Record<string, [string, number]> = { a: ['p/one.png', 1], c: ['p/one.png', 2], e: ['p/one.png', 3], b: ['p/two.png', 1], d: ['p/two.png', 2] };
    const labels = Object.keys(rects);
    const metadata = {
        files: labels.map(label => maskOf(label, label, `f/${label}.png`)),
        packed: labels.map(label => maskOf(label, label, packing[label][0], { pixel_value: packing[label][1] })),
    };
    const files: Record<string, Buffer> = Object.fromEntries(labels.map(label => [`f/${label}.png`, maskFile(FULL, rects[label])]));
    for (const picture of ['p/one.png', 'p/two.png']) {
        files[picture] = blocks(FULL, ...labels.filter(label => packing[label][0] === picture).map(label => ({ rect: rects[label], value: packing[label][1] })));
    }
    const colours: Record<string, string> = { a: RED, b: GREEN, c: BLUE, d: YELLOW, e: MAGENTA };
    await withGrid('files-packed', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeGrid(page, { metadata: byId(ids, [metadata]), picture: () => image(FULL), files });
        await openGrid(page, datasetId);
        await overlayOn(page, 'files');
        await overlayOn(page, 'packed');
        const cell = cellOf(page, ids[0]);
        const expected = labels.map(label => [...centre(rects[label]), colours[label]] as [number, number, string]);
        await expectColors(cellCanvas(cell, 'files'), FULL, expected, 30_000);
        await expectColors(cellCanvas(cell, 'packed'), FULL, expected, 30_000);
        const handle = await cellCanvas(cell, 'packed').elementHandle();
        const differing = await cellCanvas(cell, 'files').evaluate((first: HTMLCanvasElement, second) => {
            const read = (node: HTMLCanvasElement) => {
                const copy = document.createElement('canvas');
                copy.width = node.width;
                copy.height = node.height;
                const context = copy.getContext('2d')!;
                context.drawImage(node, 0, 0);
                return context.getImageData(0, 0, node.width, node.height).data;
            };
            const one = read(first), two = read(second as HTMLCanvasElement);
            if (one.length !== two.length) return -1;
            let count = 0;
            for (let i = 0; i < one.length; i++) if (one[i] !== two[i]) count++;
            return count;
        }, handle);
        expect(differing).toBe(0);
    }, { files: colours, packed: colours });
});

// --- 9.2, pull request (b): a worker checks itself too ---

const STRIPES: Size = { width: 120, height: 20 };
const STRIPE = (k: number): [number, number] => [20 * k + 10, 10];

function selfCheckSample() {
    const metadata = { masks: [maskOf('o', 'own', 'p/own.png'), maskOf('p', 'packed', 'p/gray.png', { pixel_value: 2 })] };
    const files = {
        'p/own.png': maskFile(STRIPES, { x: 20, y: 0, w: 20, h: 20 }),                    // stripe 1
        'p/gray.png': blocks(STRIPES, ...[0, 1, 2, 3, 127, 255].map((value, k) => ({ rect: { x: 20 * k, y: 0, w: 20, h: 20 }, value }))),
    };
    return { metadata, files };
}

/** A stand-in for the page's check of itself on the main thread: decodes with the browser's colour conversion whatever
 * the page asks (which reads the check's tagged 1, 2, 3 as 0 in Chromium). */
const MISREADS = () => {
    const original = window.createImageBitmap.bind(window) as (...args: unknown[]) => Promise<ImageBitmap>;
    window.createImageBitmap = ((...args: unknown[]) => {
        const last = args[args.length - 1];
        if (last && typeof last === 'object' && Object.getPrototypeOf(last) === Object.prototype) {
            const options = { ...(last as Record<string, unknown>) };
            delete options.colorSpaceConversion;
            args[args.length - 1] = options;
        }
        return original(...args);
    }) as typeof window.createImageBitmap;
};

// The same stand-in, for workers only: put in front of every script the app serves, where it acts only inside a
// worker's global scope (the page's own check is left to read exactly).
const IN_WORKERS = `;(function () {
  if (typeof WorkerGlobalScope === 'undefined' || !(self instanceof WorkerGlobalScope)) return;
  var original = self.createImageBitmap.bind(self);
  self.createImageBitmap = function () {
    var args = Array.prototype.slice.call(arguments);
    var last = args[args.length - 1];
    if (last && typeof last === 'object' && Object.getPrototypeOf(last) === Object.prototype) {
      var options = Object.assign({}, last);
      delete options.colorSpaceConversion;
      args[args.length - 1] = options;
    }
    return original.apply(self, args);
  };
})();\n`;

test('when the page\'s check of itself fails, a cell draws no packed mask, shows the mark, and draws a mask that is a file of its own', async ({ page }) => {
    await page.addInitScript(MISREADS);
    const { metadata, files } = selfCheckSample();
    await withGrid('self-check-page', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeGrid(page, { metadata: byId(ids, [metadata]), picture: () => image(STRIPES), files });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        // 11.3: the packed mask is not drawn, and the cell says so; read once that is its final state.
        await expectMark(cell, { browser: 1 });
        await expectColors(cellCanvas(cell, 'masks'), STRIPES, [[...STRIPE(1), RED], [...STRIPE(2), null]], 30_000);
    }, { masks: { own: RED, packed: GREEN } });
});

test('when only a worker\'s check of itself fails, a cell draws no packed mask and shows the mark while the sample view draws it', async ({ page }) => {
    await page.route('**/_next/**/*.js', async route => {
        const response = await route.fetch();
        const body = await response.text();
        // After a leading "use strict" directive, so that the script keeps it.
        const directive = body.match(/^\s*(['"])use strict\1;?/);
        const at = directive ? directive[0].length : 0;
        await route.fulfill({ response, body: body.slice(0, at) + IN_WORKERS + body.slice(at) });
    });
    const { metadata, files } = selfCheckSample();
    await withGrid('self-check-worker', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeGrid(page, { metadata: byId(ids, [metadata]), picture: () => image(STRIPES), files });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        // 11.3: the packed mask is not drawn, and the cell says so; read once that is its final state.
        await expectMark(cell, { browser: 1 });
        await expectColors(cellCanvas(cell, 'masks'), STRIPES, [[...STRIPE(1), RED]], 30_000);
        expect((await colorsAt(cellCanvas(cell, 'masks'), STRIPES, [STRIPE(2)]))[0][3], 'a packed mask in a cell').toBe(0);
        // The sample view decodes on the main thread, whose check read exactly: it draws the packed mask.
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), STRIPES, [[...STRIPE(1), RED], [...STRIPE(2), GREEN]], 30_000);
    }, { masks: { own: RED, packed: GREEN } });
});

// --- 12.13: a worker that dies is not silent ---

// A stand-in put in front of every script the app serves, acting only in a worker's global scope: the first worker
// to take a file (a message carrying a mask's bytes, 8 KB or more, or a mask's address) asks the test whether it is
// to die, by a synchronous request the test answers "die" once and "live" after; the one told to die throws on that
// message, unhandled (so the page hears of it as its Worker's error), and from then sends nothing back. Smaller
// buffers (a check picture of 9.2) do not count as files: the test's mask files are made larger than 8 KB.
const DIES_IN_WORKERS = `;(function () {
  if (typeof WorkerGlobalScope === 'undefined' || !(self instanceof WorkerGlobalScope)) return;
  var state = 'unknown';
  function carriesFile(value, depth) {
    if (value === null || value === undefined || depth > 3) return false;
    if (typeof value === 'string') return value.indexOf('/api/samples/') >= 0;
    if (value instanceof ArrayBuffer) return value.byteLength >= 8192;
    if (ArrayBuffer.isView(value)) return value.byteLength >= 8192;
    if (typeof Blob !== 'undefined' && value instanceof Blob) return value.size >= 8192;
    if (typeof value === 'object') {
      for (var key in value) { try { if (carriesFile(value[key], depth + 1)) return true; } catch (e) {} }
    }
    return false;
  }
  function dies(event) {
    if (state === 'unknown' && carriesFile(event.data, 0)) {
      try {
        var request = new XMLHttpRequest();
        request.open('GET', '/__fr-test/worker-dies', false);
        request.send();
        state = request.responseText === 'die' ? 'die' : 'live';
      } catch (e) { state = 'live'; }
      if (state === 'die') self.postMessage = function () {};
    }
    return state === 'die';
  }
  function wrap(handler) {
    return function (event) {
      if (dies(event)) throw new Error('a test makes this worker die');
      return handler.apply(this, arguments);
    };
  }
  var add = self.addEventListener;
  self.addEventListener = function (type, handler, options) {
    return add.call(this, type, type === 'message' && typeof handler === 'function' ? wrap(handler) : handler, options);
  };
  var owner = self;
  while (owner && !Object.getOwnPropertyDescriptor(owner, 'onmessage')) owner = Object.getPrototypeOf(owner);
  var property = owner && Object.getOwnPropertyDescriptor(owner, 'onmessage');
  if (property && property.set) {
    var given = null;
    Object.defineProperty(self, 'onmessage', {
      configurable: true,
      get: function () { return given; },
      set: function (handler) { given = handler; property.set.call(self, typeof handler === 'function' ? wrap(handler) : handler); },
    });
  }
})();\n`;

test('a worker that dies is not silent: the cells of the files it had count them as not loaded, every cell on the screen ends drawn or marked, and a new worker draws the cells asked for afterwards', async ({ page }) => {
    test.setTimeout(180_000);
    const BIG: Size = { width: 256, height: 192 };
    const left: Rect = { x: 16, y: 16, w: 100, h: 160 }, right: Rect = { x: 140, y: 16, w: 100, h: 160 };
    // Masks of their own files, their pixels inside of many values (all not zero: rule 1.3), so that each file is
    // more than 8 KB.
    const noisy = (rect: Rect) => png({
        ...BIG, at: (x, y) => (x >= rect.x && x < rect.x + rect.w && y >= rect.y && y < rect.y + rect.h
            ? 1 + ((((x + 1) * 73856093) ^ ((y + 1) * 19349663)) >>> 0) % 255 : 0),
    });
    const files = { 'm/left.png': noisy(left), 'm/right.png': noisy(right) };
    expect(Math.min(...Object.values(files).map(file => file.length))).toBeGreaterThan(8192);
    const drawn: [number, number, string][] = [[...centre(left), RED], [...centre(right), GREEN]];

    const told: number[] = [];
    await page.route('**/__fr-test/worker-dies', async route => {
        told.push(Date.now());
        await route.fulfill({ contentType: 'text/plain', body: told.length === 1 ? 'die' : 'live' });
    });
    await page.route('**/_next/**/*.js', async route => {
        const response = await route.fetch();
        const body = await response.text();
        const directive = body.match(/^\s*(['"])use strict\1;?/);
        const at = directive ? directive[0].length : 0;
        await route.fulfill({ response, body: body.slice(0, at) + DIES_IN_WORKERS + body.slice(at) });
    });
    // The page's workers of its own bundle (11.2: scripts under /_next/), with when each started.
    const workers: number[] = [];
    page.on('worker', worker => { if (worker.url().includes('/_next/')) workers.push(Date.now()); });

    const metadata = Array.from({ length: 200 }, () => ({ masks: [maskOf('l', 'cake', 'm/left.png'), maskOf('r', 'cup', 'm/right.png')] }));
    await withGrid('worker-dies', metadata.map((m, k) => sample(`s${k}`, m)), async ({ datasetId, ids }) => {
        await routeGrid(page, { metadata: byId(ids, metadata), picture: () => image(BIG), files });
        await openGrid(page, datasetId);
        await smallestCells(page);
        await overlayOn(page, 'masks');
        await expect.poll(() => told.length, { timeout: 30_000, message: 'a worker took a file and asked the stand-in' }).toBeGreaterThan(0);
        const died = told[0];

        // Within a bounded wait every cell on the screen is drawn, or marked with only "could not be loaded".
        const { on } = await cellsOnScreen(page);
        const unsettled = async (samples: number[]) => {
            const left = await undrawn(page, samples, 'masks', BIG, drawn);
            const wrong: string[] = [];
            for (const id of left) {
                const mark = cellMark(cellOf(page, id));
                const title = (await mark.count()) === 1 ? ((await mark.getAttribute('title')) ?? '').toLowerCase() : null;
                if (title === null) wrong.push(`${id}: neither drawn nor marked`);
                else if (!title.includes(NOT_DRAWN.loaded) || title.includes(NOT_DRAWN.drawn) || title.includes(NOT_DRAWN.browser)) wrong.push(`${id}: "${title}"`);
            }
            return wrong;
        };
        await expect.poll(() => unsettled([...on]), { timeout: 45_000 }).toEqual([]);
        // The file the worker had in hand counts as not loaded: its cell is marked.
        await expect(page.getByTestId('grid-cell').getByTestId('cell-mask-missing').first()).toBeVisible();
        // No cell on the screen is left loading (12.7's `data-masks`). One marked for the lost file may still be reading
        // its other file, by the new worker: waited for.
        const loading = () => page.getByTestId('grid-cell').evaluateAll((cells, wanted) => cells.filter(cell => {
            const id = Number(cell.querySelector('img[src*="/api/samples/"]')?.getAttribute('src')?.match(/\/api\/samples\/(\d+)\/media/)?.[1]);
            return wanted.includes(id) && cell.querySelector('[data-masks="loading"]') !== null;
        }).length, [...on]);
        await expect.poll(loading, { timeout: 45_000, message: 'cells on the screen still loading' }).toBe(0);
        // A new worker takes its place, and the cells asked for afterwards (the end of the grid) are drawn, unmarked.
        await expect.poll(() => workers.filter(at => at > died).length, { timeout: 30_000, message: 'a worker started after one died' }).toBeGreaterThan(0);
        await gridScroller(page).evaluate(node => node.scrollTo({ top: node.scrollHeight }));
        await expect.poll(async () => (await cellsOnScreen(page)).on.has(ids[ids.length - 1]), { timeout: 30_000 }).toBe(true);
        const end = [...(await cellsOnScreen(page)).on].filter(id => !on.has(id));
        expect(end.length).toBeGreaterThan(0);
        await expect.poll(async () => (await undrawn(page, end, 'masks', BIG, drawn)).length, { timeout: 45_000 }).toBe(0);
        for (const id of end) await expect(cellMark(cellOf(page, id))).toHaveCount(0);
    }, { masks: { cake: RED, cup: GREEN } });
});

// --- 13.8: a lost worker's replay ---

// A stand-in like 12.13's, but asked at every file: each worker (an id of its own) asks the test, by a synchronous
// request to `/__fr-test/worker-cue?w=<id>&n=<its file count>`, at each message that carries a file (a buffer of
// 8 KB or more, or a mask's address), whether to die there; one told to die throws on that message, unhandled, sends
// nothing back from then, and throws on every later message.
const CUED_IN_WORKERS = `;(function () {
  if (typeof WorkerGlobalScope === 'undefined' || !(self instanceof WorkerGlobalScope)) return;
  var me = Math.random().toString(36).slice(2), files = 0, dead = false;
  function carriesFile(value, depth) {
    if (value === null || value === undefined || depth > 3) return false;
    if (typeof value === 'string') return value.indexOf('/api/samples/') >= 0;
    if (value instanceof ArrayBuffer) return value.byteLength >= 8192;
    if (ArrayBuffer.isView(value)) return value.byteLength >= 8192;
    if (typeof Blob !== 'undefined' && value instanceof Blob) return value.size >= 8192;
    if (typeof value === 'object') {
      for (var key in value) { try { if (carriesFile(value[key], depth + 1)) return true; } catch (e) {} }
    }
    return false;
  }
  function dies(event) {
    if (dead) return true;
    if (!carriesFile(event.data, 0)) return false;
    files += 1;
    try {
      var request = new XMLHttpRequest();
      request.open('GET', '/__fr-test/worker-cue?w=' + me + '&n=' + files, false);
      request.send();
      dead = request.responseText === 'die';
    } catch (e) {}
    if (dead) self.postMessage = function () {};
    return dead;
  }
  function wrap(handler) {
    return function (event) {
      if (dies(event)) throw new Error('a test makes this worker die');
      return handler.apply(this, arguments);
    };
  }
  var add = self.addEventListener;
  self.addEventListener = function (type, handler, options) {
    return add.call(this, type, type === 'message' && typeof handler === 'function' ? wrap(handler) : handler, options);
  };
  var owner = self;
  while (owner && !Object.getOwnPropertyDescriptor(owner, 'onmessage')) owner = Object.getPrototypeOf(owner);
  var property = owner && Object.getOwnPropertyDescriptor(owner, 'onmessage');
  if (property && property.set) {
    var given = null;
    Object.defineProperty(self, 'onmessage', {
      configurable: true,
      get: function () { return given; },
      set: function (handler) { given = handler; property.set.call(self, typeof handler === 'function' ? wrap(handler) : handler); },
    });
  }
})();\n`;

interface Cue { worker: string; n: number; at: number; dies: boolean }

/** Puts the stand-in in front of the app's scripts and answers its questions by `decide`; keeps every question. `made`:
 * how many workers of its own bundle (their script under /_next/) the page has made, counted in the page as it makes
 * them: Playwright tells of each in a message of its own, which can come after what another of them has drawn. */
async function cueWorkers(page: Page, decide: (cue: { worker: string; n: number }, cues: Cue[]) => boolean) {
    const cues: Cue[] = [];
    await page.addInitScript(() => {
        const counted = window as unknown as { workersMade: number };
        counted.workersMade = 0;
        window.Worker = class extends Worker {
            constructor(url: string | URL, options?: WorkerOptions) {
                super(url, options);
                if (new URL(url, location.href).pathname.startsWith('/_next/')) counted.workersMade++;
            }
        };
    });
    await page.route('**/__fr-test/worker-cue**', async route => {
        const url = new URL(route.request().url());
        const cue = { worker: url.searchParams.get('w') ?? '', n: Number(url.searchParams.get('n')) };
        const dies = decide(cue, cues);
        cues.push({ ...cue, at: Date.now(), dies });
        await route.fulfill({ contentType: 'text/plain', body: dies ? 'die' : 'live' });
    });
    await page.route('**/_next/**/*.js', async route => {
        const response = await route.fetch();
        const body = await response.text();
        const directive = body.match(/^\s*(['"])use strict\1;?/);
        const at = directive ? directive[0].length : 0;
        await route.fulfill({ response, body: body.slice(0, at) + CUED_IN_WORKERS + body.slice(at) });
    });
    const made = () => page.evaluate(() => (window as unknown as { workersMade: number }).workersMade);
    return { cues, made, deaths: () => cues.filter(cue => cue.dies) };
}

/** A mask's own file (255 where `inside` holds), carrying a 12 KB text chunk that decoders pass over, so that the
 * stand-in takes it for a file. */
const PADDING = [{ type: 'tEXt', data: Buffer.from(`Comment\0${'x'.repeat(12_000)}`, 'latin1') }];
function padded(size: Size, inside: (x: number, y: number) => boolean): Buffer {
    return png({ ...size, chunks: PADDING, at: (x, y) => (inside(x, y) ? 255 : 0) });
}
const within = (rect: Rect) => (x: number, y: number) => x >= rect.x && x < rect.x + rect.w && y >= rect.y && y < rect.y + rect.h;

/** How many of the grid's 256 x 256 pixels differ between a cell's canvas and the sample view's, each read at the
 * grid pixel's centre, with up to five examples. */
async function differingOnTheGrid(cellView: Locator, sampleView: Locator) {
    const handle = await sampleView.elementHandle();
    return cellView.evaluate((small: HTMLCanvasElement, big) => {
        const read = (node: HTMLCanvasElement) => {
            const copy = document.createElement('canvas');
            copy.width = node.width;
            copy.height = node.height;
            const context = copy.getContext('2d')!;
            context.drawImage(node, 0, 0);
            return { width: node.width, height: node.height, data: context.getImageData(0, 0, node.width, node.height).data };
        };
        const grid = read(small), whole = read(big as HTMLCanvasElement);
        let differing = 0;
        const examples: string[] = [];
        for (let gy = 0; gy < 256; gy++) {
            for (let gx = 0; gx < 256; gx++) {
                const cx = Math.floor(((gx + 0.5) * grid.width) / 256), cy = Math.floor(((gy + 0.5) * grid.height) / 256);
                const wx = Math.floor(((gx + 0.5) * whole.width) / 256), wy = Math.floor(((gy + 0.5) * whole.height) / 256);
                const i = (cy * grid.width + cx) * 4, j = (wy * whole.width + wx) * 4;
                const one = grid.data.slice(i, i + 4), two = whole.data.slice(j, j + 4);
                const same = (one[3] === 0) === (two[3] === 0) && (one[3] === 0 || [0, 1, 2].every(k => Math.abs(one[k] - two[k]) <= 3));
                if (!same) {
                    differing++;
                    if (examples.length < 5) examples.push(`(${gx},${gy}) ${Array.from(one)} / ${Array.from(two)}`);
                }
            }
        }
        return { differing, examples };
    }, handle);
}

test('after a cell\'s worker is lost and replaced, a tie that needed shares is decided again: the cell matches the sample view at every pixel of the grid', async ({ page }) => {
    // Section 8's tie (review 6), as a cell's one field among three masks: `a` (384) and `b` (256) count 1,600 grid
    // pixels each, `a`'s share the smaller, so `a` lies on `b` only once the shares are known. The dataset has one
    // sample, so every file message of the page is this cell's, on its worker. `a` and `b` are let through first and
    // their tie drawn; then `late`, held until then, is let through, and its message is the one the test makes the
    // worker die on: that worker had given the cell its shares. The replacement lives. `late` then fails for good
    // (in the lost worker's hand, 12.13; asked again, 404), in the cell and in the sample view alike.
    test.setTimeout(120_000);
    const tieA = padded(FRAME, (x, y) => x >= 192 && x < 252 && y >= 192 && y < 252 && x % 3 !== 1 && y % 3 !== 1);
    const tieB = padded(GRID, (x, y) => x >= 148 && x < 188 && y >= 148 && y < 188);
    const latePicture = padded(FRAME, within({ x: 300, y: 20, w: 60, h: 60 }));
    let lateFails = false;
    const metadata = { tie: [maskOf('a', 'tie-a', 'm/a.png'), maskOf('b', 'tie-b', 'm/b.png'), maskOf('late', 'late', 'm/late.png')] };
    let armed = false;
    const workers = await cueWorkers(page, (_, cues) => armed && !cues.some(cue => cue.dies));
    // Grid pixels: (150,150) both, `a` on top; (130,130) `a` alone; (180,180) `b` alone; (220,33) `late`.
    const tie: [number, number, string | null][] = [[150, 150, RED], [130, 130, RED], [180, 180, GREEN], [60, 60, null]];
    await withGrid('replay-tie', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: (_, thumbnail) => image(thumbnail ? GRID : FRAME),
            files: { 'm/a.png': tieA, 'm/b.png': tieB, 'm/late.png': () => (lateFails ? 404 : latePicture) },
            hold: true,
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'tie');
        const cell = cellOf(page, ids[0]);
        const cellView = cellCanvas(cell, 'tie');
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(3);
        await letGo(media, ask => ask.element === 'a' || ask.element === 'b');
        await expectColors(cellView, GRID, tie, 30_000);

        armed = true;
        lateFails = true;
        const from = media.masks.length;
        media.holding = false;
        await letGo(media);
        await expect.poll(() => workers.deaths().length, { timeout: 30_000, message: 'the cell\'s worker died on `late`' }).toBe(1);
        // The cell moved to a new worker: its painted files are read again.
        await expect.poll(() => ['a', 'b'].every(element => media.masks.slice(from).some(ask => ask.element === element)), { timeout: 30_000 }).toBe(true);
        await expect(cellView).toHaveAttribute('data-masks', 'done', { timeout: 30_000 });
        await expectColors(cellView, GRID, [...tie, [220, 33, null]], 30_000);
        await expectMark(cell, { loaded: 1 });

        await cell.click();
        const dialog = page.getByRole('dialog');
        await expect(dialog.getByRole('heading', { name: `Sample ${ids[0]}` })).toBeVisible({ timeout: 20_000 });
        await showField(dialog, 'tie');
        const sampleView = masksCanvas(dialog, 'tie');
        await expectColors(sampleView, GRID, [...tie, [220, 33, null]], 30_000);
        const compared = await differingOnTheGrid(cellView, sampleView);
        expect(compared.differing, compared.examples.join('; ')).toBe(0);
    }, { tie: { 'tie-a': RED, 'tie-b': GREEN, late: BLUE } });
});

test('after a cell\'s worker is lost, the picture is the new worker\'s: a file that fails on being read again is no longer drawn and is marked, the others drawn', async ({ page }) => {
    // One sample. `under` and `over` (smaller, inside `under`: on top of it) are drawn first; `late`, held until then,
    // is the message the worker dies on. On being read again into the new worker, `over` is answered 404 (and
    // `late`, in the lost worker's hand, fails too): `over`'s pixels then show `under` (4.3), and the mark counts two
    // that could not be loaded. The test rests on the route keeping the browser from serving a read again from what
    // it kept (with a route in the way it keeps nothing), so the second request reaches the route.
    test.setTimeout(120_000);
    const FULL: Size = { width: 120, height: 80 };
    const under: Rect = { x: 10, y: 10, w: 80, h: 60 }, over: Rect = { x: 30, y: 20, w: 30, h: 40 }, late: Rect = { x: 100, y: 10, w: 15, h: 20 };
    const pictures = { under: padded(FULL, within(under)), over: padded(FULL, within(over)), late: padded(FULL, within(late)) };
    let readAgainFails = false;
    const metadata = { masks: [maskOf('under', 'cake', 'm/under.png'), maskOf('over', 'cup', 'm/over.png'), maskOf('late', 'tea', 'm/late.png')] };
    let armed = false;
    const workers = await cueWorkers(page, (_, cues) => armed && !cues.some(cue => cue.dies));
    await withGrid('replay-fails', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: () => image(FULL),
            files: {
                'm/under.png': pictures.under,
                'm/over.png': () => (readAgainFails ? 404 : pictures.over),
                'm/late.png': () => (readAgainFails ? 404 : pictures.late),
            },
            hold: true,
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        const canvas = cellCanvas(cell, 'masks');
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(3);
        await letGo(media, ask => ask.element === 'under' || ask.element === 'over');
        await expectColors(canvas, FULL, [[...centre(over), GREEN], [15, 15, RED]], 30_000);

        armed = true;
        readAgainFails = true;
        const from = media.masks.length;
        media.holding = false;
        await letGo(media);
        await expect.poll(() => workers.deaths().length, { timeout: 30_000, message: 'the cell\'s worker died on `late`' }).toBe(1);
        await expect.poll(() => media.masks.slice(from).some(ask => ask.element === 'over'), { timeout: 30_000, message: '`over` read again' }).toBe(true);
        await expect(canvas).toHaveAttribute('data-masks', 'done', { timeout: 30_000 });
        await expectColors(canvas, FULL, [[...centre(over), RED], [15, 15, RED], [...centre(late), null]], 30_000);
        await expectMark(cell, { loaded: 2 });
    }, { masks: { cake: RED, cup: GREEN, tea: BLUE } });
});

test('when a replacement worker is lost on the first file of its replay, no further worker starts for that place and the cell ends marked, not loading', async ({ page }) => {
    // One sample. Its worker draws `a` and `b`, then dies on `late` (held until then); the replacement is made to die
    // on the first file it is given, which is one read again: a worker that had not asked the stand-in before the
    // first death. The page's workers of its own bundle made before the first death are its places (it makes them all
    // at once, before it draws anything); after the second death and the cell settled, one more has been made, not two.
    // The masks then fail marked (13.8).
    test.setTimeout(120_000);
    const FULL: Size = { width: 120, height: 80 };
    const ra: Rect = { x: 10, y: 10, w: 40, h: 60 }, rb: Rect = { x: 60, y: 10, w: 30, h: 60 }, late: Rect = { x: 100, y: 10, w: 15, h: 20 };
    let armed = false;
    let lateFails = false;
    let askedBefore = new Set<string>();
    const workers = await cueWorkers(page, (cue, cues) => {
        if (!armed) return false;
        const died = cues.filter(c => c.dies);
        if (died.length === 0) return true;                                    // the cell's worker, on `late`
        return died.length === 1 && cue.worker !== died[0].worker && !askedBefore.has(cue.worker) && cue.n === 1;  // its replacement
    });
    const metadata = { masks: [maskOf('a', 'cake', 'm/a.png'), maskOf('b', 'cup', 'm/b.png'), maskOf('late', 'tea', 'm/late.png')] };
    await withGrid('replay-chain', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: () => image(FULL),
            files: { 'm/a.png': padded(FULL, within(ra)), 'm/b.png': padded(FULL, within(rb)), 'm/late.png': () => (lateFails ? 404 : padded(FULL, within(late))) },
            hold: true,
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'masks');
        const cell = cellOf(page, ids[0]);
        const canvas = cellCanvas(cell, 'masks');
        await expect.poll(() => heldNow(media), { timeout: 30_000 }).toBe(3);
        await letGo(media, ask => ask.element === 'a' || ask.element === 'b');
        await expectColors(canvas, FULL, [[...centre(ra), RED], [...centre(rb), GREEN]], 30_000);
        const places = await workers.made();
        expect(places, 'the page\'s workers').toBeGreaterThan(0);

        askedBefore = new Set(workers.cues.map(cue => cue.worker));
        armed = true;
        lateFails = true;
        media.holding = false;
        await letGo(media);
        await expect.poll(() => workers.deaths().length, { timeout: 30_000, message: 'the cell\'s worker, then its replacement, died' }).toBe(2);
        // Settled: done, its masks not drawn (the picture cleared for the replay), marked as not loaded.
        await expect(canvas).toHaveAttribute('data-masks', 'done', { timeout: 30_000 });
        await expectMark(cell, { loaded: 3 });
        await expectColors(canvas, FULL, [[...centre(ra), null], [...centre(rb), null], [...centre(late), null]], 30_000);
        await frames(page);
        expect(await workers.made(), 'workers of the page\'s bundle made: its places and one replacement').toBe(places + 1);
        expect(workers.deaths().length).toBe(2);
    }, { masks: { cake: RED, cup: GREEN, tea: BLUE } });
});

// --- 6.1: a single mask in a cell, as today ---

test('a single mask is drawn in a cell as today: its own canvas of the cell picture\'s size, coloured by its class', async ({ page }) => {
    const FULL: Size = { width: 80, height: 60 }, THUMB: Size = { width: 40, height: 30 };
    const left: Rect = { x: 0, y: 0, w: 40, h: 60 };
    const metadata = { instance_mask_000: { maskPath: 'm/seg.png' } };
    await withGrid('single', [sample('a', metadata)], async ({ cookie, datasetId, ids }) => {
        await apiFetch(cookie, `/datasets/${datasetId}`, {
            method: 'PATCH',
            body: JSON.stringify({ segmentation_config: { color_scheme: { fields: { instance_mask_000: { idColors: { '1': '#ff0000' } } } } } }),
        });
        await routeGrid(page, {
            metadata: byId(ids, [metadata]),
            picture: (_, thumbnail) => image(thumbnail ? THUMB : FULL),
            files: { 'm/seg.png': blocks(FULL, { rect: left, value: 1 }) },
        });
        await openGrid(page, datasetId);
        await overlayOn(page, 'instance_mask_000');
        const cell = cellOf(page, ids[0]);
        const single = cell.locator('canvas.cursor-crosshair');
        await expectColors(single, FULL, [[20, 30, RED], [60, 30, null]], 30_000);
        expect(await single.evaluate((node: HTMLCanvasElement) => [node.width, node.height])).toEqual([THUMB.width, THUMB.height]);
    });
});
