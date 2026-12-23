// Run with: node --test tests/history-keep.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

require.extensions['.ts'] = (module, filename) => {
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, esModuleInterop: true },
        fileName: filename,
    }).outputText;
    module._compile(source, filename);
};

const { keptState, keepAppHistoryState } = require('../lib/history-keep.ts');

const HREF = 'http://x/datasets/1?q=idx+%3E%3D+6';
const TREE = { tree: ['', {}], renderedSearch: '' };
// Next's own write (HistoryUpdater, a soft navigation committed in place): its two keys alone.
const nextWrite = { __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: { tree: ['', {}], renderedSearch: '?q=idx+%3E%3D+6' } };
const entry = { __NA: true, __PRIVATE_NEXTJS_INTERNALS_TREE: TREE, _fridge: true, viewStages: [1], entryId: 'a' };

test("Next's write of the address shown keeps the page's keys, with the router's new ones", () => {
    assert.deepEqual(keptState(entry, nextWrite, '/datasets/1?q=idx+%3E%3D+6', HREF), { _fridge: true, viewStages: [1], entryId: 'a', ...nextWrite });
    assert.deepEqual(keptState(entry, nextWrite, undefined, HREF), { _fridge: true, viewStages: [1], entryId: 'a', ...nextWrite });
    assert.deepEqual(keptState({ fridgeSnapshotSampleOpened: true }, nextWrite, null, HREF), { fridgeSnapshotSampleOpened: true, ...nextWrite });
});

test('a replace to another address, or one holding a key of the app, passes as it is', () => {
    assert.equal(keptState(entry, nextWrite, '/', HREF), nextWrite);
    assert.equal(keptState(entry, nextWrite, '/datasets/2?q=idx+%3E%3D+6', HREF), nextWrite);
    assert.equal(keptState(entry, nextWrite, '/datasets/1', HREF), nextWrite);
    const own = { ...nextWrite, fridgeSnapshotQuery: 'search=train' };
    assert.equal(keptState(entry, own, undefined, HREF), own);
    assert.equal(keptState({ __NA: true }, nextWrite, undefined, HREF), nextWrite);
    assert.equal(keptState(null, nextWrite, undefined, HREF), nextWrite);
    assert.equal(keptState(entry, null, undefined, HREF), null);
});

test('the wrapper writes through the method it found, and leaves pushState alone', () => {
    const calls = [];
    const history = {
        state: entry,
        replaceState(data, unused, url) { calls.push(['replace', data, url]); },
        pushState(data, unused, url) { calls.push(['push', data, url]); },
    };
    const push = history.pushState;
    keepAppHistoryState(history, { href: HREF });
    history.replaceState(nextWrite, '', '/datasets/1?q=idx+%3E%3D+6');
    history.pushState(nextWrite, '', '/');
    assert.equal(history.pushState, push);
    assert.deepEqual(calls, [
        ['replace', { _fridge: true, viewStages: [1], entryId: 'a', ...nextWrite }, '/datasets/1?q=idx+%3E%3D+6'],
        ['push', nextWrite, '/'],
    ]);
});

test("a carry that throws, or that the browser refuses, leaves the router's write as the router made it", () => {
    // Reading the entry's state throws: the write goes as it came.
    const calls = [];
    const throwing = { get state() { throw new Error('no state'); }, replaceState(data, unused, url) { calls.push([data, url]); } };
    keepAppHistoryState(throwing, { href: HREF });
    throwing.replaceState(nextWrite, '', undefined);
    assert.deepEqual(calls, [[nextWrite, undefined]]);
    // The browser refuses the state with the page's keys (its size, say): written again as the router made it.
    const tried = [];
    const refusing = {
        state: entry,
        replaceState(data, unused, url) {
            tried.push(data);
            if ('_fridge' in data) throw new Error('DataCloneError');
        },
    };
    keepAppHistoryState(refusing, { href: HREF });
    refusing.replaceState(nextWrite, '', undefined);
    assert.deepEqual(tried, [{ _fridge: true, viewStages: [1], entryId: 'a', ...nextWrite }, nextWrite]);
    // Refused as made too: the browser's error, as without the wrapper.
    const refusingAll = { state: entry, replaceState() { throw new Error('SecurityError'); } };
    keepAppHistoryState(refusingAll, { href: HREF });
    assert.throws(() => refusingAll.replaceState(nextWrite, '', undefined), /SecurityError/);
});

