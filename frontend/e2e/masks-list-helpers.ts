// Shared helpers of the masks-list specs (contract g13, pull request (a)): pictures written byte by byte, datasets
// made through the API, the media route answered from the test's own files, and the sample view read back.
//
// What the page shows a test (contract g13, 9.2):
// - the sample view's one canvas of a field's masks (a masks list, or a box field's boxes with masks) has
//   data-testid="masks-canvas-<field>", its picture at the image's natural size, taking no pointer;
// - the sample view's hover text has data-testid="annotation-tooltip", gone when nothing is under the pointer;
// - in the properties panel, the row of each element of a list has data-testid="list-element-<field>-<index>" (index
//   from 0, the element's place in its list), and a row the sample view marks (an element that cannot be drawn, a file
//   that failed, a packed mask this browser cannot read exactly) holds data-testid="mask-mark", which says why;
// - the names kept from today: the list's eye `Toggle <field> overlay` (with aria-pressed), an element's dot
//   `Hide <label> <n>` / `Show <label> <n>` (n from 1), the sidebar's eyes data-testid="overlay-toggle-<field>" and
//   "overlay-toggle-<field>.label".
import zlib from 'zlib';
import { expect, type Locator, type Page, type Request, type Route } from '@playwright/test';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';

export type Metadata = Record<string, unknown>;

/** Whether the app is served by its production build (`next start`), as the local CI's browser job serves it: set
 * by FRIDGE_E2E_PRODUCTION_BUILD=1 (contract g13, 9.9), never guessed from timing. Under `next dev` React's Strict
 * Mode mounts twice, and an address may then be asked for twice. */
export const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';
export interface Size { width: number; height: number }
export interface Rect { x: number; y: number; w: number; h: number }

// --- PNG files, written chunk by chunk ---

const CRC_TABLE = (() => {
    const table = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
        let c = n;
        for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
        table[n] = c >>> 0;
    }
    return table;
})();

function crc32(bytes: Buffer): number {
    let c = 0xffffffff;
    for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
    return (c ^ 0xffffffff) >>> 0;
}

function chunk(type: string, data: Buffer): Buffer {
    const length = Buffer.alloc(4);
    length.writeUInt32BE(data.length);
    const body = Buffer.concat([Buffer.from(type, 'latin1'), data]);
    const crc = Buffer.alloc(4);
    crc.writeUInt32BE(crc32(body));
    return Buffer.concat([length, body, crc]);
}

function u32(...values: number[]): Buffer {
    const bytes = Buffer.alloc(4 * values.length);
    values.forEach((value, i) => bytes.writeUInt32BE(value, 4 * i));
    return bytes;
}

/** A gamma tag of 1/2.2 with sRGB's chromaticities: what ImageMagick writes into RGB pictures (rule 1.3). */
export const GAMMA_AND_CHROMATICITIES = [
    { type: 'gAMA', data: u32(45455) },
    { type: 'cHRM', data: u32(31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000) },
];

export interface Picture extends Size {
    bitDepth?: 1 | 8 | 16;            // 8 when not given
    colorType?: 0 | 2 | 3 | 6;        // gray (the default), RGB, palette, RGBA
    palette?: number[][];             // a palette picture's colours, [r, g, b] by index
    chunks?: { type: string; data: Buffer }[];  // written before the palette and the image data
    at: (x: number, y: number) => number | number[];  // a pixel's samples (a palette picture: its index)
}

