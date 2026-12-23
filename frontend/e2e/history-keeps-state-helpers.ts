import { test as base, expect, type Locator, type Page } from '@playwright/test';
import { adminLogin, createFixtureDataset, deleteDatasetAndWait, readState } from './api';
import { traverse } from './history-helpers';

// Helpers of e2e/history-keeps-state*.spec.ts and e2e/history-leaving.spec.ts: a history step keeps the page's saved
// state when the router rewrites its entry, and a navigation away is never undone by the page's own late writes.
// Everything here reads what a person or the browser can see: the screen, the address, the history entries (the state
// written on them, by whom and in what order), the requests, and the page's storage. Nothing reads the page's code.

// ---------------------------------------------------------------------------------------------------------------------
// The recorder
// ---------------------------------------------------------------------------------------------------------------------

/** The pages' own keys on a history entry: the dataset page's mark and the saved-version browser's two. */
export const PAGE_KEYS = ['_fridge', 'fridgeSnapshotQuery', 'fridgeSnapshotSampleOpened'];
/** Next's own keys, which its router writes alone when it rewrites an entry. */
export const NEXT_KEYS = ['__NA', '__PRIVATE_NEXTJS_INTERNALS_TREE'];
/** What a dataset page's entry records (docs/DATASET_MANAGEMENT.md, Links): its keys besides Next's. */
export const DATASET_ENTRY_KEYS = [
    '_fridge', 'address', 'brushedIds', 'currentEmbeddingRegion', 'currentPolygon', 'entryId', 'expiredSelections', 'sample',
    'samplePushed', 'selectedIds', 'selectionGrain', 'selectionSource', 'sourceView', 'viewStages',
];

/** An entry's state, as the recorder sums it up. */
export interface StateSummary {
    keys: string[];
    // The keys besides Next's (those not starting with __), and the pages' own among them.
    own: string[];
    page: string[];
    // The search the router's stored tree was rendered for.
    rs: string | null;
    // The dataset page's entry: its applied stages as rules ("idx >= 6"), and what else it holds.
    fr?: {
        stages: string[]; selected: number; brushed: number; polygon: boolean; sample: number | null; samplePushed: boolean;
        entryId: string | null; address: string | null;
    };
    // The saved-version browser's: the query an entry holds with the live address off, and the opened-sample mark.
    q?: string;
    opened?: boolean;
}

/** One record: a history write, an arrival, a document, a mark of the test's, a request of the router or the page. */
export interface Rec {
    kind: 'doc' | 'write' | 'pop' | 'pageshow' | 'pagehide' | 'mark' | 'rsc' | 'addr' | 'strip' | 'storage';
    // The document, and the order of the record in it: within one document the order is the page's own.
    doc: string;
    seq: number;
    at: number;
    // When the test heard of it.
    t: number;
    name?: 'pushState' | 'replaceState';
    url?: string | null;
    beforeHref?: string;
    href?: string;
    beforeKey?: string | null;
    key?: string | null;
    dataKeys?: string[] | null;
    before?: StateSummary | null;
    after?: StateSummary | null;
    state?: StateSummary | null;
    error?: string | null;
    refused?: string | null;
    stack?: string[];
    type?: string | null;
    label?: string;
    phase?: string;
    // A request's path; a storage write's key.
    path?: string;
    prefetch?: boolean;
    // A storage write: which storage, and the dataset, entry and filters its value names.
    area?: string;
    datasetId?: number | null;
    entryId?: string | null;
    stages?: string[] | null;
}

/** What the recorder offers the test inside the page (window.__g35). */
export interface InPage {
    mark: (label: string) => { doc: string; seq: number };
    refuse: (kind: 'DataCloneError' | 'TypeError' | null) => void;
    holdAddress: () => void;
    releaseAddress: () => void;
    address: () => { doc: string; pending: number; asked: number; held: number; gated: boolean };
    rsc: () => { doc: string; pending: number; started: number };
    prefetch: (path: string) => { started: number; done: number };
    strip: () => void;
    summary: () => StateSummary | null;
    click: (element: Element) => void;
    until: (ok: () => boolean) => Promise<void>;
    idle: () => Promise<void>;
}

/**
 * Runs in every document of the page before its own scripts (an init script). It wraps History.prototype's pushState
 * and replaceState, so every later wrapper, Next's history patch included (it saves what it finds as the browser's
 * own), writes through it: it is below everything, and sees each write as it reaches the browser. Each write, each
 * popstate, pageshow and pagehide, and each document, is sent to the test at once, in the page's own order. It also
 * follows the page's requests: the router's (`_rsc`), and the two that make a dataset page's address text
 * (filter_query/format and parse), whose answers it can hold back from the page until the test lets them go.
 */