// What the app leans on in Next, read from the installed package. An upgrade that changes one fails here first.
const NEXT = path.join(require.resolve('next/package.json'), '..');
const NEXT_VERSION = require('next/package.json').version;
function pin(file, pattern, what) {
    const source = fs.readFileSync(path.join(NEXT, 'dist/client/components', file), 'utf8');
    assert.match(source, pattern, `Next.js ${NEXT_VERSION} no longer has ${what} as pinned (next/dist/client/components/${file}). `
        + 'Piece g35 (a history step keeps the page\'s state: lib/history-keep.ts, instrumentation-client.ts, and '
        + 'FilterContext\'s leaving the page) leans on it. Read those lines in this version: if the router still does the '
        + 'same, update this pin; if it changed what it does, make lib/history-keep.ts (its header says what it needs) and '
        + 'FilterContext follow it before upgrading.');
}

test("Next's router still writes the entry in place as the wrapper expects (rule 7a)", () => {
    // HistoryUpdater: the entry's state is spread only when the committed state says so, under the two keys...
    pin('app-router.js', /\.\.\.pushRef\.preserveCustomHistoryState \? window\.history\.state : \{\}/, "HistoryUpdater's spread of the entry's state");
    pin('app-router.js', /__NA: true,\s*__PRIVATE_NEXTJS_INTERNALS_TREE: appHistoryState/, "HistoryUpdater's two keys");
    // ... written in place through history.replaceState, looked up when it writes;
    pin('app-router.js', /window\.history\.replaceState\(historyState, '', canonicalUrl\)/, "HistoryUpdater's replaceState in place");
    // the patch saves the method it finds when the router mounts (the wrapper, installed before), and passes a write
    // holding `__NA` straight to it.
    pin('app-router.js', /const originalReplaceState = window\.history\.replaceState\.bind\(window\.history\)/, "the history patch's saved replaceState");
    pin('app-router.js', /if \(data\?\.__NA \|\| data\?\._N\) \{\s*return originalReplaceState\(data, _unused, url\);/, "the history patch's pass-through of a write holding __NA");
});

test("Next still tells a navigation's start first, and takes only a write with an address as a navigation (rule 10)", () => {
    // A page's write with an address becomes a restore of that address (what undid a navigation away); one without
    // (the state-only write made as the page is left) tells the router nothing.
    pin('app-router.js', /data = copyNextJsInternalHistoryState\(data\);\s*if \(url\) \{\s*applyUrlFromHistoryPushReplace\(url\);\s*\}\s*return originalReplaceState\(data, _unused, url\);/, "the history patch's restore of a replace with an address only");
    pin('app-router.js', /data = copyNextJsInternalHistoryState\(data\);\s*if \(url\) \{\s*applyUrlFromHistoryPushReplace\(url\);\s*\}\s*return originalPushState\(data, _unused, url\);/, "the history patch's restore of a push with an address only");
    // instrumentation-client's onRouterTransitionStart is called as a push, replace or traverse starts, before the
    // router acts on it.
    pin('navigator.js', /require\("\.\/sequential-router-queue"\)/, "the router's operations from the sequential queue");
    pin('sequential-router-queue.js', /startRouterTransition\)\(href, navigateType, [^;]*\);\s*\(0, _useactionqueue\.dispatchAppRouterAction\)\(\{\s*type: _routerreducertypes\.ACTION_NAVIGATE/, "the navigation's start told before the navigation is dispatched");
    pin('sequential-router-queue.js', /startRouterTransition\)\(href, 'traverse', [^;]*\);\s*restore\(/, "Back or Forward's start told before the restore");
    pin('router-transition.js', /hooks\.onRouterTransitionStart\?\.\(url, type, /, 'the call of onRouterTransitionStart with the address and the kind of navigation');
});
