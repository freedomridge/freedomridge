import { test, expect, type Browser, type BrowserContext, type Locator, type Page, type Route } from '@playwright/test';
import { AUTH_STATE, expectTotal } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { REASON, createUser, openDataset, openSettings, share, signIn, stamp, type Level, type TestUser } from './access-helpers';

// A dataset's layouts setting (map_dims: 2d, 3d, both) in Dataset Settings and in the embeddings panel. The numbers in
// each test's first comment are the rules of the panel's contract. The server is real; what is routed is the server's
// own fit (it is the request the page sends that is read) and the states no API call can make, each said where it is.
// Every test but rule 14's own clicks the view it needs: a flat map opens in the 3D view (rule 14).
//
// --enable-unsafe-swiftshader lets a machine with no graphics card (a CI runner) draw WebGL in software.
test.use({ storageState: AUTH_STATE, viewport: { width: 1600, height: 1100 }, launchOptions: { args: ['--enable-unsafe-swiftshader'] } });

// The group's name and the three choices' names. Not final.
const GROUP_NAME = 'Embeddings map layouts';
const CHOICE_2D = '2D only';
const CHOICE_3D = '3D only';
const CHOICE_BOTH = '2D and 3D';

type MapDims = '2d' | '3d' | 'both';
const CHOICE: Record<MapDims, string> = { '2d': CHOICE_2D, '3d': CHOICE_3D, both: CHOICE_BOTH };
const DIMS: MapDims[] = ['2d', '3d', 'both'];

const FIELD = 'e2e_layout';
const COUNT = 8;
const PLACED = 6;  // of a partial map: the points that have a place in the 3D layout
const FLAT = [[0, 0], [10, 0], [0, 10], [10, 10], [5, 5], [2, 7], [7, 2], [3, 3]];
const SPACE = [[0, 0, 0], [10, 0, 0], [0, 10, 0], [0, 0, 4], [10, 10, 4], [5, 5, 2], [8, 1, 3], [2, 9, 1]];
const ALLOW_3D = `Allow 3D layouts (${CHOICE_BOTH})`;
const FITTING_3D = 'Fitting the 3D layout';

let cookie = '';
let datasets: number[] = [];
let users: TestUser[] = [];
let contexts: BrowserContext[] = [];

test.beforeAll(async () => {
    cookie = await adminLogin();
});

// The jobs bar would take its height from the panels while a test reads them (embeddings-3d.spec.ts): the page is told
// of no job waiting or running.
test.beforeEach(async ({ page }) => {
    await page.route('**/api/datasets/*/jobs/active?*', async route => {
        const response = await route.fetch().catch(() => null);
        if (!response) return;
        const answer = { ...(await response.json()), running: [], resuming: [], waiting: [], next_cursor: null };
        await route.fulfill({ response, json: answer }).catch(() => undefined);
    });
});

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    for (const context of contexts) await context.close();
    contexts = [];
    for (const id of datasets) await deleteDatasetAndWait(cookie, id, 120_000);
    datasets = [];
    for (const user of users) await apiFetch(cookie, `/users/${user.id}`, { method: 'DELETE' });
    users = [];
});

// ---- the states, made through the API ----

