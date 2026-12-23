import { test, expect, type Page } from '@playwright/test';

/*
 * The saved-version viewer's Previous and Next: every press moves one sample, whenever it comes relative to the page's
 * own writing of the address, and a step belongs to the history entry it was made on, and to nothing else.
 *
 * The moments that matter are a few milliseconds wide, so the tests place their presses by events, never by a wait:
 * - the page's history writes are wrapped (outermost, above Next's own patch of history), and a press, or a Back, is
 *   dispatched synchronously from inside the page's own write it must follow or precede, or in the first task after the
 *   router's write (which runs inside React's commit, where no press can arrive);
 * - the page's 250 ms pause before it writes a step is held through a wrapper of `setTimeout` and run when a test says;
 * - an observer records every title the dialog shows, as the page changes it.
 * The one fixed wait is in the test whose assertion is that nothing is written afterwards.
 */

const PIXEL = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a+XcAAAAASUVORK5CYII=', 'base64');

const snapshot = {
    id: 41,
    name: 'training-v1',
    sample_count: 130,
    include_metadata: true,
    snapshot_format: 3,
    created_at: '2026-10-16T12:00:00Z',
    dataset_snapshot: {
        name: 'Training',
        media_fields: ['filepath'],
        grid_media_field: 'filepath',
        modal_media_field: 'filepath',
        segmentation_config: {},
        fields: [],
    },
};

const savedSample = (id: number) => ({ id, version_id: 41, filepath: `saved-${id}.jpg`, media_type: 'image', tags: ['train'], metadata: {} });

const NEXT = 'Next sample (Right arrow)';
/** The page's pause before it writes a step to the address (it stays 250 ms). */
const STEP_PAUSE_MS = 250;

type Press = { key?: string; click?: string };
type Write = { own: boolean; name: 'pushState' | 'replaceState'; sample: string | null; key: string | null; at: number };
type Watch = {
    /** The document these records belong to: a new document of the page starts them again. */
    doc: number;
    /** Every title the dialog showed, in order; null while no dialog is open. */
    titles: { title: string | null; at: number }[];
    /** Every history write since wrapHistory: the page's own, and the router's that carry its mark (__NA). */
    writes: Write[];
    wrapped: boolean;
    /**
     * A press to dispatch once: synchronously at the page's own write naming a sample, or in the first task after the
     * router's write that follows it.
     */
    place: { press: Press; at: 'own' | 'router'; waiting: 'own' | 'router' | 'queued' } | null;
    placed: boolean;
    /** A Back to call once, just before the page's own write naming a sample runs. */
    backBeforeOwnWrite: boolean;
    backedBeforeOwnWrite: boolean;
    /** The page's 250 ms timers: pending ones (held ones too), and the held ones' callbacks. */
    timers: { pending: Set<number>; held: Map<number, () => void>; holding: boolean };
    /** Run once, right after the last of the page's popstate listeners (with hookAfterPagePopstate installed). */
    afterPagePopstate: (() => void) | null;
    /** Adds a popstate listener of the test's own, after the page's ones and not wrapped (hookAfterPagePopstate). */
    addPopstateAfterPage: (listener: () => void) => void;
    popstateHook: { ran: boolean; via: string; released: number };
    wrapHistory: () => void;
    release: () => number;
    settled: (live: boolean) => boolean;
};
type WithWatch = { __stepWatch: Watch };

