// One field holds a list of instance masks (contract g13, pull request (a)): the sample view (section 4), the label's
// eye (rule 2.2), lists stored before this release (rule 1.6), as the page meets them. Written from the contract, not
// from the code. The datasets are made through the API of the running backend; every media request is answered from
// the test's own pictures (masks-list-helpers.ts), as a file of the media route (section 3) would be. Rule 1.3's
// pictures and the page's check of itself are masks-list-pictures.spec.ts; the order of rule 4.3 and the addendum's
// cases masks-list-order.spec.ts. The grid (section 5) is pull request (b)'s: nothing here looks at a cell.
// frontend/e2e/mask-overlay.spec.ts, the single mask's spec, is left exactly as it is (rule 6.1).
//
// What section 9 of the contract settles, as these tests use it: the test ids and kept names of 9.2 (helpers file);
// the opacity is a single mask field's (9.6: its default and its setting, asked by equivalence with a single mask on
// the same image); a shared file's address is the first naming element that can be drawn (9.7); a box is as today, a
// mask is named in the hover text where no box takes the pointer with its confidence as a box shows it ("87%"), and a
// box's own mask is not hovered apart from its box (9.8); 1, 40 and 100 masks are drawn in one canvas, and the long
// task bar is 200 ms with 100 masks, run only with FRIDGE_E2E_PRODUCTION_BUILD=1 (9.9); a failed file is any answer
// that is no picture after asking again for a 429 or a 503 (up to 3 times) and a network error (once) (9.13).
//
// Read this way where the contract leaves it open (the full list is in the spec notes of this piece):
// - "Asked for once" is counted as the media requests of `<field>.maskPath` the page makes from turning the field on
//   until every mask is drawn, before any hiding or showing (a routed request turns the browser's cache off).
// - A mark "says why in plain words" (9.2): marks of different reasons say different things, each says something, and
//   only the page's check of itself says "cannot be read exactly in this browser"; the words are not asserted.
import { test, expect, type Locator, type Page } from '@playwright/test';
import { apiFetch } from './api';
import { AUTH_STATE, expandField, fulfillFieldStats } from './helpers';
import {
    PRODUCTION_BUILD, askedOnce, blocks, centre, colorsAt, distinctHeld, dot, elementRow, expectAsked, expectColors,
    fieldEye, hoverAt, image, letGoOfHeld, longTasksSince, markOf, markText, maskFile, masksCanvas, openFromGrid,
    openSampleView, releaseUntil, routeMedia, sampleImage, screenColor, screenPoint, showField, shows, tooltip,
    watchLongTasks, withDataset, type MediaRoute, type Metadata, type Rect, type Size,
} from './masks-list-helpers';

test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 } });

test.afterEach(async ({ page }) => {
    // A test that holds mask requests may end, or fail, with requests held or still coming (a read again waiting its
    // turn of six is asked for after the picture is right): answer them first, or unrouteAll would wait for ever.
    await letGoOfHeld();
    await page.unrouteAll({ behavior: 'wait' });
});

const RED = '#ff0000', GREEN = '#00ff00', BLUE = '#0000ff', MAGENTA = '#ff00ff', YELLOW = '#ffff00';
const SIZE: Size = { width: 120, height: 80 };

function maskOf(id: unknown, label: string, path: string, more: Metadata = {}): Metadata {
    return { maskPath: path, label, id, ...more };
}

function sample(name: string, metadata: Metadata) {
    return { filepath: `/e2e-masks/${name}.png`, metadata };
}

function byId(ids: number[], metadata: Metadata[]): Record<number, Metadata> {
    return Object.fromEntries(ids.map((id, i) => [id, metadata[i]]));
}

const SELF_CHECK = 'cannot be read exactly in this browser';

/** The mark of a row, which must be there and say something other than the self-check's words (9.2). */
async function reason(dialog: Locator, field: string, index: number): Promise<string> {
    const mark = markOf(elementRow(dialog, field, index));
    await expect(mark, `the mark of ${field} ${index}`).toBeVisible();
    const said = (await markText(mark)).trim();
    expect(said.length, `the mark of ${field} ${index} says why`).toBeGreaterThan(0);
    expect(said.toLowerCase()).not.toContain(SELF_CHECK);
    return said;
}

async function strokeColor(page: Page, index: number): Promise<number[]> {
    const stroke = await page.getByRole('dialog').locator('svg rect[fill="none"]').nth(index)
        .evaluate(rect => getComputedStyle(rect).stroke);
    return (stroke.match(/\d+/g) ?? []).slice(0, 3).map(Number);
}

// --- 4.1 and 4.2: one canvas, a label's colour ---

test('every mask of a masks list is drawn in one canvas, in its label colour, and a masks list draws no text', async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 }, cup: Rect = { x: 60, y: 10, w: 30, h: 30 }, tea: Rect = { x: 10, y: 50, w: 100, h: 20 };
    const metadata = { masks: [maskOf('m1', 'cake', 'm/cake.png'), maskOf('m2', 'cup', 'm/cup.png'), maskOf('m3', 'tea', 'm/tea.png')] };
    await withDataset('one-canvas', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: { 'm/cake.png': maskFile(SIZE, cake), 'm/cup.png': maskFile(SIZE, cup), 'm/tea.png': maskFile(SIZE, tea) },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        const canvas = masksCanvas(dialog, 'masks');
        await expectColors(canvas, SIZE, [[...centre(cake), RED], [...centre(cup), GREEN], [...centre(tea), BLUE], [100, 40, null], [50, 25, null]]);
        await expect(dialog.locator('canvas')).toHaveCount(1);
        const found = await colorsAt(canvas, SIZE, [centre(cake), centre(cup), centre(tea)]);
        expect(new Set(found.map(rgba => rgba[3])).size).toBe(1);  // one opacity for the field
        expect(await canvas.evaluate(node => getComputedStyle(node).pointerEvents)).toBe('none');
        // 9.2: its picture has the image's natural size.
        expect(await canvas.evaluate((node: HTMLCanvasElement) => [node.width, node.height])).toEqual([SIZE.width, SIZE.height]);
        const overImage = sampleImage(dialog).locator('..');
        for (const label of ['cake', 'cup', 'tea']) await expect(overImage.getByText(label, { exact: true })).toHaveCount(0);
    }, { colors: { masks: { cake: RED, cup: GREEN, tea: BLUE } } });
});

