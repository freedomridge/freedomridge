// Shared helpers of the read-again specs (contract g18, "every read the page makes is asked again after a network
// error"): what the page showed of a failure, the requests a route saw, requests held by a test, and a body cut in
// mid-read by a real connection.
//
// The contract's numbers, as the tests use them: a read is asked again up to 3 more times, after 1, 2 and 4 seconds
// (the query library's waits, rule 3); a picture up to 3 more times after 0.8, 2 and 5 seconds, with retry=N on its
// address (RetryImg's, rule 5). A fourth ask therefore comes about 7 s (7.8 s) after the first.
import http from 'http';
import type { AddressInfo } from 'net';
import { expect, type Locator, type Page, type Request, type Route } from '@playwright/test';
import { image } from './masks-list-helpers';

/** Whether the app is served by its production build (`next start`), as the local CI's browser job serves it. Under
 * `next dev` React's Strict Mode mounts twice, and a read made as a component mounts may then be asked twice. */
export const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';

/** Time allowed for a second ask: the first wait (1 s, or 0.8 s) with a wide margin for a busy machine. */
export const SECOND_ASK_TIMEOUT = 8_000;
/** Time allowed for a fourth ask: the three waits (7 s, or 7.8 s) with a wide margin. */
export const FOURTH_ASK_TIMEOUT = 20_000;
/** How long a test watches for an ask that must not come: past the first wait of either kind (1 s), with a margin. */
export const NO_FURTHER_ASK_MS = 2_500;

export const ignore = () => undefined;

// --- What the page showed (rule 7) ---

/** A node the page added, or a text it changed: its text and the test ids in it, and when (the machine's clock). */
export interface Shown { text: string; testIds: string[]; at: number }

export interface PageWatch {
    /** Every dialog the page opened (an alert is dismissed, a confirm accepted). */
    dialogs: { type: string; message: string; at: number }[];
    /** Every console line of type error or warning. */
    console: { type: string; text: string; at: number }[];
    /** Every node the page added and text it changed, from its start. */
    shown(): Promise<Shown[]>;
    /** When the page asked for a session check (`fridge:check-session`), from its start. */
    sessionChecks(): Promise<number[]>;
}

/** Records, from the page's start, what it adds (so that an error shown for a moment still counts), its dialogs, its
 * console's errors and warnings, and its session checks. Call before the page is opened. */
export async function watchPage(page: Page): Promise<PageWatch> {
    await page.addInitScript(() => {
        const shown: { text: string; testIds: string[]; at: number }[] = [];
        const checks: number[] = [];
        const w = window as unknown as { __shown: typeof shown; __checks: number[] };
        w.__shown = shown;
        w.__checks = checks;
        const note = (node: Node) => {
            if (node.nodeType === Node.TEXT_NODE) {
                const text = (node.textContent ?? '').trim();
                if (text) shown.push({ text, testIds: [], at: Date.now() });
                return;
            }
            if (!(node instanceof Element)) return;
            const testIds = [node, ...Array.from(node.querySelectorAll('[data-testid]'))]
                .map(element => element.getAttribute('data-testid'))
                .filter((id): id is string => !!id);
            shown.push({ text: node.textContent ?? '', testIds, at: Date.now() });
        };
        new MutationObserver(records => {
            for (const record of records) {
                if (record.type === 'characterData') note(record.target);
                else record.addedNodes.forEach(note);
            }
        }).observe(document, { childList: true, subtree: true, characterData: true });
        window.addEventListener('fridge:check-session', () => checks.push(Date.now()));
    });
    const watch: PageWatch = {
        dialogs: [],
        console: [],
        shown: () => page.evaluate(() => (window as unknown as { __shown: Shown[] }).__shown ?? []),
        sessionChecks: () => page.evaluate(() => (window as unknown as { __checks: number[] }).__checks ?? []),
    };
    page.on('dialog', dialog => {
        watch.dialogs.push({ type: dialog.type(), message: dialog.message(), at: Date.now() });
        void (dialog.type() === 'confirm' ? dialog.accept() : dialog.dismiss()).catch(ignore);
    });
    page.on('console', message => {
        if (message.type() === 'error' || message.type() === 'warning') {
            watch.console.push({ type: message.type(), text: message.text(), at: Date.now() });
        }
    });
    return watch;
}