/** The PNG file of a picture: signature, IHDR, the extra chunks, PLTE, one IDAT, IEND; never interlaced. */
export function png(picture: Picture): Buffer {
    const depth = picture.bitDepth ?? 8;
    const type = picture.colorType ?? 0;
    const channels = type === 2 ? 3 : type === 6 ? 4 : 1;
    const rowBytes = Math.ceil((picture.width * channels * depth) / 8);
    const raw = Buffer.alloc((rowBytes + 1) * picture.height);
    for (let y = 0; y < picture.height; y++) {
        const row = y * (rowBytes + 1) + 1;  // after the row's filter byte (0: none)
        for (let x = 0; x < picture.width; x++) {
            const value = picture.at(x, y);
            const samples = Array.isArray(value) ? value : [value];
            samples.forEach((sample, c) => {
                const index = x * channels + c;
                if (depth === 16) raw.writeUInt16BE(sample, row + 2 * index);
                else if (depth === 1) { if (sample) raw[row + (index >> 3)] |= 0x80 >> (index & 7); }
                else raw[row + index] = sample;
            });
        }
    }
    const header = Buffer.alloc(13);
    header.writeUInt32BE(picture.width, 0);
    header.writeUInt32BE(picture.height, 4);
    header[8] = depth;
    header[9] = type;
    const parts = [Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]), chunk('IHDR', header)];
    for (const extra of picture.chunks ?? []) parts.push(chunk(extra.type, extra.data));
    if (type === 3) parts.push(chunk('PLTE', Buffer.from((picture.palette ?? []).flat())));
    parts.push(chunk('IDAT', zlib.deflateSync(raw)), chunk('IEND', Buffer.alloc(0)));
    return Buffer.concat(parts);
}

export function inside(rect: Rect, x: number, y: number): boolean {
    return x >= rect.x && x < rect.x + rect.w && y >= rect.y && y < rect.y + rect.h;
}

/** An 8-bit gray picture holding `value` in the rectangles and 0 elsewhere. */
export function blocks(size: Size, ...painted: { rect: Rect; value: number }[]): Buffer {
    return png({ ...size, at: (x, y) => painted.find(p => inside(p.rect, x, y))?.value ?? 0 });
}

/** A mask's own file: its rectangle at 255 on a picture of the given size. */
export function maskFile(size: Size, rect: Rect): Buffer {
    return blocks(size, { rect, value: 255 });
}

/** The sample's image: plain gray, untagged RGB. */
export function image(size: Size): Buffer {
    return png({ ...size, colorType: 2, at: () => [64, 64, 64] });
}

export function centre(rect: Rect): [number, number] {
    return [rect.x + Math.floor(rect.w / 2), rect.y + Math.floor(rect.h / 2)];
}

// --- A dataset made through the API, deleted afterwards ---

export interface Planted { cookie: string; datasetId: number; ids: number[] }

export interface PlantOptions {
    /** `segmentation_config.color_scheme.fields`: per field, its label colours ({field: {label: '#rrggbb'}}). */
    colors?: Record<string, Record<string, string>>;
    /** The samples as JSON text, sent exactly so (a number written as 7.0, or past what JavaScript holds). */
    rawSamples?: string;
}

/** A dataset made holding `samples` (or `rawSamples`), its label colours set. */
export async function plantDataset(
    name: string,
    samples: { filepath: string; metadata: Metadata }[],
    options: PlantOptions = {},
): Promise<Planted> {
    const cookie = await adminLogin();
    const dataset = await apiFetch(cookie, '/datasets', {
        method: 'POST', body: JSON.stringify({ name: `e2e-masks-${name}-${Date.now()}` }),
    });
    const planted: Planted = { cookie, datasetId: dataset.id, ids: [] };
    try {
        const body = options.rawSamples !== undefined
            ? `{"samples": ${options.rawSamples}}`
            : JSON.stringify({ samples });
        const added = await apiFetch(cookie, `/datasets/${dataset.id}/samples`, { method: 'POST', body });
        planted.ids = added.ids as number[];
        // A list is named as boxes or masks only once the statistics have read it: until then the schema calls it a
        // plain list and the sidebar shows no eye for it. The statistics job a write starts can still be waiting its
        // turn when the page opens (the page asks for the schema once), so wait for them here.
        await apiFetch(cookie, `/datasets/${dataset.id}/refresh-stats`, { method: 'POST' });
        if (options.colors) {
            const fields = Object.fromEntries(Object.entries(options.colors)
                .map(([field, valueColors]) => [field, { valueColors }]));
            await apiFetch(cookie, `/datasets/${dataset.id}`, {
                method: 'PATCH', body: JSON.stringify({ segmentation_config: { color_scheme: { fields } } }),
            });
        }
    } catch (error) {
        await deleteDatasetAndWait(cookie, dataset.id);
        throw error;
    }
    return planted;
}