function recorderInit() {
    if (window !== window.top) return;
    const win = window as unknown as Record<string, unknown>;
    if (win.__g35) return;
    const send = (record: object) => {
        try {
            (win.__g35send as (json: string) => void)(JSON.stringify(record));
        } catch {
            // No binding in this document.
        }
    };
    const doc = Math.random().toString(36).slice(2, 8);
    let seq = 0;
    const record = (fields: object) => {
        seq += 1;
        send({ ...fields, doc, seq, at: performance.now() });
        return { doc, seq };
    };
    const navigation = (win.navigation ?? null) as { currentEntry?: { key?: string } | null } | null;
    const key = () => navigation?.currentEntry?.key ?? null;
    const stateOf = Object.getOwnPropertyDescriptor(History.prototype, 'state')!.get!;
    const native = { pushState: History.prototype.pushState, replaceState: History.prototype.replaceState };
    const pageKeys = ['_fridge', 'fridgeSnapshotQuery', 'fridgeSnapshotSampleOpened'];
    type Filter = { field?: string; operator?: string; value?: unknown; filters?: Filter[] };
    const rules = (filter: Filter | undefined): string[] => (
        !filter ? [] : filter.field ? [`${filter.field} ${filter.operator} ${String(filter.value)}`] : (filter.filters ?? []).flatMap(rules)
    );
    const summary = (value: unknown) => {
        if (!value || typeof value !== 'object') return null;
        const s = value as Record<string, unknown>;
        const keys = Object.keys(s).sort();
        const own = keys.filter((name) => !name.startsWith('__'));
        const tree = s.__PRIVATE_NEXTJS_INTERNALS_TREE as { renderedSearch?: string } | undefined;
        const out: Record<string, unknown> = { keys, own, page: own.filter((name) => pageKeys.includes(name)), rs: tree?.renderedSearch ?? null };
        if (s._fridge === true) {
            const list = (name: string) => (Array.isArray(s[name]) ? (s[name] as unknown[]) : []);
            out.fr = {
                stages: list('viewStages').map((stage) => rules((stage as { filter?: Filter }).filter).join(' AND ')),
                selected: list('selectedIds').length,
                brushed: list('brushedIds').length,
                polygon: s.currentPolygon != null,
                sample: (s.sample as { id?: number } | null)?.id ?? null,
                samplePushed: s.samplePushed === true,
                entryId: typeof s.entryId === 'string' ? s.entryId : null,
                address: typeof s.address === 'string' ? s.address : null,
            };
        }
        if (typeof s.fridgeSnapshotQuery === 'string') out.q = s.fridgeSnapshotQuery;
        if (s.fridgeSnapshotSampleOpened === true) out.opened = true;
        return out;
    };

    // Set by the test (rule 6): a replaceState that is given an address and carries a page's keys throws, as a browser
    // refusing the state would, or as anything below could.
    let refuse: string | null = null;
    for (const name of ['pushState', 'replaceState'] as const) {
        const write = native[name];
        History.prototype[name] = function (this: History, data: unknown, unused: string, url?: string | URL | null) {
            const fields = {
                kind: 'write',
                name,
                url: url == null ? null : String(url),
                beforeHref: location.href,
                beforeKey: key(),
                dataKeys: data && typeof data === 'object' ? Object.keys(data).sort() : null,
                before: summary(stateOf.call(this)),
                stack: (new Error().stack ?? '').split('\n').slice(2, 10).map((line) => line.trim()),
            };
            const carriesPageKeys = (fields.dataKeys ?? []).some((name) => pageKeys.includes(name));
            if (refuse && name === 'replaceState' && url != null && carriesPageKeys) {
                record({ ...fields, href: location.href, key: key(), after: fields.before, error: null, refused: refuse });
                throw refuse === 'DataCloneError'
                    ? new DOMException('The test refused this state (rule 6)', 'DataCloneError')
                    : new TypeError('The test made this write throw (rule 6)');
            }
            let error: string | null = null;
            try {
                return write.call(this, data, unused, url);
            } catch (thrown) {
                error = String(thrown);
                throw thrown;
            } finally {
                record({ ...fields, href: location.href, key: key(), after: summary(stateOf.call(this)), error, refused: null });
            }
        };
    }
    // What the page keeps in the browser's storage (its keys start with "fridge-"): each write, summed up as the dataset
    // and entry it names and the filters it holds.
    const setItem = Storage.prototype.setItem;
    Storage.prototype.setItem = function (this: Storage, name: string, value: string) {
        setItem.call(this, name, value);
        if (typeof name !== 'string' || !name.startsWith('fridge-')) return;
        let parsed: Record<string, unknown> | null = null;
        try {
            parsed = JSON.parse(value) as Record<string, unknown>;
        } catch {
            parsed = null;
        }
        let area = 'session';
        try {
            area = this === window.localStorage ? 'local' : 'session';
        } catch {
            // The storage can't be reached.
        }
        const stages = parsed && Array.isArray(parsed.viewStages)
            ? (parsed.viewStages as { filter?: Filter }[]).map((stage) => rules(stage.filter).join(' AND ')) : null;
        record({ kind: 'storage', area, path: name, datasetId: parsed?.datasetId ?? null, entryId: parsed?.entryId ?? null, stages });
    };
    const load = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined;
    record({ kind: 'doc', href: location.href, key: key(), type: load?.type ?? null, state: summary(stateOf.call(history)) });
    addEventListener('popstate', (event) => record({ kind: 'pop', href: location.href, key: key(), state: summary(event.state) }), true);
    addEventListener('pageshow', (event) => record({ kind: 'pageshow', persisted: event.persisted, key: key() }), true);
    addEventListener('pagehide', (event) => record({ kind: 'pagehide', persisted: event.persisted, key: key() }), true);

    // The page's requests.
    const address = { pending: 0, asked: 0, held: 0 };
    let addressGate: { wait: Promise<void>; open: () => void } | null = null;
    const rsc = { pending: 0, started: 0 };
    const prefetchStarted = new Map<string, number>();
    const prefetchDone = new Map<string, number>();
    const fetchNative = window.fetch;
    window.fetch = function (input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
        let url: URL | null = null;
        try {
            url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, location.href);
        } catch {
            url = null;
        }
        if (url && /\/filter_query\/(format|parse)$/.test(url.pathname)) {
            // The address text: the whole answer is read, then given to the page once the test lets it.
            address.pending += 1;
            address.asked += 1;
            const path = url.pathname;
            record({ kind: 'addr', phase: 'asked', path });
            return (async () => {
                try {
                    const answer = await fetchNative.call(window, input, init);
                    const body = [101, 204, 205, 304].includes(answer.status) ? null : await answer.arrayBuffer();
                    if (addressGate) {
                        address.held += 1;
                        record({ kind: 'addr', phase: 'held', path });
                        while (addressGate) await addressGate.wait;
                    }
                    record({ kind: 'addr', phase: 'answered', path });
                    return new Response(body, { status: answer.status, statusText: answer.statusText, headers: answer.headers });
                } finally {
                    address.pending -= 1;
                }
            })();
        }
        if (url && url.searchParams.has('_rsc')) {
            const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
            const prefetchHeader = headers.get('next-router-prefetch');
            const prefetch = (prefetchHeader !== null && prefetchHeader !== '4') || headers.get('next-router-segment-prefetch') !== null;
            const path = url.pathname;
            if (prefetch) prefetchStarted.set(path, (prefetchStarted.get(path) ?? 0) + 1);
            else {
                rsc.pending += 1;
                rsc.started += 1;
            }
            record({ kind: 'rsc', phase: 'asked', path, prefetch });
            const asked = fetchNative.call(window, input, init);
            const settle = (phase: string) => {
                if (prefetch) prefetchDone.set(path, (prefetchDone.get(path) ?? 0) + 1);
                else rsc.pending -= 1;
                record({ kind: 'rsc', phase, path, prefetch });
            };
            // A copy of the answer is read to its end: the router's answer has then wholly arrived.
            asked.then((answer) => answer.clone().arrayBuffer()).then(() => settle('answered'), () => settle('failed'));
            return asked;
        }
        return fetchNative.call(window, input, init);
    };

    const control = {
        mark: (label: string) => record({ kind: 'mark', label }),
        refuse: (kind: string | null) => { refuse = kind; },
        holdAddress: () => {
            if (addressGate) return;
            let open = () => {};
            const wait = new Promise<void>((resolve) => { open = resolve; });
            addressGate = { wait, open };
        },
        releaseAddress: () => {
            const gate = addressGate;
            addressGate = null;
            gate?.open();
        },
        address: () => ({ doc, ...address, gated: addressGate !== null }),
        rsc: () => ({ doc, ...rsc }),
        prefetch: (path: string) => ({ started: prefetchStarted.get(path) ?? 0, done: prefetchDone.get(path) ?? 0 }),
        // The current entry stripped to Next's own two keys, written past every wrapper (the browser's own method, as it
        // was before any script of the page ran): as Next's rewrite left entries before this fix, or another script.
        strip: () => {
            const state = stateOf.call(history) as Record<string, unknown> | null;
            native.replaceState.call(history, { __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: state?.__PRIVATE_NEXTJS_INTERNALS_TREE }, '');
            record({ kind: 'strip', key: key(), href: location.href, after: summary(stateOf.call(history)) });
        },
        summary: () => summary(stateOf.call(history)),
        // A mouse click as the browser makes one: pointer and mouse down and up, then click.
        click: (element: Element) => {
            const box = element.getBoundingClientRect();
            const at = { bubbles: true, cancelable: true, composed: true, view: window, clientX: box.left + box.width / 2, clientY: box.top + box.height / 2, button: 0 };
            const pointer = { pointerId: 1, pointerType: 'mouse', isPrimary: true };
            element.dispatchEvent(new PointerEvent('pointerdown', { ...at, ...pointer, buttons: 1 }));
            element.dispatchEvent(new MouseEvent('mousedown', { ...at, buttons: 1 }));
            element.dispatchEvent(new PointerEvent('pointerup', { ...at, ...pointer, buttons: 0 }));
            element.dispatchEvent(new MouseEvent('mouseup', { ...at, buttons: 0 }));
            element.dispatchEvent(new MouseEvent('click', { ...at, buttons: 0 }));
        },
        // Until `ok` holds, checked at each change of the page's elements.
        until: (ok: () => boolean) => new Promise<void>((resolve) => {
            if (ok()) return resolve();
            const observer = new MutationObserver(() => {
                if (!ok()) return;
                observer.disconnect();
                resolve();
            });
            observer.observe(document, { childList: true, subtree: true, characterData: true, attributes: true });
        }),
        // Until the page's main thread is idle: every task it had queued has run.
        idle: () => new Promise<void>((resolve) => { requestIdleCallback(() => resolve()); }),
    };
    Object.defineProperty(window, '__g35', { value: control, enumerable: false });
}

