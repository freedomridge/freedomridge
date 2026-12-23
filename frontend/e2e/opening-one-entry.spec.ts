import zlib from 'zlib';
import { test, expect, type Page, type Route } from '@playwright/test';
import { AUTH_STATE, expectTotal, waitForHydration } from './helpers';
import { adminLogin, apiFetch, deleteDatasetAndWait } from './api';
import { createDataset, createView } from './reload-keeps-filters-helpers';

// One opening of a dataset makes one history entry (the g27 contract, section 2). An opening that applies a default
// view or a link's filters replaces the entry its arrival made; it never adds one. A write armed by a render from before
// the opening was decided (the page's save and history timers, armed at its mount) must change nothing in the history
// once the opening is decided, whenever it runs.
//
// The forced cases place that old write where it does harm, by events, nothing sleeping: a script at each document's
// start records every pushState and replaceState and the history's length at the start, holds the page's own save and
// history timers armed before the opening is decided, and lets them run at the first task that starts after the
// decision, unless the page has cleared them by then. Each forced test also checks that this really happened (the
// release ran after the decision and before the page cleared the timers): a run where it did not is a failed
// precondition, never a pass.
test.use({ storageState: AUTH_STATE });

// --- The product internals these tests lean on (all of them; a precondition failure names the one that moved) ---
const INTERNALS = {
    // FilterContext.tsx: the save timer, armed by every render whose filters changed. It runs the history write due
    // (writeHistoryNowRef), then saves the dataset's filters in this browser.
    saveDelayMs: 300,
    // FilterContext.tsx: the history timer (write()), armed by the same renders.
    historyDelayMs: 400,
    // Which timers are the mount's: every 300 or 400 ms timer armed from this long before the page's first entry write
    // (the save effect arms its timer just before the mount's write, the history effect just after; under Strict Mode
    // both are cleared and armed again after it) until the opening is decided.
    mountWindowMs: 50,
    // What tells the save timer from any other: its run saves the dataset's filters under this key and the dataset's id.
    savedFiltersPrefix: 'fridge-filters-',
    // The key only the decision reads, for each kind of opening. Its first read is in the task that decides the opening.
    decisionKeys: {
        dv: "an extra key on the dataset answer's default_view, read only by a spread of the whole object: publicView "
            + '(FilterContext.tsx), once the default view\'s replace is set',
        view: "the view answer's dataset_id (page.tsx linkStages), read in the task that settles the link",
        w: "the working view answer's dataset_id (page.tsx linkStages), read in the task that settles the link",
        q: "the parse answer's filters (page.tsx encodedStages), read in the task that settles the link",
        'q-empty': "the dataset answer's default_view (page.tsx, the default view's effect), read in the task that settles "
            + 'a q= with no text (no request follows the dataset answer for it)',
        f: "the f= payload's stages (lib/links.ts decodeStages), as JSON.parse returns them, in the task that settles the link",
    },
} as const;

type Kind = keyof typeof INTERNALS.decisionKeys;

// --- The recorder, run at the start of every document ---

interface Setup {
    datasetId: number;
    // 'early': the page's timers are held from the moment they are armed (as if already due) until the release.
    // 'due': they run when due unless the decision has not been released yet; then they are held.
    // null: record only.
    hold: 'early' | 'due' | null;
    decision: Kind | null;
    // The D2 cases: right after the mount's entry write, another script writes these keys on the entry (a selection, or
    // a source view), so it no longer holds the state the page's armed write will write.
    foreign: Record<string, unknown> | null;
    saveDelayMs: number;
    historyDelayMs: number;
    mountWindowMs: number;
    savedFiltersPrefix: string;
}

/** The fields of a history entry the page compares (FilterContext historyStateSig), and what it records with them. */
interface EntryFields {
    stages: number;
    selected: number;
    address: string | null;
    sample: number | null;
    source: number | null;  // the id of the view its filters came from (not compared, but a differing one is written)
}
interface TimerRecord {
    delay: number;
    armedAt: number;
    state: string;
    heldAt: number | null;
    ranAt: number | null;
    clearedAt: number | null;
}
interface WriteRecord {
    t: number;
    kind: 'push' | 'replace';
    page: boolean;  // the page's own entry (marked _fridge)
    url: string | null;  // path and query, readable, when the write gave one
    entry: EntryFields | null;
    inRelease: boolean;
    length: number;  // the history's length after it
}
interface OpeningRecord {
    doc: { id: string; type: string | null };
    how: string;
    startLength: number;
    length: number;
    writes: WriteRecord[];
    mountAt: number | null;
    mountEntry: EntryFields | null;
    decisionAt: number | null;
    boundaryAt: number | null;
    releasedAt: number | null;
    timers: TimerRecord[];  // the page's timers armed before the decision (the mount's)
    releaseWrites: WriteRecord[];
    releaseSaves: number[];  // the stage counts the save timer saved during the release
    releaseError: string | null;
    entryAtRelease: EntryFields | null;
    foreign: EntryFields | null;
    shown: string;
}

