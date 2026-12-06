// Run with: node --test tests/read-again.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
// Every read the page makes is asked again after a network error (contract g18): the helper alone (its test and waits,
// shared with the query library; a fired signal; the error rethrown unchanged; a body in each form; a 429; the caller's
// "still wanted" check), the list of reads against the code, a long action's polls, the console's silence until the
// last failure, and the pictures (an element gone from the page; the three made by script).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { test } = require('node:test');
const ts = require('typescript');

const root = path.resolve(__dirname, '..');
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (specifier, ...args) {
    if (specifier.startsWith('@/')) specifier = path.join(root, specifier.slice(2));
    return originalResolve.call(this, specifier, ...args);
};
for (const extension of ['.ts', '.tsx']) {
    require.extensions[extension] = (module, filename) => {
        const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
            compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
            fileName: filename,
        }).outputText;
        module._compile(source, filename);
    };
}

const pictures = require('../lib/picture-tries.ts');
const api = require('../lib/api.ts');

const { readAgain, asksAgain, askAgainDelay, MORE_TRIES, READS, LEFT_OUT, pollIsNoNews } = api;

/** A fetch that answers each ask from `plan` in turn (a function of the ask's number), counting asks and keeping
 * each one's init. A plan entry: 'lost' (no answer), 'cut' (headers, then the body fails in mid-read), a status, or
 * a status with a body. */
function plannedFetch(plan) {
    const asks = [];
    const fetch = async (input, init) => {
        asks.push({ input, init });
        const step = plan(asks.length);
        if (step === 'lost') throw new TypeError('Failed to fetch');
        if (step === 'aborted') throw new DOMException('The user aborted a request.', 'AbortError');
        if (step === 'cut') {
            return {
                status: 200,
                statusText: 'OK',
                headers: new Headers({ 'Content-Type': 'application/json' }),
                arrayBuffer: () => Promise.reject(new TypeError('Failed to fetch')),
            };
        }
        const { status, body } = typeof step === 'number' ? { status: step, body: JSON.stringify({ status: step }) } : step;
        return new Response(body, { status, headers: { 'Content-Type': 'application/json', 'X-Answer': String(asks.length) } });
    };
    return { fetch, asks };
}

/** Waits recorded, ended at once. */
function recordedWait() {
    const waits = [];
    return { waits, wait: async ms => { waits.push(ms); } };
}

test('the test and the waits are the query library\'s: no answer, a 5xx and a 429 asked 3 more times after 1, 2 and 4 s; a 4xx never', () => {
    assert.equal(MORE_TRIES, 3);
    for (const status of [undefined, 500, 502, 503, 504, 429]) {
        assert.deepEqual([0, 1, 2, 3].map(n => asksAgain(n, status)), [true, true, true, false], String(status));
    }
    for (const status of [400, 401, 403, 404, 409, 410, 422]) assert.equal(asksAgain(0, status), false, String(status));
    assert.deepEqual([0, 1, 2].map(askAgainDelay), [1000, 2000, 4000]);
    // The library's own retry and retryDelay take them from here: one test, written once.
    const providers = fs.readFileSync(path.join(root, 'app/providers.tsx'), 'utf8');
    assert.match(providers, /return asksAgain\(failureCount, s \|\| undefined\)/);
    assert.match(providers, /: askAgainDelay\(attempt\)/);
    assert.doesNotMatch(providers, /failureCount < 3|2 \*\* attempt/);
});

test('a read lost once is asked again after 1 s, the same request, and its answer handed over whole', async () => {
    const { fetch, asks } = plannedFetch(n => (n === 1 ? 'lost' : { status: 200, body: '{"items":[1,2]}' }));
    const { waits, wait } = recordedWait();
    const init = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"limit":1}' };
    const response = await readAgain('samples-query', '/api/datasets/1/samples/query', init, {}, { fetch, wait });
    assert.equal(asks.length, 2);
    assert.deepEqual(waits, [1000]);
    assert.ok(asks.every(ask => ask.init === init && ask.input === '/api/datasets/1/samples/query'));
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('X-Answer'), '2');
    assert.deepEqual(await response.json(), { items: [1, 2] });
});

