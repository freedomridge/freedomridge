import { test, expect, type Locator, type Page } from '@playwright/test';
import { AUTH_STATE, expectTotal } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { scatterColours } from './scatter-picture';
import {
    cameraForSize, cameraMatrix, depthUnder, insideCuts, placeAt, regionCut, sceneFrame, seenFrom, toScreen, turnedAround, wholeCamera,
    zoomedToward,
    type RegionCut, type ScatterCamera,
} from '../lib/scatter-camera';

// The embeddings panel's 3D view: the map's second layout, the same points in three dimensions, drawn through a
// camera. What is read is the picture itself: each point must be on the canvas where the camera's arithmetic
// (lib/scatter-camera.ts) says it is, before and after the pointer turns and zooms the view.
//
// --enable-unsafe-swiftshader lets a machine with no graphics card (a CI runner) draw WebGL in software.
test.use({ storageState: AUTH_STATE, launchOptions: { args: ['--enable-unsafe-swiftshader'] } });

const FIELD = 'e2e_space';
const BACKDROP = [24, 24, 27];
const POINT = [59, 130, 246];  // the panel's default colour, #3b82f6
// The 2D map: its four corners, its middle and three more, in sample order.
const FLAT = [[0, 0], [10, 0], [0, 10], [10, 10], [5, 5], [2, 7], [7, 2], [3, 3]];
// The 3D layout of the first six: corners of a cube of side 10 and its middle. The last two have no place in it.
const SPACE = [[0, 0, 0], [10, 0, 0], [0, 10, 0], [0, 0, 10], [10, 10, 10], [5, 5, 5]];
// The same places as the panel frames them: each axis from -0.5 to 0.5.
const FRAMED = {
    xs: new Float32Array(SPACE.map(place => place[0] / 10 - 0.5)),
    ys: new Float32Array(SPACE.map(place => place[1] / 10 - 0.5)),
    zs: new Float32Array(SPACE.map(place => place[2] / 10 - 0.5)),
};
// How far the layout's farthest point is from its middle, in the frame's units: a corner of the cube.
const REACH = Math.sqrt(0.75);
let cookie = '';
let spaceId = 0;  // a map with a 3D layout
let flatId = 0;   // a map without
let flatSamples: number[] = [];
let lostId = 0;   // a map whose 3D layout lost every place: its field's vectors were replaced

async function makeMap(name: string): Promise<{ id: number; samples: number[] }> {
    const id = (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `${name}-${Date.now()}` }) })).id;
    // These maps have a 3D layout beside their 2D one, or are offered one: the dataset's layouts setting is "2D and
    // 3D". A new dataset starts "2D only", where the 3D view offers no fit (embeddings-layouts-setting.spec.ts).
    await apiFetch(cookie, `/datasets/${id}`, { method: 'PATCH', body: JSON.stringify({ map_dims: 'both' }) });
    // The last two samples, the ones the 3D layouts here leave out, are a batch of their own for a filter to find.
    const samples = FLAT.map((_, i) => ({
        filepath: `s3://${name}/s${i}.jpg`,
        metadata: { batch: i < SPACE.length ? 'first' : 'new' },
        embeddings: { [FIELD]: Array.from({ length: 4 }, (_, d) => Math.sin(i + d)) },
    }));
    const { ids } = await apiFetch(cookie, `/datasets/${id}/samples`, { method: 'POST', body: JSON.stringify({ samples }) });
    const coordinates = (ids as number[]).map((sampleId, i) => ({ sample_id: sampleId, x: FLAT[i][0], y: FLAT[i][1] }));
    await apiFetch(cookie, `/datasets/${id}/embeddings/coordinates?field_name=${FIELD}`, { method: 'POST', body: JSON.stringify(coordinates) });
    await apiFetch(cookie, `/datasets/${id}/embeddings/recompute-viz-rank?field_name=${FIELD}&full=true`, { method: 'POST' });
    return { id, samples: ids as number[] };
}

const places3 = (samples: number[]) => SPACE.map(([x3, y3, z3], i) => ({ sample_id: samples[i], x3, y3, z3 }));