/** The test ids of what the page shows for a failed read or picture today. */
export const FAILURE_TEST_IDS = ['grid-unavailable', 'media-unavailable', 'grid-count-failed'];
/** The words the page shows today for a failed read or picture (a toast, a panel's error, an alert's text). */
export const FAILURE_TEXT = /Failed to fetch|Couldn't load data|could not be loaded|Failed to load map data|search failed|Couldn't count|Count unavailable/i;

/** What the page added, from `since`, that shows a failure: a failure's test id (but those in `ignoredTestIds`), its
 * words, or `extra`. */
export async function failuresShown(watch: PageWatch, since: number, extra?: RegExp, ignoredTestIds: string[] = []): Promise<Shown[]> {
    const counted = FAILURE_TEST_IDS.filter(id => !ignoredTestIds.includes(id));
    return (await watch.shown()).filter(shown => shown.at >= since && (
        shown.testIds.some(id => counted.includes(id))
        || FAILURE_TEXT.test(shown.text)
        || (!!extra && extra.test(shown.text))));
}

/** Rule 7: from `since`, the page showed nothing of a failure (no error text, no "Unavailable", no toast, no dialog).
 * `ignoredTestIds`: failure test ids a spec leaves out because they are not its subject. */
export async function expectNothingShown(watch: PageWatch, since: number, extra?: RegExp, ignoredTestIds: string[] = []) {
    const failures = (await failuresShown(watch, since, extra, ignoredTestIds))
        .map(shown => `${shown.testIds.join(',')} "${shown.text.slice(0, 200)}"`);
    expect(failures, 'what the page showed of a failure that a later try mended').toEqual([]);
    expect(watch.dialogs.filter(dialog => dialog.at >= since).map(dialog => dialog.message), 'dialogs the page opened').toEqual([]);
}

/** The browser's own console line for a lost or refused request ("Failed to load resource: net::ERR_FAILED"), and the
 * browser's own notices (its interventions, and its graphics driver's messages under the map): allowed by rule 7. */
