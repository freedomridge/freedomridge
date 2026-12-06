// Helpers of the grid's masks specs (contract g13, pull request (b): section 5, the grid's side of rules 4.3 and 4.4,
// the lines of sections 9 and 10 that name pull request (b)). They stand beside masks-list-helpers.ts (pull request
// (a)'s), whose pictures, datasets and canvas reading they use.
//
// Names the page shows a test, chosen here where the contract leaves the choice (the spec notes list them):
// - a cell's one canvas of a field's masks has data-testid="masks-canvas-<field>" inside the cell
//   (data-testid="grid-cell"), as the sample view's has (9.2);
// - a cell with a mask that is not drawn (11.3) holds data-testid="cell-mask-missing", whose `title` is its hover text.
// A cell is found by its image: the img inside it whose src is the sample's media address.
import { expect, type Locator, type Page, type Request, type Route } from '@playwright/test';
import {
    PRODUCTION_BUILD, centre, colorsAt, maskFile, plantDataset, removeDataset, shows, type Answer, type Metadata, type Planted,
    type Rect, type Size,
} from './masks-list-helpers';

// --- The media route, answered from the test's own files and pictures ---

export interface MaskAsk {
    sampleId: number; field: string; element: string | null; versionId: string | null;
    w: string | null; crop: string | null; at: number;
}
export interface ImageAsk { sampleId: number; w: string | null; retry: string | null; at: number }
export interface Held { sampleId: number; element: string | null; request: Request; route: Route; answer: () => Promise<void> }
/** What a sample's image request is answered with, in turn (the last again for any after): 'picture', a status, or
 * 'hold' (kept until the test lets it go). */
export type ImageAnswer = 'picture' | 'hold' | number;

export interface GridAnswers {
    /** Each sample's metadata as the route reads it, by sample id. */
    metadata: Record<number, Metadata>;
    /** A sample's picture: the thumbnail when the request asks for a width (`w`), else the whole image. */
    picture: (sampleId: number, thumbnail: boolean) => Buffer;
    /** Each sample's image answers in turn; a sample not named here is answered its picture. */
    images?: Record<number, ImageAnswer[]>;
    /** The mask files by path: an answer, answers in turn, or a function of the ms since the file's first request. */
    files: Record<string, Answer | Answer[] | ((sinceFirst: number) => Answer)>;
    /** Hold every mask request until the test lets it go. */
    hold?: boolean;
}

export interface GridMedia {
    masks: MaskAsk[];
    images: ImageAsk[];
    held: Held[];
    heldImages: Held[];
    maxHeld: number;           // the most mask requests held at once
    maxDistinctHeld: number;   // the most distinct (sample, element) among them
    holding: boolean;          // mask requests are held
    holdingImages: boolean;    // image requests answered 'hold' are held
    /** Called once, after the first mask request has been answered. */
    onFirstAnswer?: () => Promise<void>;
}

const routes: GridMedia[] = [];

function distinct(held: Held[]): number {
    return new Set(held.map(ask => `${ask.sampleId} ${ask.element}`)).size;
}

/** The mask requests held now, as distinct (sample, element) pairs. */
export function heldNow(media: GridMedia): number {
    return distinct(media.held);
}

/** At most this many mask requests were in flight at once: every request under the production build, distinct
 * (sample, element) pairs under `next dev`, whose Strict Mode may mount a cell twice (9.9). */
export function mostInFlight(media: GridMedia): number {
    return PRODUCTION_BUILD ? media.maxHeld : media.maxDistinctHeld;
}

function pathOf(answers: GridAnswers, sampleId: number, field: string, element: string | null): string | undefined {
    const value = answers.metadata[sampleId]?.[field.replace(/\.maskPath$/, '')];
    let path: unknown;
    if (Array.isArray(value)) {
        const found = value.filter(item => item !== null && typeof item === 'object' && 'id' in item
            && String((item as Record<string, unknown>).id) === element);
        path = found.length === 1 ? (found[0] as Record<string, unknown>).maskPath : undefined;
    } else if (value !== null && typeof value === 'object' && element === null) {
        path = (value as Record<string, unknown>).maskPath;
    }
    return typeof path === 'string' ? path : undefined;
}

