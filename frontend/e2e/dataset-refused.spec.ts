import { test, expect, type Browser, type Page, type Request, type Route } from '@playwright/test';
import { adminLogin, apiFetch, deleteDatasetAndWait, readState } from './api';
import { AUTH_STATE, gotoDataset } from './helpers';
import { allSteps, createSmallDataset, createUser, signIn, stamp, type TestUser } from './access-helpers';

// A dataset you cannot open shows one message, never the grid's (contract g20, "a dataset you cannot open shows one
// message"). Opening a dataset the user may not open (403), or one that does not exist (404), shows the page's one
// message (`dataset-unavailable`), and at no moment, whatever the order the refusals arrive in, does any panel show
// the server's words for it, a line about a job, a Retry button, or a toast (rule 1). The grid's "unavailable" panel
// stays what it is for: a view that cannot be read now and can be later (rule 2).
//
// Read here:
// - The order is the test's, not chance's: the page's GET of the dataset's own record is held by a route while the
//   panels' requests are let through (test 1), or the panels' requests are held while the record's refusal goes first
//   (test 2). Every held request is let through by the test, and every route is ended before the page closes.
// - "Every panel": the page opens on a layout holding all eight panel types (grid, sidebar, embeddings, map,
//   histogram, duplicates, concepts, sparse sample), set in localStorage as the app keeps a layout. The top bar's
//   pieces are there in any layout.
// - "Let through first" is a state, never a time: the requests the page sends at once on open (ASKED_AT_ONCE) have
//   each been answered, and no request about the dataset is still on its way. Rule 3 (no request added, delayed or
//   reordered) is held for those: each was sent while the dataset's own answer was still held.
// - "Ever added": an init script records, from the page's very start, every node the page adds and every text it
//   changes (a MutationObserver), so a panel or a toast shown for a moment still counts. Before each look the page
//   takes a turn (a zero timer, a frame and a zero timer), so what it was handed is drawn first.
// - Rule 1's four things, as looked for in what was added: the server's words (the `detail` of the dataset's own
//   refusal and of every refused panel request), a line about a job (the word "job"), a Retry button (a button, or a
//   text, saying "retry" or "try again"), a toast (anything added in the toasts' corner, and the error toast's
//   "Couldn't load data"). And, by rule 1 as section 4.2 makes it exact, a panel's or the top bar's own failure text:
//   "Failed to load …" in any panel (the duplicates' "Failed to load hash data", the map's "Failed to load map data",
//   the histogram's "Failed to load histogram"), and the count's "Count unavailable".
// - While the dataset's refusal is held, the count shows its loading state (4.2): the top bar's `total-samples` says
//   "Counting…".
// - Access that ends while the page is open (rule 6) is not tested here.
test.describe.configure({ timeout: 120_000 });

const LAYOUT_KEY = 'fridge-panel-layout-v2';
const leaf = (panelType: string) => ({ id: `refused-${panelType}`, type: 'leaf', data: { panelType }, size: 25 });
const EVERY_PANEL = {
    id: 'root',
    type: 'group',
    direction: 'vertical',
    children: [
        { id: 'refused-top', type: 'group', direction: 'horizontal', size: 50, children: ['grid', 'filters', 'embeddings', 'map'].map(leaf) },
        {
            id: 'refused-bottom',
            type: 'group',
            direction: 'horizontal',
            size: 50,
            children: ['histogram', 'duplicates', 'concepts', 'sparse-sample'].map(leaf),
        },
    ],
};

// The requests the page sends at once on open, beside the dataset's own record, as today (main, a production build):
// each panel's first request and the top bar's count. The map's points go once the map has loaded, which needs no
// answer about the dataset. A request that follows another's answer (a refused one has none) is not among them.
const ASKED_AT_ONCE = [
    'POST /samples/query (objects probe)',  // the page: does the dataset have object rows
    'POST /samples/query (count)',  // the top bar's count and the grid's, one request
    'POST /samples/query (first page)',  // the grid
    'GET /coverage',  // the grid, the concepts
    'POST /field-stats',  // the page's schema (the sidebar, the histogram's fields)
    'GET /embeddings/fields',  // the embeddings, the concepts, Find similar
    'GET /embeddings/patch-scales',  // the patches
    'GET /hashes/fields',  // the grid's duplicates
    'POST /hashes/stats',  // the duplicates
    'POST /histogram',  // the histogram
    'POST /histogram/preview',  // the histogram
    'GET /concepts',  // the concepts
    'GET /sparse-sample/available-fields',  // the sparse sample
    'POST /map_points',  // the map
];