test.beforeAll(async () => {
    cookie = await adminLogin();
    const space = await makeMap('e2e-3d-space');
    spaceId = space.id;
    const answer = await apiFetch(cookie, `/datasets/${spaceId}/embeddings/coordinates3?field_name=${FIELD}`, {
        method: 'POST', body: JSON.stringify(places3(space.samples)),
    });
    expect(answer.updated).toBe(6);
    const flat = await makeMap('e2e-3d-flat');
    flatId = flat.id;
    flatSamples = flat.samples;

    // A 3D layout, then every vector of the field replaced: each point is taken off the map (its 3D place with it)
    // and the map is laid out again in 2D. The map still carries the 3D layout's id, and no point has a place in it.
    const lost = await makeMap('e2e-3d-lost');
    lostId = lost.id;
    await apiFetch(cookie, `/datasets/${lostId}/embeddings/coordinates3?field_name=${FIELD}`, {
        method: 'POST', body: JSON.stringify(places3(lost.samples)),
    });
    await apiFetch(cookie, `/datasets/${lostId}/embeddings`, {
        method: 'POST',
        body: JSON.stringify(lost.samples.map((sampleId, i) => ({
            sample_id: sampleId, field_name: FIELD, vector: Array.from({ length: 4 }, (_, d) => Math.cos(i + d)),
        }))),
    });
    await apiFetch(cookie, `/datasets/${lostId}/embeddings/coordinates?field_name=${FIELD}`, {
        method: 'POST', body: JSON.stringify(lost.samples.map((sampleId, i) => ({ sample_id: sampleId, x: FLAT[i][0], y: FLAT[i][1] }))),
    });
    await apiFetch(cookie, `/datasets/${lostId}/embeddings/recompute-viz-rank?field_name=${FIELD}&full=true`, { method: 'POST' });
});

test.afterAll(async () => {
    for (const id of [spaceId, flatId, lostId]) if (id) await deleteDatasetAndWait(cookie, id, 120_000);
});

// None of these tests is about jobs. The dataset's jobs bar appears above the panels when the page next asks for the
// dataset's active jobs (every 5 s) and takes its height from the canvas. In the middle of a lasso that left a test
// reckoning with a size the page no longer had: a new dataset's background job was still waiting, on a loaded
// machine. So the page is told of no job waiting or running, whatever the server has; the rest of the answer (what
// the fields are made of, the last statistics run) is the server's own.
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
// jobs asked for every five seconds, the map read once more) has nobody left to answer it: the handler's own work on
// the answer would fail the test after its end ("apiResponse.json: Response has been disposed"). So the routes are
// taken off first, as in embeddings-patch-3d.spec.ts.
test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

const near = (colour: number[], wanted: number[]) => colour.every((channel, i) => Math.abs(channel - wanted[i]) <= 3);
// A plain point in the 3D view: the panel's blue, dimmed by its depth to no less than a third of itself.
const blue = (colour: number[]) => {
    const share = colour[2] / POINT[2];
    return share >= 0.3 && share <= 1.02 && Math.abs(colour[0] - POINT[0] * share) <= 4 && Math.abs(colour[1] - POINT[1] * share) <= 4;
};
const size = async (canvas: Locator) => {
    const box = (await canvas.boundingBox())!;
    return { width: box.width, height: box.height };
};
type Box = { x: number; y: number; width: number; height: number };
const sameBox = (a: Box, b: Box) => a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;
// The canvas's place and size once they have stopped changing: the page around the canvas is laid out again when a
// selection is shown or cleared, and a size read too early is not the one the next lasso is drawn on.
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
// A lasso around a box of the canvas (canvas px: left, top, right, bottom), with Shift held; the outline it makes.
// The canvas must still be where and as large as it was when the outline was begun: the page takes the selection
// with the size it has when the mouse is let go, and a count reckoned for another size says nothing about the page.
// It is looked at before the mouse is let go: the page then shows the selection and is laid out again for it, which
// may rightly change the canvas, and that is what stillBox waits for.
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
// Where the camera puts each point of the 3D layout on a canvas of this size.
function drawnAt(camera: ScatterCamera, width: number, height: number): number[][] {
    const matrix = cameraMatrix(camera, width, height), frame = sceneFrame(width, height);
    return SPACE.map((_, i) => toScreen(
        [frame.x + FRAMED.xs[i] * frame.size, frame.y + FRAMED.ys[i] * frame.size, FRAMED.zs[i] * frame.size], matrix, width, height,
    ).slice(0, 2));
}
// What the picture shows at each of the camera's places for the points, and at a place away from all of them.
async function picture(page: Page, canvas: Locator, camera: ScatterCamera) {
    const { width, height } = await size(canvas);
    const points = drawnAt(camera, width, height);
    const away = [[5, 5], [width - 5, 5], [5, height - 5], [width - 5, height - 5]]
        .find(corner => points.every(point => Math.hypot(point[0] - corner[0], point[1] - corner[1]) > 20))!;
    const blocks = await scatterColours(page, canvas, [...points, away]);
    return {
        points: blocks.slice(0, points.length).map(block => block.some(blue) || JSON.stringify(block)),
        away: blocks[points.length].every(colour => near(colour, BACKDROP)) || JSON.stringify(blocks[points.length]),
    };
}
const ALL_DRAWN = { points: SPACE.map(() => true), away: true };