/** Answers every media request of the page: images from `picture` (and `images`), masks from `files`; keeps each
 * request asked. A request the page gives up is dropped from what is held, and an answer to it is let go silently. */
export async function routeGrid(page: Page, answers: GridAnswers): Promise<GridMedia> {
    const media: GridMedia = {
        masks: [], images: [], held: [], heldImages: [], maxHeld: 0, maxDistinctHeld: 0, holding: !!answers.hold, holdingImages: true,
    };
    routes.push(media);
    const turns: Record<string, number> = {};
    const firstAsked: Record<string, number> = {};
    page.on('requestfailed', request => {
        const given = [...media.held, ...media.heldImages].filter(ask => ask.request === request);
        media.held = media.held.filter(ask => ask.request !== request);
        media.heldImages = media.heldImages.filter(ask => ask.request !== request);
        // Its route is ended too: a route never handled keeps the teardown's unrouteAll({ behavior: 'wait' }) waiting.
        for (const ask of given) ask.route.abort().catch(() => undefined);
    });
    await page.route('**/api/samples/*/media**', async (route: Route) => {
        const url = new URL(route.request().url());
        const sampleId = Number(url.pathname.split('/')[3]);
        const field = url.searchParams.get('field');
        if (!field || field === 'filepath') {
            const w = url.searchParams.get('w');
            media.images.push({ sampleId, w, retry: url.searchParams.get('retry'), at: Date.now() });
            const key = `image ${sampleId}`;
            const turn = turns[key] = (turns[key] ?? -1) + 1;
            const given = answers.images?.[sampleId];
            const what: ImageAnswer = given ? given[Math.min(turn, given.length - 1)] : 'picture';
            const answer = async () => {
                const sent = what === 'picture' || what === 'hold'
                    ? route.fulfill({ contentType: 'image/png', body: answers.picture(sampleId, w !== null) })
                    : route.fulfill({ status: what, json: { detail: 'not here' } });
                await sent.catch(() => undefined);
            };
            if (what === 'hold' && media.holdingImages) media.heldImages.push({ sampleId, element: null, request: route.request(), route, answer });
            else await answer();
            return;
        }
        const element = url.searchParams.get('element');
        const first = media.masks.length === 0;
        media.masks.push({
            sampleId, field, element, versionId: url.searchParams.get('version_id'),
            w: url.searchParams.get('w'), crop: url.searchParams.get('crop'), at: Date.now(),
        });
        const path = pathOf(answers, sampleId, field, element);
        let file: Answer | undefined;
        if (path !== undefined) {
            const given = answers.files[path];
            const turn = turns[path] = (turns[path] ?? -1) + 1;
            firstAsked[path] ??= Date.now();
            file = typeof given === 'function' ? given(Date.now() - firstAsked[path])
                : Array.isArray(given) ? given[Math.min(turn, given.length - 1)] : given;
        }
        const answer = async () => {
            const sent = file === undefined
                ? route.fulfill({ status: 404, json: { detail: `Sample ${sampleId} has no value for field '${field}'` } })
                : file === 'network error'
                    ? route.abort('failed')
                    : typeof file === 'number'
                        ? route.fulfill({ status: file, json: { detail: 'not now' }, headers: file === 429 || file === 503 ? { 'Retry-After': '1' } : {} })
                        : !Buffer.isBuffer(file)
                            ? route.fulfill({ status: file.status, json: { detail: 'not now' }, headers: file.retryAfter === null ? {} : { 'Retry-After': file.retryAfter } })
                            : route.fulfill({ contentType: 'image/png', body: file, headers: { 'Cache-Control': 'private, max-age=3600' } });
            await sent.catch(() => undefined);
            if (first && media.onFirstAnswer) await media.onFirstAnswer();
        };
        if (media.holding) {
            media.held.push({ sampleId, element, request: route.request(), route, answer });
            media.maxHeld = Math.max(media.maxHeld, media.held.length);
            media.maxDistinctHeld = Math.max(media.maxDistinctHeld, distinct(media.held));
        } else {
            await answer();
        }
    });
    return media;
}