test('a mask and a box with the same label and no colour setting have the same colour; a set colour wins', async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 };
    const metadata = {
        masks: [maskOf('m1', 'cake', 'm/cake.png')],
        boxes: [{ label: 'cake', bbox: [70, 10, 30, 30], id: 'b1' }],
    };
    await withDataset('box-colour', [sample('a', metadata)], async ({ cookie, datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files: { 'm/cake.png': maskFile(SIZE, cake) } });
        let dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await showField(dialog, 'boxes');
        const boxColour = await strokeColor(page, 0);
        const hex = `#${boxColour.map(c => c.toString(16).padStart(2, '0')).join('')}`;
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), hex]]);

        await apiFetch(cookie, `/datasets/${datasetId}`, {
            method: 'PATCH',
            body: JSON.stringify({ segmentation_config: { color_scheme: { fields: { masks: { valueColors: { cake: MAGENTA } } } } } }),
        });
        dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), MAGENTA]]);
    });
});

// --- 4.3 to 4.6: order, hiding, hover ---

const BIG: Rect = { x: 10, y: 10, w: 80, h: 60 }, SMALL: Rect = { x: 30, y: 30, w: 20, h: 20 };
const OVERLAP = centre(SMALL), BIG_ONLY: [number, number] = [15, 15], OUTSIDE: [number, number] = [110, 75];

function overlapping() {
    const big = maskOf('big', 'cake', 'm/big.png');
    const small = maskOf('small', 'strawberry', 'm/small.png', { confidence: 0.87 });
    return {
        metadata: { first_big: [big, small], first_small: [small, big] },
        files: { 'm/big.png': maskFile(SIZE, BIG), 'm/small.png': maskFile(SIZE, SMALL) },
        colors: { first_big: { cake: RED, strawberry: GREEN }, first_small: { cake: RED, strawberry: GREEN } },
    };
}

test('where masks overlap the smaller is on top whichever is listed first, in one colour', async ({ page }) => {
    const { metadata, files, colors } = overlapping();
    await withDataset('order', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        for (const field of ['first_big', 'first_small']) {
            await showField(dialog, field);
            await expectColors(masksCanvas(dialog, field), SIZE, [[...OVERLAP, GREEN], [...BIG_ONLY, RED], [...OUTSIDE, null]]);
        }
        await expect(dialog.locator('canvas')).toHaveCount(2);
    }, { colors });
});

test('hiding the mask on top shows the one under it, showing it puts it back, and hiding is forgotten on another sample', async ({ page }) => {
    const { metadata, files, colors } = overlapping();
    await withDataset('hide', [sample('a', metadata), sample('b', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata, metadata]), image: image(SIZE), files });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'first_big');
        const canvas = masksCanvas(dialog, 'first_big');
        await expectColors(canvas, SIZE, [[...OVERLAP, GREEN], [...BIG_ONLY, RED]]);
        await dot(dialog, 'Hide', 'strawberry', 2).click();
        await expectColors(canvas, SIZE, [[...OVERLAP, RED], [...BIG_ONLY, RED]]);
        await dot(dialog, 'Show', 'strawberry', 2).click();
        await expectColors(canvas, SIZE, [[...OVERLAP, GREEN], [...BIG_ONLY, RED]]);
        await dot(dialog, 'Hide', 'cake', 1).click();
        await expectColors(canvas, SIZE, [[...OVERLAP, GREEN], [...BIG_ONLY, null]]);

        // Another sample opens: its masks are all drawn; back on the first, nothing is hidden any more.
        const next = page.getByTitle('Next sample (Right arrow)');
        const previous = page.getByTitle('Previous sample (Left arrow)');
        await expect(next.or(previous)).toBeVisible({ timeout: 15_000 });
        const [away, back] = await next.count() ? [next, previous] : [previous, next];
        await away.click();
        await expect(dialog.getByRole('heading', { name: `Sample ${ids[1]}` })).toBeVisible();
        await expectColors(masksCanvas(dialog, 'first_big'), SIZE, [[...OVERLAP, GREEN], [...BIG_ONLY, RED]]);
        await back.click();
        await expect(dialog.getByRole('heading', { name: `Sample ${ids[0]}` })).toBeVisible();
        await expectColors(masksCanvas(dialog, 'first_big'), SIZE, [[...OVERLAP, GREEN], [...BIG_ONLY, RED]]);
        await expect(dot(dialog, 'Hide', 'cake', 1)).toBeVisible();
    }, { colors });
});

test('hover names the mask on top under the pointer with its confidence, and the one under it once it is hidden', async ({ page }) => {
    const { metadata, files, colors } = overlapping();
    await withDataset('hover', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'first_big');
        await expectColors(masksCanvas(dialog, 'first_big'), SIZE, [[...OVERLAP, GREEN]]);
        await hoverAt(page, dialog, SIZE, ...OVERLAP);
        await expect(tooltip(page)).toContainText('strawberry');
        await expect(tooltip(page)).toContainText('87%');  // as a box shows a confidence (9.8)
        await hoverAt(page, dialog, SIZE, ...BIG_ONLY);
        await expect(tooltip(page)).toContainText('cake');
        await expect(tooltip(page)).not.toContainText('strawberry');
        await hoverAt(page, dialog, SIZE, ...OUTSIDE);
        await expect(tooltip(page)).not.toBeVisible();
        await dot(dialog, 'Hide', 'strawberry', 2).click();
        await expectColors(masksCanvas(dialog, 'first_big'), SIZE, [[...OVERLAP, RED]]);
        await hoverAt(page, dialog, SIZE, ...OVERLAP);
        await expect(tooltip(page)).toContainText('cake');
        await expect(tooltip(page)).not.toContainText('strawberry');
    }, { colors });
});