/** Runs in the page before its own scripts. */
function watchPage() {
    const PAUSE = 250;
    const titleNow = () => {
        const titles = Array.from(document.querySelectorAll('[role=dialog] h2'), heading => heading.textContent ?? '');
        return titles.length ? titles.join(' | ') : null;
    };
    // The sample a write names: with the live address off, in the entry's parameters (fridgeSnapshotQuery).
    const sampleOf = (state: unknown, url?: string | URL | null): string | null => {
        const held = (state as { fridgeSnapshotQuery?: unknown } | null)?.fridgeSnapshotQuery;
        if (typeof held === 'string') return new URLSearchParams(held).get('sample');
        if (url == null || String(url) === '') return null;
        return new URL(String(url), window.location.href).searchParams.get('sample');
    };
    const addressSample = (live: boolean) => {
        if (live) return new URLSearchParams(window.location.search).get('sample');
        return new URLSearchParams((window.history.state as { fridgeSnapshotQuery?: string } | null)?.fridgeSnapshotQuery ?? '').get('sample');
    };
    const entryKey = () => (window as unknown as { navigation?: { currentEntry?: { key: string } | null } }).navigation?.currentEntry?.key ?? null;
    const press = (what: Press) => {
        if (what.key) document.body.dispatchEvent(new KeyboardEvent('keydown', { key: what.key, bubbles: true, cancelable: true }));
        else if (what.click) document.querySelector<HTMLElement>(`[title="${what.click}"]`)?.click();
    };

    const watch: Watch = {
        doc: performance.timeOrigin,
        titles: [],
        writes: [],
        wrapped: false,
        place: null,
        placed: false,
        backBeforeOwnWrite: false,
        backedBeforeOwnWrite: false,
        timers: { pending: new Set(), held: new Map(), holding: false },
        afterPagePopstate: null,
        addPopstateAfterPage: listener => window.addEventListener('popstate', listener),
        popstateHook: { ran: false, via: '', released: 0 },
        wrapHistory: () => {},
        release: () => 0,
        settled: () => false,
    };
    (window as unknown as WithWatch).__stepWatch = watch;

    // Each change of what the dialog shows, as the DOM changes (not only as frames are painted).
    let last: string | null | undefined;
    new MutationObserver(() => {
        const title = titleNow();
        if (title === last) return;
        last = title;
        watch.titles.push({ title, at: Date.now() });
    }).observe(document, { childList: true, subtree: true, characterData: true });

    // Timers of exactly the page's pause are counted while pending, and held (not scheduled) while holding.
    const setReal = window.setTimeout.bind(window);
    const clearReal = window.clearTimeout.bind(window);
    let fakeId = 1_000_000_000;
    window.setTimeout = ((handler: TimerHandler, delay?: number, ...args: unknown[]) => {
        if (delay !== PAUSE || typeof handler !== 'function') return setReal(handler, delay, ...args);
        if (watch.timers.holding) {
            const id = fakeId++;
            watch.timers.pending.add(id);
            watch.timers.held.set(id, () => handler(...args));
            return id;
        }
        const id: number = setReal(() => {
            watch.timers.pending.delete(id);
            handler(...args);
        }, delay);
        watch.timers.pending.add(id);
        return id;
    }) as typeof window.setTimeout;
    window.clearTimeout = ((id?: number) => {
        if (id !== undefined) {
            watch.timers.pending.delete(id);
            watch.timers.held.delete(id);
        }
        clearReal(id);
    }) as typeof window.clearTimeout;
    watch.release = () => {
        watch.timers.holding = false;
        let ran = 0;
        for (const [id, run] of Array.from(watch.timers.held)) {
            watch.timers.held.delete(id);
            watch.timers.pending.delete(id);
            ran += 1;
            run();
        }
        return ran;
    };

    // Installed from the test once the app has hydrated, so that it sits above Next's own patch of history.
    watch.wrapHistory = () => {
        if (watch.wrapped) return;
        watch.wrapped = true;
        for (const name of ['pushState', 'replaceState'] as const) {
            const inner = window.history[name].bind(window.history);
            window.history[name] = (state: unknown, unused: string, url?: string | URL | null) => {
                // Read before calling through: Next's patch adds its mark to the page's own state object.
                const own = !(state as { __NA?: boolean } | null)?.__NA;
                const sample = sampleOf(state, url);
                const ownSampleWrite = own && name === 'replaceState' && sample !== null;
                if (ownSampleWrite && watch.backBeforeOwnWrite) {
                    watch.backBeforeOwnWrite = false;
                    watch.backedBeforeOwnWrite = true;
                    window.history.back();
                }
                inner(state, unused, url);
                watch.writes.push({ own, name, sample, key: entryKey(), at: Date.now() });
                const place = watch.place;
                if (!place || watch.placed) return;
                const fire = () => {
                    watch.placed = true;
                    press(place.press);
                };
                if (place.waiting === 'own' && ownSampleWrite) {
                    // The page writes from its own timer, outside React: a press can come right there.
                    if (place.at === 'own') fire();
                    else place.waiting = 'router';
                } else if (place.waiting === 'router' && !own && name === 'replaceState') {
                    // The router writes from inside React's commit, where no press can arrive: the press comes in a task
                    // of its own, the first after this one (a message, not a microtask, which could still run inside the
                    // commit; not a timer, which the wrapper above may hold).
                    place.waiting = 'queued';
                    const channel = new MessageChannel();
                    channel.port1.onmessage = () => {
                        channel.port1.close();
                        fire();
                    };
                    channel.port2.postMessage(null);
                }
            };
        }
    };

    // Nothing pending, the router has taken in the page's last write (live address), and the dialog shows the sample
    // the address (or, off, the entry) names.
    watch.settled = live => {
        if (watch.timers.pending.size > 0) return false;
        const lastWrite = watch.writes[watch.writes.length - 1];
        if (live && lastWrite?.own) return false;
        const shown = /^Sample (\d+)$/.exec(titleNow() ?? '')?.[1] ?? null;
        return shown === addressSample(live);
    };
}

