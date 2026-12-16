import { expect, type Locator, type Page, type Route } from '@playwright/test';
import { apiFetch } from './api';

// Helpers of e2e/reload-keeps-filters*.spec.ts: a reload keeps the filters just applied. Everything here reads what a
// person or another page can see (totals, chips, the address, a new tab), what a script at a document's start reads,
// or the browser's own history (the state the page wrote on its entries included); nothing reads the page's internals.

export const TOTAL = 12;  // each dataset these specs make
export const chips = (page: Page) => page.getByTestId('query-stage-chip');
export const parameters = (page: Page) => Object.fromEntries(new URL(page.url()).searchParams);
// The address's parameters, once they are `expected`: the page writes an address after its entry, asynchronously.
export async function expectAddress(page: Page, expected: Record<string, unknown>) {
    await expect.poll(() => parameters(page)).toEqual(expected);
}
// The address shown, as a path and query.
export const shown = (page: Page) => page.evaluate(() => `${location.pathname}${location.search}`);
export const historyLength = (page: Page) => page.evaluate(() => window.history.length);

export async function addIdxStage(page: Page, op: string, value: string) {
    await page.getByRole('button', { name: 'Add Filter' }).click();
    await page.getByPlaceholder('Search fields to filter by...').fill('idx');
    await page.locator('[data-radix-popper-content-wrapper] button:has(span:text-is("idx"))').click();
    const editor = page.locator('[data-radix-popper-content-wrapper]');
    await editor.locator('select').nth(1).selectOption(op);
    await editor.getByPlaceholder('Value...').fill(value);
    await editor.getByRole('button', { name: 'Apply' }).click();
}

// --- Datasets of their own ---

/** A dataset of TOTAL samples, `idx` 0 to TOTAL - 1, each located; its field statistics made before a page opens it. */
export async function createDataset(cookie: string, name: string): Promise<number> {
    const id = (await apiFetch(cookie, '/datasets', { method: 'POST', body: JSON.stringify({ name }) })).id;
    await apiFetch(cookie, `/datasets/${id}/samples`, {
        method: 'POST',
        body: JSON.stringify({
            samples: Array.from({ length: TOTAL }, (_, i) => ({
                filepath: `s3://${name}/${i}.jpg`,
                metadata: { idx: i },
                location: { type: 'Point', coordinates: [-100 + i * 0.01, 40 + i * 0.01] },
            })),
        }),
    });
    await apiFetch(cookie, `/datasets/${id}/refresh-stats`, { method: 'POST' });
    return id;
}

/** A public saved view of filters on `idx`, each [operator, value]. */
export async function createView(cookie: string, datasetId: number, name: string, filters: Array<[string, number]>) {
    const stages = filters.map(([operator, value]) => ({
        type: 'filter', description: `idx ${operator} ${value}`, filter: { field: 'idx', operator, value },
    }));
    const view = await apiFetch(cookie, `/datasets/${datasetId}/views`, {
        method: 'POST',
        body: JSON.stringify({
            name, is_public: true,
            content: { filters: { logic: 'AND', filters: stages.map((stage) => stage.filter) }, viewStages: stages },
        }),
    });
    return { id: view.id as number, slug: view.slug as string, name };
}

// --- Requests held ---

// Every gate a test opened: the specs' afterEach lets them all go, so no request waits past its test.
const gates: Array<() => void> = [];
export function releaseAll() {
    for (const release of gates.splice(0)) release();
}

function gate(): { wait: Promise<void>; release: () => void } {
    let release!: () => void;
    const wait = new Promise<void>((resolve) => { release = resolve; });
    gates.push(release);
    return { wait, release };
}

export interface Held {
    /** How many requests were held so far (those `which` picks, when given). */
    asked: (which?: (route: Route) => boolean) => number;
    /** Lets every held request go, and every later one through. */
    release: () => void;
}

