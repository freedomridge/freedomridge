import { test, expect, type Locator, type Page } from '@playwright/test';
import { AUTH_STATE, expectTotal } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { scatterColours } from './scatter-picture';
import {
    cameraForSize, cameraMatrix, depthUnder, insideCuts, moved, placeAt, regionCut, sceneFrame, seenFrom, toScreen, turnedAround, wholeCamera,
    zoomedToward,
    type RegionCut, type ScatterCamera,
} from '../lib/scatter-camera';
import { PALETTE } from '../lib/scatter-points';
import { NO_3D_LAYOUT_WARNING, STALE_LASSO_WARNING } from '../lib/stale-lasso';

// A patch map's 3D view in the embeddings panel: one point for each sample and tile. What is read is the picture, what
// the page asks the server, and the tiles the grid is handed. The numbers are the rules of the panel's contract.
//
// --enable-unsafe-swiftshader lets a machine with no graphics card (a CI runner) draw WebGL in software. The viewport
// is large enough for the grid to show all five samples.
test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 }, launchOptions: { args: ['--enable-unsafe-swiftshader'] } });

const SCALE = 'e2e_patch_2x2';          // a patch map with a 3D layout
const FLAT_SCALE = 'e2e_flat_patch_1x1';  // a patch map without
const WHOLE = 'e2e_whole';              // a whole-image field
const NAMED = 'e2e_patch_model';        // a whole-image field whose name holds _patch_
const LONG = 'measured_canopy_temperature_difference_from_the_ambient_air_in_degrees';
const TILES = ['r0c0', 'r0c1', 'r1c0', 'r1c1'];
const BACKDROP = [24, 24, 27];
const POINT = [59, 130, 246];  // the panel's default colour, #3b82f6
const AMBER = [245, 158, 11];  // a highlighted patch

/** One point of the scale: sample `s` (0 to 4), tile `t` of TILES, its place on the 2D map and in the 3D layout. */
interface Point { s: number; t: number; flat: [number, number]; space: [number, number, number] | null }
// Samples 0 to 3: the points of a 4 by 4 lattice, sample s's tile t at column (s + t) % 4 of row t, so a lasso over a
// part of the map takes some tiles of a sample and not others. In 3D the depth is scattered over the same lattice.
// Sample 4 is a fifth row of the 2D map, and has no 3D place.
const POINTS: Point[] = [0, 1, 2, 3, 4].flatMap(s => TILES.map((_, t): Point => {
    const col = (s + t) % 4, row = s === 4 ? 4 : t;
    const space: [number, number, number] | null = s === 4 ? null : [col * 10 / 3, row * 10 / 3, ((row * 4 + col) * 7 % 16) * 10 / 15];
    return { s, t, flat: [col, row], space };
}));
const PLACED = POINTS.filter(point => point.space);
const keyOf = (s: number, t: number) => `s${s}:${TILES[t]}`;
const key = (point: Point) => keyOf(point.s, point.t);
const keys = (points: Point[]) => points.map(key).sort();
const samplesOf = (points: Point[]) => new Set(points.map(point => point.s)).size;
// The sampled map of the tests below: under the filter `batch = "first"` (samples 0 to 2) the page is given sample 0
// whole, two tiles of sample 1 and nothing of sample 2.
const FILTERED = POINTS.filter(point => point.s < 3);
const DRAWN = FILTERED.filter(point => point.s === 0 || (point.s === 1 && point.t < 2));

let cookie = '';
let mapId = 0;
let samples: number[] = [];

const vector = (seed: number) => Array.from({ length: 4 }, (_, d) => Math.sin(seed + d));
const post = (path: string, body: unknown) => apiFetch(cookie, path, { method: 'POST', body: JSON.stringify(body) });

test.beforeAll(async () => {
    cookie = await adminLogin();
    mapId = (await post('/datasets', { name: `e2e-patch-3d-${Date.now()}` })).id;
    const tileFields = [...TILES.map(tile => `${SCALE}_${tile}`), `${FLAT_SCALE}_r0c0`];
    const { ids } = await post(`/datasets/${mapId}/samples`, {
        samples: [0, 1, 2, 3, 4].map(s => ({
            filepath: `s3://e2e-patch-3d/s${s}.jpg`,
            metadata: { batch: s < 3 ? 'first' : 'new', [LONG]: 'x' },
            embeddings: Object.fromEntries([...tileFields, WHOLE, NAMED].map((field, f) => [field, vector(s * 10 + f)])),
        })),
    });
    samples = ids as number[];
    for (const [t, tile] of TILES.entries()) {
        const own = POINTS.filter(point => point.t === t);
        await post(`/datasets/${mapId}/embeddings/coordinates?field_name=${SCALE}_${tile}`,
            own.map(point => ({ sample_id: samples[point.s], x: point.flat[0], y: point.flat[1] })));
        await post(`/datasets/${mapId}/embeddings/coordinates3?field_name=${SCALE}_${tile}`,
            own.filter(point => point.space).map(point => ({ sample_id: samples[point.s], x3: point.space![0], y3: point.space![1], z3: point.space![2] })));
    }
    for (const field of [`${FLAT_SCALE}_r0c0`, WHOLE, NAMED]) {
        await post(`/datasets/${mapId}/embeddings/coordinates?field_name=${field}`, samples.map((sampleId, s) => ({ sample_id: sampleId, x: s, y: s })));
    }
    await post(`/datasets/${mapId}/embeddings/coordinates3?field_name=${NAMED}`, samples.map((sampleId, s) => ({ sample_id: sampleId, x3: s, y3: s % 2, z3: s % 3 })));
    await apiFetch(cookie, `/datasets/${mapId}/embeddings/recompute-viz-rank?field_name=${WHOLE}&full=true`, { method: 'POST' });
    await apiFetch(cookie, `/datasets/${mapId}/refresh-stats`, { method: 'POST' });
});

test.afterAll(async () => {
    if (mapId) await deleteDatasetAndWait(cookie, mapId, 120_000);
});

// None of these tests is about jobs, and the jobs bar would take its height from the canvas in the middle of a lasso
// (embeddings-3d.spec.ts): the page is told of no job waiting or running.
test.beforeEach(async ({ page }) => {
    await page.route('**/api/datasets/*/jobs/active?*', async route => {
        // Asked every 5 s, so one is often on its way when a test ends: then there is nobody left to answer.
        const response = await route.fetch().catch(() => null);
        if (!response) return;
        const answer = { ...(await response.json()), running: [], resuming: [], waiting: [], next_cursor: null };
        await route.fulfill({ response, json: answer }).catch(() => undefined);
    });
});

// A test's body ends when it has seen what it waited for, and a request that one of its routes is answering then (the
// map read once more, a look-up on its way) has nobody left to answer it: the handler's own fetch would fail the test
// after its end ("route.fetch: Test ended"). So the routes are taken off first, as Playwright's message says.
test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

// ---- the picture ----