/**
 * Runs in the page before its own scripts, after watchPage: wraps each popstate listener the page adds to window, so
 * that `afterPagePopstate` runs inside the last of them to run, right after it returns: the page has heard of the Back
 * or Forward, and nothing else has run yet (not even the microtasks its listeners queued).
 */
function hookAfterPagePopstate() {
    const watch = (window as unknown as WithWatch).__stepWatch;
    type Entry = { listener: EventListenerOrEventListenerObject; capture: boolean; wrapped: EventListener };
    const entries: Entry[] = [];
    const addReal: EventTarget['addEventListener'] = window.addEventListener;
    const removeReal: EventTarget['removeEventListener'] = window.removeEventListener;
    watch.addPopstateAfterPage = listener => addReal.call(window, 'popstate', listener);
    const captureOf = (options?: boolean | EventListenerOptions) => (typeof options === 'boolean' ? options : !!options?.capture);
    // At the target, capture listeners run first, each group in the order added.
    const lastToRun = () => {
        const bubbling = entries.filter(entry => !entry.capture);
        return bubbling.length ? bubbling[bubbling.length - 1] : entries[entries.length - 1];
    };
    window.addEventListener = function (this: Window | undefined, type: string, listener: EventListenerOrEventListenerObject | null, options?: boolean | AddEventListenerOptions) {
        if (type !== 'popstate' || !listener) {
            addReal.call(this ?? window, type, listener, options);
            return;
        }
        const capture = captureOf(options);
        if (entries.some(entry => entry.listener === listener && entry.capture === capture)) return;
        const entry: Entry = {
            listener,
            capture,
            wrapped: event => {
                const lastOne = lastToRun() === entry;
                if (typeof options === 'object' && options?.once) entries.splice(entries.indexOf(entry), 1);
                try {
                    if (typeof listener === 'function') listener.call(window, event);
                    else listener.handleEvent(event);
                } finally {
                    const after = watch.afterPagePopstate;
                    if (lastOne && after) {
                        watch.afterPagePopstate = null;
                        after();
                    }
                }
            },
        };
        entries.push(entry);
        addReal.call(this ?? window, type, entry.wrapped, options);
    } as typeof window.addEventListener;
    window.removeEventListener = function (this: Window | undefined, type: string, listener: EventListenerOrEventListenerObject | null, options?: boolean | EventListenerOptions) {
        const capture = captureOf(options);
        const index = type === 'popstate' ? entries.findIndex(entry => entry.listener === listener && entry.capture === capture) : -1;
        if (index < 0) {
            removeReal.call(this ?? window, type, listener, options);
            return;
        }
        removeReal.call(this ?? window, type, entries[index].wrapped, options);
        entries.splice(index, 1);
    } as typeof window.removeEventListener;
}

test.beforeEach(async ({ page }) => {
    await page.addInitScript(watchPage);
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({ json: snapshot });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [{ name: 'rejected', description: 'tagged rejected' }] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            // 130 samples, ids 1 to 130 in pages of 60, whatever the search or view.
            const offset = Number(url.searchParams.get('offset'));
            const ids = Array.from({ length: Math.min(60, 130 - offset) }, (_, index) => offset + index + 1);
            await route.fulfill({ json: { items: ids.map(savedSample), total: 130 } });
        } else if (/^\/api\/samples\/\d+\/media$/.test(url.pathname)) {
            await route.fulfill({ contentType: 'image/png', body: PIXEL });
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
});

/** Whether the app is served by its production build (`next start`), as the local CI's browser job serves it. */
const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';

/**
 * A Back or Forward. Under the production build any error fails the test. Under the development server two of its
 * router's ways are allowed for, and nothing else:
 * - it may start, and at once cancel, a navigation of its own right after a traversal; the traversal still completes,
 *   but Playwright reports net::ERR_ABORTED (as in snapshot-browser.spec.ts);
 * - after a traversal that made it ask the server again, it may load the page anew (a browser navigation); a traversal
 *   asked for while that document loads fails with "Not attached to an active page". It is asked for once more when
 *   the new document has loaded, and a second error fails the test. Each retry is recorded in the test's annotations.
 * The checks after each traversal name that entry's own content (its history entry's key where it has one), so a
 * traversal made twice fails them.
 */