/** ASKED_AT_ONCE as this page asks: without the map's points when the page shows that it has no Mapbox token (its map
 * panel names the setting, as the map specs read it), for then the map asks for nothing. With a token, all of them. */
async function askedAtOnce(page: Page): Promise<string[]> {
    const noToken = await page.getByTestId('panel-map').getByText(/NEXT_PUBLIC_MAPBOX_TOKEN/).isVisible();
    return noToken ? ASKED_AT_ONCE.filter(kind => kind !== 'POST /map_points') : ASKED_AT_ONCE;
}

const MESSAGE = { 403: /You don't have access to this dataset\./, 404: /This dataset doesn't exist\./ } as const;
type Refusal = keyof typeof MESSAGE;

// The toasts' corner: ToastProvider's portal under <body>.
const TOAST_BOX = 'body > div.fixed.bottom-4.right-4';
const RETRY = /\bretry\b|\btry again\b/i;
const JOB = /\bjobs?\b/i;
const ERROR_TOAST = /Couldn't load data/;
// A panel's or the top bar's own failure text (4.2): "Failed to load …" in any panel, the count's "Count unavailable".
const PANEL_FAILURE = /Failed to load[^.—\n]*/;
const COUNT_FAILURE = /Count unavailable/;
// The count's loading state (4.2), in the top bar's `total-samples`.
const COUNTING = 'Counting…';

type Added = { texts: string[]; buttons: string[]; toasts: string[] };

/** Records, from the page's very start, every node it adds and every text it changes (read by `ruleOneProblems`). */
async function recordWhatThePageAdds(page: Page) {
    await page.addInitScript((toastBox) => {
        const added = { texts: [] as string[], buttons: [] as string[], toasts: [] as string[] };
        (window as unknown as { __added: typeof added }).__added = added;
        new MutationObserver(mutations => {
            for (const mutation of mutations) {
                if (mutation.type === 'characterData') {
                    added.texts.push(mutation.target.textContent ?? '');
                    continue;
                }
                mutation.addedNodes.forEach(node => {
                    added.texts.push(node.textContent ?? '');
                    if (!(node instanceof Element)) return;
                    const buttons = [...(node.matches('button, [role="button"]') ? [node] : []), ...node.querySelectorAll('button, [role="button"]')];
                    for (const button of buttons) added.buttons.push(`${button.textContent ?? ''} ${button.getAttribute('aria-label') ?? ''}`);
                    const inToastBox = node.parentElement?.closest(toastBox) || (node.matches(toastBox) && node.childElementCount > 0);
                    if (inToastBox) added.toasts.push(node.textContent || '(a toast)');
                });
            }
        }).observe(document, { childList: true, subtree: true, characterData: true });
    }, TOAST_BOX);
}

/** Opens the page on a layout of all eight panel types. */
async function onEveryPanel(page: Page) {
    await page.addInitScript(([key, layout]) => localStorage.setItem(key, layout), [LAYOUT_KEY, JSON.stringify(EVERY_PANEL)] as const);
}

/** Lets the page take its turns, so what it was handed (answers already in) is drawn: React Query notifies on a zero
 * timer, React renders in a task of its own, a frame paints. Not a wait for time. */
async function pageTurn(page: Page) {
    await page.evaluate(() => new Promise<void>(resolve => setTimeout(() => requestAnimationFrame(() => setTimeout(resolve, 0)), 0)));
}

/** Everything of rule 1 the page added since it started (and Retry buttons on it now), as readable lines. */
async function ruleOneProblems(page: Page, words: string[]): Promise<string[]> {
    await pageTurn(page);
    const added = await page.evaluate(() => (window as unknown as { __added: Added }).__added);
    const short = (text: string) => text.replace(/\s+/g, ' ').trim().slice(0, 200);
    const problems: string[] = [];
    for (const text of added.texts) {
        for (const word of words) if (text.includes(word)) problems.push(`the server's words "${word}": ${short(text)}`);
        if (JOB.test(text)) problems.push(`a line about a job: ${short(text)}`);
        if (RETRY.test(text)) problems.push(`a retry: ${short(text)}`);
        if (ERROR_TOAST.test(text)) problems.push(`an error toast: ${short(text)}`);
        const failure = text.match(PANEL_FAILURE);
        if (failure) problems.push(`a panel's own failure text: ${short(failure[0])}`);
        if (COUNT_FAILURE.test(text)) problems.push('the count\'s failure text: Count unavailable');
    }
    for (const label of added.buttons) if (RETRY.test(label)) problems.push(`a Retry button: ${short(label)}`);
    for (const text of added.toasts) problems.push(`a toast: ${short(text)}`);
    const retryButtons = await page.getByRole('button', { name: RETRY }).count();
    if (retryButtons) problems.push(`${retryButtons} Retry button(s) on the page now`);
    return [...new Set(problems)];
}