// --- 4.6 and 1.7: what is marked ---

test('a file that failed to load is marked in the list and the other masks are drawn', async ({ page }) => {
    const ok: Rect = { x: 10, y: 10, w: 30, h: 30 }, gone: Rect = { x: 50, y: 10, w: 30, h: 30 };
    const metadata = { masks: [maskOf('ok', 'cake', 'm/ok.png'), maskOf('gone', 'cup', 'm/gone.png'), maskOf('junk', 'tea', 'm/junk.png')] };
    await withDataset('failed', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: { 'm/ok.png': maskFile(SIZE, ok), 'm/gone.png': 404, 'm/junk.png': Buffer.from('this is no picture') },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(ok), RED], [...centre(gone), null]]);
        await reason(dialog, 'masks', 1);
        await reason(dialog, 'masks', 2);
        await expect(elementRow(dialog, 'masks', 0)).toBeVisible();
        await expect(markOf(elementRow(dialog, 'masks', 0))).toHaveCount(0);
    }, { colors: { masks: { cake: RED, cup: GREEN, tea: BLUE } } });
});

// The elements of rule 1.7 that cannot be drawn, each with its own picture in a cell of a 10 x 5 grid of 20 x 20 cells
// on a 200 x 100 image. `value` is what its picture holds in its cell (chosen so that a reading that took its
// pixel_value or id loosely would draw it).
const CELL = (k: number): Rect => ({ x: (k % 10) * 20, y: Math.floor(k / 10) * 20, w: 20, h: 20 });
const WIDE: Size = { width: 200, height: 100 };
const UNDRAWABLE: { key: string; id: string; more: Metadata; value: number }[] = [
    { key: 'no id', id: '', more: {}, value: 255 },
    { key: 'duplicate 1', id: '"dup"', more: {}, value: 255 },
    { key: 'duplicate 2', id: '"dup"', more: {}, value: 255 },
    { key: 'pixel_value 0', id: '"p0"', more: { pixel_value: 0 }, value: 0 },
    { key: 'pixel_value 256', id: '"p256"', more: { pixel_value: 256 }, value: 255 },
    { key: 'pixel_value 2.5', id: '"p2.5"', more: { pixel_value: 2.5 }, value: 2 },
    { key: 'pixel_value "3"', id: '"p3"', more: { pixel_value: '3' }, value: 3 },
    { key: 'pixel_value true', id: '"pt"', more: { pixel_value: true }, value: 1 },
    { key: 'id 7.5', id: '7.5', more: {}, value: 255 },
    { key: 'id true', id: 'true', more: {}, value: 255 },
    { key: 'id null', id: 'null', more: {}, value: 255 },
    { key: 'id an object', id: '{"a": 1}', more: {}, value: 255 },
    { key: 'id past 2 to the 53rd', id: '9007199254740993', more: {}, value: 255 },
    { key: 'id 7', id: '7', more: {}, value: 255 },
    { key: 'id 7.0 beside it', id: '7.0', more: {}, value: 255 },
];

// Elements with no maskPath (10.10: missing, empty, or no text): listed after UNDRAWABLE, with no picture.
const NO_MASK_PATH: [string, string][] = [
    ['no maskPath', ''],
    ['an empty maskPath', '"maskPath": "", '],
    ['a number as maskPath', '"maskPath": 7, '],
    ['an object as maskPath', '"maskPath": {"path": "m/ok.png"}, '],
];

test('elements that cannot be drawn are listed and marked, and the others are drawn', async ({ page }) => {
    // Written as JSON text so that 7.0 and 2 to the 53rd plus 1 reach the server as written.
    const elements = [`{"maskPath": "m/ok.png", "label": "cake", "id": "ok"}`, ...UNDRAWABLE.map((element, k) => {
        const id = element.id ? `, "id": ${element.id}` : '';
        const more = Object.entries(element.more).map(([key, value]) => `, "${key}": ${JSON.stringify(value)}`).join('');
        return `{"maskPath": "m/u${k}.png", "label": "u${k}"${id}${more}}`;
    }), ...NO_MASK_PATH.map(([, path], j) => `{${path}"label": "n${j}", "id": "n${j}"}`)];
    const raw = `[{"filepath": "/e2e-masks/a.png", "metadata": {"masks": [${elements.join(', ')}]}}]`;
    const metadata = JSON.parse(raw)[0].metadata as Metadata;
    const ok = CELL(0);
    const files: Record<string, Buffer> = { 'm/ok.png': maskFile(WIDE, ok) };
    // A picture whose own cell holds its value and whose every other pixel holds 0 (pixel_value 0's: all of it 0).
    UNDRAWABLE.forEach((element, k) => { files[`m/u${k}.png`] = blocks(WIDE, { rect: CELL(k + 1), value: element.value }); });
    await withDataset('undrawable', [], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(WIDE), files });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), WIDE, [
            [...centre(ok), RED],
            ...UNDRAWABLE.map((_, k) => [...centre(CELL(k + 1)), null] as [number, number, null]),
            [...centre(CELL(30)), null],
        ]);
        await expect(markOf(elementRow(dialog, 'masks', 0))).toHaveCount(0);
        const said: Record<string, string> = {};
        for (const [k, element] of UNDRAWABLE.entries()) said[element.key] = await reason(dialog, 'masks', k + 1);
        for (const [j, [key]] of NO_MASK_PATH.entries()) said[key] = await reason(dialog, 'masks', UNDRAWABLE.length + 1 + j);
        // One element of each reason 9.2 and 10.10 name says something different from each other one: no id, an id
        // another element has, an id past what the page holds exactly, an id that is neither text nor a whole number,
        // a pixel_value that is no whole number from 1 to 255, no maskPath.
        const reasons = ['no id', 'duplicate 1', 'id past 2 to the 53rd', 'id 7.5', 'pixel_value 0', 'no maskPath']
            .map(key => said[key]);
        expect(new Set(reasons).size, JSON.stringify(reasons)).toBe(reasons.length);
    }, { colors: { masks: { cake: RED } }, rawSamples: raw });
});