test('the 3D view draws each point where its camera has it, leaves out the points with no 3D place and says so', async ({ page }) => {
    const asked: Array<{ include_3d?: boolean }> = [];
    page.on('request', request => {
        if (request.method() === 'POST' && /\/embeddings\/query/.test(request.url())) asked.push(request.postDataJSON());
    });
    await page.goto(`/datasets/${spaceId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    const count = page.getByTestId('embeddings-point-count');
    await expect(count).toHaveText(/^8 points/, { timeout: 30_000 });
    await expect(canvas).toHaveAttribute('data-drawing', 'webgl');
    await expect(canvas).toHaveAttribute('data-view', '2d');
    await expect(page.getByTestId('embeddings-view-2d')).toHaveAttribute('aria-pressed', 'true');
    // The 2D map as it always was: a point at its top-left corner. The points were not asked with 3D places.
    await expect.poll(async () => (await scatterColours(page, canvas, [[20, 20]]))[0].some(colour => near(colour, POINT))).toBe(true);
    expect(asked.some(body => body.include_3d)).toBe(false);

    await page.getByTestId('embeddings-view-3d').click();
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    await expect(page.getByTestId('embeddings-view-3d')).toHaveAttribute('aria-pressed', 'true');
    expect(asked.some(body => body.include_3d)).toBe(true);
    // Six of the eight points have a place in the 3D layout: those are drawn and counted, and the others are named.
    await expect(count).toHaveText(/^6 points/);
    await expect(page.getByTestId('embeddings-3d-missing')).toHaveText('2 not in the 3D layout');
    await expect(page.getByTestId('embeddings-hint')).toContainText('Drag to turn');

    // The first look: the whole layout, each point where the camera's arithmetic has it.
    let { width, height } = await size(canvas);
    let camera = wholeCamera(width, height, REACH);
    await expect.poll(() => picture(page, canvas, camera)).toEqual(ALL_DRAWN);

    // The panel made lower: the layout is still whole on the canvas, each point where the camera has it for the new
    // size (left as it was, the camera would look past a layout that is now elsewhere and smaller).
    const area = canvas.locator('xpath=..');
    const lower = Math.round(height * 0.6);
    await area.evaluate((element, pixels) => {
        element.style.flex = 'none';
        element.style.height = `${pixels}px`;
    }, lower);
    await expect.poll(async () => (await size(canvas)).height).toBe(lower);
    const before3d = { width, height };
    ({ width, height } = await size(canvas));
    camera = cameraForSize(camera, before3d.width, before3d.height, width, height);
    await expect.poll(() => picture(page, canvas, camera)).toEqual(ALL_DRAWN);

    // Dragged from the middle of the canvas, where the layout's middle point is: the view turns around that point.
    // The pointer is put on whole pixels of the page, so the camera's arithmetic here is given what the panel is given.
    const box = (await canvas.boundingBox())!;
    const onPage = (x: number, y: number) => [Math.round(box.x + x), Math.round(box.y + y)];
    const start = onPage(width / 2, height / 2);
    const middle = [start[0] - box.x, start[1] - box.y];
    const frame = sceneFrame(width, height);
    const depth = depthUnder(cameraMatrix(camera, width, height), FRAMED, frame, middle[0], middle[1], width, height);
    expect(depth).not.toBeNull();
    const pivot = placeAt(camera, middle[0], middle[1], depth!, width, height);
    const seen = seenFrom(camera, pivot);
    const before = drawnAt(camera, width, height);
    await page.mouse.move(start[0], start[1]);
    await page.mouse.down();
    await page.mouse.move(start[0] + 90, start[1] + 40, { steps: 6 });
    await page.mouse.up();
    camera = turnedAround(camera, pivot, seen, 90, 40);
    await expect.poll(() => picture(page, canvas, camera)).toEqual(ALL_DRAWN);
    const after = drawnAt(camera, width, height);
    // The middle point stayed under the pointer, and a corner went somewhere else.
    expect(Math.hypot(after[5][0] - before[5][0], after[5][1] - before[5][1])).toBeLessThan(1);
    expect(Math.hypot(after[1][0] - before[1][0], after[1][1] - before[1][1])).toBeGreaterThan(20);

    // The wheel zooms in on the point under the pointer: it stays there, and the others move away from it.
    const over = onPage(after[4][0], after[4][1]);
    const [overX, overY] = [over[0] - box.x, over[1] - box.y];
    const anchorDepth = depthUnder(cameraMatrix(camera, width, height), FRAMED, frame, overX, overY, width, height);
    expect(anchorDepth).not.toBeNull();
    const anchor = placeAt(camera, overX, overY, anchorDepth!, width, height);
    await page.mouse.move(over[0], over[1]);
    await page.mouse.wheel(0, -300);
    camera = zoomedToward(camera, anchor, Math.exp(-300 * 0.0012), height);
    const zoomed = drawnAt(camera, width, height);
    expect(Math.hypot(zoomed[4][0] - after[4][0], zoomed[4][1] - after[4][1])).toBeLessThan(1);
    await expect.poll(async () => (await scatterColours(page, canvas, [zoomed[4]]))[0].some(blue)).toBe(true);
    await expect.poll(async () => {
        const on = zoomed.map(([x, y]) => x > 2 && y > 2 && x < width - 2 && y < height - 2);
        const blocks = await scatterColours(page, canvas, zoomed.filter((_, i) => on[i]));
        return blocks.every(block => block.some(blue)) || JSON.stringify(blocks);
    }).toBe(true);

    // Back to the map: every point again, where the 2D view had it.
    await page.getByTestId('embeddings-view-2d').click();
    await expect(canvas).toHaveAttribute('data-view', '2d', { timeout: 15_000 });
    await expect(count).toHaveText(/^8 points/);
    await expect(page.getByTestId('embeddings-3d-missing')).toHaveCount(0);
    await expect(page.getByTestId('embeddings-hint')).toContainText('Shift+Drag to lasso');
    ({ width, height } = await size(canvas));
    await expect.poll(async () => {
        const [topLeft, bottomRight] = await scatterColours(page, canvas, [[20, 20], [width - 20, height - 20]]);
        return topLeft.some(colour => near(colour, POINT)) && bottomRight.some(colour => near(colour, POINT));
    }).toBe(true);
});

test('a map with no 3D layout says so in the 3D view, and "Make 3D layout" asks the server for one', async ({ page }) => {
    await page.goto(`/datasets/${flatId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/, { timeout: 30_000 });
    await page.getByTestId('embeddings-view-3d').click();
    const none = page.getByTestId('embeddings-3d-none');
    await expect(none).toContainText('has no 3D layout yet');
    await expect(none).toContainText(`compute_visualization(field_name="${FIELD}", dims=3)`);
    // The map stays flat beneath the note.
    await expect(canvas).toHaveAttribute('data-view', '2d');

    // A map too large for the server to fit: what the server says is shown as it says it.
    const refusal = 'This map is too large to fit here. Use the SDK compute_visualization(field_name, dims=3).';
    await page.route('**/embeddings/reduce', route => route.fulfill({ status: 413, json: { detail: refusal } }), { times: 1 });
    await page.getByTestId('embeddings-make-3d').click();
    await expect(page.getByTestId('embeddings-make-3d-error')).toContainText(refusal);
    await expect(none).toBeVisible();

    // The server fits one (here: the places are stored as an upload of them is, in the server's place): the panel asks
    // for three dimensions, reads the map again and goes to the 3D view.
    const bodies: Array<{ field_name?: string; dims?: number }> = [];
    await page.route('**/embeddings/reduce', async route => {
        bodies.push(route.request().postDataJSON());
        await apiFetch(cookie, `/datasets/${flatId}/embeddings/coordinates3?field_name=${FIELD}`, {
            method: 'POST', body: JSON.stringify(places3(flatSamples)),
        });
        await route.fulfill({ json: { dims: 3, total_embeddings: 8, reduced: 6, not_on_map: 0 } });
    });
    // The page asks the dataset again too: its answer names each map's 3D layout (map_layouts3), which the chip of a
    // region drawn on the 3D view is compared with. Kept from before, it would say this map has no 3D layout. The
    // answer waited for is one that names the new layout: one asked for another reason meanwhile may come too early.
    const namesTheLayout = page.waitForResponse(async response => {
        if (response.request().method() !== 'GET' || !new URL(response.url()).pathname.endsWith(`/datasets/${flatId}`)) return false;
        const answer = await response.json().catch(() => null);
        return !!answer?.map_layouts3?.[FIELD];
    }, { timeout: 15_000 });
    await page.getByTestId('embeddings-make-3d').click();
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    expect(bodies).toEqual([{ field_name: FIELD, dims: 3 }]);
    await namesTheLayout;
    await expect(none).toHaveCount(0);
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^6 points/);
    const { width, height } = await size(canvas);
    await expect.poll(() => picture(page, canvas, wholeCamera(width, height, REACH))).toEqual(ALL_DRAWN);
});