/** What the top bar's count shows now, unless it is its loading state (a look's page turn comes first). */
async function countNotLoading(page: Page): Promise<string[]> {
    const shown = (await page.getByTestId('total-samples').allTextContents()).map(text => text.trim());
    return shown.length === 1 && shown[0] === COUNTING ? [] : [`the count shows ${JSON.stringify(shown)}, not "${COUNTING}"`];
}

/** A request of a panel or of the top bar about dataset `id`: any API request about it but its own record. */
function isPanelUrl(url: URL, id: number) {
    return url.pathname.startsWith(`/api/datasets/${id}/`) || url.searchParams.get('dataset_id') === String(id);
}

const OBJECT_PROBE = JSON.stringify({ logic: 'AND', filters: [{ field: 'media_type', operator: '=', value: 'object' }] });

/** "POST /samples/query (count)", "GET /coverage", …: the method and the path under the dataset. */
function kindOf(request: Request, id: number): string {
    const url = new URL(request.url());
    const prefix = `/api/datasets/${id}`;
    const path = url.pathname.startsWith(`${prefix}/`) ? url.pathname.slice(prefix.length) : url.pathname;
    const kind = `${request.method()} ${path}`;
    if (path !== '/samples/query') return kind;
    const body = request.postDataJSON() as { limit?: number; offset?: number; filters?: unknown } | null;
    if (body?.limit === 0) return `${kind} (${JSON.stringify(body.filters) === OBJECT_PROBE ? 'objects probe' : 'count'})`;
    return `${kind} (${body?.offset ? 'a later page' : 'first page'})`;
}

type Asked = { request: Request; kind: string; answered: boolean; status?: number; words?: Promise<string | undefined> };

/** Every panel request about dataset `id`, with whether it has been answered (or given up) and the refusal's words. */
function watchPanels(page: Page, id: number): Asked[] {
    const asked: Asked[] = [];
    const entry = (request: Request) => asked.find(each => each.request === request);
    page.on('request', request => {
        if (isPanelUrl(new URL(request.url()), id)) asked.push({ request, kind: kindOf(request, id), answered: false });
    });
    page.on('response', response => {
        const each = entry(response.request());
        if (!each) return;
        each.status = response.status();
        if (!response.ok()) {
            each.words = response.json().then(
                (body: { detail?: unknown } | null) => (typeof body?.detail === 'string' ? body.detail : undefined),
                () => undefined,  // a body the page no longer holds: nothing to look for
            );
        }
    });
    const settle = (request: Request) => {
        const each = entry(request);
        if (each) each.answered = true;
    };
    page.on('requestfinished', settle);
    page.on('requestfailed', settle);
    return asked;
}

/** Whether the app is served by its production build (`next start`), as the local CI's browser job serves it. Under
 * `next dev` (the public CI's) React's Strict Mode mounts twice, and a request sent as a panel mounts may be sent twice. */
const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';

/** Under `next dev` only: a request the page gave up itself before any answer came (Strict Mode's first mount), which
 * has no answer to look at. */
function givenUpUnderNextDev(one: Asked): boolean {
    return !PRODUCTION_BUILD && one.status === undefined && one.request.failure()?.errorText === 'net::ERR_ABORTED';
}

/** What is still open: the kinds in `expected` not answered yet, and every request still on its way. */
function stillOpen(asked: Asked[], expected: string[]) {
    return {
        notAnswered: expected.filter(kind => !asked.some(each => each.kind === kind && each.answered)),
        onItsWay: asked.filter(each => !each.answered).map(each => each.kind),
    };
}

/** The server's words for the refusal: the dataset's own and every refused panel request's. */
async function serverWords(asked: Asked[], own: string): Promise<string[]> {
    const theirs = await Promise.all(asked.map(each => each.words));
    return [...new Set([own, ...theirs.filter((word): word is string => !!word)])];
}

/** A route's request let through, unless the page gave it up meanwhile (a panel that went away): then nothing is left
 * to answer, and the route is over. */