test('a text id "07" and a number id 7 in one list are each asked for by their own text, and neither is marked', async ({ page }) => {
    const text: Rect = { x: 10, y: 10, w: 30, h: 30 }, number: Rect = { x: 60, y: 10, w: 30, h: 30 };
    const metadata = { masks: [maskOf('07', 'cake', 'm/text.png'), maskOf(7, 'cup', 'm/number.png')] };
    await withDataset('ids', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: { 'm/text.png': maskFile(SIZE, text), 'm/number.png': maskFile(SIZE, number) },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(text), RED], [...centre(number), GREEN]]);
        expect(askedOnce(media)).toEqual(['masks.maskPath 07', 'masks.maskPath 7']);
        for (const index of [0, 1]) await expect(markOf(elementRow(dialog, 'masks', index))).toHaveCount(0);
    }, { colors: { masks: { cake: RED, cup: GREEN } } });
});

// --- 4.4: files ---

test('a file several elements name is asked for once, under the first naming element, as the masks are drawn', async ({ page }) => {
    const own: Rect = { x: 5, y: 5, w: 20, h: 20 };
    const parts: Rect[] = [{ x: 35, y: 5, w: 20, h: 20 }, { x: 65, y: 5, w: 20, h: 20 }, { x: 5, y: 45, w: 100, h: 20 }];
    const metadata = {
        masks: [
            maskOf('m0', 'cake', 'm/own.png'),
            maskOf('m1', 'cup', 'm/packed.png', { pixel_value: 1 }),
            maskOf('m2', 'tea', 'm/packed.png', { pixel_value: 2 }),
            maskOf('m3', 'pie', 'm/packed.png', { pixel_value: 3 }),
        ],
    };
    await withDataset('asked-once', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: { 'm/own.png': maskFile(SIZE, own), 'm/packed.png': blocks(SIZE, ...parts.map((rect, k) => ({ rect, value: k + 1 }))) },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [
            [...centre(own), RED], [...centre(parts[0]), GREEN], [...centre(parts[1]), BLUE], [...centre(parts[2]), YELLOW],
        ]);
        expect(askedOnce(media)).toEqual(['masks.maskPath m0', 'masks.maskPath m1']);
    }, { colors: { masks: { cake: RED, cup: GREEN, tea: BLUE, pie: YELLOW } } });
});

test('a shared file is asked for under the first element naming it that can be drawn', async ({ page }) => {
    const parts: Rect[] = [5, 30, 55, 80].map(x => ({ x, y: 10, w: 20, h: 60 }));
    const metadata = {
        masks: [
            { maskPath: 'm/packed.png', label: 'no-id', pixel_value: 1 },          // no id
            maskOf('dup', 'twin', 'm/packed.png', { pixel_value: 1 }),            // an id another element has
            maskOf('dup', 'twin', 'm/packed.png', { pixel_value: 2 }),
            maskOf('bad', 'zero', 'm/packed.png', { pixel_value: 0 }),            // no whole number from 1 to 255
            maskOf('first', 'cup', 'm/packed.png', { pixel_value: 3 }),           // the first that can be drawn
            maskOf('second', 'tea', 'm/packed.png', { pixel_value: 4 }),
        ],
    };
    await withDataset('first-drawable', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: { 'm/packed.png': blocks(SIZE, ...parts.map((rect, k) => ({ rect, value: k + 1 }))) },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [
            [...centre(parts[0]), null], [...centre(parts[1]), null], [...centre(parts[2]), GREEN], [...centre(parts[3]), BLUE],
            [110, 75, null],
        ]);
        expect(askedOnce(media)).toEqual(['masks.maskPath first']);
    }, { colors: { masks: { cup: GREEN, tea: BLUE } } });
});

test('the sample view asks for its masks 6 at a time', async ({ page }) => {
    const rects = Array.from({ length: 12 }, (_, k): Rect => ({ x: (k % 6) * 20, y: Math.floor(k / 6) * 40, w: 20, h: 40 }));
    const metadata = { masks: rects.map((_, k) => maskOf(`m${k}`, 'cake', `m/${k}.png`)) };
    await withDataset('six', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE), hold: true,
            files: Object.fromEntries(rects.map((rect, k) => [`m/${k}.png`, maskFile(SIZE, rect)])),
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        // The page holds 6 elements' requests unanswered at once, and never more, until all 12 are drawn.
        await expect.poll(() => distinctHeld(media), { timeout: 15_000 }).toBe(6);
        const canvas = masksCanvas(dialog, 'masks');
        const allDrawn = async () => (await colorsAt(canvas, SIZE, rects.map(centre))).every(rgba => shows(rgba, RED));
        for (let round = 0; round < 50 && !(await allDrawn()); round++) {
            for (const ask of media.held.splice(0)) await ask.answer();
            await expect.poll(async () => media.held.length > 0 || await allDrawn(), { timeout: 15_000 }).toBe(true);
        }
        await expectColors(canvas, SIZE, rects.map(rect => [...centre(rect), RED] as [number, number, string]));
        // Exact under the production build; under `next dev` an element may be asked for twice at once (9.9).
        expect(PRODUCTION_BUILD ? media.maxHeld : media.maxDistinctHeld).toBe(6);
        expect(new Set(media.asked.map(ask => ask.element)).size).toBe(12);
    }, { colors: { masks: { cake: RED } } });
});

// --- 10.6: a read again waits its turn among the six ---