// A region is drawn on a map's 3D layout. On a map that has none (a mirror's map, which does not carry its primary's
// 3D layout, or a map whose field was deleted) no point has a 3D place, so the region takes no samples: its chip says
// that, and not that the map was laid out again. Put in place as the app keeps an applied stage.
test('a region of a 3D layout on a map that has none says it takes no samples, on its chip and in a toast', async ({ page }) => {
    const { id } = await makeMap('e2e-3d-plain');
    try {
        const region = {
            field: FIELD, operator: 'embedding_region_3d', layout3_id: '11111111-2222-3333-4444-555555555555',
            value: [{ matrix: [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1], polygon: [[-1, -1], [1, -1], [1, 1], [-1, 1]] }],
        };
        await page.goto('/');
        await page.evaluate(({ key, stage }) => localStorage.setItem(key, JSON.stringify({
            viewStages: [stage], filterMode: 'simple', simpleFilters: {}, advancedFilters: { logic: 'AND', filters: [] },
            brushedIds: [], selectedIds: [], currentPolygon: null, selectionSource: 'Embeddings',
        })), { key: `fridge-filters-${id}`, stage: { type: 'filter', description: 'Embeddings 3D Region', filter: region } });
        await page.goto(`/datasets/${id}`);
        const chip = page.getByTestId('query-stage-chip');
        const words = 'This map has no 3D layout here, so this selection takes no samples. Remove it, or draw it again once the map has one.';
        await expect(chip).toHaveAttribute('data-stale-lasso', 'true', { timeout: 30_000 });
        await expect(chip).toContainText(`Embeddings 3D region · ${FIELD} map`);
        await expect(chip.locator(`[title="${words}"]`)).toHaveCount(1);
        await expect(page.getByText(`A lasso on the ${FIELD} map: ${words}`)).toBeVisible();
        await expectTotal(page, 0);
    } finally {
        await deleteDatasetAndWait(cookie, id, 120_000);
    }
});

