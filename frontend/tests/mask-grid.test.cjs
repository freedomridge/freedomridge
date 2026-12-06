// Run with: node --test tests/mask-grid.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
// The grid's masks without a page (contract g13, section 5): the page-wide queue of 16 mask requests, a cell's masks
// counted and painted from the grid of 256 by 256, and the order module's waiting masks.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { test } = require('node:test');
const ts = require('typescript');

require.extensions['.ts'] = (module, filename) => {
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, esModuleInterop: true },
        fileName: filename,
    }).outputText;
    module._compile(source, filename);
};

const { MaskRequestQueue, Dropped, GRID_MASK_REQUESTS, gridWorkerCount, holdGridRequests, gridRequestsHeld } = require('../lib/mask-requests.ts');
const { fetchMask } = require('../lib/mask-fetch.ts');
const { GRID, cellAxes, cellMask, paintCell, shareOf } = require('../lib/mask-cell.ts');
const { MaskTops, nearestPixels } = require('../lib/mask-order.ts');

const settle = () => new Promise(resolve => setImmediate(resolve));

/** A queue whose requests end when the test says. */
function harness(limit) {
    const started = [];
    let most = 0;
    const queue = new MaskRequestQueue(limit);
    const ask = (owner, name, priority = () => 0) => {
        const done = queue.request(owner, priority, signal => new Promise((resolve, reject) => {
            started.push({ owner, name, resolve, reject, signal });
            most = Math.max(most, queue.running);
            signal.addEventListener('abort', () => reject(signal.reason));
        }));
        done.catch(() => undefined);
        return done;
    };
    return { queue, started, ask, most: () => most };
}

test('never more than 16 mask requests at once across the page, the cells on the screen first', async () => {
    assert.equal(GRID_MASK_REQUESTS, 16);
    const { queue, started, ask, most } = harness();
    const screen = new Map();
    for (let cell = 0; cell < 10; cell++) {
        screen.set(cell, cell >= 7);  // the last three cells are on the screen
        for (let file = 0; file < 4; file++) ask(`c${cell}`, `${cell}.${file}`, () => (screen.get(cell) ? 0 : 1));
    }
    assert.equal(queue.running, 16);
    assert.equal(queue.queued, 24);
    // The first 16 were asked while nothing waited; of what waits, the screen's cells go first as slots free.
    for (let n = 0; n < 12; n++) {
        started[n].resolve(null);
        await settle();
        assert.ok(queue.running <= 16);
    }
    assert.deepEqual(started.slice(16, 28).map(s => s.owner), ['c7', 'c7', 'c7', 'c7', 'c8', 'c8', 'c8', 'c8', 'c9', 'c9', 'c9', 'c9']);
    for (let n = 12; n < started.length; n++) {
        started[n].resolve(null);
        await settle();
    }
    assert.equal(started.length, 40);
    assert.equal(most(), 16);
    assert.equal(queue.running, 0);
});

test('a cell that goes drops what it had waiting and gives up its requests running, which are never a failure', async () => {
    const { queue, started, ask } = harness(2);
    const running = ask('gone', 'a');
    ask('stays', 'b');
    const waiting = ask('gone', 'c');
    const other = ask('stays', 'd');
    assert.equal(queue.queued, 2);
    queue.drop('gone');
    await assert.rejects(running, error => error instanceof Dropped);
    await assert.rejects(waiting, error => error instanceof Dropped);
    assert.ok(started[0].signal.aborted);
    await settle();
    // The slot it freed goes to the cell that stays; the dropped request never starts.
    assert.deepEqual(started.map(s => s.name), ['a', 'b', 'd']);
    started[1].resolve('B');
    started[2].resolve('D');
    assert.equal(await other, 'D');
});

test('the workers are half the client threads, at least 2 and at most 4', () => {
    assert.deepEqual([1, 2, 3, 4, 6, 8, 16, 32, 0].map(gridWorkerCount), [2, 2, 2, 2, 3, 4, 4, 4, 2]);
});

/** A 256 by 256 grid (RGBA) whose pixels are `value(gx, gy)` in gray, fully opaque. */
function grid(value) {
    const pixels = new Uint8ClampedArray(GRID * GRID * 4);
    for (let gy = 0; gy < GRID; gy++) {
        for (let gx = 0; gx < GRID; gx++) {
            const v = value(gx, gy);
            pixels.set([v, v, v, 255], (gy * GRID + gx) * 4);
        }
    }
    return pixels;
}