test('reading masks again after a hide waits its turn among six, and hiding and showing fast starts no pile of reads', async ({ page }) => {
    test.setTimeout(120_000);
    // Twelve columns of 20 x 100, each a file of its own and each larger than the band across them (2,000 pixels
    // against 1,440): the band lies on top of every column where they meet, so hiding it needs every column's picture
    // again (4.4: no decoded picture is kept), twelve reads again. Routing requests in Playwright turns the browser's
    // HTTP cache off, so each read again reaches this route as a request, is held like a first read, and is counted.
    const wide: Size = { width: 240, height: 100 };
    const band: Rect = { x: 0, y: 47, w: 240, h: 6 };
    const columns = Array.from({ length: 12 }, (_, k): Rect => ({ x: 20 * k, y: 0, w: 20, h: 100 }));
    const metadata = { masks: [maskOf('band', 'band', 'm/band.png'), ...columns.map((_, k) => maskOf(`c${k}`, 'column', `m/c${k}.png`))] };
    const files: Record<string, Buffer> = { 'm/band.png': maskFile(wide, band) };
    columns.forEach((rect, k) => { files[`m/c${k}.png`] = maskFile(wide, rect); });
    await withDataset('read-again', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(wide), files, hold: true });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        const canvas = masksCanvas(dialog, 'masks');
        const points = columns.flatMap(rect => [[rect.x + 10, 50], [rect.x + 10, 20]] as [number, number][]);
        const looks = (bandColour: string) => async () =>
            (await colorsAt(canvas, wide, points)).every((rgba, i) => shows(rgba, i % 2 === 0 ? bandColour : GREEN));
        // At most six reads in flight: every request held (under `next dev`, distinct elements: 9.9).
        const inFlight = (route: MediaRoute) => (PRODUCTION_BUILD ? route.maxHeld : route.maxDistinctHeld);
        const fresh = async () => {
            for (const ask of media.held.splice(0)) await ask.answer();
            media.maxHeld = 0;
            media.maxDistinctHeld = 0;
        };

        await showField(dialog, 'masks');
        await expect.poll(() => distinctHeld(media), { timeout: 15_000 }).toBe(6);
        await releaseUntil(media, looks(RED));
        expect(inFlight(media), 'while loading').toBeLessThanOrEqual(6);

        await fresh();
        await dot(dialog, 'Hide', 'band', 1).click();
        await expect.poll(() => distinctHeld(media), { timeout: 15_000 }).toBeGreaterThanOrEqual(6);
        await releaseUntil(media, looks(GREEN));
        expect(inFlight(media), 'reading again after the hide').toBeLessThanOrEqual(6);

        await fresh();
        await dot(dialog, 'Show', 'band', 1).click();
        await releaseUntil(media, looks(RED));
        expect(inFlight(media), 'reading again after the show').toBeLessThanOrEqual(6);

        // Hidden, shown, hidden, shown, hidden, with nothing answered between: still at most six in flight, and the
        // picture settles hidden.
        await fresh();
        for (const verb of ['Hide', 'Show', 'Hide', 'Show', 'Hide'] as const) await dot(dialog, verb, 'band', 1).click();
        await releaseUntil(media, looks(GREEN));
        expect(inFlight(media), 'hiding and showing fast').toBeLessThanOrEqual(6);
        await expect(dot(dialog, 'Show', 'band', 1)).toBeVisible();
    }, { colors: { masks: { band: RED, column: GREEN } } });
});

const LARGE: Size = { width: 600, height: 450 };
const LABELS = ['cake', 'cup', 'tea', 'pie', 'jam'];
const LABEL_COLOURS = [RED, GREEN, BLUE, YELLOW, MAGENTA];

/** `count` masks, each its own file of 600 x 450, in a 10 x 10 arrangement of 60 x 45 blocks. */
function manyMasks(count: number) {
    const rects = Array.from({ length: count }, (_, k): Rect => ({ x: (k % 10) * 60, y: Math.floor(k / 10) * 45, w: 60, h: 45 }));
    return {
        rects,
        metadata: { masks: rects.map((_, k) => maskOf(`m${k}`, LABELS[k % 5], `m/${k}.png`)) },
        files: Object.fromEntries(rects.map((rect, k) => [`m/${k}.png`, maskFile(LARGE, rect)])),
        expected: rects.map((rect, k) => [...centre(rect), LABEL_COLOURS[k % 5]] as [number, number, string]),
        colors: { masks: Object.fromEntries(LABELS.map((label, k) => [label, LABEL_COLOURS[k]])) },
    };
}

for (const count of [1, 40, 100]) {
    test(`${count} masks on an image are all drawn, in one canvas`, async ({ page }) => {
        test.setTimeout(120_000);  // its drawing is given 60 s, beside the dataset's making and removing
        const { metadata, files, expected, colors } = manyMasks(count);
        await withDataset(`sizes-${count}`, [sample('a', metadata)], async ({ datasetId, ids }) => {
            await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(LARGE), files });
            const dialog = await openSampleView(page, datasetId, ids[0]);
            await showField(dialog, 'masks');
            await expectColors(masksCanvas(dialog, 'masks'), LARGE, expected, 60_000);
            await expect(dialog.locator('canvas')).toHaveCount(1);
        }, { colors });
    });
}