/** Lets go of the held mask requests whose sample passes `which` (all when not given), in the order they came. */
export async function letGo(media: GridMedia, which: (ask: Held) => boolean = () => true) {
    const going = media.held.filter(which);
    media.held = media.held.filter(ask => !which(ask));
    for (const ask of going) await ask.answer();
}

/** Lets go of the held image requests of these samples. */
export async function letImagesGo(media: GridMedia, samples: Set<number>) {
    const going = media.heldImages.filter(ask => samples.has(ask.sampleId));
    media.heldImages = media.heldImages.filter(ask => !samples.has(ask.sampleId));
    for (const ask of going) await ask.answer();
}

/** Lets the held mask requests go, round by round, until `done` holds (each round waits for the next request held,
 * or for `done`). */
export async function releaseUntil(media: GridMedia, done: () => Promise<boolean>, timeout = 15_000) {
    for (let round = 0; round < 500 && !(await done()); round++) {
        await letGo(media);
        await expect.poll(async () => media.held.length > 0 || await done(), { timeout }).toBe(true);
    }
    expect(await done(), 'the picture once every held request was let go').toBe(true);
}

/** For the teardown: stops holding and answers everything held, for every route of the test (bounded to 10 s). */
export async function letGoOfGrid() {
    const answered = Promise.all(routes.splice(0).map(async media => {
        media.holding = false;
        media.holdingImages = false;
        for (const ask of [...media.held.splice(0), ...media.heldImages.splice(0)]) await ask.answer();
    }));
    await Promise.race([answered, new Promise(resolve => setTimeout(resolve, 10_000))]);
}

/** The mask requests of a sample. */
export function asksOf(media: GridMedia, sampleId: number): MaskAsk[] {
    return media.masks.filter(ask => ask.sampleId === sampleId);
}

/** Checks that a cell's address was asked `times` times: exactly under the production build, from `times` to twice
 * that under `next dev` (9.9). */
export function expectAskedTimes(media: GridMedia, sampleId: number, element: string, times: number) {
    const count = asksOf(media, sampleId).filter(ask => ask.element === element).length;
    if (PRODUCTION_BUILD) expect(count, `${sampleId} ${element} asked`).toBe(times);
    else expect(count >= times && count <= 2 * times, `${sampleId} ${element} asked ${count} times, ${times} wanted`).toBe(true);
}

// --- The grid ---

/** The dataset's page, its grid's cells present. */
export async function openGrid(page: Page, datasetId: number) {
    await page.goto(`/datasets/${datasetId}`);
    await expect(page.getByTestId('grid-cell').first()).toBeVisible({ timeout: 30_000 });
}

/** The smallest cells the grid's size control gives (more rows on the screen and beyond it). */
export async function smallestCells(page: Page) {
    const size = page.getByText('Size:', { exact: true }).locator('..').getByRole('slider');
    await size.focus();
    await size.press('Home');
    await expect(size).toHaveAttribute('aria-valuenow', '0');
}

/** Turns a field's overlay on from the sidebar's eye. */
export async function overlayOn(page: Page, field: string) {
    const eye = page.getByTestId(`overlay-toggle-${field}`);
    await expect(eye).toBeVisible({ timeout: 20_000 });
    if (await eye.getAttribute('aria-pressed') !== 'true') await eye.click();
    await expect(eye).toHaveAttribute('aria-pressed', 'true');
}

/** The cell showing a sample, found by its image's address. */
export function cellOf(page: Page | Locator, sampleId: number): Locator {
    return page.getByTestId('grid-cell').filter({ has: page.locator(`img[src*="/api/samples/${sampleId}/media"]`) });
}

export function cellCanvas(cell: Locator, field: string): Locator {
    return cell.getByTestId(`masks-canvas-${field}`);
}

export function cellMark(cell: Locator): Locator {
    return cell.getByTestId('cell-mask-missing');
}

/** The kinds of a mask not drawn, in 9.2's words (11.3). */
export const NOT_DRAWN = {
    loaded: 'could not be loaded',
    drawn: 'cannot be drawn',
    browser: 'cannot be read exactly in this browser',
} as const;
export type NotDrawn = Partial<Record<keyof typeof NOT_DRAWN, number>>;