test('a mask is counted on the grid and painted into the cell from it, by the nearest pixel', () => {
    // A packed grid: 1 in a block, 2 in a thin line; any other number belongs to no mask asked for.
    const pixels = grid((gx, gy) => (gx >= 64 && gx < 128 && gy >= 64 && gy < 192 ? 1 : gx === 200 ? 2 : gx === 10 ? 9 : 0));
    const axes = cellAxes(100, 50);
    const block = cellMask(pixels, 1, axes);
    assert.equal(block.count, 64 * 128);
    assert.deepEqual(block.box, { x0: 25, y0: 13, x1: 49, y1: 37 });
    const line = cellMask(pixels, 2, axes);
    assert.equal(line.count, 256);
    const whole = cellMask(pixels, null, axes);
    assert.equal(whole.count, 64 * 128 + 256 + 256);
    assert.equal(cellMask(pixels, 3, axes).box, null);
    // Every cell pixel is the grid pixel nearest its centre, as an unsmoothed drawImage takes it.
    const columns = nearestPixels(GRID, 100), rows = nearestPixels(GRID, 50);
    for (let y = block.box.y0; y <= block.box.y1; y++) {
        for (let x = block.box.x0; x <= block.box.x1; x++) {
            const gx = columns[x], gy = rows[y];
            const want = gx >= 64 && gx < 128 && gy >= 64 && gy < 192 ? 1 : 0;
            assert.equal(block.inside[(y - block.box.y0) * 25 + (x - block.box.x0)], want, `${x},${y}`);
        }
    }
});

test('the masks of a cell are painted in rule 4.3 order, a tie waiting for both shares', () => {
    const tops = new MaskTops(4, 1, 3);
    const out = new Uint8ClampedArray(4 * 4);
    const colors = [255, 0, 0, 0, 255, 0, 0, 0, 255];
    const all = { x0: 0, y0: 0, x1: 3, y1: 0 };
    tops.arrive(0, 10, all, [1, 1, 1, 1]);
    tops.arrive(1, 5, { x0: 1, y0: 0, x1: 2, y1: 0 }, [1, 1]);
    tops.arrive(2, 5, { x0: 2, y0: 0, x1: 3, y1: 0 }, [1, 1]);
    assert.deepEqual(tops.unknownShares(), [1, 2]);  // pixel 2: masks 1 and 2 have one count
    assert.equal(tops.topAt(2), 1);
    tops.giveShare(2, 0.1);
    assert.deepEqual(tops.unknownShares(), [1]);
    tops.giveShare(1, 0.2);
    assert.deepEqual(tops.unknownShares(), []);
    assert.deepEqual([0, 1, 2, 3].map(p => tops.topAt(p)), [0, 1, 2, 2]);
    const piece = paintCell(tops, out, colors, 200, all);
    assert.deepEqual([...piece], [255, 0, 0, 200, 0, 255, 0, 200, 0, 0, 255, 200, 0, 0, 255, 200]);
    assert.equal(shareOf(Uint8ClampedArray.from([5, 0, 0, 255, 0, 0, 0, 255, 5, 0, 0, 0, 3, 0, 0, 255]), 2, 2, 5), 0.25);
});

test('an open sample holds the grid: no further request starts until each hold is released, then it goes on', async () => {
    const started = [];
    const queue = new MaskRequestQueue(2, gridRequestsHeld);
    for (const name of ['a', 'b', 'c', 'd']) {
        queue.request('cell', () => 0, () => new Promise(resolve => started.push({ name, resolve }))).catch(() => undefined);
    }
    assert.deepEqual(started.map(s => s.name), ['a', 'b']);
    const releaseOne = holdGridRequests();
    const releaseTwo = holdGridRequests();  // a second field of the open sample
    started[0].resolve();
    started[1].resolve();
    await settle();
    assert.deepEqual(started.map(s => s.name), ['a', 'b']);  // those on their way finished; none further started
    releaseOne();
    releaseOne();  // a release counts once
    await settle();
    assert.equal(started.length, 2);
    releaseTwo();
    await settle();
    assert.deepEqual(started.map(s => s.name), ['a', 'b', 'c', 'd']);
    assert.equal(gridRequestsHeld(), false);
});

test('a body cut in mid-read is a network error, asked for again once; any other answer fails at once', async () => {
    let tries = 0;
    const cut = async () => {
        tries++;
        return { ok: true, status: 200, headers: new Map(), blob: async () => { if (tries === 1) throw new TypeError('network error'); return 'picture'; } };
    };
    assert.equal(await fetchMask('/m', new AbortController().signal, undefined, cut), 'picture');
    assert.equal(tries, 2);
    let asked = 0;
    let cancelled = 0;
    const body = { cancel: async () => { cancelled++; } };
    const missing = async () => { asked++; return { ok: false, status: 404, headers: new Map(), body, blob: async () => '' }; };
    await assert.rejects(fetchMask('/m', new AbortController().signal, undefined, missing), /answered 404/);
    assert.equal(asked, 1);
    assert.equal(cancelled, 1);  // the failed answer's body let go
    let cuts = 0;
    const alwaysCut = async () => { cuts++; return { ok: true, status: 200, headers: new Map(), blob: async () => { throw new TypeError('network error'); } }; };
    await assert.rejects(fetchMask('/m', new AbortController().signal, undefined, alwaysCut), /network error/);
    assert.equal(cuts, 2);
});