async function traverse(page: Page, direction: 'back' | 'forward') {
    const move = () => (direction === 'back' ? page.goBack() : page.goForward());
    // Armed before the traversal: the page's load event comes only from a new document, never from a traversal within
    // one, so it cannot be answered by the document already shown.
    let loads = 0;
    const loaded = () => { loads += 1; };
    page.on('load', loaded);
    try {
        await move();
    } catch (error) {
        if (PRODUCTION_BUILD || !(error instanceof Error)) throw error;
        if (error.message.includes('net::ERR_ABORTED')) return;
        if (!error.message.includes('Not attached to an active page')) throw error;
        await expect.poll(() => loads, { message: 'the page\'s new document loaded' }).toBeGreaterThan(0);
        const description = `${direction} asked for again after: ${error.message.split('\n')[0]}`;
        test.info().annotations.push({ type: 'traversal retried', description });
        console.log(`traversal retried: ${description}`);
        await move();
        await watchNewDocument(page);
    } finally {
        page.off('load', loaded);
    }
}

const title = (page: Page) => page.locator('[role=dialog] h2');

/** The sample the address names; with the live address off, the one the entry's parameters name. */
const addressSample = (page: Page, live = true) => page.evaluate(isLive => {
    if (isLive) return new URLSearchParams(window.location.search).get('sample');
    return new URLSearchParams((window.history.state as { fridgeSnapshotQuery?: string } | null)?.fridgeSnapshotQuery ?? '').get('sample');
}, live);

const entryKey = (page: Page) => page.evaluate(() => (window as unknown as { navigation: { currentEntry: { key: string } } }).navigation.currentEntry.key);

async function openFromGrid(page: Page, id: number, live = true) {
    await page.getByRole('button', { name: `Open saved sample ${id}`, exact: true }).click();
    await expect(title(page)).toHaveText(`Sample ${id}`);
    await expect.poll(() => addressSample(page, live)).toBe(String(id));
}

/** The pages whose history writes a test watches. */
const watchedPages = new WeakSet<Page>();

async function wrapHistory(page: Page) {
    watchedPages.add(page);
    await page.evaluate(() => (window as unknown as WithWatch).__stepWatch.wrapHistory());
}

/**
 * After a traversal asked for again: on a new document of a watched page, wraps its history writes once Next has
 * patched them (the records start again with the document; see titlesSince and writesSince).
 */
async function watchNewDocument(page: Page) {
    if (!watchedPages.has(page) || await page.evaluate(() => (window as unknown as WithWatch).__stepWatch.wrapped)) return;
    await expect.poll(() => page.evaluate(() => !Function.prototype.toString.call(window.history.replaceState).includes('[native code]'))).toBe(true);
    await wrapHistory(page);
}

/** Waits until nothing is pending, the router has caught up, and the dialog shows what the address names. */
async function settle(page: Page, live = true) {
    await expect.poll(() => page.evaluate(isLive => (window as unknown as WithWatch).__stepWatch.settled(isLive), live)).toBe(true);
}

/**
 * The page's console errors about an update scheduled inside `useInsertionEffect`, for each page a press was placed on.
 * React's development build reports one when a press runs inside its commit, a moment no real press can reach.
 */
const insertionEffectErrors = new WeakMap<Page, string[]>();

/**
 * Dispatches `press` once: synchronously from inside the page's own write naming a sample, or in the first task after
 * the router's write that follows it.
 */
async function placeAt(page: Page, press: Press, at: 'own' | 'router') {
    if (!insertionEffectErrors.has(page)) {
        const errors: string[] = [];
        insertionEffectErrors.set(page, errors);
        page.on('console', message => {
            if (message.type() === 'error' && message.text().includes('useInsertionEffect')) errors.push(message.text());
        });
    }
    await page.evaluate(({ what, where }) => {
        const watch = (window as unknown as WithWatch).__stepWatch;
        watch.placed = false;
        watch.place = { press: what, at: where, waiting: 'own' };
    }, { what: press, where: at });
}

// A placed press must not have run inside React's commit.
test.afterEach(async ({ page }) => {
    const errors = insertionEffectErrors.get(page);
    if (errors) expect(errors, 'console errors about an update scheduled inside useInsertionEffect').toEqual([]);
});

const placed = (page: Page) => page.evaluate(() => (window as unknown as WithWatch).__stepWatch.placed);

/** From now on, the page's 250 ms timers are held until released. */
const hold = (page: Page) => page.evaluate(() => { (window as unknown as WithWatch).__stepWatch.timers.holding = true; });
const heldCount = (page: Page) => page.evaluate(() => (window as unknown as WithWatch).__stepWatch.timers.held.size);
/** Runs the held timers that the page has not cleared, as if they fired now, and stops holding. */
async function release(page: Page, when: string) {
    const ran = await page.evaluate(() => (window as unknown as WithWatch).__stepWatch.release());
    console.log(`${when}: ${ran} held timer(s) still pending, run then`);
}