/** Holds the page's requests to `url` that `which` picks (all, by default) until released. */
export async function hold(page: Page, url: string, which: (route: Route) => boolean = () => true): Promise<Held> {
    const { wait, release } = gate();
    const held: Route[] = [];
    let released = false;
    await page.route(url, async (route) => {
        if (!released && which(route)) {
            held.push(route);
            await wait;
        }
        await route.continue().catch(() => undefined);  // a request of a page since gone
    });
    return {
        asked: (pick = () => true) => held.filter(pick).length,
        release: () => {
            released = true;
            release();
        },
    };
}

type Filter = { field?: string; operator?: string; value?: unknown; filters?: Filter[] };

/** Whether a filter_query/format request's filters (a parse request's: the filters it reads back) hold
 * `idx <operator> <value>`, at any depth (a stage's filter may be a group). */
export function asksFor(route: Route, operator: string, value: number): boolean {
    let body: { filters?: Filter[]; current?: Filter[] } | null = null;
    try {
        body = route.request().postDataJSON();
    } catch {
        return false;
    }
    const holds = (f: Filter): boolean => (f.field === 'idx' && f.operator === operator && String(f.value) === String(value))
        || (f.filters ?? []).some(holds);
    return (body?.filters ?? body?.current ?? []).some(holds);
}

// --- The current entry ---

/** The current history entry, as the page wrote it. */
export interface Entry {
    // The entry is the page's (marked `_fridge`); the rest is empty when it isn't.
    own: boolean;
    // Its applied stages, each as its rules ("idx >= 6"; a stage's filter may be a group, its rules joined with AND).
    stages: string[];
    // How many samples it holds selected.
    selected: number;
    // Whether it holds a map region drawn.
    polygon: boolean;
}
export const entry = (page: Page) => page.evaluate((): Entry => {
    const rules = (f: Filter | undefined): string[] => (
        !f ? [] : f.field ? [`${f.field} ${f.operator} ${String(f.value)}`] : (f.filters ?? []).flatMap(rules)
    );
    const state = window.history.state;
    const own = state?._fridge === true;
    return {
        own,
        stages: own ? (state.viewStages ?? []).map((stage: { filter?: Filter }) => rules(stage.filter).join(' AND ')) : [],
        selected: own ? (state.selectedIds ?? []).length : 0,
        polygon: own && state.currentPolygon != null,
    };
});
/**
 * Waits until the current entry is the page's and holds `expected`: the entry of the change just made is written. The
 * page writes it a while after the change (its writes are debounced), so neither a longer history (an earlier change's
 * entry pushed meanwhile) nor a request the page made says that it is.
 */
export async function expectEntry(page: Page, expected: Partial<Omit<Entry, 'own'>>) {
    await expect.poll(() => entry(page)).toMatchObject({ own: true, ...expected });
}

/**
 * Holds the document request of the next reload of the dataset page, once armed. Each step goes in `log` ('reload
 * request' when the reload's request arrives), beside the page's own lines (recordHistoryWrites).
 */
export async function holdReload(page: Page, datasetId: number, log: string[]) {
    const { wait, release } = gate();
    let armed = false;
    await page.route((url) => url.pathname === `/datasets/${datasetId}`, async (route) => {
        if (armed && route.request().isNavigationRequest()) {
            armed = false;
            log.push('reload request');
            await wait;
        }
        await route.continue().catch(() => undefined);
    });
    return { arm: () => { armed = true; }, release };
}

// --- Readings ---

/** What a document finds at its start, before any of the page's own scripts run. */
export interface AtStart {
    stateNull: boolean;
    // The entry's state is the page's (marked `_fridge`).
    ownState: boolean;
    shown: string;
    // The document's navigation entry: its type, and the address it was loaded from.
    type?: string;
    name?: string;
    // The Navigation API's key of the current entry, where the browser has the API.
    navKey?: string;
    hasNavigation: boolean;
}

/** Records, in every document the page loads from now on, what it finds at its start (read with atStart). */
export async function recordAtStart(page: Page) {
    await page.addInitScript(() => {
        const nav = (window as unknown as { navigation?: { currentEntry?: { key?: string } } }).navigation;
        const entry = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined;
        const state = window.history.state as { _fridge?: unknown } | null;
        (window as unknown as { __reloadSpecAtStart: unknown }).__reloadSpecAtStart = {
            stateNull: state === null,
            ownState: state?._fridge === true,
            shown: `${location.pathname}${location.search}`,
            type: entry?.type,
            name: entry?.name,
            navKey: nav?.currentEntry?.key,
            hasNavigation: 'navigation' in window,
        };
    });
}
export const atStart = (page: Page) => page.evaluate(() => (window as unknown as { __reloadSpecAtStart: AtStart }).__reloadSpecAtStart);