/** What is wrong with a mark's hover text against the counts by kind (11.3): it starts with the number not drawn,
 * names each kind that occurs with its count before its words (up to two words between, as in "1 mask could not be
 * loaded"), and names no kind that does not occur. The rest of its wording is not read. */
export function markTextWrong(title: string | null, kinds: NotDrawn): string[] {
    if (title === null) return ['no title'];
    const total = Object.values(kinds).reduce((sum, n) => sum + (n ?? 0), 0);
    const wrong: string[] = [];
    if (!new RegExp(`^\\s*${total}\\b`).test(title)) wrong.push(`does not start with ${total}: "${title}"`);
    for (const [kind, words] of Object.entries(NOT_DRAWN)) {
        const count = kinds[kind as keyof typeof NOT_DRAWN];
        if (count) {
            if (!new RegExp(`(^|\\D)${count}\\s+(\\S+\\s+){0,2}?${words}`, 'i').test(title)) wrong.push(`"${count} ${words}" not in "${title}"`);
        } else if (title.toLowerCase().includes(words)) {
            wrong.push(`"${words}" named in "${title}"`);
        }
    }
    return wrong;
}

/** Rule 11.3: the cell shows one mark, whose hover text (its `title`) counts its masks not drawn by kind. */
export async function expectMark(cell: Locator, kinds: NotDrawn, timeout = 30_000) {
    await expect(cellMark(cell)).toHaveCount(1, { timeout });
    await expect.poll(async () => markTextWrong(await cellMark(cell).getAttribute('title').catch(() => null), kinds), { timeout }).toEqual([]);
}

export async function overlayOff(page: Page, field: string) {
    const eye = page.getByTestId(`overlay-toggle-${field}`);
    await expect(eye).toBeVisible({ timeout: 20_000 });
    if (await eye.getAttribute('aria-pressed') === 'true') await eye.click();
    await expect(eye).not.toHaveAttribute('aria-pressed', 'true');
}

/** The image element a cell shows. */
export function cellImage(cell: Locator): Locator {
    return cell.locator('img[src*="/api/samples/"]').first();
}

/** Whether every point shows its colour on the canvas (null: nothing). */
export async function looks(canvas: Locator, size: Size, expected: [number, number, string | null][]): Promise<boolean> {
    const found = await colorsAt(canvas, size, expected.map(([x, y]) => [x, y] as [number, number]));
    return expected.every(([, , hex], i) => shows(found[i], hex));
}

/** The grid's scrolling element. */
export function gridScroller(page: Page): Locator {
    return page.locator('div.overflow-y-auto', { has: page.getByTestId('grid-cell') }).last();
}

/** The sample ids of the cells now in the page, split by whether a cell's box meets the scroller's visible box. */
export async function cellsOnScreen(page: Page): Promise<{ on: Set<number>; beyond: Set<number> }> {
    const scroller = await gridScroller(page).boundingBox();
    const found = await page.getByTestId('grid-cell').evaluateAll(cells => cells.map(cell => {
        const img = cell.querySelector('img[src*="/api/samples/"]') as HTMLImageElement | null;
        const match = img?.getAttribute('src')?.match(/\/api\/samples\/(\d+)\/media/);
        const box = cell.getBoundingClientRect();
        return { id: match ? Number(match[1]) : null, top: box.top, bottom: box.bottom };
    }));
    const on = new Set<number>(), beyond = new Set<number>();
    for (const cell of found) {
        if (cell.id === null || !scroller) continue;
        const meets = cell.bottom > scroller.y && cell.top < scroller.y + scroller.height;
        (meets ? on : beyond).add(cell.id);
    }
    return { on, beyond };
}

/** The ids of the samples whose cells are in the page now. */
export async function mountedSamples(page: Page): Promise<Set<number>> {
    const ids = await page.getByTestId('grid-cell').evaluateAll(cells => cells.map(cell => {
        const src = cell.querySelector('img[src*="/api/samples/"]')?.getAttribute('src') ?? '';
        const match = src.match(/\/api\/samples\/(\d+)\/media/);
        return match ? Number(match[1]) : null;
    }));
    return new Set(ids.filter((id): id is number => id !== null));
}