export async function removeDataset(planted: Planted) {
    await deleteDatasetAndWait(planted.cookie, planted.datasetId);
}

/** A dataset holding `samples` (or `rawSamples`), its label colours set, given to `run`; deleted afterwards. */
export async function withDataset(
    name: string,
    samples: { filepath: string; metadata: Metadata }[],
    run: (planted: Planted) => Promise<void>,
    options: PlantOptions = {},
) {
    const planted = await plantDataset(name, samples, options);
    try {
        await run(planted);
    } finally {
        await removeDataset(planted);
    }
}

// --- The media route, answered from the test's own files ---

export interface Asked {
    sampleId: number; field: string | null; element: string | null; versionId: string | null;
    at: number;  // when the request reached the route (milliseconds, the test's clock)
}

export interface MediaAnswers {
    /** Each sample's metadata (as the route reads it), by sample id. */
    metadata: Record<number, Metadata>;
    /** Each sample's image (or one for all). */
    image: Buffer | Record<number, Buffer>;
    /** The files by path: the answer to each request of it, the answers to its requests in turn (the last one again
     * for any request after), or a function of the milliseconds since the file's first request. */
    files: Record<string, Answer | Answer[] | ((sinceFirst: number) => Answer)>;
    /** When set, a mask's request waits in `held` until the test answers it. */
    hold?: boolean;
}

/** An answer of the media route: a file's bytes, a status (429 and 503 with a `Retry-After` of 1 second), a status
 * with the `Retry-After` given (null: none), or a network error. */
export type Answer = Buffer | number | { status: number; retryAfter: string | null } | 'network error';

/** A mask request the test holds: its element, and the answer to send when the test lets it go. */
export interface HeldAsk { element: string | null; request: Request; route: Route; answer: () => Promise<void> }

export interface MediaRoute {
    asked: Asked[];
    held: HeldAsk[];
    /** The most requests held at once, and the most distinct elements among them (a request the page gave up is let
     * go). */
    maxHeld: number;
    maxDistinctHeld: number;
    /** Whether a mask request arriving now is held (`hold`), until letGoOfHeld stops it. */
    holding: boolean;
    onFirstMask?: () => Promise<void>;
}

/** The distinct elements whose requests are held now. */
export function distinctHeld(media: MediaRoute): number {
    return new Set(media.held.map(ask => ask.element)).size;
}

/** The file of the element of `field`'s list whose id's text is `element` (rule 3.1), as the route answers it. */
function maskFileOf(answers: MediaAnswers, sampleId: number, field: string, element: string | null) {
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

// The media routes of the running test, so that its teardown can let go of what they hold.
const routes: MediaRoute[] = [];

/** Stops holding and answers every mask request held, for each media route of the test: what the page still asks for
 * after a test's last check (a read waiting its turn may still come) or after a failed check is answered at once, so
 * that the teardown's `unrouteAll({ behavior: 'wait' })` has nothing to wait for. Bounded: it gives up after 10 s. */
export async function letGoOfHeld() {
    const answered = Promise.all(routes.splice(0).map(async media => {
        media.holding = false;
        for (const ask of media.held.splice(0)) await ask.answer();
    }));
    await Promise.race([answered, new Promise(resolve => setTimeout(resolve, 10_000))]);
}

/** Answers every media request of the page from `answers`, keeping each mask request asked. A request the page gives
 * up before its answer (it may, for instance when React's Strict Mode of `next dev` runs an effect twice) is dropped
 * from `held`, and an answer to it is let go silently. */
export async function routeMedia(page: Page, answers: MediaAnswers): Promise<MediaRoute> {
    const media: MediaRoute = { asked: [], held: [], maxHeld: 0, maxDistinctHeld: 0, holding: !!answers.hold };
    routes.push(media);
    const turns: Record<string, number> = {};
    const firstAsked: Record<string, number> = {};
    page.on('requestfailed', request => {
        const given = media.held.filter(ask => ask.request === request);
        media.held = media.held.filter(ask => ask.request !== request);
        // Its route is ended too: a route never handled keeps the teardown's unrouteAll({ behavior: 'wait' }) waiting.
        for (const ask of given) ask.route.abort().catch(() => undefined);
    });
    await page.route('**/api/samples/*/media**', async (route: Route) => {
        const url = new URL(route.request().url());
        const sampleId = Number(url.pathname.split('/')[3]);
        const field = url.searchParams.get('field');
        if (!field || field === 'filepath') {
            const body = Buffer.isBuffer(answers.image) ? answers.image : answers.image[sampleId];
            await route.fulfill({ contentType: 'image/png', body }).catch(() => undefined);
            return;
        }
        const element = url.searchParams.get('element');
        const first = media.asked.length === 0;
        media.asked.push({ sampleId, field, element, versionId: url.searchParams.get('version_id'), at: Date.now() });
        if (first && media.onFirstMask) await media.onFirstMask();
        const path = maskFileOf(answers, sampleId, field, element);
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
            await sent.catch(() => undefined);  // a request the page gave up meanwhile
        };
        if (media.holding) {
            media.held.push({ element, request: route.request(), route, answer });
            media.maxHeld = Math.max(media.maxHeld, media.held.length);
            media.maxDistinctHeld = Math.max(media.maxDistinctHeld, distinctHeld(media));
        } else {
            await answer();
        }
    });
    return media;
}