async function letThrough(route: Route) {
    try {
        await route.continue();
    } catch {
        // The request was cancelled by the page.
    }
}

/** Holds every request `matches` takes until `release()`; later ones go straight through. `active` counts the held
 * routes not yet ended. */
async function hold(page: Page, matches: (url: URL) => boolean, method?: string) {
    let open!: () => void;
    const released = new Promise<void>(resolve => { open = resolve; });
    const state = { held: 0, active: 0, released: false };
    await page.route(matches, async route => {
        if (state.released || (method && route.request().method() !== method)) return letThrough(route);
        state.held += 1;
        state.active += 1;
        try {
            await released;
            await letThrough(route);
        } finally {
            state.active -= 1;
        }
    });
    return {
        state,
        release: () => {
            state.released = true;
            open();
        },
    };
}

/** The dataset's own refusal, asked directly: its status and the server's words. */
async function ownRefusal(page: Page, id: number, status: Refusal): Promise<string> {
    const answer = await page.request.get(`/api/datasets/${id}`);
    expect(answer.status()).toBe(status);
    const { detail } = await answer.json();
    expect(typeof detail).toBe('string');
    return detail;
}

type Holds = Array<{ release: () => void }>;

/** Runs `body` on a page of `user`'s own, and afterwards lets every held request through, ends every route and closes
 * the page, whatever became of the test. */
async function asUser(browser: Browser, user: TestUser, body: (page: Page, holds: Holds) => Promise<void>) {
    const { context, page } = await signIn(browser, user);
    const holds: Holds = [];
    try {
        await body(page, holds);
    } finally {
        for (const each of holds) each.release();
        await page.unrouteAll({ behavior: 'wait' });
        await context.close();
    }
}

/** Prepares `page` to open dataset `id`: what it adds is recorded from its start, it opens on every panel, its panel
 * requests are watched, and its GET of the dataset's own record is held. */
async function prepare(page: Page, holds: Holds, id: number, status: Refusal) {
    const own = await ownRefusal(page, id, status);
    await recordWhatThePageAdds(page);
    await onEveryPanel(page);
    const asked = watchPanels(page, id);
    const record = await hold(page, url => url.pathname === `/api/datasets/${id}`, 'GET');
    holds.push(record);
    return { own, asked, record };
}