/** Two animation frames of the page: what a load event queued has run. */
export async function frames(page: Page) {
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
}

/** The samples among `ids` whose cell does not yet show every point in its colour on its canvas of `field` (null:
 * nothing there). Cells are the elements matching `cells` (the grid's by default); a cell's sample is read from its
 * image's address, or from its accessible name `... sample <id>` (the version page's cells). */
export async function undrawn(page: Page, ids: number[], field: string, size: Size, expected: [number, number, string | null][],
    cells = '[data-testid="grid-cell"]'): Promise<number[]> {
    const wanted = expected.map(([x, y, hex]) => [x, y, hex === null ? null : [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16))]);
    const right = await page.locator(cells).evaluateAll((nodes, { field, width, height, wanted }) => {
        const found: number[] = [];
        for (const node of nodes) {
            const src = node.querySelector('img[src*="/api/samples/"]')?.getAttribute('src') ?? '';
            const match = src.match(/\/api\/samples\/(\d+)\/media/) ?? (node.getAttribute('aria-label') ?? '').match(/sample (\d+)$/);
            const canvas = node.querySelector(`[data-testid="masks-canvas-${field}"]`) as HTMLCanvasElement | null;
            if (!match || !canvas || !canvas.width || !canvas.height) continue;
            const copy = document.createElement('canvas');
            copy.width = canvas.width;
            copy.height = canvas.height;
            const context = copy.getContext('2d')!;
            context.drawImage(canvas, 0, 0);
            const ok = (wanted as [number, number, number[] | null][]).every(([x, y, rgb]) => {
                const cx = Math.floor(((x + 0.5) * canvas.width) / width), cy = Math.floor(((y + 0.5) * canvas.height) / height);
                const px = context.getImageData(cx, cy, 1, 1).data;
                if (rgb === null) return px[3] === 0;
                const tolerance = 2 + Math.ceil(128 / Math.max(px[3], 1));
                return px[3] > 0 && rgb.every((c, i) => Math.abs(c - px[i]) <= tolerance);
            });
            if (ok) found.push(Number(match[1]));
        }
        return found;
    }, { field, width: size.width, height: size.height, wanted });
    const done = new Set(right);
    return ids.filter(id => !done.has(id));
}

// --- A grid of samples with two masks each (the requests' tests' world, and the grid's long-task test's) ---

export const PAIR_SIZE: Size = { width: 64, height: 48 };
export const PAIR_LEFT: Rect = { x: 4, y: 4, w: 24, h: 40 }, PAIR_RIGHT: Rect = { x: 36, y: 4, w: 24, h: 40 };
/** Where each of a sample's two masks shows, in its label's colour (cake red, cup green). */
export const PAIR_DRAWN: [number, number, string][] = [[...centre(PAIR_LEFT), '#ff0000'], [...centre(PAIR_RIGHT), '#00ff00']];
export const PAIR_FILES = { 'm/left.png': maskFile(PAIR_SIZE, PAIR_LEFT), 'm/right.png': maskFile(PAIR_SIZE, PAIR_RIGHT) };

/** `count` samples, each with two masks (its own two files' addresses are its own elements). */
export function twoMasks(count: number): Metadata[] {
    return Array.from({ length: count }, () => ({
        masks: [{ maskPath: 'm/left.png', label: 'cake', id: 'l' }, { maskPath: 'm/right.png', label: 'cup', id: 'r' }],
    }));
}

/** A dataset of these samples for the run, removed after it. */
export async function withTwoMasksGrid(name: string, metadata: Metadata[], run: (planted: Planted) => Promise<void>) {
    const planted = await plantDataset(`grid-${name}`, metadata.map((m, k) => ({ filepath: `/e2e-grid/${name}-${k}.png`, metadata: m })),
        { colors: { masks: { cake: '#ff0000', cup: '#00ff00' } } });
    try {
        await run(planted);
    } finally {
        await removeDataset(planted);
    }
}

/** Whether every one of these samples' cells shows its two masks. */
export async function allDrawn(page: Page, ids: number[]): Promise<boolean> {
    return (await undrawn(page, ids, 'masks', PAIR_SIZE, PAIR_DRAWN)).length === 0;
}
