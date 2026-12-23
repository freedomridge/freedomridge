import { test, expect, type Locator } from '@playwright/test';
import { AUTH_STATE } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { scatterColours } from './scatter-picture';

// The embeddings scatter draws its points with WebGL2 (lib/scatter-gl.ts) and keeps its Canvas 2D drawing for a browser
// that gives no WebGL2 context. Both must put the same marks in the same places, so every test here runs twice: once as
// the browser is, and once with WebGL2 refused. What is read is the picture itself, from a screenshot of the canvas.
//
// --enable-unsafe-swiftshader lets a machine with no graphics card (a CI runner) draw WebGL in software. Without it
// Chromium gives such a machine no WebGL at all, and the first run would only repeat the second.
test.use({ storageState: AUTH_STATE, launchOptions: { args: ['--enable-unsafe-swiftshader'] } });

const FIELD = 'e2e_drawing';
const BACKDROP = [24, 24, 27];
const POINT = [59, 130, 246];  // the panel's default colour, #3b82f6
// A point outside a selection: its colour at 15% over the backdrop.
const DIMMED = POINT.map((channel, i) => Math.round(0.15 * channel + 0.85 * BACKDROP[i]));
// Coloured by a field, a point takes its value's place in the panel's palette, the values in order: 'alpha', 'beta'.
const KIND = 'e2e_kind';
const ALPHA = [230, 25, 75];   // #e6194b
const BETA = [60, 180, 75];    // #3cb44b
let cookie = '';
let dsId = 0;

test.beforeAll(async () => {
    cookie = await adminLogin();
    dsId = (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name: `e2e-drawing-${Date.now()}` }) })).id;
    const samples = Array.from({ length: 5 }, (_, i) => ({
        filepath: `s3://e2e-drawing/s${i}.jpg`,
        metadata: { [KIND]: i < 2 ? 'alpha' : 'beta' },
        embeddings: { [FIELD]: Array.from({ length: 4 }, (_, d) => Math.sin(i + d)) },
    }));
    const { ids } = await apiFetch(cookie, `/datasets/${dsId}/samples`, { method: 'POST', body: JSON.stringify({ samples }) });
    // The four corners of the map and its middle, in sample order: the grid's first cell is the top-left point.
    const places = [[0, 0], [10, 0], [0, 10], [10, 10], [5, 5]];
    const coordinates = (ids as number[]).map((sampleId, i) => ({ sample_id: sampleId, x: places[i][0], y: places[i][1] }));
    await apiFetch(cookie, `/datasets/${dsId}/embeddings/coordinates?field_name=${FIELD}`, { method: 'POST', body: JSON.stringify(coordinates) });
    await apiFetch(cookie, `/datasets/${dsId}/embeddings/recompute-viz-rank?field_name=${FIELD}&full=true`, { method: 'POST' });
});

test.afterAll(async () => {
    if (dsId) await deleteDatasetAndWait(cookie, dsId, 120_000);
});

const near = (colour: number[], wanted: number[]) => colour.every((channel, i) => Math.abs(channel - wanted[i]) <= 3);
const whitish = (colour: number[]) => colour.every(channel => channel > 120);
// true, or what was there instead: a failed check then shows the colours it found.
const shows = (block: number[][], wanted: number[]) => block.some(colour => near(colour, wanted)) || JSON.stringify(block);
const only = (block: number[][], wanted: number[]) => block.every(colour => near(colour, wanted)) || JSON.stringify(block);
const hasWhite = (blocks: number[][][]) => blocks.some(block => block.some(whitish)) || JSON.stringify(blocks);