const near = (colour: number[], wanted: number[]) => colour.every((channel, i) => Math.abs(channel - wanted[i]) <= 3);
// A colour as the 3D view may show it: dimmed by its depth to no less than a third of itself.
const shadeOf = (colour: number[], wanted: number[]) => {
    const most = wanted.indexOf(Math.max(...wanted));
    const share = colour[most] / wanted[most];
    return share >= 0.3 && share <= 1.02 && colour.every((channel, i) => Math.abs(channel - wanted[i] * share) <= 4);
};
const rgbOf = (hex: string) => [1, 3, 5].map(at => parseInt(hex.slice(at, at + 2), 16));

type Box = { x: number; y: number; width: number; height: number };
const sameBox = (a: Box, b: Box) => a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;
// The canvas's place and size once they have stopped changing: a size read too early is not the one the next lasso is
// drawn on.
async function stillBox(page: Page, canvas: Locator): Promise<Box> {
    let box = (await canvas.boundingBox())!;
    for (let same = 0, reads = 0; same < 3; reads++) {
        expect(reads, 'the canvas kept changing its place or size').toBeLessThan(80);
        await page.waitForTimeout(150);
        const now = (await canvas.boundingBox())!;
        same = sameBox(now, box) ? same + 1 : 0;
        box = now;
    }
    return box;
}
// A lasso around a box of the canvas (canvas px: left, top, right, bottom), with Shift held; the outline it makes. The
// canvas must still be where and as large as it was when the outline was begun.
async function drawLasso(page: Page, canvas: Locator, [left, top, right, bottom]: number[]) {
    const box = (await canvas.boundingBox())!;
    const corners = [[left, top], [right, top], [right, bottom], [left, bottom]].map(([x, y]) => [Math.round(box.x + x), Math.round(box.y + y)]);
    await page.keyboard.down('Shift');
    await page.mouse.move(corners[0][0], corners[0][1]);
    await page.mouse.down();
    for (const [x, y] of [...corners.slice(1), corners[0]]) await page.mouse.move(x, y, { steps: 8 });
    const drawnOn = (await canvas.boundingBox())!;
    await page.mouse.up();
    await page.keyboard.up('Shift');
    expect(drawnOn, 'the canvas moved or changed size while a lasso was drawn').toEqual(box);
    return corners.map(([x, y]) => ({ x: x - box.x, y: y - box.y }));
}
async function shiftClick(page: Page, canvas: Locator) {
    const box = await stillBox(page, canvas);
    await page.keyboard.down('Shift');
    await page.mouse.click(Math.round(box.x + box.width / 2), Math.round(box.y + 10));
    await page.keyboard.up('Shift');
}

// The frame the panel draws the 3D layout in: that of the points the map's answer gave (`base`).
function frameOf(base: Point[]) {
    const places = base.flatMap(point => (point.space ? [point.space] : []));
    const low = [0, 1, 2].map(axis => Math.min(...places.map(place => place[axis])));
    const high = [0, 1, 2].map(axis => Math.max(...places.map(place => place[axis])));
    const middle: [number, number, number] = [(low[0] + high[0]) / 2, (low[1] + high[1]) / 2, (low[2] + high[2]) / 2];
    const scale = 1 / Math.max(...high.map((value, axis) => value - low[axis]));
    const reach = Math.max(...places.map(place => Math.hypot(...place.map((value, axis) => (value - middle[axis]) * scale))));
    return { middle, scale, reach };
}
// The 3D view as this test reckons it: the canvas's size and the camera, which follows the canvas.
async function view3(page: Page, canvas: Locator, base: Point[] = PLACED) {
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    const frame = frameOf(base);
    let { width, height } = await stillBox(page, canvas);
    let camera: ScatterCamera = wholeCamera(width, height, frame.reach);
    const scene = (point: Point) => {
        const at = sceneFrame(width, height);
        const framed = point.space!.map((value, axis) => (value - frame.middle[axis]) * frame.scale);
        return [at.x + framed[0] * at.size, at.y + framed[1] * at.size, framed[2] * at.size];
    };
    const screen = (points: Point[]) => {
        const matrix = cameraMatrix(camera, width, height);
        return points.map(point => toScreen(scene(point), matrix, width, height).slice(0, 2));
    };
    return {
        frame,
        screen,
        size: () => ({ width, height }),
        camera: () => camera,
        move: (next: ScatterCamera) => { camera = next; },
        async settle() {
            const now = await stillBox(page, canvas);
            camera = cameraForSize(camera, width, height, now.width, now.height);
            ({ width, height } = now);
        },
        // A lasso left of (axis 0) or above (axis 1) the gap after the `keep` first of `among`, and its cut.
        async lasso(among: Point[], axis: 0 | 1, keep: number) {
            await this.settle();
            const values = screen(among).map(place => place[axis]).sort((a, b) => a - b);
            expect(values[keep] - values[keep - 1], 'no room for the lasso between the points').toBeGreaterThan(3);
            const split = (values[keep - 1] + values[keep]) / 2;
            const outline = await drawLasso(page, canvas, axis === 0 ? [2, 2, split, height - 2] : [2, 2, width - 2, split]);
            return regionCut(camera, width, height, sceneFrame(width, height), frame, outline)!;
        },
    };
}
const insideAll = (cuts: RegionCut[], among: Point[]) => among.filter(point => point.space && insideCuts(cuts, ...point.space));

// Where the 2D view draws a place of the map: the extent of the points the map's answer gave fills the canvas, 20 px in.
function on2d(base: Point[], [x, y]: number[], width: number, height: number) {
    const xs = base.map(point => point.flat[0]), ys = base.map(point => point.flat[1]);
    return [
        (x - Math.min(...xs)) / (Math.max(...xs) - Math.min(...xs)) * (width - 40) + 20,
        (y - Math.min(...ys)) / (Math.max(...ys) - Math.min(...ys)) * (height - 40) + 20,
    ];
}
async function screen2(page: Page, canvas: Locator, points: Point[], base: Point[] = POINTS) {
    const { width, height } = await stillBox(page, canvas);
    return points.map(point => on2d(base, point.flat, width, height));
}
// A lasso on the 2D map over what is left of x = `split` (axis 0) or above y = `split` (axis 1), in the map's units.
async function lasso2(page: Page, canvas: Locator, base: Point[], axis: 0 | 1, split: number) {
    const { width, height } = await stillBox(page, canvas);
    const at = on2d(base, [split, split], width, height)[axis];
    await drawLasso(page, canvas, axis === 0 ? [2, 2, at, height - 2] : [2, 2, width - 2, at]);
}

// Every point at its place in the plain colour: nothing selected, so none is dimmed.
async function expectPlain(page: Page, canvas: Locator, places: () => Promise<number[][]> | number[][]) {
    await expect.poll(async () => {
        const blocks = await scatterColours(page, canvas, await places());
        return blocks.every(block => block.some(colour => shadeOf(colour, POINT))) || JSON.stringify(blocks.map(block => block[4]));
    }).toBe(true);
}
// Each of `points` drawn as selected (`marked`) or dimmed as one that is not.
async function expectMarks(page: Page, canvas: Locator, places: () => Promise<number[][]> | number[][], points: Point[], marked: Point[]) {
    const selected = new Set(marked.map(key));
    await expect.poll(async () => {
        const blocks = await scatterColours(page, canvas, await places());
        return Object.fromEntries(points.map((point, i) => [key(point),
            blocks[i].some(colour => near(colour, POINT) || near(colour, AMBER)) ? 'marked'
                : blocks[i].some(colour => !near(colour, BACKDROP)) ? 'dim' : 'none']));
    }).toEqual(Object.fromEntries(points.map(point => [key(point), selected.has(key(point)) ? 'marked' : 'dim'])));
}