/** Whether a write left the address as it was. */
export const keepsAddress = (r: Rec) => r.url == null || new URL(r.url, r.beforeHref).href === r.beforeHref;
/** The path a write put in the address (the one it found, when it gave none). */
export const pathOf = (r: Rec) => new URL(r.url ?? r.beforeHref!, r.beforeHref).pathname;
export const hasPageKeys = (s: StateSummary | null | undefined) => (s?.page.length ?? 0) > 0;
/** A write that went through (neither thrown nor refused). */
export const landed = (r: Rec) => r.kind === 'write' && !r.error && !r.refused;

export class Recorder {
    readonly recs: Rec[] = [];

    static async attach(page: Page): Promise<Recorder> {
        const recorder = new Recorder();
        await page.exposeBinding('__g35send', (_source, json: string) => {
            recorder.recs.push({ ...JSON.parse(json), t: Date.now() });
        });
        await page.addInitScript(recorderInit);
        return recorder;
    }

    /** Marks this moment in the page's own order of events; returns the mark once the test has it. */
    async mark(page: Page, label: string): Promise<Rec> {
        const at = await page.evaluate((text) => (window as unknown as { __g35: InPage }).__g35.mark(text), label);
        return this.find(at);
    }

    /** The record the page numbered `at`, once the test has it. */
    async find(at: { doc: string; seq: number }): Promise<Rec> {
        const pick = () => this.recs.find((r) => r.doc === at.doc && r.seq === at.seq);
        await expect.poll(() => pick() !== undefined, { message: `the record ${at.doc}#${at.seq} arrived` }).toBe(true);
        return pick()!;
    }