/** The mask requests asked of the media route, as `field element` texts. */
export function maskAsks(media: MediaRoute): string[] {
    return media.asked.map(ask => `${ask.field} ${ask.element}`);
}

/** Lets the held mask requests go, round by round, until `done` holds (each round waits for the next request held,
 * or for `done`). */
export async function releaseUntil(media: MediaRoute, done: () => Promise<boolean>) {
    for (let round = 0; round < 200 && !(await done()); round++) {
        for (const ask of media.held.splice(0)) await ask.answer();
        await expect.poll(async () => media.held.length > 0 || await done(), { timeout: 15_000 }).toBe(true);
    }
    expect(await done(), 'the picture once every held request was let go').toBe(true);
}

/** How many times each address was asked for. */
export function askCounts(media: MediaRoute): Map<string, number> {
    const counts = new Map<string, number>();
    for (const ask of maskAsks(media)) counts.set(ask, (counts.get(ask) ?? 0) + 1);
    return counts;
}

/** Checks that an address was asked for `times` times: exactly under the production build, from `times` to twice that
 * under `next dev`, whose Strict Mode may ask for it twice over (9.9). */
export function expectAsked(media: MediaRoute, address: string, times: number) {
    const count = askCounts(media).get(address) ?? 0;
    if (PRODUCTION_BUILD) expect(count, `${address} asked`).toBe(times);
    else expect(count >= times && count <= 2 * times, `${address} asked ${count} times, ${times} wanted`).toBe(true);
}

/** Each address the masks were asked for under, sorted, each checked to be asked for once (9.9: exactly once under the
 * production build, at most twice under `next dev`). */
export function askedOnce(media: MediaRoute): string[] {
    const counts = askCounts(media);
    for (const address of counts.keys()) expectAsked(media, address, 1);
    return [...counts.keys()].sort();
}

// --- The sample view ---

/** The sample view of a sample, opened by its link, once its image has loaded. */
export async function openSampleView(page: Page, datasetId: number, sampleId: number): Promise<Locator> {
    await page.goto(`/datasets/${datasetId}?sample=${sampleId}`);
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: `Sample ${sampleId}` })).toBeVisible({ timeout: 20_000 });
    await expect.poll(() => sampleImage(dialog).evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0),
        { timeout: 15_000 }).toBe(true);
    return dialog;
}

/** The sample view of the grid's only sample, opened by clicking its cell (the page's overlays as they are). */
export async function openFromGrid(page: Page, sampleId: number): Promise<Locator> {
    await page.getByTestId('grid-cell').first().click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: `Sample ${sampleId}` })).toBeVisible({ timeout: 20_000 });
    await expect.poll(() => sampleImage(dialog).evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0),
        { timeout: 15_000 }).toBe(true);
    return dialog;
}

export function sampleImage(dialog: Locator): Locator {
    return dialog.locator('img[alt="Sample"]');
}