type Mark = { doc: number; titles: number; writes: number; at: number };

/** Where the records stand now: the title shown now is the first one counted from here. */
const mark = (page: Page): Promise<Mark> => page.evaluate(() => {
    const watch = (window as unknown as WithWatch).__stepWatch;
    return { doc: watch.doc, titles: Math.max(0, watch.titles.length - 1), writes: watch.writes.length, at: Date.now() };
});
/**
 * The records since `from`: by place in the same document; in another (a document the page loaded anew, or one it
 * came back to), by the time they were made.
 */
const titlesSince = (page: Page, from: Mark) => page.evaluate(start => {
    const watch = (window as unknown as WithWatch).__stepWatch;
    const titles = watch.doc === start.doc ? watch.titles.slice(start.titles) : watch.titles.filter(entry => entry.at >= start.at);
    return titles.map(entry => entry.title);
}, from);
const writesSince = (page: Page, from: Mark) => page.evaluate(start => {
    const watch = (window as unknown as WithWatch).__stepWatch;
    return watch.doc === start.doc ? watch.writes.slice(start.writes) : watch.writes.filter(write => write.at >= start.at);
}, from);
/** The samples named by the page's own writes since `from` (the router's writes that follow them are left out). */
const ownSampleWritesSince = async (page: Page, from: Mark) =>
    (await writesSince(page, from)).filter(write => write.own && write.sample !== null).map(write => write.sample);

const sampleNumbers = (titles: (string | null)[]) => titles.flatMap(text => {
    const match = /^Sample (\d+)$/.exec(text ?? '');
    return match ? [Number(match[1])] : [];
});

/** Rule 2: every sample the dialog showed since `from`, in order, only moves in the direction of the presses. */
async function expectNoFallingBack(page: Page, from: Mark, direction: 1 | -1) {
    const shown = sampleNumbers(await titlesSince(page, from));
    expect(shown, 'the samples the dialog showed, in order').toEqual([...shown].sort((a, b) => direction * (a - b)));
}

// --- Every press moves one sample, whenever it comes relative to the page's own write of the address ---

test('a Next key pressed as the page writes the address moves one sample on, and the address follows [rule 1]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await placeAt(page, { key: 'ArrowRight' }, 'own');
    const from = await mark(page);

    await page.keyboard.press('ArrowRight');  // to 2; the page's write of 2 presses Next again, at once
    await expect.poll(() => placed(page)).toBe(true);
    await expect.poll(() => addressSample(page)).toBe('3');
    await settle(page);
    await expect(title(page)).toHaveText('Sample 3');
    expect(await addressSample(page)).toBe('3');
    await expectNoFallingBack(page, from, 1);
});

test('a click on the Next button as the page writes the address moves one sample on [rule 1]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await placeAt(page, { click: NEXT }, 'own');
    const from = await mark(page);

    await page.getByTitle(NEXT).click();  // to 2; the page's write of 2 clicks Next again, at once
    await expect.poll(() => placed(page)).toBe(true);
    await expect.poll(() => addressSample(page)).toBe('3');
    await settle(page);
    await expect(title(page)).toHaveText('Sample 3');
    expect(await addressSample(page)).toBe('3');
    await expectNoFallingBack(page, from, 1);
});

test('a Previous key pressed as the page writes the address moves one sample back [rule 1]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    await openFromGrid(page, 5);
    await wrapHistory(page);
    await placeAt(page, { key: 'ArrowLeft' }, 'own');
    const from = await mark(page);

    await page.keyboard.press('ArrowLeft');  // to 4; the page's write of 4 presses Previous again, at once
    await expect.poll(() => placed(page)).toBe(true);
    await expect.poll(() => addressSample(page)).toBe('3');
    await settle(page);
    await expect(title(page)).toHaveText('Sample 3');
    expect(await addressSample(page)).toBe('3');
    await expectNoFallingBack(page, from, -1);
});

test('a Next key pressed just after the page has taken its address write in moves one sample on [rule 1]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    await openFromGrid(page, 1);
    await wrapHistory(page);
    // The router's own write follows the page's in the render that takes the new address in; the press comes in the
    // first task after it.
    await placeAt(page, { key: 'ArrowRight' }, 'router');
    const from = await mark(page);

    await page.keyboard.press('ArrowRight');
    await expect.poll(() => placed(page)).toBe(true);
    await expect.poll(() => addressSample(page)).toBe('3');
    await settle(page);
    await expect(title(page)).toHaveText('Sample 3');
    expect(await addressSample(page)).toBe('3');
    await expectNoFallingBack(page, from, 1);
});