test.describe('a dataset you cannot open', () => {
    let cookie = '';
    let user: TestUser;
    let privateId = 0;
    // An id no dataset has (ids are a SERIAL far below it).
    const missingId = 2_000_000_000 + Math.floor(Math.random() * 100_000_000);

    test.beforeAll(async () => {
        cookie = await adminLogin();
        privateId = await createSmallDataset(cookie, `e2e-refused-${stamp()}`);
        user = await createUser(cookie, `e2e_refused_${stamp()}`, 'guest');
    });
    test.afterAll(async () => {
        test.setTimeout(180_000);
        await allSteps([
            async () => { if (privateId) await deleteDatasetAndWait(cookie, privateId, 120_000); },
            async () => { if (user) await apiFetch(cookie, `/users/${user.id}`, { method: 'DELETE' }); },
        ]);
    });

    const cases: Array<{ status: Refusal; what: string; id: () => number }> = [
        { status: 403, what: 'a dataset the user may not open (403)', id: () => privateId },
        { status: 404, what: 'a dataset that does not exist (404)', id: () => missingId },
    ];

    for (const { status, what, id: idOf } of cases) {
        test(`${what}: the panels refused first, the dataset's refusal held, shows only the page's one message`, async ({ browser }) => {
            // Rule 1, section 2 test 1; rule 3 for the requests asked at once; rule 4 (every panel, the top bar).
            const id = idOf();
            await asUser(browser, user, async (page, holds) => {
                const { own, asked, record } = await prepare(page, holds, id, status);
                await page.goto(`/datasets/${id}`);
                // Let through first: every request asked at once has been answered, and none is on its way, while the
                // dataset's own answer is still held (rule 3: each was sent before it).
                await expect.poll(async () => stillOpen(asked, await askedAtOnce(page)), {
                    timeout: 45_000,
                    message: "the panels' requests answered while the dataset's own answer is held",
                }).toEqual({ notAnswered: [], onItsWay: [] });
                expect(record.state.held, "the page's GET of the dataset's own record is held").toBeGreaterThan(0);
                expect(record.state.active, "and is still held").toBe(record.state.held);
                // Each refused as the dataset is; one the page gave up under `next dev` has no answer, and its kind must
                // still have one refused.
                const atOnce = asked.filter(one => ASKED_AT_ONCE.includes(one.kind) && !givenUpUnderNextDev(one));
                for (const each of atOnce) {
                    expect(each.status, `${each.kind} is refused as the dataset is`).toBe(status);
                }
                expect((await askedAtOnce(page)).filter(kind => !atOnce.some(one => one.kind === kind)), 'each kind asked at once, refused')
                    .toEqual([]);

                // Nothing of rule 1 (with 4.2's failure texts), and the count still in its loading state (4.2). Soft, so
                // that a failure here still lets the look after the dataset's refusal say what it sees.
                const whileHeld = [...await ruleOneProblems(page, await serverWords(asked, own)), ...await countNotLoading(page)];
                expect.soft(whileHeld, "while the dataset's refusal is held").toEqual([]);

                record.release();
                await expect(page.getByTestId('dataset-unavailable')).toHaveText(MESSAGE[status]);
                await expect.poll(() => stillOpen(asked, []).onItsWay, { timeout: 30_000 }).toEqual([]);
                expect(await ruleOneProblems(page, await serverWords(asked, own)), "after the dataset's refusal").toEqual([]);
                await expect(page.getByTestId('dataset-unavailable')).toHaveText(MESSAGE[status]);
            });
        });

        test(`${what}: the dataset's refusal first, the panels' held and then let through, shows only the page's one message`, async ({ browser }) => {
            // Rule 1, section 2 test 2 (the other order); rule 3 for the requests asked at once.
            const id = idOf();
            await asUser(browser, user, async (page, holds) => {
                const { own, asked, record } = await prepare(page, holds, id, status);
                const panels = await hold(page, url => isPanelUrl(url, id));
                holds.push(panels);
                await page.goto(`/datasets/${id}`);
                // Every request asked at once is sent (and held) while the dataset's own answer is held (rule 3).
                await expect.poll(async () => (await askedAtOnce(page)).filter(kind => !asked.some(each => each.kind === kind)), {
                    timeout: 45_000,
                    message: "the panels' requests sent while the dataset's own answer is held",
                }).toEqual([]);
                expect(record.state.held, "the page's GET of the dataset's own record is held").toBeGreaterThan(0);
                expect(panels.state.active, "every panel request is still held as the dataset's refusal goes").toBe(panels.state.held);

                record.release();
                await expect(page.getByTestId('dataset-unavailable')).toHaveText(MESSAGE[status]);
                expect.soft(await ruleOneProblems(page, [own]), "after the dataset's refusal, the panels' held").toEqual([]);

                panels.release();
                await expect.poll(() => ({ onItsWay: stillOpen(asked, []).onItsWay, held: panels.state.active }), { timeout: 30_000 })
                    .toEqual({ onItsWay: [], held: 0 });
                expect(await ruleOneProblems(page, await serverWords(asked, own)), "after the panels' refusals").toEqual([]);
                await expect(page.getByTestId('dataset-unavailable')).toHaveText(MESSAGE[status]);
            });
        });
    }
});

test.describe('a dataset you can open', () => {
    test.use({ storageState: AUTH_STATE });

    test("a grid read refused for rescoring shows the grid's panel, its words and its Retry, as today", async ({ page }) => {
        // Rule 2's pin, section 2 test 3: the grid's "unavailable" panel stays what it is for, a view that cannot be
        // read now and can be later.
        const { datasetId } = readState();
        const refusal = 'Concept "water" is being rescored; use it again when its scoring job finishes';
        // The grid's reads (its count and its pages) are refused, as the server refuses a view filtered by a concept
        // being rescored; the has-objects probe goes through.
        await page.route(`**/api/datasets/${datasetId}/samples/query`, route => {
            const body = route.request().postDataJSON() as { limit?: number; filters?: unknown } | null;
            const probe = body?.limit === 0 && JSON.stringify(body.filters) === OBJECT_PROBE;
            return probe ? route.continue() : route.fulfill({ status: 409, json: { detail: refusal } });
        });
        await gotoDataset(page);
        const unavailable = page.getByTestId('grid-unavailable');
        await expect(unavailable).toContainText(refusal, { timeout: 15_000 });
        await expect(unavailable).toContainText(JOB);
        await expect(unavailable.getByRole('button', { name: 'Retry' })).toBeVisible();
        await expect(page.getByTestId('dataset-unavailable')).toHaveCount(0);
        await page.unrouteAll({ behavior: 'wait' });
    });
});