// ---- the page ----

const panel = (page: Page) => page.getByTestId('panel-embeddings');
const fieldSelect = (page: Page) => panel(page).locator(`select:has(option[value="${SCALE}"])`);
const colourSelect = (page: Page) => panel(page).locator('select', { has: page.locator('option', { hasText: 'Color by...' }) });
const pointCount = (page: Page) => page.getByTestId('embeddings-point-count');
const selectedText = (page: Page) => page.getByTestId('embeddings-selected-text');

async function openMap(page: Page, { field = SCALE, query = '', count = '20 points' } = {}) {
    await page.goto(`/datasets/${mapId}${query}`);
    await fieldSelect(page).selectOption(field);
    await expect(pointCount(page)).toHaveText(count, { timeout: 30_000 });
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(canvas).toHaveAttribute('data-drawing', 'webgl');
    return canvas;
}

// The tiles the grid shows as selected: each cell names its sample and has the 2 by 2 tiles over its image. (The grid
// shows the samples of the selection, so a cell's place in it does not say which sample it is.)
const gridTiles = async (page: Page) => (await page.getByTestId('grid-cell').evaluateAll(cells => cells.flatMap(cell =>
    Array.from(cell.querySelectorAll('div'))
        .filter(div => div.style.width === '50%' && div.style.height === '50%' && div.style.borderTopColor === 'rgb(0, 200, 255)')
        .map(div => [Number((cell as HTMLElement).dataset.sampleId), `r${Math.round(parseFloat(div.style.top) / 50)}c${Math.round(parseFloat(div.style.left) / 50)}`] as const))))
    .map(([sampleId, tile]) => `s${samples.indexOf(sampleId)}:${tile}`).sort();
const patchesButton = (page: Page) => page.getByRole('button', { name: /^\d+ patch(es)?/ });
async function expectTiles(page: Page, tiles: Point[]) {
    await expect.poll(() => gridTiles(page)).toEqual(keys(tiles));
    if (tiles.length === 0) await expect(patchesButton(page)).toHaveCount(0);
    else await expect(patchesButton(page)).toHaveText(new RegExp(`^${tiles.length} patch`));
}

interface Asked { url: string; path: string; body: { field?: string; filters?: unknown; include_fields?: string[]; include_3d?: boolean; sample_pct?: number; polygon?: unknown; cuts?: unknown[]; patches?: Array<{ sample_id: number; field_name: string }> } }
// Every request the page posts about the maps.
function asking(page: Page): Asked[] {
    const asked: Asked[] = [];
    page.on('request', request => {
        const url = new URL(request.url());
        if (request.method() === 'POST' && url.pathname.includes('/embeddings/')) {
            asked.push({ url: request.url(), path: url.pathname.split('/embeddings/')[1], body: request.postDataJSON() });
        }
    });
    return asked;
}
const QUERY = /\/embeddings\/query(\?|$)/;
const tileKey = (patch: { sample_id: number; field_name: string }) => keyOf(samples.indexOf(patch.sample_id), TILES.indexOf(patch.field_name.slice(SCALE.length + 1)));

// The scale's answer with only the points of `kept` in it, said to be a sample: the compact form cut down, everything
// else the server's own.
async function sampled(page: Page, kept: Point[]) {
    const wanted = new Set(kept.map(key));
    await page.route(QUERY, async route => {
        if (route.request().postDataJSON().field !== SCALE) return route.continue();
        const answer = await route.fetch();
        expect(answer.headers()['content-type'], 'the scale is answered in the compact form').toContain('application/octet-stream');
        const body = await answer.body();
        const headerLength = body.readUInt32LE(0);
        const header = JSON.parse(body.subarray(4, 4 + headerLength).toString());
        const columns = body.subarray(4 + headerLength);
        const tileColumn = header.fields.indexOf('tile');
        const rows = Array.from({ length: header.count }, (_, row) => row).filter(row => {
            const tile: string = header.tiles[columns.readUInt32LE((tileColumn * header.count + row) * 4)];
            return wanted.has(keyOf(samples.indexOf(columns.readInt32LE(row * 4)), TILES.indexOf(tile.slice(SCALE.length + 1))));
        });
        const cut = Buffer.alloc(header.fields.length * rows.length * 4);
        for (let column = 0; column < header.fields.length; column++) {
            rows.forEach((row, at) => columns.copy(cut, (column * rows.length + at) * 4, (column * header.count + row) * 4, (column * header.count + row + 1) * 4));
        }
        let described = JSON.stringify({ ...header, count: rows.length, sampled: true });
        described += ' '.repeat((4 - Buffer.byteLength(described) % 4) % 4);
        const length = Buffer.alloc(4);
        length.writeUInt32LE(Buffer.byteLength(described));
        await route.fulfill({ response: answer, body: Buffer.concat([length, Buffer.from(described), cut]) });
    });
}
const openSampled = (page: Page) => openMap(page, { query: `?q=${encodeURIComponent('batch = "first"')}`, count: `${DRAWN.length} / ${FILTERED.length} points` });

// ---- reading the points ----

// Rules 1 and 1a (and 4: the 3D view is not switched off for what a field's name holds). The server's list of map
// fields is its own here: it offers the whole-image field whose name holds _patch_.
test('a patch scale is asked in the compact form, a whole-image field whose name holds _patch_ as a whole-image field', async ({ page }) => {
    const asked = asking(page);
    const canvas = await openMap(page);
    const queries = (field: string) => asked.filter(one => one.path === 'query' && one.body.field === field).map(one => new URL(one.url).searchParams);
    expect(queries(SCALE).map(params => [params.get('format'), params.get('tile_column')])).toContainEqual(['bin', 'true']);
    expect(queries(SCALE).every(params => params.get('tile_column') === 'true')).toBe(true);

    await fieldSelect(page).selectOption(NAMED);
    await expect(pointCount(page)).toHaveText('5 points', { timeout: 30_000 });
    expect(queries(NAMED).length).toBeGreaterThan(0);
    expect(queries(NAMED).every(params => params.get('format') === 'bin' && !params.has('tile_column'))).toBe(true);
    await expect(colourSelect(page).locator('option[value="patch_position"]')).toHaveCount(0);
    await page.getByTestId('embeddings-view-3d').click();
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
});

// ---- the 3D view ----