test('100 masks make no task over 200 ms on the main thread, from the first answer to the last mask drawn', async ({ page }) => {
    // 9.9: the bar kept by the test (the design aims at 50 ms; the builder's report gives the measured figure), against
    // the production build only, which the setting names.
    test.skip(!PRODUCTION_BUILD, 'runs against the production build only (FRIDGE_E2E_PRODUCTION_BUILD=1)');
    test.setTimeout(120_000);
    const { metadata, files, expected, colors } = manyMasks(100);
    await watchLongTasks(page);
    await withDataset('long-tasks', [sample('a', metadata)], async ({ datasetId, ids }) => {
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

// --- 9.6: opacity, as a single mask field's ---

test("a masks list's opacity is a single mask field's: its default, and its setting where a single mask's is set", async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 }, single: Rect = { x: 60, y: 10, w: 30, h: 30 };
    const metadata = { masks: [maskOf('m1', 'cake', 'm/cake.png')], single: { maskPath: 'm/single.png' } };
    await withDataset('opacity', [sample('a', metadata)], async ({ cookie, datasetId, ids }) => {
        await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: { 'm/cake.png': maskFile(SIZE, cake), 'm/single.png': maskFile(SIZE, single) },
        });
        const alphas = async () => {
            const dialog = await openSampleView(page, datasetId, ids[0]);
            await showField(dialog, 'masks');
            await showField(dialog, 'single');
            await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), RED]]);
            const singleCanvas = dialog.locator('canvas.cursor-crosshair:not([data-testid])');
            await expect.poll(async () => (await colorsAt(singleCanvas, SIZE, [centre(single)]))[0][3]).toBeGreaterThan(0);
            return [
                (await colorsAt(masksCanvas(dialog, 'masks'), SIZE, [centre(cake)]))[0][3],
                (await colorsAt(singleCanvas, SIZE, [centre(single)]))[0][3],
            ];
        };
        const [byDefault, singleByDefault] = await alphas();
        expect(byDefault).toBe(singleByDefault);
        for (const field of ['masks', 'single']) {
            await apiFetch(cookie, `/datasets/${datasetId}/fields/${field}/overlay_config`, {
                method: 'PUT', body: JSON.stringify({ opacity: 0.3 }),
            });
        }
        const [set, singleSet] = await alphas();
        expect(set).toBe(singleSet);
        expect(Math.abs(set - Math.round(0.3 * 255))).toBeLessThanOrEqual(1);
    }, { colors: { masks: { cake: RED } } });
});

// --- 9.13: a file asked for again, and a file that failed ---

test('a mask answered 429 or 503 is asked for again after its wait, and one whose request failed once is asked again, and drawn', async ({ page }) => {
    test.setTimeout(120_000);  // the waits the answers name, beside the dataset's making and removing
    const rects: Rect[] = [5, 45, 85].map(x => ({ x, y: 10, w: 30, h: 60 }));
    const metadata = { masks: [maskOf('busy', 'cake', 'm/busy.png'), maskOf('down', 'cup', 'm/down.png'), maskOf('cut', 'tea', 'm/cut.png')] };
    await withDataset('asked-again', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: {
                'm/busy.png': [429, 429, 429, maskFile(SIZE, rects[0])],
                'm/down.png': [503, maskFile(SIZE, rects[1])],
                'm/cut.png': ['network error', maskFile(SIZE, rects[2])],
            },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(rects[0]), RED], [...centre(rects[1]), GREEN], [...centre(rects[2]), BLUE]], 30_000);
        for (const index of [0, 1, 2]) await expect(markOf(elementRow(dialog, 'masks', index))).toHaveCount(0);
        expectAsked(media, 'masks.maskPath busy', 4);
        expectAsked(media, 'masks.maskPath down', 2);
        expectAsked(media, 'masks.maskPath cut', 2);
    }, { colors: { masks: { cake: RED, cup: GREEN, tea: BLUE } } });
});

test('a 429 or 503 is asked again after its Retry-After brought to at least a second: 0, none, a past date or an unreadable one is a second, 2 is two', async ({ page }) => {
    test.setTimeout(120_000);
    // 10.12. Each file is refused for the first 300 ms after its first request (React's Strict Mode under `next dev`
    // may ask twice at once), then answered; the wait measured is from the first request to the first one after those
    // 300 ms. The margins are wide, so that a busy machine cannot fail it: at least 0.9 s for a second (1.9 s for two),
    // at most 8 s (10 s). The cap of 300 seconds cannot be waited for in a test.
    const rects: Rect[] = [0, 24, 48, 72, 96].map(x => ({ x, y: 10, w: 20, h: 60 }));
    const waits: [string, { status: number; retryAfter: string | null }, number, number][] = [
        ['zero', { status: 429, retryAfter: '0' }, 900, 8_000],
        ['none', { status: 503, retryAfter: null }, 900, 8_000],
        ['two', { status: 429, retryAfter: '2' }, 1_900, 10_000],
        ['past', { status: 503, retryAfter: 'Wed, 21 Oct 2015 07:28:00 GMT' }, 900, 8_000],
        ['unreadable', { status: 429, retryAfter: 'soon' }, 900, 8_000],
    ];
    const metadata = { masks: waits.map(([name]) => maskOf(name, 'cake', `m/${name}.png`)) };
    const files = Object.fromEntries(waits.map(([name, refusal], k) => {
        const picture = maskFile(SIZE, rects[k]);
        return [`m/${name}.png`, (sinceFirst: number) => (sinceFirst < 300 ? refusal : picture)];
    }));
    await withDataset('retry-after', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, rects.map(rect => [...centre(rect), RED] as [number, number, string]), 30_000);
        for (const [name, , least, most] of waits) {
            const times = media.asked.filter(ask => ask.element === name).map(ask => ask.at).sort((a, b) => a - b);
            const again = times.find(at => at - times[0] >= 300);
            expect(again, `${name} asked again`).toBeDefined();
            const waited = (again ?? times[0]) - times[0];
            expect(waited >= least && waited <= most, `${name} asked again after ${waited} ms`).toBe(true);
        }
    }, { colors: { masks: { cake: RED } } });
});