/** The eye of the field's list in the properties panel. */
export function fieldEye(dialog: Locator, field: string): Locator {
    return dialog.getByRole('button', { name: `Toggle ${field} overlay`, exact: true });
}

export async function showField(dialog: Locator, field: string) {
    const eye = fieldEye(dialog, field);
    await expect(eye).toBeVisible();
    if (await eye.getAttribute('aria-pressed') !== 'true') await eye.click();
    await expect(eye).toHaveAttribute('aria-pressed', 'true');
}

export function masksCanvas(dialog: Locator, field: string): Locator {
    return dialog.getByTestId(`masks-canvas-${field}`);
}

export function elementRow(dialog: Locator, field: string, index: number): Locator {
    return dialog.getByTestId(`list-element-${field}-${index}`);
}

export function markOf(row: Locator): Locator {
    return row.getByTestId('mask-mark');
}

/** What a mark says: its text, title and accessible label together. */
export async function markText(mark: Locator): Promise<string> {
    return mark.evaluate(node => [node.textContent, node.getAttribute('title'), node.getAttribute('aria-label')]
        .filter(Boolean).join(' '));
}

export function dot(dialog: Locator, verb: 'Hide' | 'Show', label: string, n: number): Locator {
    return dialog.getByRole('button', { name: `${verb} ${label} ${n}`, exact: true });
}

/** The RGBA each image point (its pixel, in the image's natural pixels) has on the field's canvas: [0, 0, 0, 0] when
 * the canvas is not there or holds nothing yet. */
export async function colorsAt(canvas: Locator, size: Size, points: [number, number][]): Promise<number[][]> {
    if (await canvas.count() === 0) return points.map(() => [0, 0, 0, 0]);
    return canvas.evaluate((node, { width, height, pts }) => {
        const source = node as HTMLCanvasElement;
        if (!source.width || !source.height) return pts.map(() => [0, 0, 0, 0]);
        const copy = document.createElement('canvas');
        copy.width = source.width;
        copy.height = source.height;
        const context = copy.getContext('2d')!;
        context.drawImage(source, 0, 0);
        return pts.map(([x, y]) => {
            const cx = Math.floor(((x + 0.5) * source.width) / width);
            const cy = Math.floor(((y + 0.5) * source.height) / height);
            return Array.from(context.getImageData(cx, cy, 1, 1).data);
        });
    }, { width: size.width, height: size.height, pts: points });
}

export function rgbOf(hex: string): number[] {
    return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
}

/** Whether a canvas pixel shows the colour (null: shows nothing), within the canvas's rounding of a partly
 * transparent pixel. */
export function shows(found: number[], hex: string | null): boolean {
    if (hex === null) return found[3] === 0;
    // A 2D canvas keeps colours premultiplied by alpha: read back, a channel is off by up to about 128 / alpha.
    const tolerance = 2 + Math.ceil(128 / Math.max(found[3], 1));
    return found[3] > 0 && rgbOf(hex).every((channel, i) => Math.abs(channel - found[i]) <= tolerance);
}

/** Waits until each point of the image shows its colour on the field's canvas (null: nothing), and stays so. */
export async function expectColors(canvas: Locator, size: Size, expected: [number, number, string | null][], timeout = 15_000) {
    const points = expected.map(([x, y]) => [x, y] as [number, number]);
    const wrong = async () => {
        const found = await colorsAt(canvas, size, points);
        return expected.filter(([, , hex], i) => !shows(found[i], hex))
            .map(([x, y, hex]) => `(${x},${y}) wants ${hex ?? 'nothing'}, shows ${found[expected.findIndex(e => e[0] === x && e[1] === y)]}`);
    };
    await expect.poll(wrong, { timeout }).toEqual([]);
}

/** The image's rectangle on the screen: the image element's box, its picture contained in it. */
export async function imageRect(dialog: Locator, size: Size) {
    const img = sampleImage(dialog);
    let box = await img.boundingBox();
    await expect.poll(async () => {
        const again = await img.boundingBox();
        const same = JSON.stringify(again) === JSON.stringify(box);
        box = again;
        return same && !!again;
    }, { timeout: 10_000 }).toBe(true);
    const scale = Math.min(box!.width / size.width, box!.height / size.height);
    return {
        x: box!.x + (box!.width - size.width * scale) / 2,
        y: box!.y + (box!.height - size.height * scale) / 2,
        scale,
    };
}

