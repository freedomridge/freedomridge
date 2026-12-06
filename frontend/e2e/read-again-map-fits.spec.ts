// The map's fits, each with its "still wanted" check (contract g18, 4.5, a must; docs/MAP_REQUIREMENTS.md #8, #9, #12):
// with up to seven seconds of asking, an answer can land after the user has moved on. Written from the contract, not
// from the code.
//
// - The fit to a drawn polygon: lost once, its polygon deleted before the second ask is answered, the answer must not
//   move the map (requirement 8: no auto-zoom when a drawn polygon is deleted); kept, the same answer fits the map.
// - Zoom to Data: lost once, answered on the second ask, it zooms to the data, shows no error, and its indicator (the
//   map's "Loading…" pill, requirement 9) is on from the click through both asks.
// - The fit to a selection: lost once, the selection changed before the second ask is answered, the map follows the new
//   selection and the old answer does not move it.
//
// Only what 4.5 says is asserted of the map: whether its camera moved, and where it rests after a fit. The camera is
// read from mapbox-gl itself (react-map-gl's ref, found from the map's element through React's fiber, as
// e2e/map-cluster-click.spec.ts does), and every camera change after an answer is recorded in the page from the
// map's own `move` events, so a fit started and ended between two reads still counts. The polygon is drawn as
// e2e/polygon-across-180.spec.ts draws it, and deleted with the map's "Polygon selected ✕".
//
// On main none of these fits is asked again: each test fails today waiting for the second ask.
import { test, expect, type Locator, type Page, type Request } from '@playwright/test';
import { AUTH_STATE, expectTotal, gotoDataset } from './helpers';
import { readState } from './api';
import {
    Asks, Gate, SECOND_ASK_TIMEOUT, endRoutes, expectConsoleSilent, expectNothingShown, ignore, routePictures, watchPage,
    type PageWatch,
} from './read-again-helpers';

test.use({ storageState: AUTH_STATE });

let watch: PageWatch;

test.beforeEach(async ({ page }) => {
    watch = await watchPage(page);
    await routePictures(page, () => false, () => false);  // the fixture's files are on no storage
});

test.afterEach(async ({ page }) => {
    await endRoutes(page);
});

/** How long the page is given to act on an answer it has received (a fit starts in the same task as the answer is
 * read): the window over which "the map did not move" is looked for, every move in it recorded. */
const ANSWER_HANDLED_MS = 1_500;

// --- The map's camera ---

type Bbox = [number, number, number, number];
interface Camera { moving: boolean; zoom: number; lng: number; lat: number; bounds: Bbox }
interface Move { at: number; zoom: number; lng: number; lat: number }

/** Runs on mapbox-gl's map object: reads its camera, starts recording its moves, or reads the moves recorded. */
function onMap(page: Page, action: 'camera' | 'record' | 'moves', since = 0) {
    return page.locator('.mapboxgl-map').evaluate((element, { action, since }) => {
        const key = Object.keys(element).find(name => name.startsWith('__reactFiber$'));
        // eslint-disable-next-line @typescript-eslint/no-explicit-any -- React's fiber and mapbox-gl's map have no type here.
        let map: any = null;
        // eslint-disable-next-line @typescript-eslint/no-explicit-any -- React's fiber has no public type.
        for (let fiber = key ? (element as any)[key] : null; fiber && !map; fiber = fiber.return) map = fiber.ref?.current?.getMap?.() ?? null;
        if (!map) throw new Error('The map object was not found from its element');
        const w = window as unknown as { __e2eMoves?: { at: number; zoom: number; lng: number; lat: number }[] };
        if (action === 'record') {
            if (!w.__e2eMoves) {
                const moves: { at: number; zoom: number; lng: number; lat: number }[] = [];
                w.__e2eMoves = moves;
                map.on('move', () => {
                    const centre = map.getCenter();
                    moves.push({ at: Date.now(), zoom: map.getZoom(), lng: centre.lng, lat: centre.lat });
                });
            }
            return null;
        }
        if (action === 'moves') return { moves: (w.__e2eMoves ?? []).filter(move => move.at >= since) };
        const bounds = map.getBounds();
        const centre = map.getCenter();
        return {
            camera: {
                moving: map.isMoving() as boolean, zoom: map.getZoom() as number, lng: centre.lng as number, lat: centre.lat as number,
                bounds: [bounds.getWest(), bounds.getSouth(), bounds.getEast(), bounds.getNorth()] as Bbox,
            },
        };
    }, { action, since });
}