test('a mask still refused after 3 more asks, or whose request fails twice, or answered 404 or 500, is marked', async ({ page }) => {
    test.setTimeout(120_000);
    const ok: Rect = { x: 5, y: 5, w: 20, h: 20 };
    const metadata = { masks: [
        maskOf('ok', 'cake', 'm/ok.png'),
        maskOf('busy', 'cup', 'm/busy.png'),
        maskOf('down', 'tea', 'm/down.png'),
        maskOf('cut', 'pie', 'm/cut.png'),
        maskOf('gone', 'jam', 'm/gone.png'),
        maskOf('broken', 'fig', 'm/broken.png'),
    ] };
    await withDataset('failed-for-good', [sample('a', metadata)], async ({ datasetId, ids }) => {
        const media = await routeMedia(page, {
            metadata: byId(ids, [metadata]), image: image(SIZE),
            files: {
                'm/ok.png': maskFile(SIZE, ok), 'm/busy.png': 429, 'm/down.png': 503, 'm/cut.png': 'network error',
                'm/gone.png': 404, 'm/broken.png': 500,
            },
        });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(ok), RED]]);
        for (const index of [1, 2, 3, 4, 5]) {
            await expect(markOf(elementRow(dialog, 'masks', index)), `element ${index}`).toBeVisible({ timeout: 30_000 });
            await reason(dialog, 'masks', index);
        }
        await expect(markOf(elementRow(dialog, 'masks', 0))).toHaveCount(0);
        expectAsked(media, 'masks.maskPath busy', 4);
        expectAsked(media, 'masks.maskPath down', 4);
        expectAsked(media, 'masks.maskPath cut', 2);
        expectAsked(media, 'masks.maskPath gone', 1);
        expectAsked(media, 'masks.maskPath broken', 1);
    }, { colors: { masks: { cake: RED } } });
});

// --- 4.1, 4.6 and 4.7: a box with a mask, and boxes over masks ---

test('a box with a mask has its mask drawn in its colour under the boxes; its dot hides both; Hide labels leaves the mask', async ({ page }) => {
    const carMask: Rect = { x: 5, y: 5, w: 60, h: 50 };
    const metadata = {
        boxes: [
            { label: 'car', bbox: [10, 10, 50, 40], id: 'b1', maskPath: 'm/car.png' },
            { label: 'truck', bbox: [75, 20, 40, 40], id: 'b2' },
        ],
    };
    await withDataset('box-mask', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files: { 'm/car.png': maskFile(SIZE, carMask) } });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'boxes');
        const car = await strokeColor(page, 0);
        const hex = `#${car.map(c => c.toString(16).padStart(2, '0')).join('')}`;
        const canvas = masksCanvas(dialog, 'boxes');
        await expectColors(canvas, SIZE, [[35, 30, hex], [7, 7, hex], [95, 40, null]]);
        expect(await canvas.evaluate(node => getComputedStyle(node).pointerEvents)).toBe('none');
        // 9.8: a box's own mask is not hovered apart from its box (here its mask outside the box).
        await hoverAt(page, dialog, SIZE, 7, 7);
        await expect(tooltip(page)).not.toBeVisible();

        // Under the boxes: a click where the mask lies selects the box, and its selected edge is drawn over the mask.
        const point = await screenPoint(dialog, SIZE, 35, 30);
        await page.mouse.click(point.x, point.y);
        const edge = dialog.locator('svg rect[fill="none"]').first();
        await expect(edge).toHaveCSS('stroke', 'rgb(0, 255, 255)');
        await page.mouse.move(0, 0);
        const onEdge = await screenColor(page, dialog, SIZE, 10, 30);
        expect(onEdge.every((channel, i) => Math.abs(channel - [0, 255, 255][i]) <= 8), String(onEdge)).toBe(true);

        // Hide labels hides the boxes' drawing and leaves the mask.
        await dialog.getByRole('button', { name: /Hide Labels/ }).click();
        await expect(dialog.locator('svg rect[fill="none"]')).toHaveCount(0);
        await expectColors(canvas, SIZE, [[35, 30, hex]]);
        await dialog.getByRole('button', { name: /Show Labels/ }).click();

        // The dot hides the box and its mask together; the other box stays.
        await dot(dialog, 'Hide', 'car', 1).click();
        await expect(dialog.locator('svg rect[fill="none"]')).toHaveCount(1);
        await expectColors(canvas, SIZE, [[35, 30, null]]);
    });
});

test('a box is hovered and selected where a mask of a masks list lies under it, and the mask is named where no box is', async ({ page }) => {
    const whole: Rect = { x: 0, y: 0, w: 120, h: 80 };
    const metadata = {
        masks: [maskOf('m1', 'cake', 'm/whole.png')],
        boxes: [{ label: 'car', bbox: [30, 20, 40, 30], id: 'b1' }],
    };
    await withDataset('box-over-mask', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files: { 'm/whole.png': maskFile(SIZE, whole) } });
        const dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await showField(dialog, 'boxes');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[50, 35, RED], [100, 70, RED]]);
        await hoverAt(page, dialog, SIZE, 30, 35);  // the box's left edge, over the mask
        await expect(dialog.locator('svg rect[opacity="0.2"]')).toHaveCount(1);
        await hoverAt(page, dialog, SIZE, 100, 70);  // the mask alone
        await expect(tooltip(page)).toContainText('cake');
        await hoverAt(page, dialog, SIZE, 50, 35);  // inside the box, over the mask
        await page.mouse.down();
        await page.mouse.up();
        await expect(dialog.locator('svg rect[fill="none"]').first()).toHaveCSS('stroke', 'rgb(0, 255, 255)');
    }, { colors: { masks: { cake: RED } } });
});

// --- 2.2, 1.6 and 1.5's pin: the field's eyes ---