/** The screen point of the centre of an image pixel. */
export async function screenPoint(dialog: Locator, size: Size, x: number, y: number) {
    const rect = await imageRect(dialog, size);
    return { x: rect.x + (x + 0.5) * rect.scale, y: rect.y + (y + 0.5) * rect.scale };
}

export async function hoverAt(page: Page, dialog: Locator, size: Size, x: number, y: number) {
    const point = await screenPoint(dialog, size, x, y);
    await page.mouse.move(point.x, point.y);
}

export function tooltip(page: Page): Locator {
    return page.getByTestId('annotation-tooltip');
}

/** The RGB the screen shows at an image pixel (a screenshot of that point, read back by the browser). */
export async function screenColor(page: Page, dialog: Locator, size: Size, x: number, y: number): Promise<number[]> {
    const point = await screenPoint(dialog, size, x, y);
    const shot = await page.screenshot({ clip: { x: Math.floor(point.x), y: Math.floor(point.y), width: 1, height: 1 } });
    return page.evaluate(async base64 => {
        const bytes = Uint8Array.from(atob(base64), c => c.charCodeAt(0));
        const bitmap = await createImageBitmap(new Blob([bytes], { type: 'image/png' }));
        const canvas = document.createElement('canvas');
        canvas.width = bitmap.width;
        canvas.height = bitmap.height;
        const context = canvas.getContext('2d')!;
        context.drawImage(bitmap, 0, 0);
        return Array.from(context.getImageData(0, 0, 1, 1).data).slice(0, 3);
    }, shot.toString('base64'));
}

// --- Long tasks ---

/** Keeps every long task (over 50 ms) of the page's main thread in window.__longTasks, from the page's start. */
export async function watchLongTasks(page: Page) {
    await page.addInitScript(() => {
        const kept: { start: number; duration: number }[] = [];
        (window as unknown as { __longTasks: typeof kept }).__longTasks = kept;
        new PerformanceObserver(list => {
            for (const entry of list.getEntries()) kept.push({ start: entry.startTime, duration: entry.duration });
        }).observe({ type: 'longtask', buffered: true });
    });
}

export async function longTasksSince(page: Page, since: number) {
    return page.evaluate(start => (window as unknown as { __longTasks: { start: number; duration: number }[] })
        .__longTasks.filter(task => task.start >= start), since);
}

/** The samples' metadata by sample id, the ids in the order the samples were planted. */
export function byId(ids: number[], metadata: Metadata[]): Record<number, Metadata> {
    return Object.fromEntries(ids.map((id, i) => [id, metadata[i]]));
}

// --- Many masks on one image (9.9's sizes, and its long-task test) ---

export const LARGE: Size = { width: 600, height: 450 };
const LABELS = ['cake', 'cup', 'tea', 'pie', 'jam'];
const LABEL_COLOURS = ['#ff0000', '#00ff00', '#0000ff', '#ffff00', '#ff00ff'];

/** `count` masks, each its own file of 600 x 450, in a 10 x 10 arrangement of 60 x 45 blocks. */
export function manyMasks(count: number) {
    const rects = Array.from({ length: count }, (_, k): Rect => ({ x: (k % 10) * 60, y: Math.floor(k / 10) * 45, w: 60, h: 45 }));
    return {
        rects,
        metadata: { masks: rects.map((_, k) => ({ maskPath: `m/${k}.png`, label: LABELS[k % 5], id: `m${k}` })) },
        files: Object.fromEntries(rects.map((rect, k) => [`m/${k}.png`, maskFile(LARGE, rect)])),
        expected: rects.map((rect, k) => [...centre(rect), LABEL_COLOURS[k % 5]] as [number, number, string]),
        colors: { masks: Object.fromEntries(LABELS.map((label, k) => [label, LABEL_COLOURS[k]])) },
    };
}