async function camera(page: Page): Promise<Camera> {
    return ((await onMap(page, 'camera')) as { camera: Camera }).camera;
}

/** The camera once it is at rest: not moving, and the same on two reads running. */
async function cameraAtRest(page: Page): Promise<Camera> {
    let last: Camera | null = null;
    let rest: Camera | null = null;
    await expect.poll(async () => {
        const now = await camera(page);
        rest = !now.moving && last && !moved(last, now) ? now : null;
        last = now;
        return !!rest;
    }, { timeout: 20_000, message: 'the map at rest' }).toBe(true);
    return rest!;
}

function moved(from: { zoom: number; lng: number; lat: number }, to: { zoom: number; lng: number; lat: number }): boolean {
    return Math.abs(from.zoom - to.zoom) > 1e-6 || Math.abs(from.lng - to.lng) > 1e-6 || Math.abs(from.lat - to.lat) > 1e-6;
}

function holds(bounds: Bbox, [lng, lat]: [number, number]): boolean {
    return lng >= bounds[0] && lng <= bounds[2] && lat >= bounds[1] && lat <= bounds[3];
}

/**
 * Lets `gate` go (answering `held`) and checks the answer moves the map not at all: every move the map makes from then
 * until the page has had ANSWER_HANDLED_MS to act on the answer is recorded (a resize keeps the centre and zoom and is
 * no move), and the camera at rest is the one before.
 */
async function expectAnswerMovesNothing(page: Page, gate: Gate, held: Request) {
    const before = await cameraAtRest(page);
    await onMap(page, 'record');
    const released = Date.now();
    const finished = page.waitForEvent('requestfinished', { predicate: request => request === held, timeout: 10_000 });
    gate.open();
    await finished;
    await page.waitForTimeout(ANSWER_HANDLED_MS);  // the window the moves are recorded over, not a wait for a state
    const { moves } = (await onMap(page, 'moves', released)) as { moves: Move[] };
    expect(moves.filter(move => moved(before, move)).map(move => `zoom ${move.zoom} at ${move.lng}, ${move.lat}`),
        'the camera after the late answer').toEqual([]);
    const after = await cameraAtRest(page);
    expect(moved(before, after), `the map rests where it was: ${JSON.stringify(before)} then ${JSON.stringify(after)}`).toBe(false);
}

// --- The page ---

/** The shared fixture (12 samples near -100, 40), opened, with the map in the embeddings panel's place, its first data
 * shown and its camera at rest; skips the test where no Mapbox token is configured. */
async function openMap(page: Page): Promise<{ map: Locator; start: Camera }> {
    await gotoDataset(page);
    await expectTotal(page, 12);
    await expect(page.getByTestId('panel-grid').getByTestId('grid-cell')).toHaveCount(12, { timeout: 15_000 });
    await page.getByTestId('panel-embeddings').getByTestId('panel-type-select').selectOption('map');
    const map = page.getByTestId('panel-map');
    const noToken = map.getByText(/NEXT_PUBLIC_MAPBOX_TOKEN/);
    await expect(noToken.or(map.getByRole('button', { name: 'Zoom to Data' })).first()).toBeVisible({ timeout: 20_000 });
    test.skip(await noToken.isVisible(), 'No Mapbox token configured');
    await expect(map.getByText('Loading map data...')).toHaveCount(0, { timeout: 20_000 });
    return { map, start: await cameraAtRest(page) };
}

/** The middle of the fixture's samples (longitude -100 to -99.89, latitude 40 to 40.11). */
const FIXTURE_MIDDLE: [number, number] = [-99.945, 40.055];

/** Whether the draw tool is drawing. It sets the map's classes when it next renders, so the mouse moves first. */
async function isDrawing(page: Page, mapEl: Locator, at: { x: number; y: number }): Promise<boolean> {
    await page.mouse.move(at.x + 4, at.y + 4);
    await page.mouse.move(at.x, at.y + 8);
    return expect(mapEl).toHaveClass(/mode-draw_polygon/, { timeout: 1_000 }).then(() => true, () => false);
}

