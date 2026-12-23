// The pages keep their own state in their history entries: the dataset page its filters and selections (FilterContext,
// `_fridge` and the keys beside it), a version's snapshot page its parameters with the live address off and the
// opened-sample mark (`fridgeSnapshotQuery`, `fridgeSnapshotSampleOpened`). Next's router writes the entry shown with
// its own two keys alone (`__NA`, `__PRIVATE_NEXTJS_INTERNALS_TREE`) each time it commits a navigation in place: the
// retry after a Back or Forward whose stored tree doesn't fit the server's answer (the first such move after a reload,
// to an entry made before it), a refresh, a navigation to the address shown. Without this, that write erased the step's
// state, and Back and Forward then showed the step before.
//
// keepAppHistoryState wraps history.replaceState once per document. A replace that holds none of the app's keys (keys
// not starting with "__") and keeps the address takes the app's keys of the entry it replaces, beside the router's new
// ones, in the same write. Every other write passes as it is made: a push (pushState isn't wrapped), a replace to
// another address (another page, or the same page with other parameters), a write holding a key of the app's (each of
// the pages' own writes does). So a page never clears its own keys with a replace that holds none: it writes the ones it
// keeps. If carrying them throws, or the browser refuses the state, the write goes through as the router made it.
//
// Where it must be installed, and why: in instrumentation-client.ts, which Next runs once in each document before React
// hydrates. Next's patch of history.replaceState, installed when its router mounts, saves the method it finds and calls
// it for every write, the router's own and the pages'; so this wrapper, found there, sees each write as it reaches the
// browser. Installed from inside React it would sit above or below the patch depending on how the page was reached.
//
// At a Next.js upgrade: tests/history-keep.test.cjs pins what this leans on in the installed router (app-router.js:
// HistoryUpdater's write and its two keys, the patch's saved method and its pass-through of a write holding `__NA`; and
// the navigation start below). If a pin fails, read those lines in the new version: where the router still writes the
// entry in place through history.replaceState with `__` keys alone, update the pin; where it changed how, this wrapper
// must follow it, or it does nothing (the pages then lose their state on such writes, as before it).

const appKeys = (state: object) => Object.keys(state).filter(name => !name.startsWith('__'));

const isState = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);

/** What a replace of the entry whose state is `current` (at `href`) with `data` (at `url`) writes. */
export function keptState(current: unknown, data: unknown, url: string | URL | null | undefined, href: string): unknown {
    if (!isState(data) || appKeys(data).length || !isState(current)) return data;
    const keys = appKeys(current);
    if (!keys.length) return data;
    if (url != null) {
        try {
            const from = new URL(href);
            const to = new URL(url, href);
            if (to.pathname !== from.pathname || to.search !== from.search) return data;
        } catch {
            return data;  // the browser refuses it, as it would without this
        }
    }
    return { ...Object.fromEntries(keys.map(name => [name, current[name]])), ...data };
}

/** Wraps `history.replaceState` so that a replace keeping the address keeps the app's keys on the entry (above). */
export function keepAppHistoryState(history: History, location: Location): void {
    const replace = history.replaceState;
    history.replaceState = function replaceState(data: unknown, unused: string, url?: string | URL | null) {
        let kept = data;
        try {
            kept = keptState(history.state, data, url, location.href);
        } catch {
            kept = data;
        }
        if (kept === data) return replace.call(history, data, unused, url);
        try {
            return replace.call(history, kept, unused, url);
        } catch {
            return replace.call(history, data, unused, url);  // refused with the page's keys: as the router made it
        }
    };
}

// The start of each of the router's navigations (instrumentation-client.ts's onRouterTransitionStart, which Next calls
// as a Link, router.push or replace, Back or Forward starts one, before the router does anything else), told to the
// pages as an event: the dataset page then writes no address that would undo a navigation away (FilterContext).
export const NAVIGATION_START = 'fridge:navigation-start';
export interface NavigationStart {
    url: string;
    type: 'push' | 'replace' | 'traverse';
}

export function announceNavigationStart(url: string, type: NavigationStart['type']): void {
    window.dispatchEvent(new CustomEvent<NavigationStart>(NAVIGATION_START, { detail: { url, type } }));
}