test('the eye beside <field>.label in the sidebar turns the masks on and off', async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 };
    const metadata = { masks: [maskOf('m1', 'cake', 'm/cake.png')] };
    await withDataset('label-eye', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files: { 'm/cake.png': maskFile(SIZE, cake) } });
        await page.goto(`/datasets/${datasetId}`);
        await expandField(page, 'masks.label');
        const labelEye = page.getByTestId('overlay-toggle-masks.label');
        await labelEye.click();
        await expect(labelEye).toHaveAttribute('aria-pressed', 'true');
        await expect(page.getByTestId('overlay-toggle-masks')).toHaveAttribute('aria-pressed', 'true');
        let dialog = await openFromGrid(page, ids[0]);
        await expect(fieldEye(dialog, 'masks')).toHaveAttribute('aria-pressed', 'true');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), RED]]);

        await page.keyboard.press('Escape');
        await expect(dialog).toHaveCount(0);
        await labelEye.click();
        await expect(labelEye).toHaveAttribute('aria-pressed', 'false');
        await expect(page.getByTestId('overlay-toggle-masks')).toHaveAttribute('aria-pressed', 'false');
        dialog = await openFromGrid(page, ids[0]);
        await expect(fieldEye(dialog, 'masks')).toHaveAttribute('aria-pressed', 'false');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), null]]);
    }, { colors: { masks: { cake: RED } } });
});

test('a list stored before this release, which the server still types as classifications, is drawn and its Overlays eye draws it', async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 };
    const metadata = { masks: [maskOf('m1', 'cake', 'm/cake.png')] };
    await withDataset('before', [sample('a', metadata)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [metadata]), image: image(SIZE), files: { 'm/cake.png': maskFile(SIZE, cake) } });
        // The sidebar's fields as the release before left them: the field typed as classifications (rule 1.6).
        await page.route('**/field-stats**', route => fulfillFieldStats(route, field =>
            field.name === 'masks' ? { ...field, type: 'classification' } : field));
        let dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'masks');
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), RED]]);

        await page.goto(`/datasets/${datasetId}`);
        const rowEye = page.getByTestId('overlay-toggle-masks');
        await expect(rowEye).toBeVisible({ timeout: 20_000 });
        if (await rowEye.getAttribute('aria-pressed') !== 'true') await rowEye.click();
        await expect(rowEye).toHaveAttribute('aria-pressed', 'true');
        dialog = await openFromGrid(page, ids[0]);
        await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), RED]]);
    }, { colors: { masks: { cake: RED } } });
});

test('a list field holding classifications in one sample and masks in another draws each by its own form', async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 };
    const classifications = { f: [{ label: 'sunny', id: 'c1' }] };
    const masks = { f: [maskOf('m1', 'cake', 'm/cake.png')] };
    await withDataset('both-forms', [sample('a', classifications), sample('b', masks)], async ({ datasetId, ids }) => {
        await routeMedia(page, { metadata: byId(ids, [classifications, masks]), image: image(SIZE), files: { 'm/cake.png': maskFile(SIZE, cake) } });
        let dialog = await openSampleView(page, datasetId, ids[0]);
        await showField(dialog, 'f');
        await expect(sampleImage(dialog).locator('..').getByText('sunny')).toBeVisible();
        expect(await colorsAt(masksCanvas(dialog, 'f'), SIZE, [centre(cake)])).toEqual([[0, 0, 0, 0]]);

        dialog = await openSampleView(page, datasetId, ids[1]);
        await showField(dialog, 'f');
        await expectColors(masksCanvas(dialog, 'f'), SIZE, [[...centre(cake), RED]]);
        await expect(sampleImage(dialog).locator('..').getByText('cake', { exact: true })).toHaveCount(0);
    }, { colors: { f: { cake: RED } } });
});

// --- 4.8: a version ---

test("a version's sample view draws the version's list, asking for each file with the version", async ({ page }) => {
    const cake: Rect = { x: 10, y: 10, w: 30, h: 30 }, cup: Rect = { x: 60, y: 30, w: 40, h: 30 };
    const saved = { id: 7, version_id: 41, filepath: 'saved.png', media_type: 'image', tags: [],
        metadata: { masks: [maskOf('m1', 'cake', 'm/cake.png'), maskOf('m2', 'cup', 'm/cup.png')] } };
    const files: Record<string, Buffer> = { 'm/cake.png': maskFile(SIZE, cake), 'm/cup.png': maskFile(SIZE, cup) };
    const asked: URLSearchParams[] = [];
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({ json: {
                id: 41, name: 'v1', sample_count: 1, include_metadata: true, snapshot_format: 3, created_at: '2026-12-01T12:00:00Z',
                dataset_snapshot: {
                    name: 'Masks', media_fields: ['filepath'], grid_media_field: 'filepath', modal_media_field: 'filepath',
                    segmentation_config: { color_scheme: { fields: { masks: { valueColors: { cake: RED, cup: GREEN } } } } },
                    fields: [{ field_name: 'masks', field_type: 'list' }],
                },
            } });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            await route.fulfill({ json: { items: [saved], total: 1 } });
        } else if (url.pathname === '/api/samples/7/media' && url.searchParams.get('version_id') === '41') {
            const field = url.searchParams.get('field');
            if (!field || field === 'filepath') {
                await route.fulfill({ contentType: 'image/png', body: image(SIZE) });
                return;
            }
            asked.push(url.searchParams);
            const found = saved.metadata.masks.find(element => element.id === url.searchParams.get('element'));
            if (field === 'masks.maskPath' && found) await route.fulfill({ contentType: 'image/png', body: files[found.maskPath as string] });
            else await route.fulfill({ status: 404, json: { detail: 'no such element' } });
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
    await page.goto('/datasets/1/versions/41');
    await page.getByRole('button', { name: 'Open saved sample 7' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();
    await showField(dialog, 'masks');
    await expectColors(masksCanvas(dialog, 'masks'), SIZE, [[...centre(cake), RED], [...centre(cup), GREEN], [110, 5, null]]);
    expect(asked.length).toBeGreaterThan(0);
    for (const params of asked) {
        expect(params.get('version_id')).toBe('41');
        expect(params.get('field')).toBe('masks.maskPath');
    }
    expect([...new Set(asked.map(params => params.get('element')))].sort()).toEqual(['m1', 'm2']);
});