// Rules 4 and 6.
test('the 3D view of a patch map draws every tile with a 3D place where its camera has it, and turns, zooms and moves', async ({ page }) => {
    const asked = asking(page);
    const canvas = await openMap(page);
    await expectPlain(page, canvas, () => screen2(page, canvas, POINTS));
    await expect(page.getByTestId('embeddings-view-3d')).toBeEnabled();
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    await expect(pointCount(page)).toHaveText(`${PLACED.length} points`);
    await expect(page.getByTestId('embeddings-3d-missing')).toHaveText(`${POINTS.length - PLACED.length} not in the 3D layout`);
    await expectPlain(page, canvas, () => view.screen(PLACED));
    // The same points are asked for, now with their places.
    const queries = asked.filter(one => one.path === 'query' && one.body.field === SCALE);
    const flat = queries.find(one => !one.body.include_3d)!, deep = queries.find(one => one.body.include_3d)!;
    expect({ ...deep.body, include_3d: undefined }).toEqual({ ...flat.body, include_3d: undefined });
    expect(new URL(deep.url).searchParams.get('tile_column')).toBe('true');

    // Turned around what is under the middle of the canvas.
    const { width, height } = view.size();
    const box = (await canvas.boundingBox())!;
    const start = [Math.round(box.x + width / 2), Math.round(box.y + height / 2)];
    const [sx, sy] = [start[0] - box.x, start[1] - box.y];
    const framed = (axis: 0 | 1 | 2) => new Float32Array(PLACED.map(point => (point.space![axis] - view.frame.middle[axis]) * view.frame.scale));
    const places = { xs: framed(0), ys: framed(1), zs: framed(2) };
    const depth = depthUnder(cameraMatrix(view.camera(), width, height), places, sceneFrame(width, height), sx, sy, width, height);
    const pivot = placeAt(view.camera(), sx, sy, depth ?? view.camera().distance, width, height);
    const seen = seenFrom(view.camera(), pivot);
    await page.mouse.move(start[0], start[1]);
    await page.mouse.down();
    await page.mouse.move(start[0] + 60, start[1] + 30, { steps: 6 });
    await page.mouse.up();
    view.move(turnedAround(view.camera(), pivot, seen, 60, 30));
    await expectPlain(page, canvas, () => view.screen(PLACED));

    // Moved with the right button, then zoomed out about a point of the layout.
    await page.mouse.move(start[0], start[1]);
    await page.mouse.down({ button: 'right' });
    await page.mouse.move(start[0] + 20, start[1] - 40, { steps: 4 });
    await page.mouse.up({ button: 'right' });
    view.move(moved(view.camera(), 20, -40, height));
    await expectPlain(page, canvas, () => view.screen(PLACED));
    const over = view.screen([PLACED[0]])[0];
    const onPage = [Math.round(box.x + over[0]), Math.round(box.y + over[1])];
    const [overX, overY] = [onPage[0] - box.x, onPage[1] - box.y];
    const at = depthUnder(cameraMatrix(view.camera(), width, height), places, sceneFrame(width, height), overX, overY, width, height);
    expect(at).not.toBeNull();
    const anchor = placeAt(view.camera(), overX, overY, at!, width, height);
    await page.mouse.move(onPage[0], onPage[1]);
    await page.mouse.wheel(0, 200);
    view.move(zoomedToward(view.camera(), anchor, Math.exp(200 * 0.0012), height));
    await expectPlain(page, canvas, () => view.screen(PLACED));

    await page.getByTestId('embeddings-view-2d').click();
    await expect(canvas).toHaveAttribute('data-view', '2d', { timeout: 15_000 });
    await expect(pointCount(page)).toHaveText(`${POINTS.length} points`);
    await expect(page.getByTestId('embeddings-3d-missing')).toHaveCount(0);
    await expectPlain(page, canvas, () => screen2(page, canvas, POINTS));
});

// ---- colour by ----

const POSITION_LEGEND = TILES.map((tile, t) => [tile, `rgb(${rgbOf(PALETTE[t]).join(', ')})`]);
const BATCH_LEGEND = ['first', 'new'].map((batch, i) => [batch, `rgb(${rgbOf(PALETTE[i]).join(', ')})`]);
// The legend's entries and their colours; then it is hidden, as it lies over a corner of the canvas.
async function expectLegend(page: Page, wanted: string[][]) {
    const entries = panel(page).locator('div.rounded-full + span[title]');
    await expect.poll(() => entries.evaluateAll(spans => spans.map(span => [span.textContent, getComputedStyle(span.previousElementSibling!).backgroundColor]))).toEqual(wanted);
    await entries.first().evaluate(span => { (span.closest('.absolute') as HTMLElement).style.visibility = 'hidden'; });
}
async function expectColoured(page: Page, canvas: Locator, places: () => Promise<number[][]> | number[][], points: Point[], colourOf: (point: Point) => number[]) {
    await expect.poll(async () => {
        const blocks = await scatterColours(page, canvas, await places());
        return points.filter((point, i) => !blocks[i].some(colour => shadeOf(colour, colourOf(point)))).map(key);
    }).toEqual([]);
}
const positionColour = (point: Point) => rgbOf(PALETTE[point.t]);
const batchColour = (point: Point) => rgbOf(PALETTE[point.s < 3 ? 0 : 1]);

// Rule 3.
test('a patch map in the compact form is coloured by tile position and by a field, in 2D and in 3D', async ({ page }) => {
    const asked = asking(page);
    const canvas = await openMap(page);
    await colourSelect(page).selectOption('patch_position');
    await expectLegend(page, POSITION_LEGEND);
    await expectColoured(page, canvas, () => screen2(page, canvas, POINTS), POINTS, positionColour);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    await expectColoured(page, canvas, () => view.screen(PLACED), PLACED, positionColour);

    await colourSelect(page).selectOption('batch');
    await expectLegend(page, BATCH_LEGEND);
    await view.settle();
    await expectColoured(page, canvas, () => view.screen(PLACED), PLACED, batchColour);
    await page.getByTestId('embeddings-view-2d').click();
    await expect(canvas).toHaveAttribute('data-view', '2d', { timeout: 15_000 });
    await expectColoured(page, canvas, () => screen2(page, canvas, POINTS), POINTS, batchColour);
    const values = asked.filter(one => one.path === 'query' && one.body.include_fields?.[0] === 'batch');
    expect(values.length).toBeGreaterThan(0);
    expect(values.every(one => new URL(one.url).searchParams.get('tile_column') === 'true')).toBe(true);
});

// The legend lies over a corner of the map. It folds down to its heading, which names the field, and the points
// keep their colours; the choice is kept, so nobody folds it again for each field, each view or each visit.
test('the legend folds down to its heading and opens again: the points stay coloured, and the choice is kept', async ({ page }) => {
    const canvas = await openMap(page);
    await colourSelect(page).selectOption('batch');
    const legend = page.getByTestId('embeddings-legend');
    const toggle = page.getByTestId('embeddings-legend-toggle');
    const entries = legend.locator('div.rounded-full + span[title]');
    await expect(entries).toHaveText(['first', 'new']);
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    await expect(toggle).toContainText('batch');

    // Folded, with the keyboard: the heading stays, the entries go.
    await toggle.focus();
    await page.keyboard.press('Enter');
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await expect(toggle).toContainText('batch');
    await expect(entries).toHaveCount(0);
    // The points are coloured as before (the folded box is hidden for the look: it still lies over a corner).
    await legend.evaluate(box => { (box as HTMLElement).style.visibility = 'hidden'; });
    await expectColoured(page, canvas, () => screen2(page, canvas, POINTS), POINTS, batchColour);

    // It stays folded for another field and in the 3D view,
    await colourSelect(page).selectOption('patch_position');
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await expect(toggle).toContainText('patch_position');
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await expectColoured(page, canvas, () => view.screen(PLACED), PLACED, positionColour);
    // and when the page is loaded again (a load starts on the dataset's first field: the scale is chosen anew).
    await openMap(page);
    await colourSelect(page).selectOption('batch');
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await expect(toggle).toContainText('batch');
    await expect(entries).toHaveCount(0);

    // Opened again with a click: the entries are back.
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    await expect(entries).toHaveText(['first', 'new']);
});