function recorder(setup: Setup) {
    type TimerState = 'armed' | 'held' | 'ran' | 'cleared' | 'cleared while held';
    interface Timer {
        delay: number;
        armedAt: number;
        state: TimerState;
        id: number;
        run: () => void;
        adopted: boolean;
        heldAt: number | null;
        ranAt: number | null;
        clearedAt: number | null;
    }
    interface Visit {
        how: string;
        at: number;
        startLength: number;
        writes: WriteRecord[];
        timers: Timer[];
        mountAt: number | null;
        mountEntry: EntryFields | null;
        decisionAt: number | null;
        pendingRelease: boolean;
        boundaryAt: number | null;
        releasedAt: number | null;
        inRelease: boolean;
        releaseWrites: WriteRecord[];
        releaseSaves: number[];
        releaseError: string | null;
        entryAtRelease: EntryFields | null;
        foreign: EntryFields | null;
        fMarked: boolean;
    }
    const w = window as unknown as Window & { __g27spec?: unknown };
    if (w.__g27spec) return;
    const now = () => Math.round(performance.now() * 10) / 10;
    const nativeSet = window.setTimeout.bind(window);
    const nativeClear = window.clearTimeout.bind(window);
    const nativeMicrotask = window.queueMicrotask.bind(window);
    const nativePush = History.prototype.pushState;
    const nativeReplace = History.prototype.replaceState;
    const nativeSetItem = Storage.prototype.setItem;
    const nativeJson = Response.prototype.json;
    const nativeParse = JSON.parse;
    const filtersKey = `${setup.savedFiltersPrefix}${setup.datasetId}`;
    const navigation = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined;
    const doc = { id: Math.random().toString(36).slice(2), type: navigation?.type ?? null };

    const readable = (url: string) => {
        const u = new URL(url, location.href);
        const query = [...u.searchParams].map(([k, v]) => `${k}=${v}`).join('&');
        return `${u.pathname}${query ? `?${query}` : ''}`;
    };
    const fields = (state: unknown): EntryFields | null => {
        if (!state || typeof state !== 'object') return null;
        const s = state as Record<string, unknown>;
        if (s._fridge !== true) return null;
        const sample = s.sample as { id?: unknown } | null | undefined;
        const source = s.sourceView as { id?: unknown } | null | undefined;
        return {
            stages: Array.isArray(s.viewStages) ? s.viewStages.length : -1,
            selected: Array.isArray(s.selectedIds) ? s.selectedIds.length : -1,
            address: typeof s.address === 'string' ? s.address : null,
            sample: sample && typeof sample.id === 'number' ? sample.id : null,
            source: source && typeof source.id === 'number' ? source.id : null,
        };
    };

    const all: Timer[] = [];
    const byId = new Map<number, Timer>();
    const newVisit = (how: string): Visit => ({
        how, at: now(), startLength: history.length, writes: [], timers: [], mountAt: null, mountEntry: null,
        decisionAt: null, pendingRelease: false, boundaryAt: null, releasedAt: null, inRelease: false, releaseWrites: [],
        releaseSaves: [], releaseError: null, entryAtRelease: null, foreign: null, fMarked: false,
    });
    let visit = newVisit('document');

    const hold = (t: Timer) => {
        nativeClear(t.id);
        t.state = 'held';
        t.heldAt = now();
    };
    const adopt = (t: Timer) => {
        t.adopted = true;
        visit.timers.push(t);
        if (setup.hold === 'early' && t.state === 'armed') hold(t);
    };
    const runTimer = (t: Timer) => {
        t.state = 'ran';
        t.ranAt = now();
        t.run();
    };
    // The held timers run, in the order they were due, unless the page cleared them meanwhile.
    const release = () => {
        const v = visit;
        if (v.releasedAt !== null) return;
        v.releasedAt = now();
        v.entryAtRelease = fields(history.state);
        v.inRelease = true;
        try {
            const held = v.timers.filter(t => t.state === 'held').sort((a, b) => (a.armedAt + a.delay) - (b.armedAt + b.delay));
            for (const t of held) {
                if (t.state !== 'held') continue;  // the run before it cleared it
                try {
                    runTimer(t);
                } catch (error) {
                    v.releaseError = String(error);
                }
            }
        } finally {
            v.inRelease = false;
        }
    };
    // A task starts (a MessagePort message, as React's scheduler posts its work, or a timer): the first one after the
    // decision releases the held timers before anything else in it runs.
    const taskStart = () => {
        const v = visit;
        if (!v.pendingRelease) return;
        v.pendingRelease = false;
        v.boundaryAt = now();
        release();
    };
    const port = Object.getOwnPropertyDescriptor(MessagePort.prototype, 'onmessage') as PropertyDescriptor;
    Object.defineProperty(MessagePort.prototype, 'onmessage', {
        configurable: true,
        enumerable: port.enumerable,
        get() {
            return port.get!.call(this);
        },
        set(handler: unknown) {
            if (typeof handler !== 'function') return port.set!.call(this, handler);
            port.set!.call(this, function (this: MessagePort, event: MessageEvent) {
                taskStart();
                return (handler as (this: MessagePort, e: MessageEvent) => unknown).call(this, event);
            });
        },
    });

    const timers = window as unknown as {
        setTimeout: (handler: unknown, delay?: number, ...args: unknown[]) => number;
        clearTimeout: (id?: number) => void;
    };
    timers.setTimeout = function (handler: unknown, delay?: number, ...args: unknown[]): number {
        if (typeof handler !== 'function') return nativeSet(handler as string, delay, ...args);
        const call = () => (handler as (...a: unknown[]) => unknown)(...args);
        if (delay !== setup.saveDelayMs && delay !== setup.historyDelayMs) {
            return nativeSet(() => {
                taskStart();
                call();
            }, delay);
        }
        const t: Timer = {
            delay, armedAt: now(), state: 'armed', id: 0, run: call, adopted: false, heldAt: null, ranAt: null, clearedAt: null,
        };
        t.id = nativeSet(() => {
            taskStart();
            if (t.state !== 'armed') return;
            if (t.adopted && setup.hold && visit.releasedAt === null) {
                hold(t);
                return;
            }
            runTimer(t);
        }, delay);
        byId.set(t.id, t);
        all.push(t);
        if (visit.mountAt !== null && visit.decisionAt === null) adopt(t);
        return t.id;
    };
    timers.clearTimeout = function (id?: number) {
        const t = id === undefined ? undefined : byId.get(id);
        if (t && (t.state === 'armed' || t.state === 'held')) {
            t.state = t.state === 'held' ? 'cleared while held' : 'cleared';
            t.clearedAt = now();
        }
        nativeClear(id);
    };

    // Every history write, after the call (the router's patch calls through to these; so does its echo of ours).
    const recordWrite = (kind: 'push' | 'replace', data: unknown, url: unknown) => {
        const v = visit;
        const write: WriteRecord = {
            t: now(), kind, page: fields(data) !== null, url: url == null ? null : readable(String(url)),
            entry: fields(data), inRelease: v.inRelease, length: history.length,
        };
        v.writes.push(write);
        if (v.inRelease) v.releaseWrites.push(write);
        if (write.page && kind === 'replace' && v.mountAt === null) {
            // The mount's entry: the page's timers armed just before it are the mount's too.
            v.mountAt = write.t;
            v.mountEntry = write.entry;
            for (const t of all) if (!t.adopted && t.state === 'armed' && write.t - t.armedAt <= setup.mountWindowMs) adopt(t);
            if (setup.foreign !== null) {
                const keys = setup.foreign;
                nativeMicrotask(() => {
                    const state = history.state as Record<string, unknown> | null;
                    if (!state || state._fridge !== true) return;
                    const next = { ...state, ...keys };
                    nativeReplace.call(history, next, '');
                    v.foreign = fields(next);
                });
            }
        }
    };
    History.prototype.pushState = function (this: History, data: unknown, unused: string, url?: string | URL | null) {
        nativePush.call(this, data, unused, url);
        recordWrite('push', data, url);
    };
    History.prototype.replaceState = function (this: History, data: unknown, unused: string, url?: string | URL | null) {
        nativeReplace.call(this, data, unused, url);
        recordWrite('replace', data, url);
    };

    // What the save timer saved for the dataset, while the held timers run.
    Storage.prototype.setItem = function (this: Storage, key: string, value: string) {
        nativeSetItem.call(this, key, value);
        if (visit.inRelease && key === filtersKey) {
            try {
                const saved = nativeParse.call(JSON, value) as { viewStages?: unknown[] };
                visit.releaseSaves.push(Array.isArray(saved.viewStages) ? saved.viewStages.length : -1);
            } catch {
                visit.releaseSaves.push(-1);
            }
        }
    };

    // The decision: the first read of the key only it reads.
    const decided = (kind: Kind) => {
        const v = visit;
        if (setup.decision !== kind || v.decisionAt !== null) return;
        v.decisionAt = now();
        if (setup.hold) v.pendingRelease = true;
    };
    const watch = (object: Record<string, unknown>, key: string, kind: Kind) => {
        let value = object[key];
        Object.defineProperty(object, key, {
            enumerable: true,
            configurable: true,
            get() {
                decided(kind);
                return value;
            },
            set(next: unknown) {
                value = next;
            },
        });
    };
    const mark = (url: string, data: unknown) => {
        if (!data || typeof data !== 'object' || Array.isArray(data)) return;
        const answer = data as Record<string, unknown>;
        const path = new URL(url, location.href).pathname;
        if (path === `/api/datasets/${setup.datasetId}`) {
            if (setup.decision === 'dv' && answer.default_view && typeof answer.default_view === 'object') {
                Object.defineProperty(answer.default_view, '__g27spec', {
                    enumerable: true,
                    configurable: true,
                    get() {
                        decided('dv');
                        return undefined;
                    },
                });
            }
            if (setup.decision === 'q-empty' && 'default_view' in answer) watch(answer, 'default_view', 'q-empty');
        } else if (/^\/api\/views\/[^/]+$/.test(path) && 'dataset_id' in answer) {
            watch(answer, 'dataset_id', 'view');
        } else if (/^\/api\/assistant\/views\/[^/]+$/.test(path) && 'dataset_id' in answer) {
            watch(answer, 'dataset_id', 'w');
        } else if (/\/filter_query\/parse$/.test(path) && Array.isArray(answer.filters)) {
            watch(answer, 'filters', 'q');
        }
    };
    Response.prototype.json = function (this: Response) {
        const url = this.url;
        return nativeJson.call(this).then((data: unknown) => {
            try {
                mark(url, data);
            } catch {
                // not one of the answers watched
            }
            return data;
        });
    };
    if (setup.decision === 'f') {
        JSON.parse = function (text: string, reviver?: (this: unknown, key: string, value: unknown) => unknown) {
            const result: unknown = nativeParse.call(JSON, text, reviver);
            const v = visit;
            if (!v.fMarked && result && typeof result === 'object' && !Array.isArray(result)) {
                const payload = result as Record<string, unknown>;
                if (Array.isArray(payload.stages) && Object.keys(payload).length === 1) {
                    v.fMarked = true;
                    watch(payload, 'stages', 'f');
                }
            }
            return result;
        } as typeof JSON.parse;
    }

    const recordOf = (): OpeningRecord => {
        const v = visit;
        return {
            doc, how: v.how, startLength: v.startLength, length: history.length, writes: v.writes, mountAt: v.mountAt,
            mountEntry: v.mountEntry, decisionAt: v.decisionAt, boundaryAt: v.boundaryAt, releasedAt: v.releasedAt,
            timers: v.timers.map(t => ({ delay: t.delay, armedAt: t.armedAt, state: t.state, heldAt: t.heldAt, ranAt: t.ranAt, clearedAt: t.clearedAt })),
            releaseWrites: v.releaseWrites, releaseSaves: v.releaseSaves, releaseError: v.releaseError,
            entryAtRelease: v.entryAtRelease, foreign: v.foreign, shown: readable(location.href),
        };
    };
    w.__g27spec = {
        // A new opening inside this document (a navigation inside the app): its record starts here.
        visit: (how: string) => { visit = newVisit(how); },
        record: recordOf,
        // The page's last save timer armed with its mount is held (it came due before the opening was decided).
        saveHeld: () => {
            const saves = visit.timers.filter(t => t.delay === setup.saveDelayMs);
            return saves.length > 0 && saves[saves.length - 1].state === 'held';
        },
        // A timer of the page is still to run (armed, or held).
        busy: () => all.some(t => t.armedAt >= visit.at && (t.state === 'armed' || t.state === 'held')),
    };
}