    /** Everything recorded after `mark` (everything, without one). */
    since(mark?: Rec): Rec[] {
        return mark ? this.recs.slice(this.recs.indexOf(mark) + 1) : [...this.recs];
    }

    /**
     * Every write that left an entry of a page without the page's keys while keeping its address: the router's rewrite
     * that this piece is about. A write that changes the address (the saved-version browser closing a sample in place,
     * say) is not one.
     */
    losses(from?: Rec): Rec[] {
        return this.since(from).filter((r) => landed(r) && r.name === 'replaceState' && keepsAddress(r)
            && hasPageKeys(r.before) && !hasPageKeys(r.after));
    }

    /** Waits until the tab has arrived at the entry `key` (a popstate there, or a document of it) after `from`. */
    async arrived(key: string, from: number): Promise<Rec> {
        const pick = () => this.recs.slice(from).find((r) => (r.kind === 'pop' || r.kind === 'doc') && r.key === key);
        await expect.poll(() => pick() !== undefined, { message: `arrived at the entry ${key}` }).toBe(true);
        return pick()!;
    }

    /** The record, in lines, for a failure message (the last `last` records after `from`). */
    told(from?: Rec, last = 60): string {
        const line = (r: Rec) => {
            const head = `${r.doc}#${r.seq} ${r.kind}`;
            if (r.kind === 'write') {
                const own = (s: StateSummary | null | undefined) => (s ? `[${s.own.join(',')}]${s.fr ? ` stages=${JSON.stringify(s.fr.stages)} sel=${s.fr.selected} id=${s.fr.entryId}` : ''}${s.q !== undefined ? ` q=${s.q}` : ''}${s.opened ? ' opened' : ''}` : 'null');
                return `${head} ${r.name}${r.refused ? ` REFUSED(${r.refused})` : ''}${r.error ? ` ERROR(${r.error})` : ''} url=${r.url ?? '-'} at ${new URL(r.beforeHref!).pathname}${new URL(r.beforeHref!).search} key=${r.key} data=[${(r.dataKeys ?? []).join(',')}] ${own(r.before)} -> ${own(r.after)}`;
            }
            if (r.kind === 'pop' || r.kind === 'doc') return `${head} ${r.href} key=${r.key}${r.type ? ` ${r.type}` : ''} state=[${r.state?.own.join(',') ?? 'null'}]`;
            if (r.kind === 'mark') return `${head} ${r.label}`;
            if (r.kind === 'rsc' || r.kind === 'addr') return `${head} ${r.phase} ${r.path}${r.prefetch ? ' (prefetch)' : ''}`;
            if (r.kind === 'storage') return `${head} ${r.area} ${r.path} dataset=${r.datasetId} entry=${r.entryId} stages=${JSON.stringify(r.stages)}`;
            return `${head} key=${r.key ?? ''}`;
        };
        return this.since(from).slice(-last).map(line).join('\n');
    }
}