test('without WebGL2 the 3D view cannot be chosen, and the switch says why', async ({ page }) => {
    await page.addInitScript(() => {
        const getContext = HTMLCanvasElement.prototype.getContext;
        HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, kind: string, ...rest: unknown[]) {
            return kind === 'webgl2' ? null : (getContext as (...given: unknown[]) => unknown).call(this, kind, ...rest);
        } as typeof getContext;
    });
    await page.goto(`/datasets/${spaceId}`);
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/, { timeout: 30_000 });
    await expect(page.getByTestId('embeddings-canvas')).toHaveAttribute('data-drawing', 'canvas2d');
    const choose3d = page.getByTestId('embeddings-view-3d');
    await expect(choose3d).toBeDisabled();
    await expect(choose3d).toHaveAttribute('title', /needs WebGL2/);
    await expect(page.getByTestId('embeddings-view-2d')).toHaveAttribute('aria-pressed', 'true');
});

test('a map whose 3D layout lost every place says it has none, and offers to make one', async ({ page }) => {
    await page.goto(`/datasets/${lostId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/, { timeout: 30_000 });
    await page.getByTestId('embeddings-view-3d').click();
    // Not an empty 3D view that says "0 points": the note, over the flat map, with the way to make the layout again.
    // The map still names a 3D layout, so what is said is what is known: no point shown has a place in it.
    await expect(page.getByTestId('embeddings-3d-none')).toContainText('None of the points shown has a place in the 3D layout');
    await expect(page.getByTestId('embeddings-make-3d')).toBeEnabled();
    await expect(page.getByTestId('embeddings-make-3d')).toHaveText('Make the 3D layout again');
    await expect(canvas).toHaveAttribute('data-view', '2d');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/);
    await expect(page.getByTestId('embeddings-3d-missing')).toHaveCount(0);
});

test('a filter that shows only points with no 3D place says that, and not that the map has no 3D layout', async ({ page }) => {
    // The map has a 3D layout: six of its eight points have a place. The filter shows the other two.
    await page.goto(`/datasets/${spaceId}?q=${encodeURIComponent('batch = "new"')}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^2 points/, { timeout: 30_000 });
    await page.getByTestId('embeddings-view-3d').click();
    const note = page.getByTestId('embeddings-3d-none');
    await expect(note).toContainText('None of the points shown has a place in the 3D layout');
    await expect(note).not.toContainText('has no 3D layout yet');
    // The way to place them is the layout made again, for every point: said so, not offered as a first layout.
    await expect(page.getByTestId('embeddings-make-3d')).toHaveText('Make the 3D layout again');
    await expect(canvas).toHaveAttribute('data-view', '2d');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^2 points/);
});