// Rules 2 and 3 (and 7, 8 on a JSON answer).
test('a patch map answered in JSON has the same points, tiles, places and legend', async ({ page }) => {
    await page.route(QUERY, async route => {
        if (route.request().postDataJSON().field !== SCALE) return route.continue();
        const url = new URL(route.request().url());
        url.searchParams.delete('tile_column');
        const response = await route.fetch({ url: url.toString() });
        expect(response.headers()['content-type']).toContain('application/json');
        await route.fulfill({ response });
    });
    const canvas = await openMap(page);
    await colourSelect(page).selectOption('patch_position');
    await expectLegend(page, POSITION_LEGEND);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    await expect(pointCount(page)).toHaveText(`${PLACED.length} points`);
    await expectColoured(page, canvas, () => view.screen(PLACED), PLACED, positionColour);
    await colourSelect(page).selectOption('');
    const cut = await view.lasso(PLACED, 0, 8);
    await expectTiles(page, insideAll([cut], PLACED));
});

// Rule 5.
test('a patch scale with no 3D layout says so, with the SDK call for the scale and no button to make one', async ({ page }) => {
    const canvas = await openMap(page, { field: FLAT_SCALE, count: '5 points' });
    const choose3d = page.getByTestId('embeddings-view-3d');
    await expect(choose3d).toBeEnabled();
    await expect(choose3d).not.toHaveAttribute('title', /patch scale/i);
    await choose3d.click();
    const none = page.getByTestId('embeddings-3d-none');
    await expect(none).toContainText('has no 3D layout');
    await expect(none).toContainText(`compute_visualization(field_name="${FLAT_SCALE}", dims=3)`);
    await expect(page.getByTestId('embeddings-make-3d')).toHaveCount(0);
    await expect(canvas).toHaveAttribute('data-view', '2d');
});

// ---- selecting ----

// Rules 14 and 8.
test('a lasso on the 2D patch map selects the tiles inside it and hands the grid those patches', async ({ page }) => {
    const asked = asking(page);
    const canvas = await openMap(page);
    await lasso2(page, canvas, POINTS, 0, 1.5);
    const inside = POINTS.filter(point => point.flat[0] < 1.5);
    await expectTiles(page, inside);
    await expect(selectedText(page)).toHaveText(`${samplesOf(inside)} selected`);
    await expectMarks(page, canvas, () => screen2(page, canvas, POINTS), POINTS, inside);
    expect(asked.some(one => one.path === 'select-region' || one.path === 'lookup')).toBe(false);
});

// Rules 7 and 8.
test('lassos on the 3D view of a patch map select tiles, each one narrowing to the tiles inside all of them', async ({ page }) => {
    const canvas = await openMap(page);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    const first = await view.lasso(PLACED, 0, 8);
    const afterFirst = insideAll([first], PLACED);
    expect(afterFirst.length).toBe(8);
    await expectTiles(page, afterFirst);
    await expect(selectedText(page)).toHaveText(`${samplesOf(afterFirst)} selected`);
    await expect(pointCount(page)).toHaveText(`${PLACED.length} points`);
    await view.settle();
    await expectMarks(page, canvas, () => view.screen(PLACED), PLACED, afterFirst);

    const second = await view.lasso(PLACED, 1, 8);
    const afterSecond = insideAll([first, second], PLACED);
    // Sample 1 has a tile in each lasso alone, and one only in both: narrowed by tile, not by sample.
    expect(insideAll([second], PLACED).some(point => point.s === 1 && !afterFirst.includes(point))).toBe(true);
    expect(afterSecond.length).toBeGreaterThan(0);
    expect(afterSecond.length).toBeLessThan(afterFirst.length);
    await expectTiles(page, afterSecond);
    await expect(selectedText(page)).toHaveText(`${samplesOf(afterSecond)} selected · 2 lassos`);
    await view.settle();
    await expectMarks(page, canvas, () => view.screen(PLACED), PLACED, afterSecond);
});

// As on a whole-image map (embeddings-3d.spec.ts): a lasso that takes nothing is not a cut that stays.
test('a lasso on the 3D view of a patch map that takes no tile ends the selection, its lassos and its tiles', async ({ page }) => {
    const canvas = await openMap(page);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    const chip = page.getByTestId('embeddings-selected-count');
    // A lasso in a corner of the canvas, where no tile is drawn.
    const lassoBesideTheCloud = async () => {
        await view.settle();
        expect(view.screen(PLACED).every(([x, y]) => x > 48 || y > 48), 'a tile is drawn in the corner').toBe(true);
        await drawLasso(page, canvas, [4, 4, 36, 36]);
    };

    // As the first lasso: nothing is selected, and the next lasso is not cut by it.
    await lassoBesideTheCloud();
    await expect(chip).toHaveCount(0);
    const first = await view.lasso(PLACED, 0, 8);
    const afterFirst = insideAll([first], PLACED);
    expect(afterFirst.length).toBe(8);
    await expectTiles(page, afterFirst);
    await expect(selectedText(page)).toHaveText(`${samplesOf(afterFirst)} selected`);
    // After one that selected: no tile is inside both, so the selection ends: in the grid, and in the map's marks.
    await lassoBesideTheCloud();
    await expect(chip).toHaveCount(0);
    await expectTiles(page, []);
    await view.settle();
    await expectPlain(page, canvas, () => view.screen(PLACED));
    // And both lassos went with it: the next one takes the tiles of its own outline.
    const next = await view.lasso(PLACED, 1, 8);
    const afterNext = insideAll([next], PLACED);
    expect(afterNext.length).toBe(8);
    await expectTiles(page, afterNext);
    await expect(selectedText(page)).toHaveText(`${samplesOf(afterNext)} selected`);
});