// ---------------------------------------------------------------------------------------------------------------------
// Waits on the page
// ---------------------------------------------------------------------------------------------------------------------

/** The router's requests so far in the current document. */
export const rscNow = (page: Page) => page.evaluate(() => (window as unknown as { __g35: InPage }).__g35.rsc());

/**
 * Until the router has done what its requests lead to: at least `min` requests of the router since `since` (in the same
 * document), none in flight, their answers wholly arrived, and the page's main thread idle with nothing new asked (so
 * the router has committed what it will commit, its history writes included). A new document of the page (the
 * development server may load one after a traversal) counts as settled once it is idle.
 */
export async function routerSettled(page: Page, since: { doc: string; started: number }, min = 0) {
    await expect.poll(async () => {
        try {
            return await page.evaluate(async ({ since, min }) => {
                const g35 = (window as unknown as { __g35: InPage }).__g35;
                const now = g35.rsc();
                if (now.pending > 0 || (now.doc === since.doc && now.started < since.started + min)) return false;
                await g35.idle();
                await g35.idle();
                const later = g35.rsc();
                return later.pending === 0 && later.started === now.started;
            }, { since, min });
        } catch {
            return false;  // a document the page was leaving
        }
    }, { message: `the router's requests answered and the page idle (at least ${min} asked)`, timeout: 30_000, intervals: [50] }).toBe(true);
}

/**
 * Until the dataset page's address text is settled: no filter_query request asked and unanswered or held, and the page
 * idle after the last answer (it has done what the answer led to, an address write included).
 */
export async function addressSettled(page: Page) {
    await expect.poll(async () => {
        try {
            return await page.evaluate(async () => {
                const g35 = (window as unknown as { __g35: InPage }).__g35;
                const now = g35.address();
                if (now.pending > 0) return false;
                await g35.idle();
                await g35.idle();
                const later = g35.address();
                return later.pending === 0 && later.asked === now.asked;
            });
        } catch {
            return false;
        }
    }, { message: 'the address text answered and the page idle', timeout: 30_000, intervals: [50] }).toBe(true);
}

/**
 * A person's pause, used only where the page's own timers are what is under test (the 300 ms save, the 400 ms history
 * timer, the 600 ms after a Back or Forward, the saved-version browser's 250 ms step): long enough for them to come due.
 */
export async function humanPause(page: Page, ms: number, why: string) {
    base.info().annotations.push({ type: 'human-paced pause', description: `${ms} ms: ${why}` });
    await page.waitForTimeout(ms);
}

/** Soft checks, polled until they hold or a ceiling passes; a test goes on after one fails, to show the rest. */
export const soft = expect.configure({ soft: true, timeout: 10_000 });

// ---------------------------------------------------------------------------------------------------------------------
// The router's requests: held, or prefetches refused
// ---------------------------------------------------------------------------------------------------------------------