/** Draws a square round the middle of the canvas and finishes it with Enter (as e2e/polygon-across-180.spec.ts). */
async function drawSquare(page: Page, map: Locator) {
    const canvasLocator = map.locator('canvas.mapboxgl-canvas').first();
    const canvas = (await canvasLocator.boundingBox())!;
    const cx = canvas.x + canvas.width / 2;
    const cy = canvas.y + canvas.height / 2;
    const half = Math.min(canvas.width, canvas.height) * 0.15;
    const mapEl = map.locator('.mapboxgl-map');
    const start = { x: cx - half, y: cy };
    await expect(async () => {
        if (await isDrawing(page, mapEl, start)) return;
        await page.mouse.click(start.x, start.y);
        expect(await isDrawing(page, mapEl, start), 'a click on the map started a drawing').toBe(true);
    }).toPass({ timeout: 15_000 });
    for (const [dx, dy] of [[-1, -1], [1, -1], [1, 1], [-1, 1]]) await page.mouse.click(cx + dx * half, cy + dy * half);
    await canvasLocator.focus();  // the draw tool reads Enter on the map
    await page.keyboard.press('Enter');
}

// --- The fit to a drawn polygon ---

/** The extent the polygon's fit is answered with on its second ask: data at 10 to 10.5, inside the square drawn round
 * the world view's middle. */
const EXTENT = { count: 3, w: 10, s: 10, e: 10.5, n: 10.5 };

/**
 * Routes the fixture's map_extent: the polygon fit's first ask is lost, its second held until the test opens the gate
 * and then answered with EXTENT; any other extent goes to the server. Opens the map, draws the square, and waits for
 * the second ask.
 */
async function drawWithItsFitLostOnce(page: Page) {
    const asks = new Asks();
    const second = new Gate();
    const held: { request?: Request } = {};
    await page.route(`**/api/datasets/${readState().datasetId}/map_extent`, async route => {
        const body = route.request().postData() ?? '';
        if (!body.includes('geo_polygon')) return route.continue().catch(ignore);
        const turn = asks.note(body);
        if (turn === 1) return route.abort('failed').catch(ignore);
        if (turn !== 2) return route.continue().catch(ignore);
        held.request = route.request();
        await second.wait();
        await route.fulfill({ json: EXTENT }).catch(ignore);
    });
    const { map, start } = await openMap(page);
    await drawSquare(page, map);
    await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: "the polygon's fit asks for its extent again" })
        .toBeGreaterThanOrEqual(2);
    expect(asks.keys().length, 'the same request asked again').toBe(1);
    return { map, start, second, held: held.request! };
}

test("the polygon's fit, lost once: deleted before the second ask is answered, the polygon's late extent does not move the map", async ({ page }) => {
    // 4.5 (a must): the fit to a drawn polygon is still wanted only while the polygon is the one drawn; requirement 8.
    test.setTimeout(90_000);
    const { second, held } = await drawWithItsFitLostOnce(page);
    const clear = page.getByTitle('Clear polygon selection');
    await clear.click();
    await expect(clear, 'the polygon is deleted').toHaveCount(0);
    await expectAnswerMovesNothing(page, second, held);
});

test("the polygon's fit, lost once: kept, the second ask's answer fits the map to the polygon's data", async ({ page }) => {
    // 4.5, the other half: the same loss and the same answer, the polygon kept: the fit works.
    test.setTimeout(90_000);
    const { start, second } = await drawWithItsFitLostOnce(page);
    second.open();
    await expect.poll(async () => {
        const now = await camera(page);
        return !now.moving && now.zoom > start.zoom + 3 && holds(now.bounds, [10.25, 10.25]);
    }, { timeout: 20_000, message: "the map rests on the polygon's data (10 to 10.5)" }).toBe(true);
});

// --- Zoom to Data ---