const BROWSER_LINE = /^Failed to load resource: |^\[(Intervention|Violation|Deprecation)\]|^\[\.WebGL-/;

/** Rule 7: the page wrote nothing of its own to the console (errors and warnings) from `since`. */
export function expectConsoleSilent(watch: PageWatch, since: number) {
    const lines = watch.console.filter(line => line.at >= since && !BROWSER_LINE.test(line.text)).map(line => `${line.type}: ${line.text}`);
    expect(lines, "the page's own console lines while a later try mended the failure").toEqual([]);
}

/** When the first node holding this test id was added from `since` (Infinity: never). */
export async function firstShownAt(watch: PageWatch, testId: string, since: number): Promise<number> {
    const found = (await watch.shown()).find(shown => shown.at >= since && shown.testIds.includes(testId));
    return found ? found.at : Infinity;
}

// --- Requests a route saw ---

/** The requests a route saw, each by its key (its method, address and body as the test chooses), in order. */
export class Asks {
    readonly all: { key: string; at: number }[] = [];

    /** Notes an ask; answers how many times its key has now been asked. */
    note(key: string): number {
        this.all.push({ key, at: Date.now() });
        return this.count(key);
    }

    count(key: string): number {
        return this.all.filter(ask => ask.key === key).length;
    }

    keys(): string[] {
        return [...new Set(this.all.map(ask => ask.key))];
    }

    /** When the key's n-th ask came (1: the first). */
    at(key: string, n: number): number {
        return this.all.filter(ask => ask.key === key)[n - 1]?.at ?? Infinity;
    }
}

// --- Requests held by a test ---

const gates: Gate[] = [];

/** A gate a held request waits at until the test opens it. Every gate is opened by `openGates` when a test ends. */
export class Gate {
    private opened = false;
    private waiting: (() => void)[] = [];

    constructor() {
        gates.push(this);
    }

    wait(): Promise<void> {
        if (this.opened) return Promise.resolve();
        return new Promise(resolve => this.waiting.push(resolve));
    }

    open() {
        this.opened = true;
        for (const resolve of this.waiting.splice(0)) resolve();
    }
}

/** Opens every gate of the test, so that what it holds is answered and its routes end. */
export function openGates() {
    for (const gate of gates.splice(0)) gate.open();
}

/** Ends a test's routes: lets go of what it holds, then waits for every route handler to end. */
export async function endRoutes(page: Page) {
    openGates();
    await page.unrouteAll({ behavior: 'wait' });
}

// --- A body cut in mid-read ---

/**
 * A server on this machine that answers with an answer's status and headers (its Content-Length the whole body's) and
 * the first half of its body, then ends the connection. A request sent there with `route.continue({ url })` (a change
 * the page does not see) reaches the page as an answer whose body fails in mid-read: the page's `fetch` resolves with
 * the status, and reading the body rejects (Chromium: net::ERR_CONTENT_LENGTH_MISMATCH). `route.fulfill` cannot do
 * this: given a Content-Length longer than its body, Chromium hands the short body to the page as whole.
 */
type CutPlan = { status: number; contentType: string; body: Buffer };

export class BodyCutter {
    /** The requests sent to be cut. */
    readonly cut: Request[] = [];
    private next = 0;

    private constructor(
        private readonly server: http.Server, private readonly port: number, private readonly plans: Map<string, CutPlan>,
    ) {}

    static async start(): Promise<BodyCutter> {
        const plans = new Map<string, CutPlan>();
        const server = http.createServer((request, response) => {
            request.resume();
            request.on('end', () => {
                const plan = plans.get(request.url ?? '');
                if (!plan) {
                    response.writeHead(404, { Connection: 'close' });
                    response.end();
                    return;
                }
                response.writeHead(plan.status, {
                    'Content-Type': plan.contentType,
                    'Content-Length': String(plan.body.length),
                    'Cache-Control': 'no-store',
                    Connection: 'close',
                });
                response.write(plan.body.subarray(0, Math.max(1, Math.floor(plan.body.length / 2))), () => response.socket?.end());
            });
        });
        await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
        return new BodyCutter(server, (server.address() as AddressInfo).port, plans);
    }

    /** Answers the route's request with `answer`, its body cut in half after the headers. */
    async send(route: Route, answer: { status?: number; contentType: string; body: Buffer }) {
        const path = `/cut/${++this.next}`;
        this.plans.set(path, { status: answer.status ?? 200, contentType: answer.contentType, body: answer.body });
        this.cut.push(route.request());
        await route.continue({ url: `http://127.0.0.1:${this.port}${path}` }).catch(ignore);
    }

    stop(): Promise<void> {
        return new Promise(resolve => this.server.close(() => resolve()));
    }
}

/** How each request cut from now on ended as the browser saw it: whether its answer (status and headers) came, and its
 * failure. */
export interface CutWatch {
    /** The requests cut since the watch began. */
    cut(): Request[];
    outcome(request: Request): { answered: boolean; failure?: string } | undefined;
    /** Settles once the cut request has failed as the browser saw it (a cut request never ends whole). */
    ended(request: Request): Promise<void>;
}

export function watchCuts(page: Page, cutter: BodyCutter): CutWatch {
    const from = cutter.cut.length;
    // Every request's, not only those cut so far: a request the page gives up at once can fail before its route has
    // sent it to be cut.
    const outcomes = new Map<Request, { answered: boolean; failure?: string }>();
    const ends = new Map<Request, { done: Promise<void>; end: () => void }>();
    const endOf = (request: Request) => {
        let entry = ends.get(request);
        if (!entry) {
            let end = () => {};
            const done = new Promise<void>(resolve => { end = resolve; });
            entry = { done, end };
            ends.set(request, entry);
        }
        return entry;
    };
    page.on('response', response => {
        outcomes.set(response.request(), { ...outcomes.get(response.request()), answered: true });
    });
    page.on('requestfailed', request => {
        outcomes.set(request, { answered: outcomes.get(request)?.answered ?? false, failure: request.failure()?.errorText });
        endOf(request).end();
    });
    return { cut: () => cutter.cut.slice(from), outcome: request => outcomes.get(request), ended: request => endOf(request).done };
}

/** How a cut request ended, as the tests read it: whether its answer came, and its failure. */
function cutOutcome(cuts: CutWatch, request: Request): string {
    const outcome = cuts.outcome(request);
    return `${outcome?.answered ? 'answered' : 'not answered'}, ${outcome?.failure ? `then failed (${outcome.failure})` : 'not failed'}`;
}

/** A cut that reached a read the page kept: its answer (status and headers) came, then its body failed in mid-read. */
const CUT_IN_MID_READ = 'answered, then failed (net::ERR_CONTENT_LENGTH_MISMATCH)';
/** A cut the page gave up itself before its answer came (Strict Mode's first mount under `next dev`): no read kept it. */
const GIVEN_UP_BY_THE_PAGE = 'not answered, then failed (net::ERR_ABORTED)';

/**
 * Under `next dev`: whether to cut the body of a read's next ask, so that a cut reaches a read the page keeps. Every ask
 * is cut until one cut has reached such a read (`CUT_IN_MID_READ`); a cut the page gave up itself does not count. Each
 * earlier cut has ended first, as the browser saw it (or the test has: `openGates`), so the answer is read from how they
 * ended.
 */
export async function cutUntilAKeptRead(cuts: CutWatch): Promise<boolean> {
    const open = cuts.cut().filter(request => !cuts.outcome(request)?.failure);
    if (open.length) await Promise.race([Promise.all(open.map(request => cuts.ended(request))), new Gate().wait()]);
    return !cuts.cut().some(request => cutOutcome(cuts, request) === CUT_IN_MID_READ);
}

/**
 * Under `next dev`, where a read made as a component mounts may be given up by the page's own second mount: waits until
 * a cut request reached a read the page kept (its answer came, then its body failed in mid-read), and checks that every
 * cut before it was given up by the page before its answer came. Answers that request. Both failures list what each cut
 * request became.
 */
export async function expectCutReachedAKeptRead(cuts: CutWatch): Promise<Request> {
    const outcomes = () => cuts.cut().map(request => cutOutcome(cuts, request));
    await expect.poll(outcomes, { timeout: 10_000, message: 'each cut request: one reached a read the page kept, its headers came, then its body failed' })
        .toContain(CUT_IN_MID_READ);
    const each = outcomes();
    expect(each, 'each cut request: those before the read the page kept were given up by the page before their answer came')
        .toEqual([...Array.from({ length: each.length - 1 }, () => GIVEN_UP_BY_THE_PAGE), CUT_IN_MID_READ]);
    return cuts.cut()[each.length - 1];
}

/** Waits until `count` requests have been cut, each reaching the page as a body failed in mid-read: its answer (status
 * and headers) came, then the request failed. */
export async function expectBodiesCut(cuts: CutWatch, count: number) {
    await expect.poll(() => cuts.cut().map(request => cutOutcome(cuts, request)), { timeout: 10_000, message: 'each cut request: its headers came, then its body failed' })
        .toEqual(Array.from({ length: count }, () => CUT_IN_MID_READ));
}

// --- Pictures ---

/** The small picture every media request is answered with. */
export const PICTURE = image({ width: 64, height: 48 });

/** A picture's address as the tests count it: its path and query without the retry=N a later try adds. */
export function pictureKey(url: URL): string {
    const params = new URLSearchParams(url.search);
    params.delete('retry');
    const query = params.toString();
    return query ? `${url.pathname}?${query}` : url.pathname;
}

export interface PictureRoute {
    asks: Asks;
    /** The retry=N of each ask of a key, in order (null: none). */
    retries: Map<string, (string | null)[]>;
}

/**
 * Answers every media request with PICTURE, except the requests `watched` names: those are counted by address (without
 * retry=N), and the n-th ask of an address is lost on the network (`route.abort('failed')`) when `fails(n)`.
 */
export async function routePictures(page: Page, watched: (url: URL) => boolean, fails: (turn: number) => boolean): Promise<PictureRoute> {
    const pictures: PictureRoute = { asks: new Asks(), retries: new Map() };
    await page.route('**/api/samples/*/media**', async route => {
        const url = new URL(route.request().url());
        if (watched(url)) {
            const key = pictureKey(url);
            const turn = pictures.asks.note(key);
            pictures.retries.set(key, [...(pictures.retries.get(key) ?? []), url.searchParams.get('retry')]);
            if (fails(turn)) {
                await route.abort('failed').catch(ignore);
                return;
            }
        }
        await route.fulfill({ contentType: 'image/png', body: PICTURE }).catch(ignore);
    });
    return pictures;
}

/** Whether a picture element has loaded a picture. */
export async function pictureLoaded(img: Locator): Promise<boolean> {
    if (await img.count() === 0) return false;
    return img.first().evaluate((node: HTMLImageElement) => node.complete && node.naturalWidth > 0);
}

/** The retry params of each ask a picture wants: none, then 1, 2, 3 (rule 5: retry=N on the address, as today). */
export function retryParams(asks: number): (string | null)[] {
    return Array.from({ length: asks }, (_, i) => (i === 0 ? null : String(i)));
}

/** Checks there are `keys` pictures asked, each `times` times, with retry=N on each later try. */
export function expectEachAsked(pictures: PictureRoute, keys: number, times: number) {
    expect(pictures.asks.keys().map(key => pictures.asks.count(key)), `${keys} pictures, each asked ${times} times`)
        .toEqual(Array.from({ length: keys }, () => times));
    for (const key of pictures.asks.keys()) {
        expect(pictures.retries.get(key), `${key}: retry=N on each later try`).toEqual(retryParams(times));
    }
}

/** Waits until there are `keys` pictures asked, each `times` times (a failure shows how often each was asked). */
export async function untilEachAsked(pictures: PictureRoute, keys: number, times: number, timeout: number) {
    await expect.poll(() => pictures.asks.keys().map(key => pictures.asks.count(key)),
        { timeout, message: `${keys} pictures, each asked ${times} times` }).toEqual(Array.from({ length: keys }, () => times));
}

// --- Grid tiles asking for a new address ---

export interface TileCase { pictures: PictureRoute; since: number }

/**
 * Opens the dataset and waits until each of its `tiles` tiles shows its picture; with `overlay`, turns that box field's
 * overlay on and waits until each tile draws its box. Then makes the tiles larger (the grid's Size slider, ten steps up
 * from 25 to 35, so the thumbnail's w= goes from 256 to 384): each tile asks for a new address, whose n-th ask is lost
 * on the network when `fails(n)`. Only the new addresses are counted.
 */
export async function changeTileSize(
    page: Page, datasetId: number, tiles: number, fails: (turn: number) => boolean, overlay?: string,
): Promise<TileCase> {
    const before = new Set<string>();
    let watching = false;
    const pictures = await routePictures(page, url => {
        const w = url.searchParams.get('w');
        if (!watching) {
            if (w) before.add(w);
            return false;
        }
        return !!w && !before.has(w);
    }, fails);
    await page.goto(`/datasets/${datasetId}`);
    const grid = page.getByTestId('panel-grid');
    const cells = grid.getByTestId('grid-cell');
    await expect(cells).toHaveCount(tiles, { timeout: 20_000 });
    for (const cell of await cells.all()) {
        await expect.poll(() => pictureLoaded(cell.locator('img')), { timeout: 15_000 }).toBe(true);
    }
    if (overlay) {
        const toggle = page.getByTestId(`overlay-toggle-${overlay}`);
        await expect(toggle).toBeVisible({ timeout: 15_000 });
        await toggle.click();
        await expect(toggle).toHaveAttribute('aria-pressed', 'true');
        for (const cell of await cells.all()) {
            await expect(cell.locator('rect[fill="none"][stroke]'), 'the tile draws its box').toHaveCount(1, { timeout: 15_000 });
        }
    }
    const slider = grid.getByRole('slider');
    await expect(slider).toHaveAttribute('aria-valuenow', '25');
    watching = true;
    const since = Date.now();
    await slider.press('PageUp');
    await expect(slider).toHaveAttribute('aria-valuenow', '35');
    return { pictures, since };
}