/**
 * The router's requests (those with `_rsc`), at the network: while `hold` picks a request's path, the request waits
 * until `release`; with `blockPrefetch`, prefetches are refused, so a navigation must ask the server. Every request let
 * go is released when the test ends (`releaseAll`).
 */
export class RscGate {
    blockPrefetch = false;
    // The paths of the requests held since `hold`.
    asked: string[] = [];
    private which: ((path: string) => boolean) | null = null;
    private waiting: Array<() => void> = [];
    private static all: RscGate[] = [];

    static async install(page: Page): Promise<RscGate> {
        const gate = new RscGate();
        RscGate.all.push(gate);
        await page.route((url) => url.searchParams.has('_rsc'), async (route) => {
            const headers = route.request().headers();
            const prefetchHeader = headers['next-router-prefetch'];
            const prefetch = (prefetchHeader !== undefined && prefetchHeader !== '4') || headers['next-router-segment-prefetch'] !== undefined;
            if (prefetch) {
                if (gate.blockPrefetch) await route.abort('aborted').catch(() => undefined);
                else await route.fallback().catch(() => undefined);
                return;
            }
            const path = new URL(route.request().url()).pathname;
            if (gate.which?.(path)) {
                gate.asked.push(path);
                await new Promise<void>((resolve) => gate.waiting.push(resolve));
            }
            await route.fallback().catch(() => undefined);
        });
        return gate;
    }

    /** Holds the router's requests whose path `which` picks, from now on. */
    hold(which: (path: string) => boolean) {
        this.asked = [];
        this.which = which;
    }

    /** Lets every held request go, and the later ones through. */
    release() {
        this.which = null;
        for (const go of this.waiting.splice(0)) go();
    }

    static releaseAll() {
        for (const gate of RscGate.all.splice(0)) gate.release();
    }
}

// ---------------------------------------------------------------------------------------------------------------------
// The dataset page
// ---------------------------------------------------------------------------------------------------------------------

export const TOTAL = 12;  // the fixture datasets: idx 0 to 11
export const datasetPath = (id: number) => `/datasets/${id}`;
export const fixtureId = () => readState().datasetId;

/**
 * Another dataset of the fixture's kind, for the tests of the describe this is called in: made before them (in each
 * worker that runs one) and deleted after. `id()` gives it.
 */
export function anotherDataset(): { id: () => number } {
    let cookie = '';
    let id = 0;
    base.beforeAll(async () => {
        base.setTimeout(120_000);
        cookie = await adminLogin();
        id = await createFixtureDataset(cookie, `e2e-history-keeps-state-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`);
    });
    base.afterAll(async () => {
        base.setTimeout(180_000);
        if (id) await deleteDatasetAndWait(cookie, id, 120_000);
    });
    return { id: () => id };
}

/** FRIDGE_LIVE_ADDRESS=off, as the frontend server answers with it: its real answer, with liveAddress false. */
export async function liveAddressOff(page: Page) {
    await page.route('**/runtime-config', async (route) => {
        const response = await route.fetch();
        await route.fulfill({ response, json: { ...(await response.json()), liveAddress: false } });
    });
}

export async function addIdxStage(page: Page, op: string, value: string) {
    await page.getByRole('button', { name: 'Add Filter' }).click();
    await page.getByPlaceholder('Search fields to filter by...').fill('idx');
    await page.locator('[data-radix-popper-content-wrapper] button:has(span:text-is("idx"))').click();
    const editor = page.locator('[data-radix-popper-content-wrapper]');
    await editor.locator('select').nth(1).selectOption(op);
    await editor.getByPlaceholder('Value...').fill(value);
    await editor.getByRole('button', { name: 'Apply' }).click();
}

/** What the dataset page shows (or the path of another page). */
export interface DsScreen {
    path: string;
    total: number | null;
    chips: number;
    selected: number;
    lasso: boolean;
    polygon: boolean;
    sample: number | null;
    q: string | null;
}
export const dsScreen = (page: Page): Promise<DsScreen | null> => page.evaluate(() => {
    const total = document.querySelector('[data-testid="total-samples"]')?.textContent?.replace(/[^0-9]/g, '');
    const count = /([\d,]+)\s+selected/.exec(document.querySelector('[data-testid="grid-selection-count"]')?.textContent ?? '');
    const draft = document.querySelector('[data-testid="draft-filters"]')?.textContent ?? '';
    const heading = [...document.querySelectorAll('h1, h2, h3, h4, [role="heading"]')]
        .map((element) => (element.textContent ?? '').trim()).find((text) => /^Sample \d+$/.test(text));
    return {
        path: location.pathname,
        total: total ? Number(total) : null,
        chips: document.querySelectorAll('[data-testid="query-stage-chip"]').length,
        selected: count ? Number(count[1].replace(/,/g, '')) : 0,
        lasso: draft.includes('Embeddings region'),
        polygon: draft.includes('Map region'),
        sample: heading ? Number(heading.slice(7)) : null,
        q: new URLSearchParams(location.search).get('q'),
    };
}).catch(() => null);