interface Spec {
    visit: (how: string) => void;
    record: () => OpeningRecord;
    saveHeld: () => boolean;
    busy: () => boolean;
}
const spec = (page: Page) => page.evaluate(() => (window as unknown as { __g27spec: Spec }).__g27spec.record());

async function install(page: Page, setup: Omit<Setup, 'saveDelayMs' | 'historyDelayMs' | 'mountWindowMs' | 'savedFiltersPrefix'>) {
    await page.addInitScript(recorder, {
        ...setup,
        saveDelayMs: INTERNALS.saveDelayMs,
        historyDelayMs: INTERNALS.historyDelayMs,
        mountWindowMs: INTERNALS.mountWindowMs,
        savedFiltersPrefix: INTERNALS.savedFiltersPrefix,
    });
}

// --- Readings and steps ---

/** `address` (a path and query) as the recorder writes it: its values decoded. */
const readable = (address: string) => {
    const u = new URL(address, 'http://x');
    const query = [...u.searchParams].map(([k, v]) => `${k}=${v}`).join('&');
    return `${u.pathname}${query ? `?${query}` : ''}`;
};

/** A record, short enough for a failure message. */
function told(rec: OpeningRecord & { back?: Landing }): string {
    const page = (e: EntryFields) => `[page: ${e.stages} stage(s), ${e.selected} selected, source view ${e.source ?? 'none'}, address ${e.address ?? 'none'}]`;
    const writes = rec.writes.map(x => `${x.t} ${x.kind}${x.page ? page(x.entry!) : ''}${x.url ? ` ${x.url}` : ''}${x.inRelease ? ' (in the release)' : ''}`);
    const timers = rec.timers.map(t => `${t.delay} ms armed ${t.armedAt}: ${t.state}${t.ranAt !== null ? ` at ${t.ranAt}` : ''}${t.clearedAt !== null ? ` at ${t.clearedAt}` : ''}`);
    return [
        `history length ${rec.startLength} at the start, ${rec.length} settled (${rec.how}, document ${rec.doc.type})`,
        `mount ${rec.mountAt}, decision ${rec.decisionAt}, first task after it ${rec.boundaryAt}, release ${rec.releasedAt}`,
        `the page's timers armed before the decision: ${timers.join('; ') || 'none'}`,
        `entry at the release: ${JSON.stringify(rec.entryAtRelease)}; saved in the release: ${JSON.stringify(rec.releaseSaves)}`,
        `writes: ${writes.join(' | ')}`,
        rec.back ? `Back: ${rec.back.url}${rec.back.total ? ` (${rec.back.total})` : ''}` : '',
    ].filter(Boolean).join('\n');
}