test('after a press the dialog never shows the sample it moved to and then an earlier one [rule 2]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    await openFromGrid(page, 1);
    await wrapHistory(page);
    const from = await mark(page);

    // A key placed at the page's write, then a click placed at its next one.
    await placeAt(page, { key: 'ArrowRight' }, 'own');
    await page.keyboard.press('ArrowRight');
    await expect.poll(() => placed(page)).toBe(true);
    await settle(page);
    await expectNoFallingBack(page, from, 1);

    await placeAt(page, { click: NEXT }, 'own');
    await page.getByTitle(NEXT).click();
    await expect.poll(() => placed(page)).toBe(true);
    await settle(page);
    await expectNoFallingBack(page, from, 1);
    await expect(title(page)).toHaveText('Sample 5');
});

test('with the live address off, a Next pressed as the page writes the entry moves one sample on [rule 3]', async ({ page }) => {
    // FRIDGE_LIVE_ADDRESS=off: the frontend server's real answer, with liveAddress false.
    await page.route('**/runtime-config', async route => {
        const response = await route.fetch();
        await route.fulfill({ response, json: { ...(await response.json()), liveAddress: false } });
    });
    await page.goto('/datasets/1/versions/41');
    await openFromGrid(page, 1, false);
    await wrapHistory(page);
    await placeAt(page, { key: 'ArrowRight' }, 'own');
    const from = await mark(page);

    await page.keyboard.press('ArrowRight');  // to 2; the page's write of 2 to the entry presses Next again, at once
    await expect.poll(() => placed(page)).toBe(true);
    await expect.poll(() => addressSample(page, false)).toBe('3');
    await settle(page, false);
    await expect(title(page)).toHaveText('Sample 3');
    expect(await addressSample(page, false)).toBe('3');
    expect(new URL(page.url()).search).toBe('');
    await expectNoFallingBack(page, from, 1);
});

// --- A step belongs to the history entry it was made on ---

test('after Next and Back, the sample opened again from the grid is the one shown and named, and nothing writes another [rule 4]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await page.keyboard.press('ArrowRight');
    await expect.poll(() => addressSample(page)).toBe('2');
    await settle(page);
    await expect(title(page)).toHaveText('Sample 2');

    await traverse(page, 'back');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => addressSample(page)).toBeNull();
    expect(await entryKey(page)).toBe(grid);
    const from = await mark(page);
    await page.getByRole('button', { name: 'Open saved sample 1', exact: true }).click();
    await expect(title(page)).toHaveText('Sample 1');
    await expect.poll(() => addressSample(page)).toBe('1');

    // The assertion is that nothing is written afterwards: wait longer than the page's pause before it writes a step.
    await page.waitForTimeout(STEP_PAUSE_MS + 150);
    expect((await ownSampleWritesSince(page, from)).filter(sample => sample !== '1')).toEqual([]);
    await expect(title(page)).toHaveText('Sample 1');
    expect(await addressSample(page)).toBe('1');
});

test('after Next and a Back before the step was written, the sample opened again from the grid is the one shown [rule 4]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await hold(page);
    await page.keyboard.press('ArrowRight');
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => heldCount(page)).toBeGreaterThan(0);  // the step's write is pending

    await traverse(page, 'back');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => addressSample(page)).toBeNull();
    expect(await entryKey(page)).toBe(grid);
    await release(page, 'after the Back');  // the pause ends after the Back
    await settle(page);

    const from = await mark(page);
    await page.getByRole('button', { name: 'Open saved sample 1', exact: true }).click();
    await expect(title(page)).toHaveText('Sample 1');
    await expect.poll(() => addressSample(page)).toBe('1');
    await settle(page);
    expect((await ownSampleWritesSince(page, from)).filter(sample => sample !== '1')).toEqual([]);
    await expect(title(page)).toHaveText('Sample 1');
    expect(await addressSample(page)).toBe('1');
});