/** The current entry's state, summed up. */
export const entryNow = (page: Page): Promise<StateSummary | null> => page.evaluate(() => (
    (window as unknown as { __g35: InPage }).__g35.summary()
)).catch(() => null);

/** The current entry's key (the Navigation API's); null while no document can be read. */
export const entryKey = (page: Page): Promise<string | null> => page.evaluate(() => (
    (window as unknown as { navigation: { currentEntry: { key: string } } }).navigation.currentEntry.key
)).catch(() => null);

/** The tab's entries' keys, from the one shown back to the first. */
export const keysBack = (page: Page) => page.evaluate(() => {
    const { navigation } = window as unknown as { navigation: { entries: () => { key: string }[]; currentEntry: { index: number } } };
    return navigation.entries().slice(0, navigation.currentEntry.index + 1).map((entry) => entry.key).reverse();
});

/** The address (path and query) the tab holds for the entry `key`, or null when the tab has no such entry. */
export const addressOfEntry = (page: Page, key: string) => page.evaluate((wanted) => {
    const { navigation } = window as unknown as { navigation: { entries: () => { key: string; url: string | null }[] } };
    const found = navigation.entries().find((entry) => entry.key === wanted);
    if (!found?.url) return null;
    const url = new URL(found.url);
    return `${url.pathname}${url.search}`;
}, key);

const addressQ = (page: Page) => new URL(page.url()).searchParams.get('q');

/**
 * Until a step of the dataset page is settled: what it shows, its entry holding `stages` (and `selected`), and with
 * the live address on its address naming `q`; then the page's address text settled.
 */
export async function settleStep(page: Page, live: boolean, step: { total: number; stages: string[]; selected?: number; q: string }) {
    await expect(page.getByTestId('total-samples')).toBeVisible({ timeout: 30_000 });
    await expect.poll(async () => (await dsScreen(page))?.total, { message: 'the count shown' }).toBe(step.total);
    await expect.poll(async () => {
        const fr = (await entryNow(page))?.fr;
        return fr ? { stages: fr.stages, selected: step.selected === undefined ? undefined : fr.selected } : null;
    }, { message: 'the step\'s entry is written' }).toEqual({ stages: step.stages, selected: step.selected });
    if (live) await expect.poll(() => addressQ(page), { message: 'the step\'s address' }).toBe(step.q);
    else await expect.poll(() => new URL(page.url()).search, { message: 'the address bare' }).toBe('');
    await addressSettled(page);
}

/** The first grid cell ticked (its selection, held only by the entry, not the address). */
export async function tickFirst(page: Page) {
    await page.getByTestId('panel-grid').getByTestId('grid-cell').first().click({ modifiers: ['ControlOrMeta'] });
    await expect(page.getByTestId('grid-selection-count')).toContainText('1 selected');
}

/** An embeddings lasso round the left half of the scatter (as e2e/panels.spec.ts draws one). */
export async function lassoLeftHalf(page: Page) {
    await expect(page.getByTestId('embeddings-point-count')).toBeVisible({ timeout: 20_000 });
    const box = (await page.getByTestId('embeddings-canvas').boundingBox())!;
    const x = (fx: number) => box.x + box.width * fx;
    const y = (fy: number) => box.y + box.height * fy;
    await page.mouse.move(x(0.03), y(0.03));
    await page.keyboard.down('Shift');
    await page.mouse.down();
    await page.mouse.move(x(0.55), y(0.03), { steps: 8 });
    await page.mouse.move(x(0.55), y(0.97), { steps: 8 });
    await page.mouse.move(x(0.03), y(0.97), { steps: 8 });
    await page.mouse.move(x(0.03), y(0.03), { steps: 8 });
    await page.mouse.up();
    await page.keyboard.up('Shift');
}

/** The home page, ready: its card for the dataset `id`. */
export const homeCard = (page: Page, id: number): Locator => page.locator(`a[href="${datasetPath(id)}"]`).first();

/** The dataset page's own link out to the home page. */
export const backLink = (page: Page) => page.getByRole('link', { name: '← Back', exact: true });

/** A Back or Forward of the browser, then until the router has settled; `min`: requests it must have asked. */
export async function move(page: Page, direction: 'back' | 'forward', min = 0) {
    const since = await rscNow(page);
    await traverse(page, direction);
    await routerSettled(page, since, min);
}