/**
 * Whether the forced race was really placed: the release ran after the decision and before the page cleared the timers
 * it held, and the save timer was among those it ran (it saved the dataset's filters). Else, which internal moved.
 */
function precondition(rec: OpeningRecord, kind: Kind): { met: boolean; why: string } {
    if (rec.mountAt === null) return { met: false, why: 'the page\'s first entry write (its mount\'s) was not seen' };
    if (!rec.timers.length) {
        return {
            met: false,
            why: `no ${INTERNALS.saveDelayMs} or ${INTERNALS.historyDelayMs} ms timer was armed within ${INTERNALS.mountWindowMs} ms of the `
                + 'mount\'s entry write: the two delays (INTERNALS.saveDelayMs, historyDelayMs) or which timers are the mount\'s '
                + '(INTERNALS.mountWindowMs) moved',
        };
    }
    if (rec.decisionAt === null) {
        return { met: false, why: `the decision was never seen: ${INTERNALS.decisionKeys[kind]} was never read (INTERNALS.decisionKeys moved)` };
    }
    if (rec.releaseSaves.length) return { met: true, why: '' };
    const decision = rec.decisionAt;
    const toRun = rec.timers.filter(t => !(t.clearedAt !== null && t.clearedAt < decision) && !(t.ranAt !== null && t.ranAt < decision));
    if (!toRun.length) {
        return {
            met: false,
            why: 'every timer the page armed before the decision had run or been cleared before it: the opening was decided '
                + `later than the ${INTERNALS.saveDelayMs} ms save (INTERNALS.saveDelayMs moved?)`,
        };
    }
    if (rec.releasedAt === null || toRun.some(t => t.clearedAt !== null && t.clearedAt <= rec.releasedAt!)) {
        return {
            met: false,
            why: 'the page cleared the timers it had armed before any task started after the decision (the decision and the '
                + 'clearing ran in one chain: no task boundary between them)',
        };
    }
    return {
        met: false,
        why: `the release ran after the decision, but no timer it ran saved the dataset's filters (${INTERNALS.savedFiltersPrefix}<id>): `
            + 'which timer is the save timer (INTERNALS.savedFiltersPrefix, saveDelayMs) moved',
    };
}

/** The opening is over: no timer of the page still to run, the entry the page's own and recording the address shown. */
async function settle(page: Page, search: string, timeout = 30_000) {
    const reading = () => page.evaluate(() => {
        const s = window.history.state as { _fridge?: boolean; address?: string } | null;
        const query = [...new URLSearchParams(location.search)].map(([k, v]) => `${k}=${v}`).join('&');
        return {
            search: query,
            busy: (window as unknown as { __g27spec: Spec }).__g27spec.busy(),
            owned: !!s && s._fridge === true && s.address === `${location.pathname}${location.search}`,
        };
    }).catch(() => null);
    try {
        await expect.poll(reading, { timeout }).toEqual({ search, busy: false, owned: true });
    } catch {
        const rec = await spec(page).catch(() => null);
        throw new Error(`The opening did not settle on "${search}" (now: ${JSON.stringify(await reading())})\n${rec ? told(rec) : ''}`);
    }
}

interface Landing {
    url: string;
    total: string | null;
}
/** Back once: where it lands (and, when it stays on a dataset, the count shown there). */
async function back(page: Page): Promise<Landing> {
    await page.goBack().catch(() => null);
    await expect.poll(() => new URL(page.url()).pathname, { timeout: 5_000 }).toBe('/').catch(() => undefined);
    const url = readable(page.url());
    if (!url.startsWith('/datasets/')) return { url, total: null };
    const total = await page.getByTestId('total-samples').textContent({ timeout: 10_000 }).catch(() => null);
    return { url, total: total?.trim() ?? null };
}

/** Holds the first `method` request to `url` until released; `answer`, when given, answers every such request. */
async function holdFirst(page: Page, url: RegExp, method: string, answer?: object) {
    let open!: () => void;
    const gate = new Promise<void>((resolve) => { open = resolve; });
    let first = true;
    const handler = async (route: Route) => {
        if (route.request().method() !== method) return route.continue().catch(() => undefined);
        if (first) {
            first = false;
            await gate;
        }
        if (answer) return route.fulfill({ json: answer }).catch(() => undefined);
        return route.continue().catch(() => undefined);
    };
    await page.route(url, handler);
    return { release: () => open(), done: () => page.unroute(url, handler) };
}

// The filters this browser kept for the dataset (none: null), written from the home page so no dataset page saves over them.
async function home(page: Page, datasetId: number, kept: object | null) {
    await page.goto('/');
    await page.evaluate(({ key, kept }) => {
        localStorage.removeItem(key);
        if (kept) localStorage.setItem(key, JSON.stringify(kept));
    }, { key: `${INTERNALS.savedFiltersPrefix}${datasetId}`, kept });
}