// The default layout with a Sparse Sample panel beside it, a way to replace the page's selection from outside the map.
const WITH_SPARSE = {
    id: 'root', type: 'group', direction: 'horizontal', children: [
        { id: 'center', type: 'leaf', data: { panelType: 'grid' }, size: 40 },
        { id: 'right', type: 'leaf', data: { panelType: 'embeddings' }, size: 40 },
        { id: 'sparse', type: 'leaf', data: { panelType: 'sparse-sample' }, size: 20 },
    ],
};
// Its server is played by the test: it "samples" every sample of the dataset.
async function withSparsePanel(page: Page) {
    await page.addInitScript(layout => localStorage.setItem('fridge-panel-layout-v2', layout), JSON.stringify(WITH_SPARSE));
    await page.route('**/sparse-sample/available-fields', route => route.fulfill({ json: [{ name: WHOLE, type: 'embedding', description: 'vectors' }] }));
    await page.route('**/sparse-sample', route => route.fulfill({ json: { sample_ids: samples, count: 5, candidate_count: 5, elapsed_seconds: 0 } }));
    return async () => {
        const sparse = page.getByTestId('panel-sparse-sample');
        const run = sparse.getByRole('button', { name: 'Sample', exact: true });
        if (await run.isDisabled()) await sparse.getByRole('button', { name: new RegExp(WHOLE) }).click();
        await run.click();
        await expect(selectedText(page)).toHaveText('5 selected');
    };
}

const ENDS: Array<[string, (page: Page, canvas: Locator, replace: () => Promise<void>) => Promise<void>]> = [
    ['Shift+Click on the 3D view', (page, canvas) => shiftClick(page, canvas)],
    ['the region\'s chip removed', page => page.getByTestId('draft-chip').filter({ hasText: /Embeddings/ }).getByTitle('Clear this').click()],
    ['the panel\'s selection cleared', page => page.getByTestId('embeddings-selected-count').click()],
    ['Clear Draft', page => page.getByRole('button', { name: 'Clear Draft' }).click()],
    ['another panel\'s selection', (_page, _canvas, replace) => replace()],
];
// Rule 7a.
for (const [name, end] of ENDS) {
    test(`${name} ends the selected tiles with the region: in the grid, and in the panel's own marks`, async ({ page }) => {
        const replace = await withSparsePanel(page);
        const canvas = await openMap(page);
        await page.getByTestId('embeddings-view-3d').click();
        const view = await view3(page, canvas);
        const cut = await view.lasso(PLACED, 0, 8);
        await expectTiles(page, insideAll([cut], PLACED));
        await view.settle();
        await end(page, canvas, replace);
        await expectTiles(page, []);
        // Another panel then selects every sample: every tile of them is drawn as selected, none held back by the
        // marks of the tiles selected before.
        if (name !== 'another panel\'s selection') {
            await view.settle();
            await expectPlain(page, canvas, () => view.screen(PLACED));
            await replace();
        }
        await view.settle();
        await expectMarks(page, canvas, () => view.screen(PLACED), PLACED, PLACED);
    });
}

// Rule 7a.
test('another field chosen ends the selected tiles: none in the grid, and none left marked on the map', async ({ page }) => {
    const canvas = await openMap(page);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas);
    const cut = await view.lasso(PLACED, 0, 8);
    const inside = insideAll([cut], PLACED);
    await expectTiles(page, inside);
    await fieldSelect(page).selectOption(WHOLE);
    await expectTiles(page, []);
    await fieldSelect(page).selectOption(SCALE);
    await page.getByTestId('embeddings-view-2d').click();
    await expect(canvas).toHaveAttribute('data-view', '2d', { timeout: 15_000 });
    await expect(pointCount(page)).toHaveText(`${POINTS.length} points`);
    // Whether the samples stay selected is not said. If they do, all of their tiles are marked, not the lassoed ones.
    if (await page.getByTestId('embeddings-selected-count').count()) {
        const chosen = new Set(inside.map(point => point.s));
        await expectMarks(page, canvas, () => screen2(page, canvas, POINTS), POINTS, POINTS.filter(point => chosen.has(point.s)));
    } else {
        await expectPlain(page, canvas, () => screen2(page, canvas, POINTS));
    }
    // And the lasso went with them: the next one takes the tiles of its own outline, not narrowed by the one before.
    await page.getByTestId('embeddings-view-3d').click();
    const again = await view3(page, canvas);
    const next = await again.lasso(PLACED, 1, 8);
    const alone = insideAll([next], PLACED);
    expect(insideAll([cut, next], PLACED).length).toBeLessThan(alone.length);
    await expectTiles(page, alone);
    await expect(selectedText(page)).toHaveText(`${samplesOf(alone)} selected`);
});

// ---- a sampled patch map ----

// Rules 9, 10 and 14.
test('on a sampled patch map the tiles a 2D lasso takes beyond the drawn ones are looked up and drawn in 3D', async ({ page }) => {
    await sampled(page, DRAWN);
    const asked = asking(page);
    const canvas = await openSampled(page);
    const inside = FILTERED.filter(point => point.flat[0] < 1.5);
    const beyond = inside.filter(point => !DRAWN.includes(point));
    expect(beyond.some(point => point.s === 2)).toBe(true);
    await lasso2(page, canvas, DRAWN, 0, 1.5);
    await expectTiles(page, inside);
    await expect(selectedText(page)).toHaveText(`${samplesOf(inside.filter(point => DRAWN.includes(point)))} selected`);

    // Sample 2, of which no tile is drawn, highlighted from the grid: nothing is asked of /lookup with the scale's name.
    const checkbox = page.locator(`[data-testid="grid-cell"][data-sample-id="${samples[2]}"]`).getByTestId('cell-checkbox');
    await checkbox.click();
    await checkbox.click();

    const before = asked.length;
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas, DRAWN);
    const lookedUp = () => asked.slice(before).filter(one => one.path === 'lookup-patches' && one.body.include_3d).flatMap(one => one.body.patches!.map(tileKey));
    await expect.poll(() => beyond.filter(point => !lookedUp().includes(key(point))).map(key)).toEqual([]);
    await view.settle();
    await expectMarks(page, canvas, () => view.screen([...DRAWN, ...beyond]), [...DRAWN, ...beyond], inside);
    await expect(page.getByTestId('embeddings-3d-missing')).toHaveCount(0);
    expect(asked.filter(one => one.path === 'lookup' && one.body.field === SCALE)).toEqual([]);
});