/**
 * One entry Back (-1) or Forward (1), by the page's own history.go, then until the router has settled. Whether the tab
 * arrived at the entry `key` (false: it did not within the ceiling, say because the entry is no longer there).
 */
export async function stepTo(page: Page, rec: Recorder, delta: 1 | -1, key: string): Promise<boolean> {
    const since = await rscNow(page);
    const from = rec.recs.length;
    await page.evaluate((by) => history.go(by), delta);
    const arrived = await expect.poll(() => rec.recs.slice(from).some((r) => (r.kind === 'pop' || r.kind === 'doc') && r.key === key), { timeout: 10_000 })
        .toBe(true).then(() => true, () => false);
    await routerSettled(page, since).catch(() => undefined);
    return arrived;
}

/** Until the page's main thread is idle twice over: what it had queued has run. */
export async function pageIdle(page: Page) {
    await page.evaluate(async () => {
        const g35 = (window as unknown as { __g35: InPage }).__g35;
        await g35.idle();
        await g35.idle();
    });
}

// ---------------------------------------------------------------------------------------------------------------------
// The saved-version browser (its API faked, as e2e/snapshot-browser.spec.ts does): 130 saved samples, pages of 60
// ---------------------------------------------------------------------------------------------------------------------

export const SNAP_PATH = '/datasets/1/versions/41';
export const SNAP_COMPARE = `${SNAP_PATH}?change_type=removed&diff_base=40&diff_target=41`;
export const SNAP_BANNER = 'Showing removed samples as they were in this saved version.';
const savedSample = { id: 7, version_id: 41, filepath: 'saved-image.jpg', media_type: 'image', tags: ['train', 'accepted'], metadata: {} };
const snapshot = {
    id: 41,
    name: 'training-v1',
    sample_count: 1,
    include_metadata: true,
    snapshot_format: 3,
    created_at: '2026-10-16T12:00:00Z',
    dataset_snapshot: {
        name: 'Training',
        media_fields: ['filepath'],
        grid_media_field: 'filepath',
        modal_media_field: 'filepath',
        segmentation_config: { default_mask_targets: { '1': 'car' } },
        fields: [{ field_name: 'segmentation', field_type: 'dict' }],
    },
};
const PIXEL = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a+XcAAAAASUVORK5CYII=', 'base64');

export async function snapshotRoutes(page: Page, live: boolean) {
    await page.route('**/api/**', async (route) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({ json: snapshot });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [{ name: 'rejected', description: 'tagged rejected' }] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            const offset = Number(url.searchParams.get('offset'));
            const ids = Array.from({ length: Math.min(60, 130 - offset) }, (_, index) => offset + index + 1);
            await route.fulfill({ json: { items: ids.map((id) => ({ ...savedSample, id })), total: 130 } });
        } else if (/^\/api\/samples\/\d+\/media$/.test(url.pathname)) {
            await route.fulfill({ contentType: 'image/png', body: PIXEL });
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
    await page.route('**/runtime-config', async (route) => {
        const response = await route.fetch();
        await route.fulfill({ response, json: { ...(await response.json()), liveAddress: live } });
    });
}

/** What the saved-version browser shows (or the path of another page). */
export type SnapScreen = { search: string | null; page: number | null; sample: number | null; compare: boolean } | { other: string };
export const snapScreen = (page: Page): Promise<SnapScreen | null> => page.evaluate((path) => {
    if (location.pathname !== path) return { other: location.pathname };
    const input = document.querySelector('input[aria-label="Search snapshot"]') as HTMLInputElement | null;
    const pageSpan = [...document.querySelectorAll('span')].find((span) => /^Page \d+$/.test(span.textContent ?? ''));
    const dialog = document.querySelector('[role="dialog"]');
    const sampleText = dialog ? [...dialog.querySelectorAll('*')].map((element) => element.textContent ?? '').find((text) => /^Sample \d+$/.test(text)) : undefined;
    return {
        search: input ? input.value : null,
        page: pageSpan ? Number(pageSpan.textContent!.slice(5)) : null,
        sample: sampleText ? Number(sampleText.slice(7)) : null,
        compare: document.body.textContent?.includes('Showing removed samples as they were in this saved version.') ?? false,
    };
}, SNAP_PATH).catch(() => null);

/** The saved-version browser's step of an entry: its search, page and Compare filter, and the open sample. */
export async function searchSnapshot(page: Page, text: string) {
    const search = page.getByRole('textbox', { name: 'Search snapshot' });
    await search.fill(text);
    await search.press('Enter');
}