test('a read lost every time is asked 4 times, after 1, 2 and 4 s, and the caller gets the very error it got before', async () => {
    const lost = new TypeError('Failed to fetch');
    const asks = [];
    const fetch = async () => { asks.push(1); throw lost; };
    const { waits, wait } = recordedWait();
    await assert.rejects(readAgain('map-extent', '/api/datasets/1/map_extent', {}, {}, { fetch, wait }), error => {
        assert.equal(error, lost);  // the same object: its text unchanged
        assert.equal(error.message, 'Failed to fetch');
        return true;
    });
    assert.equal(asks.length, 4);
    assert.deepEqual(waits, [1000, 2000, 4000]);
});

test('a 5xx is asked as the library asks it: 4 times, then the last answer is the caller\'s; one 503 then the data', async () => {
    let { fetch, asks } = plannedFetch(() => 503);
    const { waits, wait } = recordedWait();
    const last = await readAgain('search', '/api/search', {}, {}, { fetch, wait });
    assert.equal(asks.length, 4);
    assert.deepEqual(waits, [1000, 2000, 4000]);
    assert.equal(last.status, 503);
    assert.equal(last.headers.get('X-Answer'), '4');
    assert.deepEqual(await last.json(), { status: 503 });

    ({ fetch, asks } = plannedFetch(n => (n === 1 ? 502 : 200)));
    const answer = await readAgain('search', '/api/search', {}, {}, { fetch, wait: async () => {} });
    assert.equal(asks.length, 2);
    assert.equal(answer.status, 200);
});

test('a 429 is asked again as the library treats it (3 more times); any other 4xx is an answer, asked once', async () => {
    let { fetch, asks } = plannedFetch(() => 429);
    const { waits, wait } = recordedWait();
    const refused = await readAgain('concept-step', '/api/x', {}, {}, { fetch, wait });
    assert.equal(asks.length, 4);
    assert.deepEqual(waits, [1000, 2000, 4000]);
    assert.equal(refused.status, 429);

    ({ fetch, asks } = plannedFetch(n => (n === 1 ? 429 : 200)));
    assert.equal((await readAgain('concept-step', '/api/x', {}, {}, { fetch, wait: async () => {} })).status, 200);
    assert.equal(asks.length, 2);

    for (const status of [400, 403, 404, 409]) {
        ({ fetch, asks } = plannedFetch(() => status));
        const answer = await readAgain('concept-step', '/api/x', {}, {}, { fetch, wait: async () => { throw new Error('no wait'); } });
        assert.equal(answer.status, status);
        assert.equal(asks.length, 1, String(status));
    }
});

test('a body cut in mid-read is a lost answer: asked again, and the whole answer is read in each form from memory', async () => {
    for (const form of ['json', 'text', 'arrayBuffer', 'blob']) {
        const { fetch, asks } = plannedFetch(n => (n === 1 ? 'cut' : { status: 200, body: '{"ok":true}' }));
        const { waits, wait } = recordedWait();
        const response = await readAgain('tag-counts', '/api/t', {}, {}, { fetch, wait });
        assert.equal(asks.length, 2, form);
        assert.deepEqual(waits, [1000]);
        const body = await response[form]();
        const text = form === 'json' ? JSON.stringify(body)
            : form === 'text' ? body
                : form === 'arrayBuffer' ? Buffer.from(body).toString()
                    : await body.text();
        assert.equal(text.replace(/\s/g, ''), '{"ok":true}', form);
    }
    // A cut body every time: 4 asks, then the TypeError of the last read.
    const { fetch, asks } = plannedFetch(() => 'cut');
    await assert.rejects(readAgain('tag-counts', '/api/t', {}, {}, { fetch, wait: async () => {} }), TypeError);
    assert.equal(asks.length, 4);
    // An answer with no body (204) is handed over as one.
    const empty = await readAgain('tag-counts', '/api/t', {}, {}, { fetch: async () => new Response(null, { status: 204 }) });
    assert.equal(empty.status, 204);
});