// Rules 9, 9a, 10 and 8.
test('on a sampled patch map a 3D lasso is the region at once, and the server gives every tile inside it', async ({ page }) => {
    await sampled(page, DRAWN);
    const asked = asking(page);
    const canvas = await openSampled(page);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas, DRAWN);
    const regions = () => asked.filter(one => one.path === 'select-region');

    const first = await view.lasso(FILTERED, 0, 6);
    const afterFirst = insideAll([first], FILTERED);
    const beyond = afterFirst.filter(point => !DRAWN.includes(point));
    expect(beyond.length).toBeGreaterThan(0);
    await expectTiles(page, afterFirst);
    await expect(selectedText(page)).toHaveText(`${samplesOf(afterFirst.filter(point => DRAWN.includes(point)))} selected`);
    await expect(page.getByTestId('draft-filters').getByText('Embeddings 3D region')).toBeVisible();
    expect(regions()).toHaveLength(1);
    const read = asked.filter(one => one.path === 'query' && one.body.field === SCALE).at(-1)!;
    expect(regions()[0].body.field).toBe(SCALE);
    expect(regions()[0].body.cuts).toHaveLength(1);
    expect(regions()[0].body.polygon).toBeUndefined();
    expect(read.body.filters).toBeTruthy();
    expect(regions()[0].body.filters).toEqual(read.body.filters);
    // The looked-up tiles are on the 3D view with the drawn ones.
    await view.settle();
    await expectMarks(page, canvas, () => view.screen([...DRAWN, ...beyond]), [...DRAWN, ...beyond], afterFirst);

    // The answer handed the page tiles only: a second lasso still narrows the first.
    const second = await view.lasso(FILTERED, 1, 8);
    const afterSecond = insideAll([first, second], FILTERED);
    expect(afterSecond.some(point => !DRAWN.includes(point))).toBe(true);
    expect(afterSecond.length).toBeLessThan(afterFirst.length);
    await expectTiles(page, afterSecond);
    await expect(selectedText(page)).toHaveText(`${samplesOf(afterSecond)} selected · 2 lassos`);
    expect(regions().at(-1)!.body.cuts).toHaveLength(2);

    // Applied, the region is the filter, on the scale, with its cuts and the 3D layout's id.
    const layout3 = (await apiFetch(cookie, `/datasets/${mapId}`)).map_layouts3[SCALE];
    const filtered = page.waitForRequest(request => request.method() === 'POST' && (request.postData() ?? '').includes('embedding_region_3d'));
    await page.getByTestId('apply-filters').click();
    const sent = (await filtered).postData()!;
    expect(sent).toContain(`"field":"${SCALE}"`);
    expect(sent).toContain(layout3);
    await expect(page.getByTestId('query-stage-chip').filter({ hasText: 'Embeddings 3D region' })).toContainText(`${SCALE} map · 2 lassos`);
    await expectTotal(page, samplesOf(afterSecond));
});

// Rule 10: the looked-up tiles are held with the layout they were read on.
test('on a new layout of the map the tiles beyond the drawn ones are looked up again', async ({ page }) => {
    await sampled(page, DRAWN);
    const asked = asking(page);
    const canvas = await openSampled(page);
    const beyond = FILTERED.filter(point => point.flat[0] < 1.5 && !DRAWN.includes(point));
    const notAsked = (from: number) => {
        const lookedUp = asked.slice(from).filter(one => one.path === 'lookup-patches').flatMap(one => one.body.patches!.map(tileKey));
        return beyond.filter(point => !lookedUp.includes(key(point))).map(key);
    };
    await lasso2(page, canvas, DRAWN, 0, 1.5);
    await expect.poll(() => notAsked(0)).toEqual([]);
    // A point of the scale moved and moved back: the places are as they were, the layout is a new one. The map is read
    // again when it is coloured by a field, and that answer names the new layout.
    const moved = POINTS.find(point => point.s === 4 && point.t === 0)!;
    for (const x of [moved.flat[0] + 0.25, moved.flat[0]]) {
        await post(`/datasets/${mapId}/embeddings/coordinates?field_name=${SCALE}_${TILES[0]}`, [{ sample_id: samples[4], x, y: moved.flat[1] }]);
    }
    const before = asked.length;
    await colourSelect(page).selectOption('batch');
    await expect.poll(() => notAsked(before)).toEqual([]);
});

// The first answer of /select-region is held until it is let go; the ones after it pass.
async function holdFirstRegion(page: Page) {
    let release = () => {};
    const let_go = new Promise<void>(resolve => { release = resolve; });
    let count = 0;
    await page.route('**/embeddings/select-region', async route => {
        if (count++ > 0) return route.continue();
        const response = await route.fetch();
        await let_go;
        // The page may have given the request up meanwhile.
        await route.fulfill({ response }).catch(() => undefined);
    });
    const request = page.waitForRequest('**/embeddings/select-region');
    return async () => {
        release();
        const response = await (await request).response();
        await response?.finished();
        await page.waitForTimeout(1_000);  // long enough for a late answer to show, were it taken
    };
}

// Rule 9a.
test('a late answer for the first 3D lasso does not widen the second one\'s tiles', async ({ page }) => {
    await sampled(page, DRAWN);
    const letGo = await holdFirstRegion(page);
    const canvas = await openSampled(page);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas, DRAWN);
    const first = await view.lasso(FILTERED, 0, 6);
    await expect(selectedText(page)).toHaveText(/selected/);
    const second = await view.lasso(FILTERED, 1, 8);
    const both = insideAll([first, second], FILTERED);
    expect(both.length).toBeLessThan(insideAll([first], FILTERED).length);
    await expectTiles(page, both);
    await letGo();
    await expectTiles(page, both);
});

// Rule 9a.
test('a late answer for the first 2D lasso does not put its tiles back over the second one\'s', async ({ page }) => {
    await sampled(page, DRAWN);
    const letGo = await holdFirstRegion(page);
    const canvas = await openSampled(page);
    await lasso2(page, canvas, DRAWN, 0, 1.5);
    await page.waitForTimeout(200);
    await lasso2(page, canvas, DRAWN, 1, 1.5);
    const second = FILTERED.filter(point => point.flat[1] < 1.5);
    await expectTiles(page, second);
    await letGo();
    await expectTiles(page, second);
});

// Rule 9a. The tiles are asked for once: what changes the field or the filters the points are read with gives the
// request up, and does not send it again for a map it was not drawn on (the page's samples are still the lasso's
// then, so only what the points were read with tells).
for (const [name, change] of [
    ['Shift+Click', (page: Page, canvas: Locator) => shiftClick(page, canvas)],
    ['another field', async (page: Page) => { await fieldSelect(page).selectOption(WHOLE); }],
    ['another filter', async (page: Page) => {
        await page.getByTestId('query-stage-chip').filter({ hasText: 'batch' }).getByRole('button').click();
        await expect(page.getByTestId('query-stage-chip')).toHaveCount(0);
    }],
] as const) {
    test(`a region answer that comes after ${name} is dropped`, async ({ page }) => {
        await sampled(page, DRAWN);
        const letGo = await holdFirstRegion(page);
        const asked = asking(page);
        const canvas = await openSampled(page);
        await page.getByTestId('embeddings-view-3d').click();
        const view = await view3(page, canvas, DRAWN);
        await view.lasso(FILTERED, 0, 6);
        await expect(selectedText(page)).toHaveText(/selected/);
        await change(page, canvas);
        await letGo();
        await expectTiles(page, []);
        expect(asked.filter(one => one.path === 'select-region')).toHaveLength(1);
    });
}

// Rule 9a, and the grid's own "clear patches": the rest of a lasso's tiles do not put back patches cleared meanwhile.
test('a region answer that comes after the grid\'s patches were cleared does not put them back', async ({ page }) => {
    await sampled(page, DRAWN);
    const letGo = await holdFirstRegion(page);
    const canvas = await openSampled(page);
    await page.getByTestId('embeddings-view-3d').click();
    const view = await view3(page, canvas, DRAWN);
    await view.lasso(FILTERED, 0, 6);
    await expect(patchesButton(page)).toBeVisible();  // the drawn tiles inside, handed over at once
    await patchesButton(page).click();
    await expectTiles(page, []);
    await letGo();
    await expectTiles(page, []);
});