test('a panel taken off the page gives its graphics context back', async ({ page }) => {
    // A page may hold 16 WebGL contexts in Chrome; one more and the browser takes the oldest away and says so, and the
    // oldest could be the map's. The scatter is taken away and put back more often than that here.
    const evictions: string[] = [];
    page.on('console', message => { if (/Too many active WebGL contexts/.test(message.text())) evictions.push(message.text()); });
    await page.goto(`/datasets/${dsId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(canvas).toHaveAttribute('data-drawing', 'webgl');
    const select = page.getByTestId('panel-embeddings').getByTestId('panel-type-select');
    for (let i = 0; i < 20; i++) {
        await select.selectOption('empty');
        await expect(canvas).toHaveCount(0);
        await page.getByTestId('panel-empty').getByTestId('panel-type-select').selectOption('embeddings');
        await expect(canvas).toHaveAttribute('data-drawing', 'webgl');
    }
    expect(evictions).toEqual([]);
});

test('dragging the map does not resize the WebGL canvas when the panel is a fraction of a pixel high', async ({ page }) => {
    // A canvas holds whole pixels. Compared with the panel's own size, which is often a fraction (resizable panels),
    // it was resized on every frame, and a resized WebGL canvas makes its drawing buffer anew.
    await page.goto(`/datasets/${dsId}`);
    const canvas = page.getByTestId('embeddings-canvas');
    await expect(canvas).toHaveAttribute('data-drawing', 'webgl');
    await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^5(\s|\/|$).*points/, { timeout: 30_000 });
    // The scatter's own area, given half a pixel, whatever the page's layout makes of the panels. The panel draws to
    // the size of this area; the canvas in it holds the whole pixels.
    const area = canvas.locator('xpath=..');
    await area.evaluate(element => {
        element.style.flex = 'none';
        element.style.height = '300.5px';
    });
    await expect.poll(async () => (await area.boundingBox())!.height).toBe(300.5);
    await expect.poll(() => canvas.evaluate(element => (element as HTMLCanvasElement).height)).toBe(300);
    await page.evaluate(() => {
        const counter = window as unknown as { resizes: number };
        counter.resizes = 0;
        for (const side of ['width', 'height'] as const) {
            const own = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, side)!;
            Object.defineProperty(HTMLCanvasElement.prototype, side, {
                ...own,
                set(this: HTMLCanvasElement, value: number) {
                    if (this.dataset.testid === 'embeddings-canvas') counter.resizes += 1;
                    own.set!.call(this, value);
                },
            });
        }
    });
    const box = (await canvas.boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    for (let i = 1; i <= 10; i++) await page.mouse.move(box.x + box.width / 2 + i * 5, box.y + box.height / 2 + i * 3);
    await page.mouse.up();
    await page.waitForTimeout(250);  // let the animation frames run
    expect(await page.evaluate(() => (window as unknown as { resizes: number }).resizes)).toBe(0);
});

for (const drawing of ['webgl', 'canvas2d'] as const) {
    test.describe(`drawn with ${drawing}`, () => {
        let canvas: Locator;
        // Where the map's corners and middle are drawn now: the panel keeps a 20 px margin around the points. Measured
        // at each reading, because the canvas changes size when the page around it does (a lasso adds a filter chip).
        const places = async () => {
            const box = (await canvas.boundingBox())!;
            return {
                topLeft: [20, 20],
                bottomRight: [box.width - 20, box.height - 20],
                middle: [box.width / 2, box.height / 2],
                empty: [box.width / 4, box.height / 2],
            };
        };

        test.beforeEach(async ({ page }) => {
            if (drawing === 'canvas2d') {
                await page.addInitScript(() => {
                    const getContext = HTMLCanvasElement.prototype.getContext;
                    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, kind: string, ...rest: unknown[]) {
                        return kind === 'webgl2' ? null : (getContext as (...given: unknown[]) => unknown).call(this, kind, ...rest);
                    } as typeof getContext;
                });
            }
            await page.goto(`/datasets/${dsId}`);
            await expect(page.getByTestId('embeddings-point-count')).toHaveText(/^5(\s|\/|$).*points/, { timeout: 30_000 });
            canvas = page.getByTestId('embeddings-canvas');
            // The run that is meant to draw with WebGL must not pass by quietly falling back.
            await expect(canvas).toHaveAttribute('data-drawing', drawing);
        });

        test('each point is drawn at its place in its colour, on the backdrop', async ({ page }) => {
            await expect.poll(async () => {
                const place = await places();
                const [topLeft, bottomRight, middle, empty] = await scatterColours(page, canvas, [place.topLeft, place.bottomRight, place.middle, place.empty]);
                return { topLeft: shows(topLeft, POINT), bottomRight: shows(bottomRight, POINT), middle: shows(middle, POINT), empty: only(empty, BACKDROP) };
            }).toEqual({ topLeft: true, bottomRight: true, middle: true, empty: true });
        });

        test('coloured by a field, each point takes its value\'s colour, and the values come in the binary answer', async ({ page }) => {
            const answers: string[] = [];
            page.on('response', response => {
                const sent = response.request().postData() ?? '';
                if (response.url().includes('/embeddings/query') && sent.includes(`"include_fields":["${KIND}"]`)) {
                    answers.push(`${new URL(response.url()).search} ${response.headers()['content-type']}`);
                }
            });
            const colourBy = page.getByTestId('panel-embeddings').locator('select').filter({ has: page.locator('option[value=""]') });
            await expect(colourBy.locator(`option[value="${KIND}"]`)).toHaveCount(1, { timeout: 30_000 });
            await colourBy.selectOption(KIND);
            await expect.poll(async () => {
                const place = await places();
                const [topLeft, bottomRight, middle, empty] = await scatterColours(page, canvas, [place.topLeft, place.bottomRight, place.middle, place.empty]);
                return { topLeft: shows(topLeft, ALPHA), bottomRight: shows(bottomRight, BETA), middle: shows(middle, BETA), empty: only(empty, BACKDROP) };
            }).toEqual({ topLeft: true, bottomRight: true, middle: true, empty: true });
            // Not the JSON answer, which names the field and its value in every point.
            expect(answers.length).toBeGreaterThan(0);
            expect(answers.filter(answer => answer !== '?format=bin application/octet-stream')).toEqual([]);
        });

        test('choosing a colour field leaves the map on screen while its values are on their way', async ({ page }) => {
            // The answer that brings the field's values is held back. Until it comes the map must stay as it is: its
            // points in the plain colour, a note that colours are loading, and nothing laid over the whole panel.
            let release: () => void = () => {};
            const held = new Promise<void>(resolve => { release = resolve; });
            await page.route(`**/api/datasets/${dsId}/embeddings/query**`, async route => {
                if ((route.request().postData() ?? '').includes(`"include_fields":["${KIND}"]`)) await held;
                await route.continue();
            });
            const panel = page.getByTestId('panel-embeddings');
            const colourBy = panel.locator('select').filter({ has: page.locator('option[value=""]') });
            await expect(colourBy.locator(`option[value="${KIND}"]`)).toHaveCount(1, { timeout: 30_000 });
            await colourBy.selectOption(KIND);
            await expect(panel.getByTestId('embeddings-colours-loading')).toBeVisible();
            await expect(panel.getByText('Loading embeddings...')).toHaveCount(0);
            await expect.poll(async () => {
                const place = await places();
                const [topLeft, bottomRight, middle, empty] = await scatterColours(page, canvas, [place.topLeft, place.bottomRight, place.middle, place.empty]);
                return { topLeft: shows(topLeft, POINT), bottomRight: shows(bottomRight, POINT), middle: shows(middle, POINT), empty: only(empty, BACKDROP) };
            }).toEqual({ topLeft: true, bottomRight: true, middle: true, empty: true });
            // The values come: the note goes and each point takes its value's colour.
            release();
            await expect(panel.getByTestId('embeddings-colours-loading')).toHaveCount(0);
            await expect.poll(async () => {
                const place = await places();
                const [topLeft, bottomRight, middle] = await scatterColours(page, canvas, [place.topLeft, place.bottomRight, place.middle]);
                return { topLeft: shows(topLeft, ALPHA), bottomRight: shows(bottomRight, BETA), middle: shows(middle, BETA) };
            }).toEqual({ topLeft: true, bottomRight: true, middle: true });
        });

        test('a sample ticked in the grid is a cyan disc with a white ring', async ({ page }) => {
            const firstCell = page.getByTestId('grid-cell').first();
            await firstCell.hover();
            await firstCell.getByTestId('cell-checkbox').click();
            await expect.poll(async () => {
                const place = await places();
                const [x, y] = place.topLeft;
                const [centre, ringNear, ringFar, other] = await scatterColours(page, canvas, [[x, y], [x + 7, y], [x + 9, y], place.middle]);
                return { centre: only(centre, [0, 255, 255]), ring: hasWhite([ringNear, ringFar]), other: shows(other, POINT) };
            }).toEqual({ centre: true, ring: true, other: true });
        });

        test('a lassoed point keeps its colour inside a white outline, and the others are dimmed', async ({ page }) => {
            const box = (await canvas.boundingBox())!;
            const [cornerX, cornerY] = (await places()).bottomRight;
            const corners = [[cornerX - 40, cornerY - 40], [cornerX + 15, cornerY - 40], [cornerX + 15, cornerY + 15], [cornerX - 40, cornerY + 15], [cornerX - 40, cornerY - 40]];
            await page.mouse.move(box.x + corners[0][0], box.y + corners[0][1]);
            await page.keyboard.down('Shift');
            await page.mouse.down();
            for (const [cx, cy] of corners.slice(1)) await page.mouse.move(box.x + cx, box.y + cy, { steps: 6 });
            await page.mouse.up();
            await page.keyboard.up('Shift');
            await expect(page.getByTestId('embeddings-selected-count')).toHaveText(/^1 selected/);
            await page.mouse.move(box.x + box.width / 4, box.y + box.height / 2);  // off the marker
            await expect.poll(async () => {
                const place = await places();
                const [x, y] = place.bottomRight;
                const [centre, outlineNear, outlineFar, other, empty] = await scatterColours(page, canvas, [[x, y], [x - 4, y], [x - 6, y], place.middle, place.empty]);
                return { centre: only(centre, POINT), outline: hasWhite([outlineNear, outlineFar]), other: shows(other, DIMMED), empty: only(empty, BACKDROP) };
            }).toEqual({ centre: true, outline: true, other: true, empty: true });
        });
    });
}
