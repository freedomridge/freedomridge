import { test, expect, type Locator, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { scatterColours } from './scatter-picture';
import {
    cameraForSize, cameraMatrix, depthUnder, placeAt, sceneFrame, seenFrom, toScreen, turnedAround, wholeCamera, zoomedToward,
    type ScatterCamera,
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
    await page.getByTestId('embeddings-make-3d').click();
    await expect(canvas).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    expect(bodies).toEqual([{ field_name: FIELD, dims: 3 }]);
    await expect(none).toHaveCount(0);
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^6 points/);
    const { width, height } = await size(canvas);
    await expect.poll(() => picture(page, canvas, wholeCamera(width, height, REACH))).toEqual(ALL_DRAWN);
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