const STAGE_IDX_GE_9 = { type: 'filter', description: 'idx ≥ 9', filter: { field: 'idx', operator: '>=', value: 9 } };
const KEPT_IDX_GE_9 = {
    viewStages: [STAGE_IDX_GE_9], filterMode: 'simple', simpleFilters: {}, advancedFilters: { logic: 'AND', filters: [] },
    brushedIds: [], selectedIds: [], currentPolygon: null, selectionSource: 'Manual',
};
const KEPT_EXPIRED = {
    viewStages: [], expiredSelections: [{ expired: true, description: 'Map (50003 Selected)', count: 50003 }],
    filterMode: 'simple', simpleFilters: {}, advancedFilters: { logic: 'AND', filters: [] },
    brushedIds: [], selectedIds: [], currentPolygon: null, selectionSource: 'Map',
};
const F_IDX_LT_4 = `1.${zlib.deflateRawSync(Buffer.from(JSON.stringify({
    stages: [{ type: 'filter', description: 'idx < 4', filter: { field: 'idx', operator: '<', value: 4 } }],
}))).toString('base64url')}`;
const WORKING_VIEW = 'wv_g27specworkingview';
// The server is the production build (`next start`); unset, it is `next dev` (React's development build, Strict Mode),
// as in the public CI's browser run (.github/workflows/ci.yml, scripts/ci_local.sh).
const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';

// The rules every opening keeps (section 2): no entry of its own (1); Back to the page before and the opening's own
// address (2); no other address written (3); the old write, run after the decision, changed nothing (4).
function expectOneEntry(rec: OpeningRecord & { back: Landing }, { opened, settled, inApp = false }: { opened: string; settled: string; inApp?: boolean }) {
    const record = `\n${told(rec)}`;
    const pushes = rec.writes.filter(x => x.kind === 'push');
    expect(pushes.filter(x => x.page).length, `rule 1: the opening pushed no entry of its own${record}`).toBe(0);
    if (inApp) {
        // The arrival is the router's one push. (The length before it says nothing when entries lay ahead of the page
        // it left: the push dropped them.)
        expect(pushes.length, `rule 1: the router's push is the only one${record}`).toBe(1);
        expect(rec.length, `rule 1: the history grew by the router's one push and nothing after it${record}`).toBe(pushes[0].length);
    } else {
        expect(rec.length, `rule 1: the history grew by nothing${record}`).toBe(rec.startLength);
    }
    expect(rec.back.url, `rule 2: Back went to the page before${record}`).toBe('/');
    expect(readable(rec.shown), `rule 2: the address is the opening's own${record}`).toBe(readable(settled));
    const others = rec.writes.filter(x => x.url !== null && x.url !== readable(opened) && x.url !== readable(settled)).map(x => x.url);
    expect(others, `rule 3: no address but the opening's own was written${record}`).toEqual([]);
    expect(rec.releaseWrites.map(x => `${x.kind} ${x.url ?? ''}`), `rule 4: the write armed before the decision, run after it, `
        + `neither pushed nor replaced${record}`).toEqual([]);
}