test('after two steps and Back, the sample opened again from the grid is the one shown [rule 4]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await page.keyboard.press('ArrowRight');
    await expect.poll(() => addressSample(page)).toBe('2');
    await settle(page);
    await page.keyboard.press('ArrowRight');
    await expect.poll(() => addressSample(page)).toBe('3');
    await settle(page);
    await expect(title(page)).toHaveText('Sample 3');

    await traverse(page, 'back');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => addressSample(page)).toBeNull();
    expect(await entryKey(page)).toBe(grid);
    await settle(page);
    const from = await mark(page);
    await page.getByRole('button', { name: 'Open saved sample 2', exact: true }).click();
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => addressSample(page)).toBe('2');
    await settle(page);
    expect((await ownSampleWritesSince(page, from)).filter(sample => sample !== '2')).toEqual([]);
    await expect(title(page)).toHaveText('Sample 2');
    expect(await addressSample(page)).toBe('2');
});

/**
 * A step shown and not yet written, then `event` (a new search, a saved view, another page), dispatched from the page
 * itself: the sample's dialog covers the controls, so no pointer reaches them. The step's pending write runs in the
 * same task, right after the page has added its entry; `stillPending` says it must still be pending then, so that the
 * test reaches the write's own check.
 */
async function stepThenAddEntry(page: Page, event: 'search' | 'view' | 'page', address: string, stillPending: boolean) {
    await page.goto('/datasets/1/versions/41');
    await expect(page.getByText('130 matching samples')).toBeVisible();
    await expect(page.getByLabel('Saved view of this version')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Next page' })).toBeEnabled();
    if (event === 'search') await page.getByRole('textbox', { name: 'Search snapshot' }).fill('train');
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await hold(page);
    await page.keyboard.press('ArrowRight');
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => heldCount(page)).toBeGreaterThan(0);  // the step's write is pending

    const from = await mark(page);
    const released = await page.evaluate(kind => {
        if (kind === 'search') {
            document.querySelector<HTMLInputElement>('input[aria-label="Search snapshot"]')?.form?.requestSubmit();
        } else if (kind === 'view') {
            const select = document.querySelector<HTMLSelectElement>('select[aria-label="Saved view of this version"]');
            if (select) {
                select.value = 'rejected';
                select.dispatchEvent(new Event('change', { bubbles: true }));
            }
        } else {
            Array.from(document.querySelectorAll('button')).find(button => button.textContent === 'Next page')?.click();
        }
        return (window as unknown as WithWatch).__stepWatch.release();
    }, event);
    console.log(`${event}: ${released} held timer(s) still pending right after the page added its entry, run then`);
    if (stillPending) expect(released, 'held step writes still pending when the page had added its entry').toBeGreaterThanOrEqual(1);

    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => page.evaluate(() => window.location.search)).toBe(address);
    await expect(page.getByText('130 matching samples')).toBeVisible();
    await settle(page);
    // The step's sample is neither written nor shown again once the dialog has closed.
    expect(await ownSampleWritesSince(page, from)).toEqual([]);
    const titles = await titlesSince(page, from);
    expect(titles).toContain(null);
    const closed = titles.slice(titles.indexOf(null));
    expect(closed, 'what the dialog showed once it had closed').toEqual(closed.map(() => null));
    await expect(page.getByRole('dialog')).toHaveCount(0);
    expect(await addressSample(page)).toBeNull();
}

test('a new search made while a step is not yet written ends the step: it is neither shown nor written afterwards [rule 4]', async ({ page }) => {
    await stepThenAddEntry(page, 'search', '?search=train', true);
});

test('a saved view chosen while a step is not yet written ends the step: it is neither shown nor written afterwards [rule 4]', async ({ page }) => {
    // Not required to be still pending: React renders a controlled select's change before the event returns, so a page
    // that ends the step in its own state has cleared the write by then, as it does for a person choosing a view. The
    // count is only logged.
    await stepThenAddEntry(page, 'view', '?view=rejected', false);
});

test('another page shown while a step is not yet written ends the step: it is neither shown nor written afterwards [rule 4]', async ({ page }) => {
    await stepThenAddEntry(page, 'page', '?page=2', true);
});

// --- A step not yet written when Back or Forward leaves its entry is dropped ---

test('after Next, a Back before the step was written and Forward, the entry\'s own sample is shown and stays [rule 5]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    const opened = await entryKey(page);
    await wrapHistory(page);
    await hold(page);
    await page.keyboard.press('ArrowRight');
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => heldCount(page)).toBeGreaterThan(0);  // the step's write is pending

    await traverse(page, 'back');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => addressSample(page)).toBeNull();
    expect(await entryKey(page)).toBe(grid);
    await release(page, 'after the Back');  // the pause ends after the Back
    await settle(page);

    const from = await mark(page);
    await traverse(page, 'forward');
    await expect(title(page)).toHaveText('Sample 1');
    await expect.poll(() => addressSample(page)).toBe('1');
    expect(await entryKey(page)).toBe(opened);
    await settle(page);
    expect(await ownSampleWritesSince(page, from)).toEqual([]);
    await expect(title(page)).toHaveText('Sample 1');
    expect(await addressSample(page)).toBe('1');
});