test('a fired signal ends the wait at once with its reason, and no further try is made', async () => {
    const controller = new AbortController();
    const { fetch, asks } = plannedFetch(() => 'lost');
    // The real wait (1 s): the signal fires as soon as the first failure is in, so the wait is cut short.
    const started = performance.now();
    const pending = readAgain('samples-query', '/api/q', { signal: controller.signal }, {}, { fetch });
    setImmediate(() => controller.abort());
    await assert.rejects(pending, error => error.name === 'AbortError');
    assert.equal(asks.length, 1);
    assert.ok(performance.now() - started < 900, 'the wait ended with the signal, not after its second');
    // A request the page gave up itself during its try: never asked again.
    const own = plannedFetch(() => 'aborted');
    await assert.rejects(readAgain('samples-query', '/api/q', {}, {}, { fetch: own.fetch, wait: async () => {} }),
        error => error.name === 'AbortError');
    assert.equal(own.asks.length, 1);
});

test('the caller\'s "still wanted" check stops a further try: before the wait, and after it', async () => {
    const lost = new TypeError('Failed to fetch');
    let asks = 0;
    const fetch = async () => { asks += 1; throw lost; };
    // No longer wanted when the first failure comes back (another value ticked meanwhile): asked once.
    await assert.rejects(readAgain('samples-query', '/api/q', {}, { stillWanted: () => false }, { fetch, wait: async () => {} }),
        error => error === lost);
    assert.equal(asks, 1);
    // No longer wanted by the end of the wait (a region removed while it waited): no second ask.
    asks = 0;
    let wanted = true;
    await assert.rejects(readAgain('map-extent', '/api/e', {}, { stillWanted: () => wanted },
        { fetch, wait: async () => { wanted = false; } }), error => error === lost);
    assert.equal(asks, 1);
    // A 5xx that is no longer wanted: the answer as it came, asked once.
    const refused = plannedFetch(() => 503);
    const answer = await readAgain('map-extent', '/api/e', {}, { stillWanted: () => false }, { fetch: refused.fetch });
    assert.equal(answer.status, 503);
    assert.equal(refused.asks.length, 1);
});