test('Zoom to Data, lost once, is asked again: the map zooms to the data, no error shows, and its indicator stays on through both asks', async ({ page }) => {
    // 4.5 and requirement 9: its indicator (the map's "Loading…" pill) is on through the asks and goes after the answer.
    test.setTimeout(90_000);
    const asks = new Asks();
    const second = new Gate();
    await page.route(`**/api/datasets/${readState().datasetId}/map_extent`, async route => {
        const body = route.request().postData() ?? '';
        if (body.includes('geo_polygon')) return route.continue().catch(ignore);
        const turn = asks.note(body);
        if (turn === 1) return route.abort('failed').catch(ignore);
        if (turn === 2) await second.wait();
        await route.continue().catch(ignore);
    });
    const { map, start } = await openMap(page);
    const busy = map.getByText('Loading…', { exact: true });
    const since = Date.now();
    await map.getByRole('button', { name: 'Zoom to Data' }).click();
    await expect.poll(() => asks.all.length, { timeout: SECOND_ASK_TIMEOUT, message: 'Zoom to Data asks for the extent again' })
        .toBeGreaterThanOrEqual(2);
    await expect(busy, 'the indicator, while the second ask is on its way').toBeVisible();
    const busyShown = (await watch.shown()).filter(shown => shown.at >= since && shown.text.trim() === 'Loading…').length;
    expect(busyShown, 'the indicator was shown once from the click: not taken down between the asks').toBe(1);
    second.open();
    await expect.poll(async () => {
        const now = await camera(page);
        return !now.moving && now.zoom > Math.max(start.zoom + 3, 8) && holds(now.bounds, FIXTURE_MIDDLE);
    }, { timeout: 20_000, message: "the map rests on the fixture's samples" }).toBe(true);
    await expect(busy, 'the indicator goes once the answer is in').toHaveCount(0, { timeout: 15_000 });
    expect(asks.keys().map(key => asks.count(key)), 'the extent, asked twice').toEqual([2]);
    await expectNothingShown(watch, since);
    expectConsoleSilent(watch, since);
});

// --- The fit to a selection ---

test('the fit to a selection, lost once: the selection changed before the second ask is answered, the old answer does not move the map', async ({ page }) => {
    // 4.5: the fit to a selection keeps the check it has today (the selection is still the one that asked);
    // requirement 12: the map follows the new selection.
    test.setTimeout(90_000);
    const asks = new Asks();
    const second = new Gate();
    let firstKey = '';
    const held: { request?: Request } = {};
    await page.route(`**/api/datasets/${readState().datasetId}/map_points`, async route => {
        const body = route.request().postDataJSON() ?? {};
        const selection = body.points === true && body.zoom == null && JSON.stringify(body.filters ?? null).includes('"id"');
        if (!selection) return route.continue().catch(ignore);
        const key = route.request().postData() ?? '';
        firstKey ||= key;
        const turn = asks.note(key);
        if (key !== firstKey || turn > 2) return route.continue().catch(ignore);
        if (turn === 1) return route.abort('failed').catch(ignore);
        held.request = route.request();
        await second.wait();
        // Were the old answer used, the map would fly to this point, far from the fixture.
        await route.fulfill({ json: { mode: 'points', items: [{ id: 1, lon: 10, lat: 10 }] } }).catch(ignore);
    });
    await openMap(page);
    const cells = page.getByTestId('panel-grid').getByTestId('grid-cell');
    const tick = async (index: number, selected: string) => {
        const cell = cells.nth(index);
        await cell.hover();
        await cell.getByTestId('cell-checkbox').click({ force: true });
        await expect(page.getByTestId('grid-selection-count')).toContainText(selected);
    };
    await tick(0, '1 selected');
    await expect.poll(() => asks.count(firstKey), { timeout: SECOND_ASK_TIMEOUT, message: 'the fit to the first selection asks again' })
        .toBeGreaterThanOrEqual(2);
    await tick(1, '2 selected');
    // The map follows the new selection: it rests on the two samples (the first two of the fixture, at -100, 40).
    await expect.poll(async () => {
        const now = await camera(page);
        return !now.moving && now.zoom > 10 && holds(now.bounds, [-99.995, 40.005]);
    }, { timeout: 20_000, message: 'the map rests on the new selection' }).toBe(true);
    await expectAnswerMovesNothing(page, second, held.request!);
});