test.describe('one opening of a dataset makes one history entry', () => {
    let cookie = '';
    let dsId = 0;
    let laterHalf = '';  // the default view: idx ≥ 6, 6 samples
    let firstThree = '';  // another public view: idx < 3, 3 samples
    let firstThreeView: { id: number; slug: string; name: string } = { id: 0, slug: '', name: '' };
    let noFilters = '';  // a public view with no filters
    const ids: Record<number, number> = {};  // the sample ids by idx
    let emptyId = 0;  // a dataset whose default view holds no filters

    test.beforeAll(async () => {
        test.setTimeout(180_000);
        cookie = await adminLogin();
        dsId = await createDataset(cookie, `e2e-g27-spec-${Date.now()}`);
        const later = await createView(cookie, dsId, `later-half-${Date.now()}`, [['>=', 6]]);
        laterHalf = later.slug;
        firstThreeView = await createView(cookie, dsId, `first-three-${Date.now()}`, [['<', 3]]);
        firstThree = firstThreeView.slug;
        noFilters = (await createView(cookie, dsId, `no-filters-${Date.now()}`, [])).slug;
        await apiFetch(cookie, `/datasets/${dsId}`, { method: 'PATCH', body: JSON.stringify({ default_view_id: later.id }) });
        for (const sample of (await apiFetch(cookie, `/datasets/${dsId}/samples?limit=50`)).items) ids[sample.metadata.idx] = sample.id;
        emptyId = await createDataset(cookie, `e2e-g27-spec-empty-${Date.now()}`);
        const empty = await createView(cookie, emptyId, `no-filters-${Date.now()}`, []);
        await apiFetch(cookie, `/datasets/${emptyId}`, { method: 'PATCH', body: JSON.stringify({ default_view_id: empty.id }) });
    });
    test.afterAll(async () => {
        for (const id of [dsId, emptyId]) {
            if (!id) continue;
            // The default view is cleared first: deleting its row while the dataset is deleted is refused.
            await apiFetch(cookie, `/datasets/${id}`, { method: 'PATCH', body: JSON.stringify({ default_view_id: null }) });
            await deleteDatasetAndWait(cookie, id, 120_000);
        }
    });
    // A route handler still waiting on the network when the test ends (a request held, or one the page asked late) is
    // let go: its errors after this are ignored, not reported against the test.
    test.afterEach(async ({ page }) => {
        await page.unrouteAll({ behavior: 'ignoreErrors' });
    });

    const dataset = () => `/datasets/${dsId}`;
    const atDefaultView = () => `${dataset()}?view=${laterHalf}`;

    // --- Forced: each NEW, failing on main where the race is placed ---

    // A forced opening, `tries` times at most: each must keep the rules, and at least one must have had the release
    // between the decision and the clearing.
    async function forced(title: string, kind: Kind, tries: number, open: () => Promise<OpeningRecord & { back: Landing }>,
        expected: { opened: string; settled: string; inApp?: boolean }, extra?: (rec: OpeningRecord) => { met: boolean; why: string }) {
        const missed: string[] = [];
        const last: string[] = [];  // the records of the last three openings
        for (let i = 0; i < tries; i++) {
            const rec = await open();
            let pre = precondition(rec, kind);
            if (pre.met && extra) pre = extra(rec);
            // One line per opening, for the count of openings that really placed the old write after the decision.
            console.log(`g27 spec: ${title}: opening ${i + 1}: ${pre.met ? 'the release came between the decision and the clearing' : `not placed: ${pre.why}`}`);
            expectOneEntry(rec, expected);
            if (pre.met) return;
            missed.push(`opening ${i + 1}: ${pre.why}`);
            last.push(`opening ${i + 1}:\n${told(rec)}`);
            if (last.length > 3) last.shift();
        }
        throw new Error(`precondition: in none of ${tries} openings did the release come after the decision and before the page `
            + `cleared its timers, so nothing was tested:\n${missed.join('\n')}\n\nThe last openings' records:\n${last.join('\n\n')}`);
    }

    // A link opened in a new document, the request it waits for held until the page's save timer is due (and held).
    async function linkOpening(page: Page, to: string, settled: string, kept: object | null, request: { url: RegExp; method: string; answer?: object }) {
        await home(page, dsId, kept);
        const held = await holdFirst(page, request.url, request.method, request.answer);
        await page.goto(to, { waitUntil: 'commit' });
        try {
            await page.waitForFunction(() => (window as unknown as { __g27spec: Spec }).__g27spec.saveHeld(), null, { timeout: 30_000 });
        } catch {
            const rec = await spec(page).catch(() => null);
            throw new Error(`precondition: the page's save timer, armed with its mount, never came due while the link waited: the delays `
                + `(INTERNALS.saveDelayMs) or which timers are the mount's (INTERNALS.mountWindowMs) moved\n${rec ? told(rec) : ''}`);
        } finally {
            held.release();
        }
        await settle(page, readable(settled).split('?')[1] ?? '');
        await held.done();
        const rec = await spec(page);
        return { ...rec, back: await back(page) };
    }

    test('a view link, nothing kept: one entry, even when the page\'s timer armed before the link settled runs right after it', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'view', foreign: null });
        const to = `${dataset()}?view=${firstThree}`;
        await forced('view link', 'view', 3,
            () => linkOpening(page, to, to, null, { url: new RegExp(`/api/views/${firstThree}$`), method: 'GET' }),
            { opened: to, settled: to });
    });

    test('a q= link over filters this browser kept: one entry, and Back never returns to the kept filters', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'q', foreign: null });
        const to = `${dataset()}?q=${encodeURIComponent('idx < 2')}`;
        await forced('q= link over kept filters', 'q', 3,
            () => linkOpening(page, to, to, KEPT_IDX_GE_9, { url: /\/filter_query\/parse$/, method: 'POST' }),
            { opened: to, settled: to });
    });

    test('a q= link, nothing kept: one entry', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'q', foreign: null });
        const to = `${dataset()}?q=${encodeURIComponent('idx < 2')}`;
        await forced('q= link', 'q', 3,
            () => linkOpening(page, to, to, null, { url: /\/filter_query\/parse$/, method: 'POST' }),
            { opened: to, settled: to });
    });

    test('a q= link with no text, over filters this browser kept: one entry with no filters (a replace with no stages)', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'q-empty', foreign: null });
        const to = `${dataset()}?q=`;
        await forced('empty q= link over kept filters', 'q-empty', 3,
            () => linkOpening(page, to, to, KEPT_IDX_GE_9, { url: new RegExp(`/api/datasets/${dsId}$`), method: 'GET' }),
            { opened: to, settled: to });
    });

    test('a view link to a view with no filters, over filters this browser kept: one entry with no filters (a replace with no stages)', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'view', foreign: null });
        const to = `${dataset()}?view=${noFilters}`;
        await forced('view link to a view with no filters, over kept filters', 'view', 3,
            () => linkOpening(page, to, to, KEPT_IDX_GE_9, { url: new RegExp(`/api/views/${noFilters}$`), method: 'GET' }),
            { opened: to, settled: to });
    });

    test('an f= link: one entry, on the address of its filters', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'f', foreign: null });
        const to = `${dataset()}?f=${F_IDX_LT_4}`;
        const settled = `${dataset()}?q=${encodeURIComponent('idx < 4')}`;
        await forced('f= link', 'f', 3,
            () => linkOpening(page, to, settled, null, { url: new RegExp(`/api/datasets/${dsId}$`), method: 'GET' }),
            { opened: to, settled });
    });

    // A working view is made by the assistant over /mcp, with the server's MCP switch on: the routes give a test no other
    // way to make one. The page reads only its answer to GET /api/assistant/views/<handle>, given here in the server's
    // shape.
    test('a w= link: one entry, on the address of its filters', async ({ page }) => {
        test.setTimeout(180_000);
        await install(page, { datasetId: dsId, hold: 'due', decision: 'w', foreign: null });
        const to = `${dataset()}?w=${WORKING_VIEW}`;
        const settled = `${dataset()}?q=${encodeURIComponent('idx < 5')}`;
        const answer = {
            dataset_id: dsId,
            stages: [{ type: 'filter', description: 'idx < 5', filter: { field: 'idx', operator: '<', value: 5 } }],
            created_at: new Date().toISOString(),
            expires_at: new Date(Date.now() + 86_400_000).toISOString(),
        };
        await forced('w= link', 'w', 3,
            () => linkOpening(page, to, settled, null, { url: new RegExp(`/api/assistant/views/${WORKING_VIEW}$`), method: 'GET', answer }),
            { opened: to, settled });
    });

    // The default view: its answer is left free (held, React decides and clears in one chain and nothing can be placed);
    // the page's timers are held from the moment they are armed, as if already due. Even so, many openings decide and
    // clear in one chain, with no task between: measured, a third placed under the production build (27 of 81), so up to
    // 100 openings there, and a time limit to match. Under `next dev` it is about 1 in 70 (6 of 418, one case 0 of 100):
    // no bound is safe there, so these cases are forced under the production build only.
    const DEFAULT_VIEW_TRIES = 100;
    const DEFAULT_VIEW_TIME_LIMIT = 900_000;
    async function defaultViewOpening(page: Page, to: string, settled: string) {
        await home(page, dsId, null);
        await page.goto(to, { waitUntil: 'commit' });
        await settle(page, readable(settled).split('?')[1] ?? '');
        const rec = await spec(page);
        return { ...rec, back: await back(page) };
    }

    // Forced under the production build; under `next dev` a pin (see DEFAULT_VIEW_TRIES), its rules asserted unforced.
    test('bare over a default view: one entry, the default view\'s address, Back leaves', async ({ page }) => {
        test.setTimeout(DEFAULT_VIEW_TIME_LIMIT);
        await install(page, PRODUCTION_BUILD
            ? { datasetId: dsId, hold: 'early', decision: 'dv', foreign: null }
            : { datasetId: dsId, hold: null, decision: null, foreign: null });
        const open = () => defaultViewOpening(page, dataset(), atDefaultView());
        const expected = { opened: dataset(), settled: atDefaultView() };
        if (PRODUCTION_BUILD) await forced('bare over a default view', 'dv', DEFAULT_VIEW_TRIES, open, expected);
        else expectOneEntry(await open(), expected);
    });

    // Forced under the production build only. Under `next dev` (React's development build, Strict Mode) React decided
    // this opening and cleared the page's timers in one chain in 100 of 100 openings: it cannot be placed there, so it is
    // held as a pin, its rules asserted with nothing held.
    test('a sample link alone over a default view: one entry, the default view\'s address with the sample', async ({ page }) => {
        test.setTimeout(DEFAULT_VIEW_TIME_LIMIT);
        await install(page, PRODUCTION_BUILD
            ? { datasetId: dsId, hold: 'early', decision: 'dv', foreign: null }
            : { datasetId: dsId, hold: null, decision: null, foreign: null });
        const to = `${dataset()}?sample=${ids[7]}`;
        const settled = `${atDefaultView()}&sample=${ids[7]}`;
        const open = async () => {
            await home(page, dsId, null);
            await page.goto(to, { waitUntil: 'commit' });
            await expect(page.getByRole('heading', { name: `Sample ${ids[7]}` })).toBeVisible({ timeout: 20_000 });
            await settle(page, readable(settled).split('?')[1]);
            const rec = await spec(page);
            return { ...rec, back: await back(page) };
        };
        if (PRODUCTION_BUILD) await forced('sample link over a default view', 'dv', DEFAULT_VIEW_TRIES, open, { opened: to, settled });
        else expectOneEntry(await open(), { opened: to, settled });
    });

    // Opened from the home page's card, inside the app, it is NOT forced: there React decides the opening and clears the
    // timers the page armed before it in one synchronous chain (no task starts between them, in every opening measured
    // under the production build), so no old write can run after the decision and none can be placed there. KEPT: the
    // same recorder, nothing held; the history grows by the router's one push and by nothing else.
    test('opened from the home page\'s card over a default view: the router\'s one entry, no other', async ({ page }) => {
        await install(page, { datasetId: dsId, hold: null, decision: null, foreign: null });
        await home(page, dsId, null);
        // Clicked before the home page is hydrated, the card would load the dataset in a new document.
        const card = page.locator(`a[href="${dataset()}"]`).first();
        await waitForHydration(card);
        const document = (await spec(page)).doc.id;
        await page.evaluate(() => (window as unknown as { __g27spec: Spec }).__g27spec.visit('inside the app'));
        await card.click();
        await settle(page, `view=${laterHalf}`);
        await expectTotal(page, 6);
        const rec = { ...(await spec(page)), back: await back(page) };
        expect(rec.doc.id, 'the card opened the dataset inside the app (the same document)').toBe(document);
        expectOneEntry(rec, { opened: dataset(), settled: atDefaultView(), inApp: true });
    });

    // (D2) The old write's state differs from what the entry holds when it runs. No state the page makes does that before
    // the decision (a sample is not among what the write compares, a kept selection is in the mount's entry already, and
    // a user's change needs a slow dataset answer, with which React decides and clears in one chain), so another script
    // rewrites the entry right after the mount's write. The old write, run after the decision, must still do nothing:
    // blind to the replace only, it would push (a selection the old state lacks) or replace (another source view).
    // These exist only forced, so only under the production build (see DEFAULT_VIEW_TRIES): unforced, each would be the
    // bare default view's pin again.
    const onlyForced = () => test.skip(!PRODUCTION_BUILD, 'forced under the production build only: under next dev React '
        + 'decides a default view and clears the page\'s timers in one chain in about 69 openings of 70');
    const entryDiffers = (key: keyof EntryFields) => (rec: OpeningRecord) => {
        const differs = rec.entryAtRelease !== null && rec.mountEntry !== null && rec.entryAtRelease[key] !== rec.mountEntry[key];
        return differs ? { met: true, why: '' } : {
            met: false,
            why: `the entry held the mount's ${key} when the old write ran (mount ${JSON.stringify(rec.mountEntry)}, at the release `
                + `${JSON.stringify(rec.entryAtRelease)}; the other script's write: ${JSON.stringify(rec.foreign)})`,
        };
    };

    test('a write armed before the decision does nothing after it, also when the entry holds a selection its state lacks', async ({ page }) => {
        onlyForced();
        test.setTimeout(DEFAULT_VIEW_TIME_LIMIT);
        await install(page, { datasetId: dsId, hold: 'early', decision: 'dv', foreign: { selectedIds: [ids[0]] } });
        await forced('the entry holds a selection (D2)', 'dv', DEFAULT_VIEW_TRIES, () => defaultViewOpening(page, dataset(), atDefaultView()),
            { opened: dataset(), settled: atDefaultView() }, entryDiffers('selected'));
    });

    test('a write armed before the decision does nothing after it, also when the entry holds another source view', async ({ page }) => {
        onlyForced();
        test.setTimeout(DEFAULT_VIEW_TIME_LIMIT);
        const stages = [{ type: 'filter', description: 'idx < 3', filter: { field: 'idx', operator: '<', value: 3 } }];
        const sourceView = {
            id: firstThreeView.id, slug: firstThreeView.slug, name: firstThreeView.name, userId: null, fromPrimary: false,
            isPublic: true, stages, updatedAt: null,
        };
        await install(page, { datasetId: dsId, hold: 'early', decision: 'dv', foreign: { sourceView } });
        await forced('the entry holds another source view (D2)', 'dv', DEFAULT_VIEW_TRIES, () => defaultViewOpening(page, dataset(), atDefaultView()),
            { opened: dataset(), settled: atDefaultView() }, entryDiffers('source'));
    });

    // --- Openings that set no replace: KEPT (pass on main), the same recorder, nothing held ---

    test('a default view that holds no filters applies nothing and makes no entry', async ({ page }) => {
        await install(page, { datasetId: emptyId, hold: null, decision: null, foreign: null });
        const answer = await apiFetch(cookie, `/datasets/${emptyId}`);
        expect(answer.default_view?.content?.viewStages, 'the server keeps a default view with no filters').toEqual([]);
        await home(page, emptyId, null);
        await page.goto(`/datasets/${emptyId}`);
        await settle(page, 'q=');
        await expectTotal(page, 12);
        const rec = { ...(await spec(page)), back: await back(page) };
        expectOneEntry(rec, { opened: `/datasets/${emptyId}`, settled: `/datasets/${emptyId}?q=` });
    });

    test('a reload: no push, one entry', async ({ page }) => {
        await install(page, { datasetId: dsId, hold: null, decision: null, foreign: null });
        await home(page, dsId, null);
        await page.goto(dataset());
        await settle(page, `view=${laterHalf}`);
        const before = await page.evaluate(() => window.history.length);
        await page.reload();
        await settle(page, `view=${laterHalf}`);
        await expectTotal(page, 6);
        const rec = await spec(page);
        const record = `\n${told(rec)}`;
        expect(rec.doc.type, `a reload${record}`).toBe('reload');
        expect(rec.writes.filter(x => x.kind === 'push'), `no push${record}`).toEqual([]);
        expect(rec.length, `one entry${record}`).toBe(before);
    });

    test('Back and Forward into the page in a new document: no push, one entry', async ({ page }) => {
        await install(page, { datasetId: dsId, hold: null, decision: null, foreign: null });
        await home(page, dsId, null);
        await page.goto(dataset());
        await settle(page, `view=${laterHalf}`);
        const opened = (await spec(page)).doc.id;
        await page.goto('/');
        const length = await page.evaluate(() => window.history.length);
        for (const step of ['Back', 'Forward'] as const) {
            if (step === 'Back') await page.goBack();
            else {
                await page.goBack();  // to the home page before the dataset
                await expect(page).toHaveURL(/\/$/);
                await page.goForward();
            }
            await settle(page, `view=${laterHalf}`);
            await expectTotal(page, 6);
            const rec = await spec(page);
            const record = `\n${told(rec)}`;
            expect(rec.doc.id !== opened && rec.doc.type === 'back_forward', `${step} loaded the page in a new document${record}`).toBe(true);
            expect(rec.writes.filter(x => x.kind === 'push'), `${step}: no push${record}`).toEqual([]);
            expect(rec.length, `${step}: one entry${record}`).toBe(length);
        }
    });

    test('Back and Forward into the page inside the app: no push, one entry', async ({ page }) => {
        await install(page, { datasetId: dsId, hold: null, decision: null, foreign: null });
        const toHome = () => page.locator('a[href="/"]').filter({ hasText: 'Back' }).first().click();
        const arrive = async (step: 'Back' | 'Forward', go: () => Promise<unknown>, document: string) => {
            const length = await page.evaluate(() => window.history.length);
            await page.evaluate(() => (window as unknown as { __g27spec: Spec }).__g27spec.visit('arrival inside the app'));
            await go();
            await settle(page, `view=${laterHalf}`);
            await expectTotal(page, 6);
            const rec = await spec(page);
            const record = `\n${told(rec)}`;
            expect(rec.doc.id, `${step} stayed inside the app (the same document)${record}`).toBe(document);
            expect(rec.writes.filter(x => x.kind === 'push'), `${step}: no push${record}`).toEqual([]);
            expect(rec.length, `${step}: one entry${record}`).toBe(length);
        };
        await home(page, dsId, null);
        await page.goto(dataset());
        await settle(page, `view=${laterHalf}`);
        const document = (await spec(page)).doc.id;
        await toHome();
        await expect(page).toHaveURL(/\/$/);
        await arrive('Back', () => page.goBack(), document);
        // Forward: the dataset opened again from the home page inside the app, then Back to the home page.
        await toHome();
        await expect(page).toHaveURL(/\/$/);
        await page.locator(`a[href="${dataset()}"]`).first().click();
        await settle(page, `view=${laterHalf}`);
        await page.goBack();
        await expect(page).toHaveURL(/\/$/);
        await arrive('Forward', () => page.goForward(), document);
    });

    test('an opening with an expired selection\'s chip: no push, one entry', async ({ page }) => {
        await install(page, { datasetId: dsId, hold: null, decision: null, foreign: null });
        await home(page, dsId, KEPT_EXPIRED);
        await page.goto(dataset());
        await settle(page, '');
        await expect(page.getByTestId('expired-selection-chip')).toHaveCount(1);
        await expect(page.getByTestId('default-view-label')).toHaveCount(0);
        const rec = { ...(await spec(page)), back: await back(page) };
        expectOneEntry(rec, { opened: dataset(), settled: dataset() });
    });

    test('with the live address off: no push, one entry, the address the dataset\'s alone', async ({ page }) => {
        await install(page, { datasetId: dsId, hold: null, decision: null, foreign: null });
        // The setting off, as the frontend server answers with FRIDGE_LIVE_ADDRESS=off (e2e/live-address-off.spec.ts). The
        // page may ask again as the test ends (`next dev` does): a request of a page since gone is left alone.
        await page.route('**/runtime-config', async (route) => {
            try {
                const response = await route.fetch();
                await route.fulfill({ response, json: { ...(await response.json()), liveAddress: false } });
            } catch {
                // the page is gone
            }
        });
        await home(page, dsId, null);
        await page.goto(dataset());
        await settle(page, '');
        await expectTotal(page, 6);
        await expect(page.getByTestId('default-view-label')).toBeVisible();
        const rec = { ...(await spec(page)), back: await back(page) };
        expectOneEntry(rec, { opened: dataset(), settled: dataset() });
    });
});