const post = (path: string, body?: unknown) => apiFetch(cookie, path, { method: 'POST', ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
const setDims = (id: number, map_dims: MapDims) => apiFetch(cookie, `/datasets/${id}`, { method: 'PATCH', body: JSON.stringify({ map_dims }) });
const readDataset = (id: number) => apiFetch(cookie, `/datasets/${id}`);

interface Made { id: number; samples: number[] }

/** A dataset whose field has vectors and no map. The last two samples are a batch of their own for a filter to find. */
async function withVectors(name: string): Promise<Made> {
    const id = (await post('/datasets', { name: `${name}-${stamp()}` })).id as number;
    datasets.push(id);
    const { ids } = await post(`/datasets/${id}/samples`, {
        samples: FLAT.map((_, i) => ({
            filepath: `s3://e2e-layouts/${name}-${i}.jpg`,
            metadata: { batch: i < PLACED ? 'first' : 'new' },
            embeddings: { [FIELD]: Array.from({ length: 4 }, (_, d) => Math.sin(i + d)) },
        })),
    });
    return { id, samples: ids as number[] };
}

const rank = (id: number) => post(`/datasets/${id}/embeddings/recompute-viz-rank?field_name=${FIELD}&full=true`);
const upload2d = ({ id, samples }: Made) => post(`/datasets/${id}/embeddings/coordinates?field_name=${FIELD}`,
    samples.map((sampleId, i) => ({ sample_id: sampleId, x: FLAT[i][0], y: FLAT[i][1] })));
const places3 = (samples: number[]) => samples.map((sampleId, i) => ({ sample_id: sampleId, x3: SPACE[i][0], y3: SPACE[i][1], z3: SPACE[i][2] }));

/** A ranked 2D map with no 3D layout. */
async function plainMap(name: string): Promise<Made> {
    const made = await withVectors(name);
    await upload2d(made);
    await rank(made.id);
    return made;
}

/** A ranked 2D map whose 3D layout has the first six points and not the last two. */
async function partialMap(name: string): Promise<Made> {
    const made = await plainMap(name);
    await post(`/datasets/${made.id}/embeddings/coordinates3?field_name=${FIELD}`, places3(made.samples.slice(0, PLACED)));
    return made;
}

/** Stores a flat map's places, as a '3d' fit's upload does: the dataset's setting is '3d'. */
const uploadFlat = async (made: Made) => {
    await post(`/datasets/${made.id}/embeddings/coordinates3?field_name=${FIELD}&map_dims=3d`, places3(made.samples));
    await rank(made.id);
};

/** A flat map, left under `dims` (it stays flat when the setting is changed). */
async function flatMap(name: string, dims: MapDims = '3d'): Promise<Made> {
    const made = await withVectors(name);
    await setDims(made.id, '3d');
    await uploadFlat(made);
    if (dims !== '3d') await setDims(made.id, dims);
    expect((await readDataset(made.id)).flat_maps).toContain(FIELD);
    return made;
}

// ---- the page ----

const canvasOf = (page: Page) => page.getByTestId('embeddings-canvas');
const pointCount = (page: Page) => page.getByTestId('embeddings-point-count');
const panelOf = (page: Page) => page.getByTestId('panel-embeddings');
const none = (page: Page) => page.getByTestId('embeddings-3d-none');

/** The dataset's page with its map drawn, and the 3D view chosen where asked. */
async function openMap(page: Page, id: number, { view = '2d', query = '', count = COUNT }: { view?: '2d' | '3d'; query?: string; count?: number } = {}) {
    await page.goto(`/datasets/${id}${query}`);
    await expect(pointCount(page)).toHaveText(new RegExp(`^${count} points`), { timeout: 30_000 });
    await page.getByTestId(`embeddings-view-${view}`).click();
    await expect(page.getByTestId(`embeddings-view-${view}`)).toHaveAttribute('aria-pressed', 'true');
}

/** The bodies of the server fits the page asks for. Each is answered here, with nothing stored unless `store` does. */
async function answerFits(page: Page, store?: (body: { field_name: string; dims?: number }, nth: number) => Promise<void>) {
    const bodies: Array<{ field_name: string; dims?: number }> = [];
    await page.route('**/embeddings/reduce', async route => {
        const body = route.request().postDataJSON();
        bodies.push(body);
        await store?.(body, bodies.length);
        await route.fulfill({ json: { dims: body.dims ?? 2, total_embeddings: COUNT, reduced: COUNT, not_on_map: 0 } });
    });
    return bodies;
}

/**
 * A stand-in for a state no API call makes: a map that is still flat and has points with no place in the 3D layout
 * (a flat map refuses points without one). The real answers, with the map said to be flat.
 */
async function sayFlat(page: Page, id: number) {
    await page.route(/\/embeddings\/query(\?|$)/, async route => {
        const answer = await route.fetch();
        if ((answer.headers()['content-type'] ?? '').includes('json')) {
            return route.fulfill({ response: answer, json: { ...(await answer.json()), flat: true } });
        }
        const body = await answer.body();
        const length = body.readUInt32LE(0);
        let header = JSON.stringify({ ...JSON.parse(body.subarray(4, 4 + length).toString()), flat: true });
        header += ' '.repeat((4 - Buffer.byteLength(header) % 4) % 4);
        const prefix = Buffer.alloc(4);
        prefix.writeUInt32LE(Buffer.byteLength(header));
        await route.fulfill({ response: answer, body: Buffer.concat([prefix, Buffer.from(header), body.subarray(4 + length)]) });
    });
    await page.route(new RegExp(`/api/datasets/${id}$`), async route => {
        if (route.request().method() !== 'GET') return route.continue();
        const response = await route.fetch();
        await route.fulfill({ response, json: { ...(await response.json()), flat_maps: [FIELD] } });
    });
}

/** Another user at `level` in the dataset, signed in, in a context of their own that the afterEach closes. */
async function userAt(browser: Browser, id: number, level: Level): Promise<{ page: Page; user: TestUser }> {
    const user = await createUser(cookie, `e2e-layouts-${level}-${stamp()}`);
    users.push(user);
    await share(cookie, id, { user_id: user.id }, level);
    const { context, page } = await signIn(browser, user);
    contexts.push(context);
    return { page, user };
}

// ---- Dataset Settings ----

const group = (dialog: Locator) => dialog.getByTestId('dataset-map-dims');
const choice = (dialog: Locator, dims: MapDims) => group(dialog).getByRole('radio', { name: CHOICE[dims], exact: true });
const groupError = (dialog: Locator) => dialog.getByTestId('map-dims-error');
const willRemove = (dialog: Locator) => dialog.getByTestId('map-dims-will-remove');

async function openGroup(page: Page, id: number): Promise<Locator> {
    await openDataset(page, id);
    const dialog = await openSettings(page);
    await expect(group(dialog)).toBeVisible();
    return dialog;
}
async function closeSettings(page: Page, dialog: Locator) {
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
}
async function expectChosen(dialog: Locator, dims: MapDims) {
    for (const each of DIMS) await expect(choice(dialog, each)).toBeChecked({ checked: each === dims });
}
/** The PATCH requests of the dataset itself, with their bodies. */
function patchesOf(page: Page, id: number) {
    const sent: unknown[] = [];
    page.on('request', request => {
        if (request.method() === 'PATCH' && new URL(request.url()).pathname.endsWith(`/api/datasets/${id}`)) sent.push(request.postDataJSON());
    });
    return sent;
}

for (const dims of DIMS) {
    // Rule 1.
    test(`Dataset Settings shows the layouts group with its three choices and "${CHOICE[dims]}" chosen`, async ({ page }) => {
        const made = await withVectors('e2e-layouts-group');
        await setDims(made.id, dims);
        const dialog = await openGroup(page, made.id);
        await expect(group(dialog)).toContainText(GROUP_NAME);
        await expect(group(dialog).getByRole('radio')).toHaveCount(3);
        await expectChosen(dialog, dims);
    });
}

// Rule 2.
test('each choice says, before it is clicked, what it does at a map\'s next fit', async ({ page }) => {
    const made = await withVectors('e2e-layouts-does');
    const dialog = await openGroup(page, made.id);
    await expectChosen(dialog, '2d');
    const two = dialog.getByTestId('map-dims-does-2d');
    for (const words of ['next fit', '2D layout', 'removes', '3D layout']) await expect(two).toContainText(words);
    const three = dialog.getByTestId('map-dims-does-3d');
    for (const words of ['next fit', '3D layout', 'widest side', 'replaced']) await expect(three).toContainText(words);
    const both = dialog.getByTestId('map-dims-does-both');
    for (const words of ['next fit', 'both', 'two fits', 'twice as long']) await expect(both).toContainText(words);
});

for (const level of ['view', 'tag', 'edit'] as const) {
    // Rules 3 and 4 (read by anybody who can open the dialog).
    test(`at ${level} level the group is shown and cannot be changed, says it needs manage, and still names what a next fit removes`, async ({ browser }) => {
        const made = await partialMap('e2e-layouts-level');
        const { page } = await userAt(browser, made.id, level);
        const dialog = await openGroup(page, made.id);
        for (const each of DIMS) await expect(choice(dialog, each)).toBeDisabled();
        await expectChosen(dialog, '2d');
        await expect(group(dialog)).toContainText(REASON.manage);
        for (const each of DIMS) await expect(dialog.getByTestId(`map-dims-does-${each}`)).toBeVisible();
        await expect(willRemove(dialog)).toContainText(FIELD);
    });
}

// Rule 4.
test('after a change to "2D only" the group names the map whose next fit removes its 3D layout, at once and on every opening', async ({ page }) => {
    const made = await partialMap('e2e-layouts-removes-3d');
    await setDims(made.id, 'both');
    const dialog = await openGroup(page, made.id);
    await expect(willRemove(dialog)).toHaveCount(0);
    await choice(dialog, '2d').click();
    for (const words of [FIELD, 'next fit', '3D layout']) await expect(willRemove(dialog)).toContainText(words);
    await expect(willRemove(dialog)).toContainText(/nothing has been removed/i);
    await closeSettings(page, dialog);
    await page.reload();
    const again = await openGroup(page, made.id);
    for (const words of [FIELD, 'next fit', '3D layout']) await expect(willRemove(again)).toContainText(words);
});

// Rule 4.
test('the dialog asks for the dataset anew each time it opens: a removal to come is named, and gone once that fit was made', async ({ page }) => {
    const made = await plainMap('e2e-layouts-anew');
    let dialog = await openGroup(page, made.id);
    await expectChosen(dialog, '2d');
    await expect(willRemove(dialog)).toHaveCount(0);
    await closeSettings(page, dialog);

    // Changed behind the page's back: what the page cached says "2d" and nothing to remove.
    await setDims(made.id, '3d');
    dialog = await openSettings(page);
    await expectChosen(dialog, '3d');
    for (const words of [FIELD, 'next fit', '2D layout']) await expect(willRemove(dialog)).toContainText(words);
    await expect(willRemove(dialog)).toContainText(/nothing has been removed/i);
    await closeSettings(page, dialog);

    // The fit's upload, made by somebody's script.
    await uploadFlat(made);
    dialog = await openSettings(page);
    await expectChosen(dialog, '3d');
    await expect(willRemove(dialog)).toHaveCount(0);
});

// Rule 4 (the panel has the dataset asked for anew after a fit made from it).
test('after a fit made from the panel the dataset is asked for anew, and the dialog names no removal any more', async ({ page }) => {
    const made = await plainMap('e2e-layouts-fit-anew');
    await setDims(made.id, '3d');
    let dialog = await openGroup(page, made.id);
    await expect(willRemove(dialog)).toContainText(FIELD);
    await closeSettings(page, dialog);
    await page.getByTestId('embeddings-view-3d').click();
    const bodies = await answerFits(page, () => uploadFlat(made));
    const anew = page.waitForResponse(async response => {
        if (response.request().method() !== 'GET' || !new URL(response.url()).pathname.endsWith(`/api/datasets/${made.id}`)) return false;
        const answer = await response.json().catch(() => null);
        return !!answer?.flat_maps?.includes(FIELD);
    }, { timeout: 20_000 });
    await page.getByTestId('embeddings-make-3d').click();
    await anew;
    expect(bodies).toEqual([{ field_name: FIELD }]);
    dialog = await openSettings(page);
    await expectChosen(dialog, '3d');
    await expect(willRemove(dialog)).toHaveCount(0);
});

// Rule 5.
test('a choice is sent at once and alone, with no question and no Save', async ({ page }) => {
    const made = await withVectors('e2e-layouts-send');
    const questions: string[] = [];
    page.on('dialog', question => { questions.push(question.message()); void question.dismiss(); });
    const sent = patchesOf(page, made.id);
    const dialog = await openGroup(page, made.id);
    // The group stands above Cancel and Save Changes: it says that a choice needs neither.
    await expect(group(dialog)).toContainText('Saved at once');
    // A change in the form that Save would send stays unsent.
    await dialog.getByLabel('Description', { exact: true }).fill('not saved');
    await choice(dialog, '3d').click();
    await expectChosen(dialog, '3d');
    await expect.poll(async () => (await readDataset(made.id)).map_dims).toBe('3d');
    await choice(dialog, 'both').click();
    await expect.poll(async () => (await readDataset(made.id)).map_dims).toBe('both');
    await expectChosen(dialog, 'both');
    expect(sent).toEqual([{ map_dims: '3d' }, { map_dims: 'both' }]);
    expect(questions).toEqual([]);
    await expect(dialog).toBeVisible();
    expect((await readDataset(made.id)).description ?? '').not.toBe('not saved');
});

// Rule 5, with the keyboard: an arrow key chooses at once, and a choice being sent is disabled.
test('a choice made with the keyboard is sent, and the focus is on it once it is answered', async ({ page }) => {
    const made = await withVectors('e2e-layouts-keyboard');
    const dialog = await openGroup(page, made.id);
    await choice(dialog, '2d').focus();
    await page.keyboard.press('ArrowDown');
    await expectChosen(dialog, '3d');
    await expect(choice(dialog, '3d')).toBeFocused();
    await expect.poll(async () => (await readDataset(made.id)).map_dims).toBe('3d');
});

// Rule 6.
test('while a change is being sent the group cannot be clicked and says it is being changed', async ({ page }) => {
    const made = await withVectors('e2e-layouts-busy');
    const dialog = await openGroup(page, made.id);
    let release = () => {};
    const held = new Promise<void>(resolve => { release = resolve; });
    await page.route(new RegExp(`/api/datasets/${made.id}$`), async route => {
        if (route.request().method() === 'PATCH') await held;
        await route.fallback();
    });
    await choice(dialog, 'both').click();
    await expect(dialog.getByTestId('map-dims-changing')).toContainText(/being changed/i);
    for (const each of DIMS) await expect(choice(dialog, each)).toBeDisabled();
    release();
    await expect(dialog.getByTestId('map-dims-changing')).toHaveCount(0);
    for (const each of DIMS) await expect(choice(dialog, each)).toBeEnabled();
    await expectChosen(dialog, 'both');
});

// Rules 7 and 21: the server's own 409.
test('a change to "3D only" that a re-fit schedule refuses shows the server\'s words and the stored choice', async ({ page }) => {
    const made = await plainMap('e2e-layouts-scheduled');
    await post(`/datasets/${made.id}/schedules`, { target: FIELD });
    const dialog = await openGroup(page, made.id);
    await choice(dialog, '3d').click();
    await expect(groupError(dialog)).toContainText(
        `map_dims cannot be '3d': the map of '${FIELD}' has a re-fit scheduled (one that is switched off too: delete the schedule)`);
    await expectChosen(dialog, '2d');
    await expect.poll(async () => (await readDataset(made.id)).map_dims).toBe('2d');
});

// Rules 7 and 21: the server's own 403, the level lowered while the dialog is open.
test('a change the level no longer allows shows the server\'s words and the stored choice', async ({ browser }) => {
    const made = await withVectors('e2e-layouts-lowered');
    const { page, user } = await userAt(browser, made.id, 'manage');
    const dialog = await openGroup(page, made.id);
    await expect(choice(dialog, 'both')).toBeEnabled();
    await share(cookie, made.id, { user_id: user.id }, 'edit');
    await choice(dialog, 'both').click();
    await expect(groupError(dialog)).toContainText(REASON.manage);
    await expectChosen(dialog, '2d');
});

// Rule 7. A stand-in: the server is busy only while millions of places are being written.
test('a change refused because the maps are being written says to change it again shortly', async ({ page }) => {
    const made = await withVectors('e2e-layouts-dataset-busy');
    const words = "The dataset's maps are being written, which holds the layouts setting as it is (the end of a fit can take a minute for millions of points); change it again shortly";
    const dialog = await openGroup(page, made.id);
    await page.route(new RegExp(`/api/datasets/${made.id}$`), async route => {
        if (route.request().method() !== 'PATCH') return route.fallback();
        await route.fulfill({ status: 409, headers: { 'Retry-After': '5' }, json: { detail: words, code: 'dataset_busy' } });
    });
    await choice(dialog, '3d').click();
    await expect(groupError(dialog)).toContainText('change it again shortly', { timeout: 30_000 });
    await expectChosen(dialog, '2d');
});

// Rule 8.
test('after a change the panel has the new setting with no reload, from the change\'s own answer', async ({ page }) => {
    const made = await plainMap('e2e-layouts-no-reload');
    await openMap(page, made.id, { view: '3d' });
    await expect(page.getByTestId('embeddings-allow-3d')).toBeVisible();
    await page.evaluate(() => { (window as unknown as { stayed?: boolean }).stayed = true; });
    const dialog = await openSettings(page);
    await expectChosen(dialog, '2d');
    // The dataset cannot be read again from here on: what the panel shows comes from the change's answer.
    await page.route(new RegExp(`/api/datasets/${made.id}$`), route => (
        route.request().method() === 'GET' ? route.abort() : route.fallback()));
    await choice(dialog, 'both').click();
    await expectChosen(dialog, 'both');
    await closeSettings(page, dialog);
    await expect(page.getByTestId('embeddings-make-3d')).toHaveText('Make 3D layout');
    await expect(page.getByTestId('embeddings-allow-3d')).toHaveCount(0);
    expect(await page.evaluate(() => (window as unknown as { stayed?: boolean }).stayed)).toBe(true);
});

// ---- rule 10: what a flat map's 2D view says ----

const flatLabel = (page: Page) => page.getByTestId('embeddings-flat-label');

for (const dims of DIMS) {
    // Rule 10.
    test(`the 2D view of a flat map under "${CHOICE[dims]}" says it is the view of the 3D layout`, async ({ page }) => {
        const made = await flatMap('e2e-layouts-flat-label', dims);
        await openMap(page, made.id);
        await expect(flatLabel(page)).toHaveText('2D view of the 3D layout');
        await expect(flatLabel(page)).toHaveAttribute('title', /widest side/);
        await expect(flatLabel(page)).toHaveAttribute('title', /lasso/i);
        if (dims === '3d') await expect(flatLabel(page)).not.toHaveAttribute('title', /next fit/);
        else {
            await expect(flatLabel(page)).toHaveAttribute('title', /next fit/);
            await expect(flatLabel(page)).toHaveAttribute('title', /2D layout of its own/);
        }
        await page.getByTestId('embeddings-view-3d').click();
        await expect(canvasOf(page)).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
        await expect(flatLabel(page)).toHaveCount(0);
    });
}

// Rule 10.
test('a map that is not flat carries no label of a flat map', async ({ page }) => {
    const made = await partialMap('e2e-layouts-not-flat');
    await openMap(page, made.id);
    await expect(page.getByTestId('embeddings-view-2d')).toHaveAttribute('aria-pressed', 'true');
    await expect(flatLabel(page)).toHaveCount(0);
});

// Rule 10.
test('in a panel a third of the page wide nothing of the first row is cut off or covered beside the flat map\'s label', async ({ page }) => {
    const made = await flatMap('e2e-layouts-narrow');
    const layout = {
        id: 'root', type: 'group', direction: 'horizontal', children: [
            { id: 'left', type: 'leaf', data: { panelType: 'filters' }, size: 20 },
            { id: 'center', type: 'leaf', data: { panelType: 'grid' }, size: 47 },
            { id: 'right', type: 'leaf', data: { panelType: 'embeddings' }, size: 33 },
        ],
    };
    await page.addInitScript(stored => localStorage.setItem('fridge-panel-layout-v2', stored), JSON.stringify(layout));
    await openMap(page, made.id);
    await expect(flatLabel(page)).toBeVisible();
    expect((await panelOf(page).boundingBox())!.width).toBeLessThan(1600 * 0.33 + 20);
    const controls = {
        field: panelOf(page).locator(`select:has(option[value="${FIELD}"])`),
        colour: panelOf(page).locator('select', { has: page.locator('option', { hasText: 'Color by...' }) }),
        sample: panelOf(page).getByRole('button', { name: /^Sample:/ }),
        reset: panelOf(page).getByTitle('Reset Zoom'),
        view2d: page.getByTestId('embeddings-view-2d'),
        view3d: page.getByTestId('embeddings-view-3d'),
        count: pointCount(page),
        label: flatLabel(page),
    };
    for (const [name, control] of Object.entries(controls)) {
        await expect(control, name).toBeVisible();
        // Inside the panel, on top at its middle, and its words not cut short.
        await expect.poll(() => control.evaluate(element => {
            const box = element.getBoundingClientRect();
            const within = element.closest('[data-testid="panel-embeddings"]')!.getBoundingClientRect();
            const top = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
            const whole = element.tagName === 'SELECT' || element.clientWidth === 0 || element.scrollWidth <= element.clientWidth + 1;
            return box.width >= 14 && box.left >= within.left - 0.5 && box.right <= within.right + 0.5 && !!top && element.contains(top) && whole;
        }), `${name} is cut off or covered`).toBe(true);
    }
    // The 3D view's hint is the longest line of the panel: it wraps inside it.
    await page.getByTestId('embeddings-view-3d').click();
    await expect(canvasOf(page)).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    const hint = page.getByTestId('embeddings-hint');
    await expect(hint).toContainText('Right-drag to move');
    await expect.poll(() => hint.evaluate(element => {
        const box = element.getBoundingClientRect();
        const within = element.closest('[data-testid="panel-embeddings"]')!.getBoundingClientRect();
        return box.left >= within.left - 0.5 && box.right <= within.right + 0.5;
    }), 'the hint is cut off').toBe(true);
});

test('in a narrow panel the SDK lines of the 3D view stay inside it, whatever the field is called', async ({ page }) => {
    // A name with no place to break, longer than the panel is wide in the lines' type.
    const long = 'e2e_layout_long_name_for_a_narrow_panel';
    const id = (await post('/datasets', { name: `e2e-layouts-narrow-sdk-${stamp()}` })).id as number;
    datasets.push(id);
    const { ids } = await post(`/datasets/${id}/samples`, {
        samples: FLAT.map((_, i) => ({
            filepath: `s3://e2e-layouts/narrow-sdk-${i}.jpg`,
            embeddings: { [long]: Array.from({ length: 4 }, (_, d) => Math.sin(i + d)) },
        })),
    });
    await post(`/datasets/${id}/embeddings/coordinates?field_name=${long}`, (ids as number[]).map((sampleId, i) => ({ sample_id: sampleId, x: FLAT[i][0], y: FLAT[i][1] })));
    await post(`/datasets/${id}/embeddings/recompute-viz-rank?field_name=${long}&full=true`);
    const layout = {
        id: 'root', type: 'group', direction: 'horizontal', children: [
            { id: 'left', type: 'leaf', data: { panelType: 'filters' }, size: 20 },
            { id: 'center', type: 'leaf', data: { panelType: 'grid' }, size: 47 },
            { id: 'right', type: 'leaf', data: { panelType: 'embeddings' }, size: 33 },
        ],
    };
    await page.addInitScript(stored => localStorage.setItem('fridge-panel-layout-v2', stored), JSON.stringify(layout));
    await openMap(page, id, { view: '3d' });
    const lines = page.getByTestId('embeddings-3d-none').locator('code');
    await expect(lines.last()).toContainText(long);
    for (const line of await lines.all()) {
        await expect.poll(() => line.evaluate(element => {
            const within = element.closest('[data-testid="panel-embeddings"]')!.getBoundingClientRect();
            // Every piece of the line, as it is laid out: one that runs out of the panel has a piece that ends beyond it.
            return [...element.getClientRects()].every(piece => piece.left >= within.left - 0.5 && piece.right <= within.right + 0.5)
                && element.scrollWidth <= element.clientWidth + 1;
        }), 'an SDK line runs out of the panel').toBe(true);
    }
});

// ---- rule 14: the view a flat map opens in ----

const OTHER = 'e2e_other';

/** A flat map of FIELD and, beside it, an ordinary 2D map of another field, on a "3D only" dataset. */
async function flatAndPlain(name: string): Promise<Made> {
    const id = (await post('/datasets', { name: `${name}-${stamp()}` })).id as number;
    datasets.push(id);
    const { ids } = await post(`/datasets/${id}/samples`, {
        samples: FLAT.map((_, i) => ({
            filepath: `s3://e2e-layouts/${name}-${i}.jpg`,
            embeddings: Object.fromEntries([FIELD, OTHER].map(field => [field, Array.from({ length: 4 }, (_, d) => Math.sin(i + d))])),
        })),
    });
    const made = { id, samples: ids as number[] };
    // The other field's 2D map is somebody's own upload: an ordinary map, whatever the setting.
    await post(`/datasets/${id}/embeddings/coordinates?field_name=${OTHER}`, made.samples.map((sampleId, i) => ({ sample_id: sampleId, x: FLAT[i][0], y: FLAT[i][1] })));
    await post(`/datasets/${id}/embeddings/recompute-viz-rank?field_name=${OTHER}&full=true`);
    await setDims(id, '3d');
    await uploadFlat(made);
    return made;
}

const pressed = (page: Page, view: '2d' | '3d') => expect(page.getByTestId(`embeddings-view-${view}`)).toHaveAttribute('aria-pressed', 'true');

// Rule 14.
test('a flat map opens in the 3D view and a map that is not flat in 2D; a view once chosen holds, also on another field', async ({ page }) => {
    const made = await flatAndPlain('e2e-layouts-opens');
    await page.goto(`/datasets/${made.id}`);
    const field = panelOf(page).locator(`select:has(option[value="${FIELD}"])`);
    await field.selectOption(FIELD);
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await pressed(page, '3d');
    await expect(canvasOf(page)).toHaveAttribute('data-view', '3d', { timeout: 15_000 });
    // Nobody has chosen a view: the other field's map, which is not flat, is shown in 2D, and the flat one in 3D again.
    await field.selectOption(OTHER);
    await pressed(page, '2d');
    await expect(flatLabel(page)).toHaveCount(0);
    await field.selectOption(FIELD);
    await pressed(page, '3d');
    // A choice holds for as long as the panel is open.
    await page.getByTestId('embeddings-view-2d').click();
    await expect(flatLabel(page)).toHaveText('2D view of the 3D layout');
    await field.selectOption(OTHER);
    await pressed(page, '2d');
    await field.selectOption(FIELD);
    await expect(flatLabel(page)).toHaveText('2D view of the 3D layout');
    await pressed(page, '2d');
});

// Rule 14.
test('a flat map opened with a 2D lasso on it in the filter opens in 2D, where the outline is seen', async ({ page }) => {
    const made = await flatMap('e2e-layouts-opens-lasso');
    const layoutId = (await readDataset(made.id)).map_layouts[FIELD];
    // The filter as the app keeps it for the dataset, written from another page (stale-lasso-helpers.ts).
    await page.goto('/');
    await page.evaluate(({ key, stage }) => {
        localStorage.setItem(key, JSON.stringify({
            viewStages: [stage], filterMode: 'simple', simpleFilters: {}, advancedFilters: { logic: 'AND', filters: [] },
            brushedIds: [], selectedIds: [], currentPolygon: null, selectionSource: 'Embeddings',
        }));
    }, {
        key: `fridge-filters-${made.id}`,
        stage: {
            type: 'filter', description: 'Embeddings Region',
            filter: { field: FIELD, operator: 'embedding_polygon', value: [[-1000, -1000], [1000, -1000], [1000, 1000], [-1000, 1000]], layout_id: layoutId },
        },
    });
    await page.goto(`/datasets/${made.id}`);
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await pressed(page, '2d');
    await expect(flatLabel(page)).toHaveText('2D view of the 3D layout');
});

// Rule 14.
test('without WebGL2 a flat map opens in 2D, as every map does', async ({ page }) => {
    await page.addInitScript(() => {
        const getContext = HTMLCanvasElement.prototype.getContext;
        HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, kind: string, ...rest: unknown[]) {
            return kind === 'webgl2' ? null : (getContext as (...given: unknown[]) => unknown).call(this, kind, ...rest);
        } as typeof getContext;
    });
    const made = await flatMap('e2e-layouts-opens-no-webgl');
    await page.goto(`/datasets/${made.id}`);
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await pressed(page, '2d');
    await expect(page.getByTestId('embeddings-view-3d')).toBeDisabled();
    await expect(flatLabel(page)).toHaveText('2D view of the 3D layout');
});

// ---- rule 11: the table ----

type Column = 'both' | 'bothFlat' | '2d' | '3d';
type Row = 'a field with no map' | '3D view, no 3D layout' | '3D view, a 3D layout with no point shown in it' | 'the count "N not in the 3D layout"';
interface Cell {
    /** The fit button's words (a string: exactly; a list: each contained), or null where there is no fit button. */
    button: string | string[] | null;
    /** The `dims` of the requests a click sends, in order; undefined: a request with no `dims`. */
    sends?: Array<2 | 3 | undefined>;
    says?: Array<string | RegExp>;
    saysNot?: string[];
    /** The SDK calls named, with <id> and <f> to fill in. */
    sdk?: string[];
    sdkNot?: string[];
    /** Rule 12's button stands here. */
    allow?: boolean;
}

const PLAIN_SDK = 'compute_visualization(field_name="<f>")';
const DIMS3_SDK = 'compute_visualization(field_name="<f>", dims=3)';
const ALLOW_SDK = 'client.update_dataset(<id>, map_dims="both")';

// null: the contract has no such state.
const CELLS: Record<Row, Record<Column, Cell | null>> = {
    'a field with no map': {
        both: { button: ['2D, then 3D'], sends: [2, 3], sdk: [PLAIN_SDK], sdkNot: ['dims='] },
        bothFlat: null,
        '2d': { button: 'Run UMAP reduction', sends: [undefined], sdk: [PLAIN_SDK], sdkNot: ['dims='] },
        '3d': { button: ['in 3D'], sends: [undefined], sdk: [PLAIN_SDK], sdkNot: ['dims='] },
    },
    '3D view, no 3D layout': {
        both: { button: 'Make 3D layout', sends: [3], says: ['has no 3D layout yet', 'Making it leaves the 2D map as it is'], sdk: [DIMS3_SDK] },
        bothFlat: null,
        '2d': { button: null, allow: true, says: ['maps are 2D only'], sdk: [ALLOW_SDK, DIMS3_SDK] },
        '3d': { button: 'Fit this map in 3D', sends: [undefined], says: ['replaced by the view of its 3D layout'], saysNot: ['leaves the 2D map as it is'], sdk: [PLAIN_SDK], sdkNot: ['dims=3'] },
    },
    '3D view, a 3D layout with no point shown in it': {
        both: { button: 'Make the 3D layout again', sends: [3], says: ['The 2D map stays as it is'], sdk: [DIMS3_SDK] },
        bothFlat: { button: 'Make the 3D layout again', sends: [3], says: ['seen from one side', 'follows it'], saysNot: ['The 2D map stays', 'leaves the 2D map'], sdk: [DIMS3_SDK] },
        '2d': { button: null, allow: true, says: ['maps are 2D only', /removed at (its|the map.s) next fit/], saysNot: ['The 2D map stays'], sdk: [ALLOW_SDK, DIMS3_SDK] },
        '3d': { button: 'Fit this map in 3D', sends: [undefined], says: ['widest side'], saysNot: ['The 2D map stays'], sdk: [PLAIN_SDK], sdkNot: ['dims=3'] },
    },
    // Here `says` and `sdk` are read in the count's title, and there is no button.
    'the count "N not in the 3D layout"': {
        both: { button: null, says: ['They are on the 2D map', 'Fitting the 3D layout again places them'], sdk: [DIMS3_SDK] },
        bothFlat: { button: null, says: [/placed at the map.s next fit/], saysNot: ['They are on the 2D map'] },
        '2d': { button: null, says: ['on the 2D map', /removed at the map.s next fit/], sdkNot: ['dims=3'] },
        '3d': { button: null, says: [/fitting the map again places them/i], sdk: [PLAIN_SDK], sdkNot: ['dims=3'] },
    },
};

const fill = (text: string, id: number) => text.replaceAll('<id>', String(id)).replaceAll('<f>', FIELD);
const bodiesFor = (sends: Array<2 | 3 | undefined>) => sends.map(dims => ({ field_name: FIELD, ...(dims ? { dims } : {}) }));

/** Makes the cell's state and brings the page to it; the element whose words are read. */
async function reach(page: Page, row: Row, column: Column): Promise<{ id: number; where: Locator }> {
    const dims: MapDims = column === 'bothFlat' ? 'both' : column;
    if (row === 'a field with no map') {
        const made = await withVectors('e2e-layouts-cell');
        await setDims(made.id, dims);
        await page.goto(`/datasets/${made.id}`);
        const where = page.getByTestId('embeddings-empty-no-points');
        await expect(where).toBeVisible({ timeout: 30_000 });
        return { id: made.id, where };
    }
    if (row === '3D view, no 3D layout') {
        const made = await plainMap('e2e-layouts-cell');
        await setDims(made.id, dims);
        await openMap(page, made.id, { view: '3d' });
        await expect(none(page)).toBeVisible();
        return { id: made.id, where: none(page) };
    }
    const made = await partialMap('e2e-layouts-cell');
    await setDims(made.id, dims);
    if (column === 'bothFlat') await sayFlat(page, made.id);
    if (row === '3D view, a 3D layout with no point shown in it') {
        // The filter shows the two points that have no place in the layout.
        await openMap(page, made.id, { view: '3d', query: `?q=${encodeURIComponent('batch = "new"')}`, count: COUNT - PLACED });
        await expect(none(page)).toBeVisible();
        return { id: made.id, where: none(page) };
    }
    // A map said to be flat opens in the 3D view (rule 14), which counts the points it draws: the placed ones.
    await openMap(page, made.id, column === 'bothFlat' ? { view: '3d', count: PLACED } : {});
    await page.getByTestId('embeddings-view-3d').click();
    const chip = page.getByTestId('embeddings-3d-missing');
    await expect(chip).toHaveText(`${COUNT - PLACED} not in the 3D layout`, { timeout: 15_000 });
    return { id: made.id, where: chip };
}

for (const [row, columns] of Object.entries(CELLS) as Array<[Row, Record<Column, Cell | null>]>) {
    for (const [column, cell] of Object.entries(columns) as Array<[Column, Cell | null]>) {
        if (!cell) continue;
        // Rule 11.
        test(`fitting words, ${row}, ${column === 'bothFlat' ? 'both, map still flat' : column}`, async ({ page }) => {
            const { id, where } = await reach(page, row, column);
            const inTitle = row === 'the count "N not in the 3D layout"';
            const expectWords = async (words: string | RegExp, has: boolean) => {
                const wanted = typeof words === 'string' ? new RegExp(words.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')) : words;
                if (inTitle) await (has ? expect(where) : expect(where).not).toHaveAttribute('title', wanted);
                else await (has ? expect(where) : expect(where).not).toContainText(wanted);
            };
            for (const words of cell.says ?? []) await expectWords(words, true);
            for (const words of cell.saysNot ?? []) await expectWords(words, false);
            for (const call of cell.sdk ?? []) await expectWords(fill(call, id), true);
            for (const call of cell.sdkNot ?? []) await expectWords(call, false);
            if (inTitle) return;

            const button = page.getByTestId(row === 'a field with no map' ? 'embeddings-run-reduction' : 'embeddings-make-3d');
            if (cell.allow) await expect(page.getByTestId('embeddings-allow-3d')).toHaveText(ALLOW_3D);
            else await expect(page.getByTestId('embeddings-allow-3d')).toHaveCount(0);
            if (cell.button === null) {
                await expect(page.getByTestId('embeddings-make-3d')).toHaveCount(0);
                return;
            }
            if (typeof cell.button === 'string') await expect(button).toHaveText(cell.button);
            else for (const words of cell.button) await expect(button).toContainText(words);
            const bodies = await answerFits(page);
            await button.click();
            await expect.poll(() => bodies).toEqual(bodiesFor(cell.sends!));
        });
    }
}

// ---- rule 11a: the second fit under "2D and 3D" ----

async function startBothFits(page: Page, second: (route: Route, made: Made) => Promise<void>) {
    const made = await withVectors('e2e-layouts-two-fits');
    await setDims(made.id, 'both');
    const bodies: unknown[] = [];
    let release = () => {};
    const held = new Promise<void>(resolve => { release = resolve; });
    await page.route('**/embeddings/reduce', async route => {
        bodies.push(route.request().postDataJSON());
        if (bodies.length === 1) {
            await upload2d(made);
            await rank(made.id);
            return route.fulfill({ json: { dims: 2, total_embeddings: COUNT, reduced: COUNT, not_on_map: 0 } });
        }
        await held;
        await second(route, made);
    });
    await page.goto(`/datasets/${made.id}`);
    await page.getByTestId('embeddings-run-reduction').click();
    await expect.poll(() => bodies.length, { timeout: 20_000 }).toBe(2);
    expect(bodies).toEqual(bodiesFor([2, 3]));
    return { made, bodies, release };
}

// Rule 11a.
test('while the second fit runs the 2D map is shown, the first row and the 3D view say so, and no second fit is offered', async ({ page }) => {
    const { made, bodies, release } = await startBothFits(page, async (route, map) => {
        await post(`/datasets/${map.id}/embeddings/coordinates3?field_name=${FIELD}`, places3(map.samples));
        await route.fulfill({ json: { dims: 3, total_embeddings: COUNT, reduced: COUNT, not_on_map: 0 } });
    });
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    const first = page.getByTestId('embeddings-fitting-3d');
    await expect(first).toContainText(FITTING_3D);
    await page.getByTestId('embeddings-view-3d').click();
    await expect(none(page)).toContainText(FITTING_3D);
    await expect(page.locator('[data-testid="embeddings-make-3d"]:enabled')).toHaveCount(0);
    expect(bodies).toHaveLength(2);
    release();
    await expect(first).toHaveCount(0, { timeout: 20_000 });
    await expect(canvasOf(page)).toHaveAttribute('data-view', '3d', { timeout: 20_000 });
    await expect(none(page)).toHaveCount(0);
    expect((await readDataset(made.id)).map_layouts3[FIELD]).toBeTruthy();
});

// Rule 11a.
test('a second fit that fails says under the 3D button that the 2D map is stored and the 3D layout is not', async ({ page }) => {
    const words = 'The fit ran out of memory';
    const { release } = await startBothFits(page, route => route.fulfill({ status: 500, json: { detail: words } }));
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await page.getByTestId('embeddings-view-3d').click();
    await expect(none(page)).toContainText(FITTING_3D);
    release();
    const failure = page.getByTestId('embeddings-make-3d-error');
    await expect(failure).toContainText(words);
    await expect(failure).toContainText('2D map is stored');
    await expect(failure).toContainText('3D layout is not');
    await expect(page.getByTestId('embeddings-make-3d')).toHaveText('Make 3D layout');
    await expect(page.getByTestId('embeddings-make-3d')).toBeEnabled();
    await expect(page.getByTestId('embeddings-fitting-3d')).toHaveCount(0);
});

// Rule 11a.
test('a second fit that fails is said in the first row while the 2D map is shown, until the 3D view was opened', async ({ page }) => {
    const words = 'The fit ran out of memory';
    const { release } = await startBothFits(page, route => route.fulfill({ status: 500, json: { detail: words } }));
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await expect(page.getByTestId('embeddings-view-2d')).toHaveAttribute('aria-pressed', 'true');
    await expect(page.getByTestId('embeddings-fitting-3d')).toContainText(FITTING_3D);
    release();
    // The panel stays in 2D: the line that said a fit was running does not just go.
    const notMade = page.getByTestId('embeddings-3d-not-made');
    await expect(notMade).toHaveText('3D layout not made');
    await expect(notMade).toHaveAttribute('title', new RegExp(words));
    await expect(notMade).toHaveAttribute('title', /2D map is stored/);
    await expect(page.getByTestId('embeddings-fitting-3d')).toHaveCount(0);
    await expect(page.getByTestId('embeddings-view-2d')).toHaveAttribute('aria-pressed', 'true');
    // The 3D view says it in full; once it was opened the first row says it no more.
    await page.getByTestId('embeddings-view-3d').click();
    await expect(page.getByTestId('embeddings-make-3d-error')).toContainText(words);
    await page.getByTestId('embeddings-view-2d').click();
    await expect(page.getByTestId('embeddings-view-2d')).toHaveAttribute('aria-pressed', 'true');
    await expect(notMade).toHaveCount(0);
});

// ---- rule 12: "Allow 3D layouts" ----

// Rule 12.
test('on a "2D only" dataset a manager allows 3D layouts with one button, which changes the setting and fits nothing', async ({ page }) => {
    const made = await plainMap('e2e-layouts-allow');
    const sent = patchesOf(page, made.id);
    const bodies = await answerFits(page);
    await openMap(page, made.id, { view: '3d' });
    const allow = page.getByTestId('embeddings-allow-3d');
    await expect(allow).toHaveText(ALLOW_3D);
    await expect(none(page)).toContainText('all embeddings maps');
    await expect(none(page)).toContainText('twice as long');
    await allow.click();
    await expect(page.getByTestId('embeddings-make-3d')).toHaveText('Make 3D layout');
    await expect(none(page)).toContainText('Making it leaves the 2D map as it is');
    await expect(allow).toHaveCount(0);
    expect(sent).toEqual([{ map_dims: 'both' }]);
    expect(bodies).toEqual([]);
    await expect.poll(async () => (await readDataset(made.id)).map_dims).toBe('both');
});

// Rule 12.
test('below manage there is no button to allow 3D layouts: a manager can do it in Dataset Settings', async ({ browser }) => {
    const made = await plainMap('e2e-layouts-allow-editor');
    const { page } = await userAt(browser, made.id, 'edit');
    await openMap(page, made.id, { view: '3d' });
    await expect(none(page)).toContainText('manager');
    await expect(none(page)).toContainText('Dataset Settings');
    await expect(page.getByTestId('embeddings-allow-3d')).toHaveCount(0);
    await expect(page.getByTestId('embeddings-make-3d')).toHaveCount(0);
});

// Rules 9 and 12: the group's code, so its refusals in the server's words.
test('"Allow 3D layouts" refused by the server shows the server\'s words', async ({ browser }) => {
    const made = await plainMap('e2e-layouts-allow-refused');
    const { page, user } = await userAt(browser, made.id, 'manage');
    await openMap(page, made.id, { view: '3d' });
    const allow = page.getByTestId('embeddings-allow-3d');
    await expect(allow).toBeVisible();
    await share(cookie, made.id, { user_id: user.id }, 'edit');
    await allow.click();
    await expect(none(page)).toContainText(REASON.manage);
    expect((await readDataset(made.id)).map_dims).toBe('2d');
});

// ---- rule 13: the server's own fit, refused or with a warning ----

// Rules 13 and 21: the server's own 422, the setting changed behind the page's back.
test('a 3D fit the setting no longer has shows the server\'s words under the button', async ({ page }) => {
    const made = await plainMap('e2e-layouts-422');
    await setDims(made.id, 'both');
    await openMap(page, made.id, { view: '3d' });
    const button = page.getByTestId('embeddings-make-3d');
    await expect(button).toHaveText('Make 3D layout');
    await setDims(made.id, '2d');
    await button.click();
    await expect(page.getByTestId('embeddings-make-3d-error')).toContainText(
        "This dataset's layouts setting (map_dims) is '2d', which has no 3D layout. A manager of the dataset can change that");
});

// Rule 13. Stand-ins: the server refuses these only for a map too large or a fit under way.
const REFUSALS: Array<{ name: string; dims: MapDims; status: number; words: string; code?: string }> = [
    { name: 'a map too large', dims: '2d', status: 413, words: `9000000 vectors exceeds the in-process reduce limit; use the SDK Dataset(name).compute_visualization(field_name='${FIELD}')` },
    { name: 'a setting changed during the fit', dims: '3d', status: 409, code: 'map_dims_changed', words: "Nothing was stored: the setting changed. The request names map_dims '3d', and the dataset has 'both' now" },
    { name: 'a busy dataset', dims: '3d', status: 409, code: 'dataset_busy', words: "The dataset's maps are being written; change it again shortly" },
];
for (const refused of REFUSALS) {
    // Rule 13.
    test(`${refused.name}: the refusal of a fit is shown under the button, under "${CHOICE[refused.dims]}"`, async ({ page }) => {
        const made = await withVectors('e2e-layouts-refused');
        await setDims(made.id, refused.dims);
        await page.route('**/embeddings/reduce', route => route.fulfill({ status: refused.status, json: { detail: refused.words, code: refused.code } }));
        await page.goto(`/datasets/${made.id}`);
        const button = page.getByTestId('embeddings-run-reduction');
        await button.click();
        await expect(page.getByTestId('embeddings-run-reduction-error')).toContainText(refused.words, { timeout: 30_000 });
        await expect(button).toBeEnabled();
    });
}

const WARNING = `Nothing was removed: the layout of '${FIELD}' is not the one this fit stored (another was stored since)`;

// Rule 13. A stand-in: the server warns only when a layout was stored while it fitted.
test('a fit answered with a warning shows it, not as a failure, until the next fit', async ({ page }) => {
    const made = await withVectors('e2e-layouts-warning-next');
    let asked = 0;
    await page.route('**/embeddings/reduce', async route => {
        asked += 1;
        if (asked === 2) {
            await upload2d(made);
            await rank(made.id);
        }
        await route.fulfill({ json: { total_embeddings: COUNT, ...(asked === 1 ? { warning: WARNING } : {}) } });
    });
    await page.goto(`/datasets/${made.id}`);
    const button = page.getByTestId('embeddings-run-reduction');
    await button.click();
    const warning = page.getByTestId('embeddings-fit-warning');
    await expect(warning).toContainText(WARNING);
    await expect(page.getByTestId('embeddings-run-reduction-error')).toHaveCount(0);
    await button.click();
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await expect(warning).toHaveCount(0);
});

// Rule 13. A stand-in, as above, for the usual case: the 2D layout is stored, and the map replaces the empty state.
test('a warning of a fit stays in sight once the map it stored is shown', async ({ page }) => {
    const made = await withVectors('e2e-layouts-warning-map');
    await page.route('**/embeddings/reduce', async route => {
        await upload2d(made);
        await rank(made.id);
        await route.fulfill({ json: { total_embeddings: COUNT, warning: WARNING } });
    });
    await page.goto(`/datasets/${made.id}`);
    await page.getByTestId('embeddings-run-reduction').click();
    await expect(pointCount(page)).toHaveText(new RegExp(`^${COUNT} points`), { timeout: 30_000 });
    await expect(page.getByTestId('embeddings-fit-warning')).toContainText(WARNING);
});

// ---- rule 15: a revert that keeps the present setting ----

// Rule 15.
test('a revert that keeps the present setting shows the server\'s sentence as a note, not a failure', async ({ page }) => {
    const made = await plainMap('e2e-layouts-revert');
    await setDims(made.id, '3d');
    await post(`/datasets/${made.id}/versions`, { name: 'three-d' });
    await setDims(made.id, '2d');
    await post(`/datasets/${made.id}/schedules`, { target: FIELD });
    await post(`/datasets/${made.id}/samples`, { samples: [{ filepath: 's3://e2e-layouts/added-since.jpg' }] });
    const messages: string[] = [];
    page.on('dialog', question => { messages.push(question.message()); void question.accept(); });

    await page.goto(`/datasets/${made.id}`);
    await expectTotal(page, COUNT + 1);
    const dialog = await openSettings(page);
    await dialog.getByRole('button', { name: 'Versions', exact: true }).click();
    await dialog.getByLabel(/Also restore the dataset's settings/).check();
    await dialog.getByRole('button', { name: 'Revert to this snapshot' }).first().click();

    const note = dialog.getByTestId('version-revert-note');
    await expect(note).toContainText(
        `The layouts setting (map_dims) stays '2d', not the version's '3d': the map of '${FIELD}' has a re-fit scheduled`);
    await expect(note).not.toHaveAttribute('role', 'alert');
    await expectTotal(page, COUNT);
    expect(messages).toHaveLength(1);  // the revert's question, and no alert of a failure
    expect((await readDataset(made.id)).map_dims).toBe('2d');
});

// ---- rule 16: the schedule form ----

const SCHEDULE_REFUSALS: Array<{ name: string; dims: MapDims; make: () => Promise<Made>; words: string }> = [
    {
        name: 'on a "3D only" dataset', dims: '3d',
        make: async () => { const made = await plainMap('e2e-layouts-sched-3d'); await setDims(made.id, '3d'); return made; },
        words: `The map of '${FIELD}' cannot be re-fitted: this dataset's layouts setting (map_dims) is '3d', and re-fits make 2D layouts`,
    },
    {
        name: 'for a map that is still flat', dims: '2d',
        make: () => flatMap('e2e-layouts-sched-flat', '2d'),
        words: `The map of '${FIELD}' cannot be re-fitted yet: it is flat`,
    },
];
for (const refused of SCHEDULE_REFUSALS) {
    // Rules 16 and 21: the server's own refusal.
    test(`the schedule form shows the server's refusal ${refused.name}`, async ({ page }) => {
        const made = await refused.make();
        await openDataset(page, made.id);
        await page.getByTestId('open-job-history').click();
        const jobs = page.getByTestId('job-history-dialog');
        await jobs.getByTestId('jobs-schedules-tab').click();
        const schedules = jobs.getByTestId('dataset-schedules');
        await schedules.getByTestId('add-schedule').click();
        const form = schedules.getByTestId('schedule-form');
        await expect(form.getByTestId('schedule-target')).toHaveValue(FIELD);
        await form.getByTestId('schedule-save').click();
        await expect(form.getByRole('alert')).toContainText(refused.words);
        await expect(schedules.getByTestId('schedule-row')).toHaveCount(0);
    });
}

// ---- rule 21: a patch map is as before under every value ----

const SCALE = 'e2e_patch_2x2';        // a patch map with a 3D layout that lacks one tile
const BARE_SCALE = 'e2e_bare_patch_1x1';  // a patch map without

for (const dims of DIMS) {
    // Rules 17 and 21.
    test(`patch maps say and offer what they did before, under "${CHOICE[dims]}"`, async ({ page }) => {
        const id = (await post('/datasets', { name: `e2e-layouts-patch-${stamp()}` })).id as number;
        datasets.push(id);
        const tiles = ['r0c0', 'r0c1', 'r1c0', 'r1c1'].map(tile => `${SCALE}_${tile}`);
        const fields = [...tiles, `${BARE_SCALE}_r0c0`];
        const { ids } = await post(`/datasets/${id}/samples`, {
            samples: [0, 1, 2].map(s => ({
                filepath: `s3://e2e-layouts-patch/s${s}.jpg`,
                embeddings: Object.fromEntries(fields.map((field, f) => [field, Array.from({ length: 4 }, (_, d) => Math.sin(s * 10 + f + d))])),
            })),
        });
        const samples = ids as number[];
        for (const [t, field] of fields.entries()) {
            await post(`/datasets/${id}/embeddings/coordinates?field_name=${field}`, samples.map((sampleId, s) => ({ sample_id: sampleId, x: s * 4 + t, y: s + t })));
        }
        for (const [t, field] of tiles.entries()) {
            await post(`/datasets/${id}/embeddings/coordinates3?field_name=${field}`,
                samples.filter((_, s) => t > 0 || s > 0).map((sampleId, s) => ({ sample_id: sampleId, x3: s * 4 + t, y3: s, z3: t })));
        }
        await setDims(id, dims);

        await page.goto(`/datasets/${id}`);
        const select = panelOf(page).locator(`select:has(option[value="${SCALE}"])`);
        await select.selectOption(BARE_SCALE);
        await expect(pointCount(page)).toHaveText('3 points', { timeout: 30_000 });
        await page.getByTestId('embeddings-view-2d').click();
        await expect(flatLabel(page)).toHaveCount(0);
        await page.getByTestId('embeddings-view-3d').click();
        await expect(none(page)).toContainText('has no 3D layout yet');
        await expect(none(page)).toContainText('Making it leaves the 2D map as it is');
        await expect(none(page)).toContainText(`compute_visualization(field_name="${BARE_SCALE}", dims=3)`);
        await expect(none(page)).not.toContainText('maps are 2D only');
        await expect(page.getByTestId('embeddings-make-3d')).toHaveCount(0);
        await expect(page.getByTestId('embeddings-allow-3d')).toHaveCount(0);

        await select.selectOption(SCALE);
        const missing = page.getByTestId('embeddings-3d-missing');
        await expect(missing).toHaveText('1 not in the 3D layout', { timeout: 30_000 });
        await expect(missing).toHaveAttribute('title', /They are on the 2D map\. Fitting the 3D layout again places them/);
        await expect(missing).toHaveAttribute('title', new RegExp(`compute_visualization\\(field_name="${SCALE}", dims=3\\)`));

        const dialog = await openSettings(page);
        await expectChosen(dialog, dims);
        await expect(willRemove(dialog)).toHaveCount(0);
    });
}