test('a Back just as the page writes a step: the write lands on the step\'s own entry, none on the entry arrived at [rule 5]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    const opened = await entryKey(page);
    await wrapHistory(page);
    await page.evaluate(() => { (window as unknown as WithWatch).__stepWatch.backBeforeOwnWrite = true; });
    const from = await mark(page);

    await page.keyboard.press('ArrowRight');  // to 2; Back is called just before the page's write of 2 runs
    await expect.poll(() => page.evaluate(() => (window as unknown as WithWatch).__stepWatch.backedBeforeOwnWrite)).toBe(true);
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => addressSample(page)).toBeNull();
    await settle(page);
    expect(await entryKey(page)).toBe(grid);
    const writes = (await writesSince(page, from)).filter(write => write.own && write.sample !== null);
    expect(writes.map(write => [write.sample, write.key])).toEqual([['2', opened]]);

    const forward = await mark(page);
    await traverse(page, 'forward');
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => addressSample(page)).toBe('2');
    expect(await entryKey(page)).toBe(opened);
    await settle(page);
    expect(await ownSampleWritesSince(page, forward)).toEqual([]);
    await expect(title(page)).toHaveText('Sample 2');
    expect(await addressSample(page)).toBe('2');
});

test('a step\'s pending write run right after the page hears of the Back writes nothing; Forward shows the entry\'s own sample [rule 5]', async ({ page }) => {
    await page.addInitScript(hookAfterPagePopstate);
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    const opened = await entryKey(page);
    await wrapHistory(page);
    await hold(page);
    await page.keyboard.press('ArrowRight');
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => heldCount(page)).toBeGreaterThan(0);  // the step's write is pending
    // When the Back's popstate has been delivered to the page, before anything else runs: the pending write runs. A
    // listener of the test's own, after the page's, runs it instead if the page's last listener did not get to.
    await page.evaluate(() => {
        const watch = (window as unknown as WithWatch).__stepWatch;
        const runPending = (via: string) => {
            if (watch.popstateHook.ran) return;
            watch.popstateHook = { ran: true, via, released: watch.release() };
        };
        watch.afterPagePopstate = () => runPending('inside the page\'s last popstate listener');
        watch.addPopstateAfterPage(() => runPending('a later popstate listener'));
    });
    const from = await mark(page);

    await traverse(page, 'back');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    await expect.poll(() => addressSample(page)).toBeNull();
    await settle(page);
    const hook = await page.evaluate(() => (window as unknown as WithWatch).__stepWatch.popstateHook);
    console.log(`pending write run ${hook.via}; ${hook.released} held timer(s) still pending then`);
    expect(hook.ran).toBe(true);
    // Placed where the rule means, and the write still pending there: else the test never reaches the write's own check.
    expect(hook.via).toBe('inside the page\'s last popstate listener');
    expect(hook.released, 'held step writes still pending when the page had heard of the Back').toBeGreaterThanOrEqual(1);
    expect(await entryKey(page)).toBe(grid);
    expect(await ownSampleWritesSince(page, from)).toEqual([]);

    const forward = await mark(page);
    await traverse(page, 'forward');
    await expect(title(page)).toHaveText('Sample 1');
    await expect.poll(() => addressSample(page)).toBe('1');
    expect(await entryKey(page)).toBe(opened);
    await settle(page);
    expect(await ownSampleWritesSince(page, forward)).toEqual([]);
    await expect(title(page)).toHaveText('Sample 1');
    expect(await addressSample(page)).toBe('1');
});

// --- Back with a step shown ---

test('with a step shown and not yet written, Back closes the dialog without showing another sample first [rule 6]', async ({ page }) => {
    await page.goto('/datasets/1/versions/41');
    const grid = await entryKey(page);
    await openFromGrid(page, 1);
    await wrapHistory(page);
    await hold(page);
    await page.keyboard.press('ArrowRight');
    await expect(title(page)).toHaveText('Sample 2');
    await expect.poll(() => heldCount(page)).toBeGreaterThan(0);  // the step's write is pending

    const from = await mark(page);
    await traverse(page, 'back');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    expect(await entryKey(page)).toBe(grid);
    const titles = await titlesSince(page, from);
    expect(titles.filter(text => text !== null && text !== 'Sample 2'), 'samples shown between the Back and the close').toEqual([]);
    await release(page, 'after the close');
});