// ---- looking the tiles up in pieces ----

// 40,000 tiles: some 2 MB if asked for at once.
const MANY = Array.from({ length: 40_000 }, (_, i) => ({ sample_id: 10_000_000 + Math.floor(i / 4), field_name: `${SCALE}_${TILES[i % 4]}` }));
// A lasso on the sampled map, to which the test answers MANY as the tiles inside.
async function lassoOfMany(page: Page) {
    await sampled(page, DRAWN);
    await page.route('**/embeddings/select-region', route => route.fulfill({ json: { token: null, total: 10_000, patches: MANY } }));
    const canvas = await openSampled(page);
    await lasso2(page, canvas, DRAWN, 0, 1.5);
    return canvas;
}

// Rule 10a.
test('more tiles than one request holds are looked up in pieces, one after another', async ({ page }) => {
    const bytes: number[] = [];
    const asked = new Set<string>();
    let now = 0, most = 0;
    await page.route('**/embeddings/lookup-patches', async route => {
        most = Math.max(most, ++now);
        bytes.push(Buffer.byteLength(route.request().postData()!));
        for (const patch of route.request().postDataJSON().patches) asked.add(`${patch.sample_id}_${patch.field_name}`);
        await new Promise(resolve => setTimeout(resolve, 200));
        now--;
        await route.fulfill({ json: { points: [] } }).catch(() => undefined);
    });
    await lassoOfMany(page);
    await expect.poll(() => MANY.filter(patch => !asked.has(`${patch.sample_id}_${patch.field_name}`)).length, { timeout: 30_000 }).toBe(0);
    expect(bytes.length).toBeGreaterThan(1);
    expect(Math.max(...bytes)).toBeLessThan(900_000);
    // One after another; a run given up for a newer set of tiles may still have one on its way.
    expect(most).toBeLessThanOrEqual(2);
});

// Rule 10a.
test('a look-up of tiles that fails is said', async ({ page }) => {
    await page.route('**/embeddings/lookup-patches', route => route.fulfill({ status: 500, json: { detail: 'e2e: no look-up today' } }));
    await lassoOfMany(page);
    await expect(page.getByTestId('embeddings-lookup-failed')).toBeVisible();
});

// Rule 10a.
test('the look-up stops when the tiles are no longer wanted', async ({ page }) => {
    let release = () => {};
    const let_go = new Promise<void>(resolve => { release = resolve; });
    let requests = 0;
    await page.route('**/embeddings/lookup-patches', async route => {
        requests++;
        await let_go;
        await route.fulfill({ json: { points: [] } }).catch(() => undefined);
    });
    const canvas = await lassoOfMany(page);
    await expect.poll(() => requests).toBeGreaterThan(0);
    await shiftClick(page, canvas);
    await expectTiles(page, []);
    const sent = requests;
    release();
    await page.waitForTimeout(2_000);
    expect(requests).toBe(sent);
});

// ---- the region's chip ----

// Rule 11.
for (const [name, field, layout, words] of [
    ['warns when the scale\'s 3D layout was made again', SCALE, '11111111-2222-3333-4444-555555555555', STALE_LASSO_WARNING],
    ['warns when the scale has no 3D layout', FLAT_SCALE, '11111111-2222-3333-4444-555555555555', NO_3D_LAYOUT_WARNING],
    ['does not warn on the scale\'s 3D layout as it is', SCALE, 'current', null],
] as const) {
    test(`a region chip on a patch scale ${name}`, async ({ page }) => {
        const layout3 = layout === 'current' ? (await apiFetch(cookie, `/datasets/${mapId}`)).map_layouts3[SCALE] : layout;
        const region = {
            field, operator: 'embedding_region_3d', layout3_id: layout3,
            value: [{ matrix: [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], polygon: [[-1, -1], [1, -1], [1, 1], [-1, 1]] }],
        };
        await page.goto('/');
        await page.evaluate(({ storage, stage }) => localStorage.setItem(storage, JSON.stringify({
            viewStages: [stage], filterMode: 'simple', simpleFilters: {}, advancedFilters: { logic: 'AND', filters: [] },
            brushedIds: [], selectedIds: [], currentPolygon: null, selectionSource: 'Embeddings',
        })), { storage: `fridge-filters-${mapId}`, stage: { type: 'filter', description: 'Embeddings 3D Region', filter: region } });
        await page.goto(`/datasets/${mapId}`);
        const chip = page.getByTestId('query-stage-chip');
        await expect(chip).toContainText(`Embeddings 3D region · ${field} map`, { timeout: 30_000 });
        await expect(page.getByTestId('total-samples')).toBeVisible();
        if (words) {
            await expect(chip).toHaveAttribute('data-stale-lasso', 'true');
            await expect(chip.locator(`[title="${words}"]`)).toHaveCount(1);
        } else {
            await expect(chip).not.toHaveAttribute('data-stale-lasso', 'true');
        }
    });
}

// ---- the first row ----

// The page's layout gives a panel no less than 10% of its group (panel-layout.tsx): in one row of panels, 160 px of a
// 1600 px page. 30% is the default layout's third, about 475 px.
for (const share of [10, 30]) {
    // Rule 12.
    test(`every control of the panel's first row can be reached with the panel at ${share}% of the page`, async ({ page }) => {
        const layout = {
            id: 'root', type: 'group', direction: 'horizontal', children: [
                { id: 'left', type: 'leaf', data: { panelType: 'filters' }, size: 20 },
                { id: 'center', type: 'leaf', data: { panelType: 'grid' }, size: 80 - share },
                { id: 'right', type: 'leaf', data: { panelType: 'embeddings' }, size: share },
            ],
        };
        await page.addInitScript(stored => localStorage.setItem('fridge-panel-layout-v2', stored), JSON.stringify(layout));
        await page.goto(`/datasets/${mapId}`);
        await fieldSelect(page).selectOption(SCALE);
        await expect(pointCount(page)).toHaveText('20 points', { timeout: 30_000 });
        await expect(colourSelect(page).locator(`option[value="${LONG}"]`)).toHaveCount(1);
        const outer = (await panel(page).boundingBox())!;
        expect(outer.width).toBeLessThan(1600 * share / 100 + 20);
        const sample = panel(page).getByRole('button', { name: /^Sample:/ });
        const reset = panel(page).getByTitle('Reset Zoom');
        for (const [name, control] of Object.entries({ field: fieldSelect(page), colour: colourSelect(page), sample, reset })) {
            await expect(control, name).toBeVisible();
            // Inside the panel and on top at its middle, without scrolling anything.
            await expect.poll(() => control.evaluate(element => {
                const box = element.getBoundingClientRect();
                const within = element.closest('[data-testid="panel-embeddings"]')!.getBoundingClientRect();
                const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
                return box.width >= 14 && box.left >= within.left - 0.5 && box.right <= within.right + 0.5 && !!top && element.contains(top);
            }), `${name} is cut off or covered`).toBe(true);
        }
        await reset.click();
        await sample.click();
        await expect(panel(page).locator('option[value="100"]')).toHaveCount(1);
    });
}