test('lassos on the 3D view: each narrows the selection to what is inside all of them, and Shift+Click clears it', async ({ page }) => {
    await page.goto(`/datasets/${spaceId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/, { timeout: 30_000 });
    await page.getByTestId('embeddings-view-3d').click();
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    await expect(page.getByTestId('embeddings-hint')).toContainText('Shift+Drag to lasso, again to narrow');
    let { width, height } = await stillBox(page, canvas);
    let camera = wholeCamera(width, height, REACH);
    // The layout as it is stored, for the cuts: each axis from 0 to 10, framed about 5 to a tenth.
    const STORED = { middle: [5, 5, 5], scale: 1 / 10 };
    const selected = page.getByTestId('embeddings-selected-text');

    // A lasso around everything left of `split` (canvas px), top to bottom, with Shift held; the outline it makes.
    const lassoLeftOf = (split: number) => drawLasso(page, canvas, [2, 2, split, height - 2]);
    // Where to split so that the lasso takes `keep` of the points in `among`, well clear of every point.
    const splitFor = (among: number[], keep: number) => {
        const xs = among.map(i => drawnAt(camera, width, height)[i][0]).sort((a, b) => a - b);
        expect(xs[keep] - xs[keep - 1]).toBeGreaterThan(16);
        return (xs[keep - 1] + xs[keep]) / 2;
    };
    const inside = (cuts: RegionCut[]) => SPACE.map((_, i) => i).filter(i => insideCuts(cuts, SPACE[i][0], SPACE[i][1], SPACE[i][2]));
    // The page around the canvas changes when a selection is shown, and the canvas with it: the camera follows.
    const settled = async () => {
        const now = await stillBox(page, canvas);
        camera = cameraForSize(camera, width, height, now.width, now.height);
        ({ width, height } = now);
    };

    // The first lasso: the three points drawn farthest left, whatever their depth.
    const all = SPACE.map((_, i) => i);
    const first = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoLeftOf(splitFor(all, 3)))!;
    const afterFirst = inside([first]);
    expect(afterFirst).toHaveLength(3);
    await expect(selected).toHaveText('3 selected');
    await settled();

    // The view turned, and a second lasso from that side around two of the three: only what both took stays.
    const box = (await canvas.boundingBox())!;
    const start = [Math.round(box.x + width / 2), Math.round(box.y + height / 2)];
    const depth = depthUnder(cameraMatrix(camera, width, height), FRAMED, sceneFrame(width, height), start[0] - box.x, start[1] - box.y, width, height);
    const pivot = placeAt(camera, start[0] - box.x, start[1] - box.y, depth ?? camera.distance, width, height);
    const seen = seenFrom(camera, pivot);
    await page.mouse.move(start[0], start[1]);
    await page.mouse.down();
    await page.mouse.move(start[0] + 150, start[1] + 30, { steps: 6 });
    await page.mouse.up();
    camera = turnedAround(camera, pivot, seen, 150, 30);
    await expect(selected).toHaveText('3 selected');  // turning the view selects nothing
    const second = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoLeftOf(splitFor(afterFirst, 2)))!;
    const afterSecond = inside([first, second]);
    expect(afterSecond.length).toBeGreaterThan(0);
    expect(afterSecond.length).toBeLessThan(3);
    expect(afterSecond.every(i => afterFirst.includes(i))).toBe(true);
    await expect(selected).toHaveText(`${afterSecond.length} selected · 2 lassos`);

    // Shift+Click clears the selection and its lassos; the next lasso starts anew.
    await settled();
    const again = (await canvas.boundingBox())!;
    await page.keyboard.down('Shift');
    await page.mouse.click(Math.round(again.x + width / 2), Math.round(again.y + 10));
    await page.keyboard.up('Shift');
    await expect(page.getByTestId('embeddings-selected-count')).toHaveCount(0);
    await settled();
    const fresh = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoLeftOf(splitFor(all, 4)))!;
    await expect(selected).toHaveText(`${inside([fresh]).length} selected`);
    expect(inside([fresh])).toHaveLength(4);
});

// A lasso that takes none of the points is not a cut that stays. Kept, it would cut every later lasso down to nothing
// as well, and with nothing selected no chip says that a lasso is in force.
test('a lasso on the 3D view that takes no point ends the selection and its lassos: the next one begins anew', async ({ page }) => {
    await page.goto(`/datasets/${spaceId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^8 points/, { timeout: 30_000 });
    await page.getByTestId('embeddings-view-3d').click();
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    let { width, height } = await stillBox(page, canvas);
    let camera = wholeCamera(width, height, REACH);
    const selected = page.getByTestId('embeddings-selected-text');
    const chip = page.getByTestId('embeddings-selected-count');
    const settled = async () => {
        const now = await stillBox(page, canvas);
        camera = cameraForSize(camera, width, height, now.width, now.height);
        ({ width, height } = now);
    };
    // A lasso, top to bottom, around the points drawn farthest left: as many as the first of `wanted` that has a
    // clear gap after it. Answers how many.
    const lassoLeftmost = async (wanted: number[]) => {
        await settled();
        const xs = drawnAt(camera, width, height).map(point => point[0]).sort((a, b) => a - b);
        const keep = wanted.find(count => xs[count] - xs[count - 1] > 16);
        expect(keep, 'no gap between the points wide enough for the lasso').toBeDefined();
        await drawLasso(page, canvas, [2, 2, (xs[keep! - 1] + xs[keep!]) / 2, height - 2]);
        return keep!;
    };
    // A lasso in a corner of the canvas, where no point is drawn.
    const lassoBesideTheCloud = async () => {
        await settled();
        expect(drawnAt(camera, width, height).every(([x, y]) => x > 48 || y > 48), 'a point is drawn in the corner').toBe(true);
        await drawLasso(page, canvas, [4, 4, 36, 36]);
    };

    // As the first lasso: nothing is selected, and the next lasso is not cut by it.
    await lassoBesideTheCloud();
    await expect(chip).toHaveCount(0);
    const first = await lassoLeftmost([3, 2, 4]);
    await expect(selected).toHaveText(`${first} selected`);
    // After one that selected: no point is inside both, so the selection ends, and both lassos with it.
    await lassoBesideTheCloud();
    await expect(chip).toHaveCount(0);
    const next = await lassoLeftmost([4, 5, 2, 6, 3].filter(count => count !== first));
    await expect(selected).toHaveText(`${next} selected`);
});

// On a sampled map the page draws some of the points and the lassos are applied by the server to all of them. The
// server samples a map of more than 100,000 points, so here the page is given a sampled answer of a small one: of the
// map's 300 points it gets the eight corners of the layout's cube (which set the frame) and a third of the rest, with
// the header's `sampled` set. Everything else is the real thing: the cuts the page makes, the filter it sends, and
// the server's test of all 300 stored places.
test('on a sampled map two lassos are applied to every point of the map, and a click that slips makes no lasso', async ({ page }) => {
    const CLOUD: number[][] = [
        ...[0, 1, 2, 3, 4, 5, 6, 7].map(corner => [corner & 1 ? 10 : 0, corner & 2 ? 10 : 0, corner & 4 ? 10 : 0]),
        ...Array.from({ length: 292 }, (_, i) => [1 + (i * 37 % 81) / 10, 1 + (i * 53 % 79) / 9.875, 1 + (i * 71 % 83) / 10.375]),
    ];
    const drawn = (i: number) => i < 8 || i % 3 === 0;
    const id = (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-3d-cloud-${Date.now()}` }) })).id;
    try {
        const { ids } = await apiFetch(cookie, `/datasets/${id}/samples`, {
            method: 'POST',
            body: JSON.stringify({ samples: CLOUD.map((_, i) => ({
                filepath: `s3://e2e-3d-cloud/s${i}.jpg`, embeddings: { [FIELD]: Array.from({ length: 4 }, (_, d) => Math.sin(i + d)) },
            })) }),
        });
        const samples = ids as number[];
        await apiFetch(cookie, `/datasets/${id}/embeddings/coordinates?field_name=${FIELD}`, {
            method: 'POST', body: JSON.stringify(samples.map((sampleId, i) => ({ sample_id: sampleId, x: i % 20, y: Math.floor(i / 20) }))),
        });
        await apiFetch(cookie, `/datasets/${id}/embeddings/recompute-viz-rank?field_name=${FIELD}&full=true`, { method: 'POST' });
        await apiFetch(cookie, `/datasets/${id}/embeddings/coordinates3?field_name=${FIELD}`, {
            method: 'POST', body: JSON.stringify(samples.map((sampleId, i) => ({ sample_id: sampleId, x3: CLOUD[i][0], y3: CLOUD[i][1], z3: CLOUD[i][2] }))),
        });
        const kept = new Set(samples.filter((_, i) => drawn(i)));

        // The map's answer with only the kept points in it, said to be a sample.
        await page.route('**/embeddings/query?format=bin', async route => {
            const answer = await route.fetch();
            const body = await answer.body();
            const headerLength = body.readUInt32LE(0);
            const header = JSON.parse(body.subarray(4, 4 + headerLength).toString());
            expect(header.fields).not.toContain('value');
            const columns = body.subarray(4 + headerLength);
            const rows = Array.from({ length: header.count }, (_, row) => row).filter(row => kept.has(columns.readInt32LE(row * 4)));
            const sampled = Buffer.alloc(header.fields.length * rows.length * 4);
            for (let column = 0; column < header.fields.length; column++) {
                rows.forEach((row, at) => columns.copy(sampled, (column * rows.length + at) * 4, (column * header.count + row) * 4, (column * header.count + row + 1) * 4));
            }
            let described = JSON.stringify({ ...header, count: rows.length, sampled: true });
            described += ' '.repeat((4 - Buffer.byteLength(described) % 4) % 4);
            const length = Buffer.alloc(4);
            length.writeUInt32LE(Buffer.byteLength(described));
            await route.fulfill({ response: answer, body: Buffer.concat([length, Buffer.from(described), sampled]) });
        });
        const failures: string[] = [];
        page.on('response', response => { if (response.status() >= 500) failures.push(`${response.status()} ${response.url()}`); });

        await page.goto(`/datasets/${id}`);
        const canvas = page.getByTestId('embeddings-canvas');
        await expect(page.getByTestId('embeddings-point-count')).toHaveText(`${kept.size} / 300 points`, { timeout: 30_000 });
        await page.getByTestId('embeddings-view-3d').click();
        await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
        let { width, height } = await stillBox(page, canvas);
        let camera = wholeCamera(width, height, REACH);
        const STORED = { middle: [5, 5, 5], scale: 1 / 10 };
        const selected = page.getByTestId('embeddings-selected-text');
        const draft = page.getByTestId('draft-filters');

        // Where the camera draws every point of the map, the ones the page was not given too.
        const screen = () => {
            const matrix = cameraMatrix(camera, width, height), frame = sceneFrame(width, height);
            return CLOUD.map(place => toScreen(
                [frame.x + (place[0] / 10 - 0.5) * frame.size, frame.y + (place[1] / 10 - 0.5) * frame.size, (place[2] / 10 - 0.5) * frame.size],
                matrix, width, height,
            ));
        };
        // A place for a lasso's edge near `wanted` with no point of the map within 3 px of it, along x or along y.
        const clear = (axis: 0 | 1, wanted: number) => {
            const taken = screen().map(point => point[axis]);
            for (let step = 0; step < 200; step++) {
                for (const at of [wanted + step, wanted - step]) if (taken.every(value => Math.abs(value - at) > 3)) return Math.round(at);
            }
            throw new Error('no clear place for the lasso');
        };
        // A lasso around a box of the canvas (px), with Shift held; the outline it makes.
        const lassoBox = (left: number, top: number, right: number, bottom: number) => drawLasso(page, canvas, [left, top, right, bottom]);
        const settled = async () => {
            const now = await stillBox(page, canvas);
            camera = cameraForSize(camera, width, height, now.width, now.height);
            ({ width, height } = now);
        };
        const inside = (cuts: RegionCut[], among: (i: number) => boolean) =>
            CLOUD.filter((place, i) => among(i) && insideCuts(cuts, place[0], place[1], place[2])).length;

        // The first lasso: the left part of the view. The panel counts the points it drew; the page's chip for what
        // is not yet applied names the selection as the applied filter will be named.
        const first = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoBox(2, 2, clear(0, width * 0.55), height - 2))!;
        await expect(selected).toHaveText(`${inside([first], drawn)} selected`);
        await expect(draft.getByText('Embeddings 3D region')).toBeVisible();
        await settled();

        // A Shift+Click that slips by a pixel and comes back is a click: it clears, and asks the server for nothing
        // it would refuse.
        const box = (await canvas.boundingBox())!;
        const spot = [Math.round(box.x + width / 2), Math.round(box.y + 10)];
        await page.keyboard.down('Shift');
        await page.mouse.move(spot[0], spot[1]);
        await page.mouse.down();
        await page.mouse.move(spot[0] + 1, spot[1]);
        await page.mouse.move(spot[0], spot[1]);
        await page.mouse.up();
        await page.keyboard.up('Shift');
        await expect(page.getByTestId('embeddings-selected-count')).toHaveCount(0);
        await expect(draft).toHaveCount(0);
        await settled();

        // A lasso that takes none of the points the page drew is still the region on a sampled map: it may hold
        // points the page was not given, as this one does, and only the server can say. Its chip says it is there.
        const lone = (() => {
            const at = screen();
            for (let i = 8; i < CLOUD.length; i++) {
                const [x, y] = at[i];
                if (drawn(i) || x < 12 || y < 12 || x > width - 12 || y > height - 12) continue;
                if (at.every((other, j) => !drawn(j) || Math.abs(other[0] - x) > 9 || Math.abs(other[1] - y) > 9)) return [x - 6, y - 6, x + 6, y + 6];
            }
            throw new Error('no point of the map stands clear of the drawn ones');
        })();
        const alone = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoBox(lone[0], lone[1], lone[2], lone[3]))!;
        expect(inside([alone], drawn)).toBe(0);
        expect(inside([alone], () => true)).toBeGreaterThan(0);
        await expect(page.getByTestId('embeddings-selected-count')).toHaveCount(0);
        await expect(draft.getByText('Embeddings 3D region')).toBeVisible();
        await settled();
        const cleared = (await canvas.boundingBox())!;
        await page.keyboard.down('Shift');
        await page.mouse.click(Math.round(cleared.x + width / 2), Math.round(cleared.y + 10));
        await page.keyboard.up('Shift');
        await expect(draft).toHaveCount(0);
        await settled();

        // Two lassos again: the left part, then of that the upper part.
        const left = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoBox(2, 2, clear(0, width * 0.55), height - 2))!;
        await expect(selected).toHaveText(`${inside([left], drawn)} selected`);
        await settled();
        const upper = regionCut(camera, width, height, sceneFrame(width, height), STORED, await lassoBox(2, 2, width - 2, clear(1, height * 0.55)))!;
        const cuts = [left, upper];
        await expect(selected).toHaveText(`${inside(cuts, drawn)} selected · 2 lassos`);

        // Applied, the region is the filter: the server takes every point of the map inside both lassos, more than
        // the page drew.
        const all = inside(cuts, () => true);
        expect(all).toBeGreaterThan(inside(cuts, drawn));
        expect(all).toBeLessThan(inside([left], () => true));
        await page.getByTestId('apply-filters').click();
        await expect(page.getByTestId('query-stage-chip')).toContainText(`Embeddings 3D region · ${FIELD} map · 2 lassos`);
        await expectTotal(page, all);
        expect(failures).toEqual([]);
    } finally {
        await deleteDatasetAndWait(cookie, id, 120_000);
    }
});