test('the fit to a region no longer wanted: getMapExtent asks once more only while the fit is wanted', async () => {
    const originalFetch = global.fetch;
    let asks = 0;
    let cancelled = false;
    global.fetch = async () => {
        asks += 1;
        cancelled = true;  // the region chip is removed while its extent is on the way
        throw new TypeError('Failed to fetch');
    };
    try {
        await assert.rejects(api.getMapExtent(1, { field: 'location', operator: 'geo_region', value: 'US-KS' },
            { stillWanted: () => !cancelled }), TypeError);
        assert.equal(asks, 1);
    } finally {
        global.fetch = originalFetch;
    }
    // Each of the map's fits names its check (contract g18, 4.5): every extent read, and the selected samples' points.
    const map = fs.readFileSync(path.join(root, 'components/map-panel.tsx'), 'utf8');
    const calls = [...map.matchAll(/await getMapExtent\(([^;]*?)\);/gs)].map(match => match[1]);
    assert.equal(calls.length, 3);
    for (const call of calls) assert.match(call, /stillWanted/);
    assert.match(map, /getMapPoints\(\s*datasetId, \{ field: 'id', operator: 'in', value: selectedIds \}, \{ points: true \}, \{ stillWanted: \(\) => !cancelled \}/);
    assert.match(map, /getMapExtent\(datasetId, filtersRef\.current, \{ stillWanted: \(\) => !cancelled \}\)/);
});

test('the list of reads against the code: every read the helper asks is listed with its reason, and every listed read is asked', () => {
    const names = Object.keys(READS);
    for (const name of names) {
        const read = READS[name];
        assert.match(read.route, /^(GET|POST) \/api\//, name);
        assert.match(read.handler, /^backend\/[\w/]+\.py \w+$/, name);
        const [file, handler] = read.handler.split(' ');
        assert.match(fs.readFileSync(path.join(root, '..', file), 'utf8'), new RegExp(`def ${handler}\\(`), `${name}: ${read.handler}`);
        assert.ok(read.why.length > 10, `${name} says why it only reads`);
        assert.ok(read.where.length > 5, `${name} says where it is asked`);
    }
    for (const [name, reason] of Object.entries(LEFT_OUT)) {
        assert.ok(!names.includes(name), `${name} is both listed and left out`);
        assert.ok(reason.length > 10, `${name} says why it is left out`);
    }
    const files = [];
    const walk = dir => {
        for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
            const full = path.join(dir, entry.name);
            if (entry.isDirectory()) walk(full);
            else if (/\.tsx?$/.test(entry.name)) files.push(full);
        }
    };
    for (const dir of ['app', 'components', 'contexts', 'hooks', 'lib']) walk(path.join(root, dir));
    const used = new Set();
    for (const file of files) {
        const relative = path.relative(root, file);
        const source = fs.readFileSync(file, 'utf8');
        for (const match of source.matchAll(/\b(readAgain|readMaybeAgain)\(\s*([^,)\s]+)/g)) {
            const [, helper, first] = match;
            // The helpers' own definitions, and the one forwarding call (readMaybeAgain hands its listed name on).
            if (/function\s+$/.test(source.slice(Math.max(0, match.index - 20), match.index))) continue;
            if (relative === path.join('lib', 'api.ts') && helper === 'readAgain' && first === 'read') continue;
            const literal = /^'([^']+)'$/.exec(first);
            assert.ok(literal, `${relative}: ${helper} names its read with a literal, not ${first}`);
            assert.ok(names.includes(literal[1]), `${relative}: '${literal[1]}' is in the list of reads, with its reason`);
            used.add(literal[1]);
        }
    }
    assert.deepEqual(names.filter(name => !used.has(name)), [], 'every listed read is asked through the helper');
    // The sidebar stays out (rule 2): its field statistics never go through the helper.
    const apiSource = fs.readFileSync(path.join(root, 'lib/api.ts'), 'utf8');
    for (const match of apiSource.matchAll(/(readAgain|readMaybeAgain)\([^)]*field-stats/g)) assert.fail(`field-stats through the helper: ${match[0]}`);
});

test('a long action\'s poll that is lost or answered 5xx or 429 is no news: it polls on at its pace until the job ends; another 4xx fails it', async () => {
    assert.equal(pollIsNoNews(new TypeError('Failed to fetch')), true);
    assert.equal(pollIsNoNews(new api.ApiError(503, 'unavailable')), true);
    assert.equal(pollIsNoNews(new api.ApiError(500, 'boom')), true);
    assert.equal(pollIsNoNews(new api.ApiError(429, 'Too Many Requests')), true);
    assert.equal(pollIsNoNews(new api.ApiError(404, 'gone')), false);
    assert.equal(pollIsNoNews(new Error('something else')), false);

    const originalFetch = global.fetch;
    const job = state => new Response(JSON.stringify({ id: 'j', state, result: state === 'succeeded' ? { done: 1 } : null }), { status: 200 });
    const plan = ['lost', 'lost', 503, 'lost', 'cut', 502, 'running', 'lost', 'succeeded'];
    let polls = 0;
    global.fetch = async url => {
        assert.match(url, /\/api\/jobs\/j$/);
        const step = plan[polls++];
        if (step === 'lost') throw new TypeError('Failed to fetch');
        if (step === 'cut') return { ok: true, status: 200, json: () => Promise.reject(new TypeError('Failed to fetch')) };
        if (typeof step === 'number') return new Response(JSON.stringify({ detail: 'unavailable' }), { status: step });
        return job(step);
    };
    try {
        assert.deepEqual(await api.waitForJob('j', 'Failed', 1), { done: 1 });
        assert.equal(polls, plan.length);
        polls = 0;
        plan.splice(0, plan.length, 'lost', 503, 404);
        await assert.rejects(api.waitForJob('j', 'Failed', 1), error => error.status === 404);
        assert.equal(polls, 3);
        // A poll refused for its pace (429), then the job's end: the action ends as when nothing was refused.
        polls = 0;
        plan.splice(0, plan.length, 429, 'running', 429, 'succeeded');
        assert.deepEqual(await api.waitForJob('j', 'Failed', 1), { done: 1 });
        assert.equal(polls, 4);
        // Another 4xx still fails it, after a 429.
        polls = 0;
        plan.splice(0, plan.length, 429, 404);
        await assert.rejects(api.waitForJob('j', 'Failed', 1), error => error.status === 404);
        assert.equal(polls, 2);
        // The job's own failure still fails the action.
        polls = 0;
        plan.splice(0, plan.length, 'lost', 'failed');
        await assert.rejects(api.waitForJob('j', 'Failed to promote', 1), error => error.status === 500 && /Failed to promote/.test(error.message));
    } finally {
        global.fetch = originalFetch;
    }
});