/**
 * Every history write given an address, from now on and in every document, Next's own included (its history patch
 * calls through to these), and each document's beforeunload, in `log` in the order the page made them.
 */
export async function recordHistoryWrites(page: Page, log: string[]) {
    await page.exposeBinding('reloadSpecLog', (_source, line: string) => { log.push(line); });
    await page.addInitScript(() => {
        const say = (line: string) => {
            void (window as unknown as { reloadSpecLog?: (line: string) => Promise<void> }).reloadSpecLog?.(line);
        };
        for (const name of ['pushState', 'replaceState'] as const) {
            const write = window.history[name].bind(window.history);
            window.history[name] = (data: unknown, unused: string, url?: string | URL | null) => {
                if (url) say(`${name} ${String(url)}`);
                write(data, unused, url);
            };
        }
        window.addEventListener('beforeunload', () => say('beforeunload'));
    });
}
/** Whether a line of recordHistoryWrites is a write of an address whose q= is `q`. */
export function writesQuery(line: string, q: string): boolean {
    const space = line.indexOf(' ');
    if (space < 0 || !['replaceState', 'pushState'].includes(line.slice(0, space))) return false;
    return new URL(line.slice(space + 1), 'http://x').searchParams.get('q') === q;
}

// --- The fault ---

/**
 * The fault, made on purpose: as the reload begins (in beforeunload), the browser's own History.prototype.replaceState,
 * not the router's, puts another address on the entry. The browser then reloads the address from before that write
 * and gives the page none of the entry's state. Checks that this is what happened: a reload, of
 * the address shown before it, with no state at the document's start (recordAtStart first). Returns that address.
 */
export async function reloadWithStateDropped(page: Page): Promise<string> {
    const before = await shown(page);
    await page.evaluate(() => {
        window.addEventListener('beforeunload', () => {
            const state = { ...(window.history.state ?? {}), reloadSpecDropped: true };
            const other = `${location.pathname}${location.search}${location.search ? '&' : '?'}reload-spec-drop=1`;
            History.prototype.replaceState.call(window.history, state, '', other);
        }, { once: true });
    });
    await page.reload();
    const start = await atStart(page);
    expect(start.type, 'the document was loaded by a reload').toBe('reload');
    expect(start.shown, 'the reload loaded the address it began with').toBe(before);
    expect(start.stateNull, 'the browser gave the reloaded page no state').toBe(true);
    return before;
}

// --- The map ---

/** The map in the embeddings panel's place; false where no Mapbox token is configured. */
export async function showMap(page: Page): Promise<Locator | null> {
    await page.getByTestId('panel-embeddings').getByTestId('panel-type-select').selectOption('map');
    const map = page.getByTestId('panel-map');
    const noToken = map.getByText(/NEXT_PUBLIC_MAPBOX_TOKEN/);
    await expect(noToken.or(map.getByRole('button', { name: 'Zoom to Data' })).first()).toBeVisible({ timeout: 20_000 });
    if (await noToken.isVisible()) return null;
    await expect(map.getByText('Loading map data...')).toHaveCount(0, { timeout: 20_000 });
    return map;
}

/** Whether the draw tool is drawing. It sets the map's classes when it next renders, so the mouse moves first. */
async function isDrawing(page: Page, mapEl: Locator, at: { x: number; y: number }): Promise<boolean> {
    await page.mouse.move(at.x + 4, at.y + 4);
    await page.mouse.move(at.x, at.y + 8);
    return expect(mapEl).toHaveClass(/mode-draw_polygon/, { timeout: 1_000 }).then(() => true, () => false);
}

/** Draws a square round the middle of the canvas and finishes it with Enter (as e2e/polygon-across-180.spec.ts). */
export async function drawSquare(page: Page, map: Locator) {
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