test('the console hears nothing of a failure a later try mends: not from the helper, not from a picture before its last try', async () => {
    const heard = [];
    const original = { error: console.error, warn: console.warn, log: console.log };
    for (const level of Object.keys(original)) console[level] = (...args) => heard.push([level, ...args]);
    try {
        const { fetch } = plannedFetch(n => (n <= 3 ? (n === 2 ? 'cut' : 'lost') : 200));
        assert.equal((await readAgain('samples-query', '/api/q', {}, {}, { fetch, wait: async () => {} })).status, 200);
        const fake = fakePictures(['error', 'error', 'error', 'load']);
        let gaveUp = 0;
        pictures.loadScriptPicture('/api/samples/1/media?field=m.maskPath', {
            onLoad: () => {}, onGiveUp: () => { gaveUp += 1; },
        }, fake.makeImage, fake.timers);
        fake.runAll();
        assert.equal(gaveUp, 0);
        assert.equal(fake.loaded, 1);
    } finally {
        Object.assign(console, original);
    }
    assert.deepEqual(heard, []);
    // The single mask and the heatmap write their error only where the last try has failed (onGiveUp).
    for (const file of ['MaskRenderer.tsx', 'HeatmapRenderer.tsx']) {
        const source = fs.readFileSync(path.join(root, 'components/annotations', file), 'utf8');
        const errors = [...source.matchAll(/console\.error\(/g)];
        assert.equal(errors.length, 1, file);
        assert.match(source, /onGiveUp: e => console\.error\(/, file);
    }
});

/** Images made by script that load or fail as `outcomes` says, one outcome a load, with timers run by the test. */
function fakePictures(outcomes) {
    const made = [];
    const pending = [];
    const fake = {
        made,
        loaded: 0,
        failed: 0,
        waits: [],
        makeImage: () => {
            const image = { crossOrigin: null, onload: null, onerror: null, srcSetAfterCrossOrigin: null };
            let src = '';
            Object.defineProperty(image, 'src', {
                get: () => src,
                set: value => {
                    src = value;
                    image.srcSetAfterCrossOrigin = image.crossOrigin;
                    const outcome = outcomes[made.length - 1];
                    pending.push(() => {
                        if (outcome === 'load') { fake.loaded += 1; image.onload?.(new Event('load')); }
                        else { fake.failed += 1; image.onerror?.(new Event('error')); }
                    });
                },
            });
            made.push(image);
            return image;
        },
        timers: {
            set: (run, ms) => { fake.waits.push(ms); const timer = { run, cleared: false }; pending.push(() => { if (!timer.cleared) run(); }); return timer; },
            clear: timer => { if (timer) timer.cleared = true; },
        },
        /** Runs the next thing due (a load's outcome or a wait's end). */
        runNext: () => pending.shift()?.(),
        /** Runs what is due (loads and waits) in order until nothing is left. */
        runAll: () => { while (pending.length) pending.shift()(); },
    };
    return fake;
}

test('the three pictures made by script: asked 3 more times after 0.8, 2 and 5 s with retry=N, crossOrigin kept, then given up', () => {
    const fake = fakePictures(['error', 'error', 'error', 'error']);
    let gaveUp = 0;
    let loaded = null;
    pictures.loadScriptPicture('/api/samples/7/media?field=h.map_path', {
        crossOrigin: 'Anonymous', onLoad: image => { loaded = image; }, onGiveUp: () => { gaveUp += 1; },
    }, fake.makeImage, fake.timers);
    fake.runAll();
    assert.deepEqual(fake.made.map(image => image.src), [
        '/api/samples/7/media?field=h.map_path',
        '/api/samples/7/media?field=h.map_path&retry=1',
        '/api/samples/7/media?field=h.map_path&retry=2',
        '/api/samples/7/media?field=h.map_path&retry=3',
    ]);
    assert.deepEqual(fake.waits, [800, 2000, 5000]);
    assert.ok(fake.made.every(image => image.srcSetAfterCrossOrigin === 'Anonymous'));
    assert.equal(gaveUp, 1);
    assert.equal(loaded, null);

    // Failing once, then loaded: shown, and asked twice.
    const once = fakePictures(['error', 'load']);
    pictures.loadScriptPicture('/a', { onLoad: image => { loaded = image; }, onGiveUp: () => { gaveUp += 1; } }, once.makeImage, once.timers);
    once.runAll();
    assert.equal(once.made.length, 2);
    assert.equal(loaded, once.made[1]);
    assert.equal(gaveUp, 1);

    // Unmounted (a cancel) during a wait: no further try, nothing heard.
    const gone = fakePictures(['error', 'load']);
    let heard = 0;
    const cancel = pictures.loadScriptPicture('/a', { onLoad: () => { heard += 1; }, onGiveUp: () => { heard += 1; } }, gone.makeImage, gone.timers);
    gone.runNext();  // the first load fails: a wait begins
    cancel();
    gone.runAll();
    assert.equal(gone.made.length, 1);
    assert.equal(heard, 0);

    // The three renderers load their picture this way, and none makes its own.
    for (const file of ['MaskRenderer.tsx', 'HeatmapRenderer.tsx', 'ClassProbabilityRenderer.tsx']) {
        const source = fs.readFileSync(path.join(root, 'components/annotations', file), 'utf8');
        assert.match(source, /return loadScriptPicture\(src, \{\n\s+crossOrigin: 'Anonymous',/, file);
        assert.doesNotMatch(source, /new Image\(/, file);
    }
});

test('a picture whose element is gone from the page is not asked for again; one still there is, and the last failure gives up', () => {
    const due = [];
    const timers = { set: (run, ms) => { due.push({ run, ms }); return due.length; }, clear: () => {} };
    const element = { isConnected: true };
    let tries = 0;
    let gaveUp = 0;
    pictures.afterPictureFailure(0, () => element.isConnected, () => { tries += 1; }, () => { gaveUp += 1; }, timers);
    element.isConnected = false;  // the tile scrolled away, the sample view closed
    due.shift().run();
    assert.equal(tries, 0);
    assert.equal(gaveUp, 0);
    element.isConnected = true;
    pictures.afterPictureFailure(1, () => element.isConnected, () => { tries += 1; }, () => { gaveUp += 1; }, timers);
    assert.equal(due[0].ms, 2000);
    due.shift().run();
    assert.equal(tries, 1);
    pictures.afterPictureFailure(3, () => true, () => { tries += 1; }, () => { gaveUp += 1; }, timers);
    assert.equal(gaveUp, 1);
    assert.equal(due.length, 0);
    assert.deepEqual([...pictures.PICTURE_TRY_DELAYS_MS], [800, 2000, 5000]);
    assert.equal(pictures.pictureTryUrl('/m?w=256', 2), '/m?w=256&retry=2');
    assert.equal(pictures.pictureTryUrl('/m', 1), '/m?retry=1');
    // The picture elements check their element: RetryImg's hook, shared by the sample view's picture.
    const hook = fs.readFileSync(path.join(root, 'components/use-picture-tries.ts'), 'utf8');
    assert.match(hook, /element\.current\?\.isConnected === true/);
});
