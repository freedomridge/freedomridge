// Run with: node --test tests/mask-reads.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
// The sample view's reads of a field's mask files (contract g13, rules 10.6 and 10.12), with no page: one limiter of
// six for loading and reading again, a waiting file taking the masks asked of it later, and the wait a refusal names.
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

const { MaskReadQueue, MASK_READS, retryAfterMs } = require('../lib/mask-reads.ts');

/** A queue whose reads end when the test says: `started` lists each read as it starts, `finish(i)` ends the i-th. */
function harness(limit) {
    const started = [];
    let most = 0;
    const queue = new MaskReadQueue(read => new Promise((resolve, reject) => {
        started.push({ ...read, indices: [...read.indices], resolve, reject });
        most = Math.max(most, queue.running);
    }), limit);
    const settle = () => new Promise(resolve => setImmediate(resolve));
    return { queue, started, most: () => most, settle };
}

test('never more than six reads run at once, loading and reading again alike, in the order asked', async () => {
    assert.equal(MASK_READS, 6);
    const { queue, started, most, settle } = harness();
    const done = [];
    for (let file = 0; file < 20; file++) queue.request(`f${file}`, [file]).then(() => done.push(file));
    for (let file = 20; file < 30; file++) queue.request(`f${file}`, [file], true);  // reads again, after
    assert.equal(queue.running, 6);
    assert.equal(queue.queued, 24);
    assert.deepEqual(started.map(read => read.file), ['f0', 'f1', 'f2', 'f3', 'f4', 'f5']);
    while (started.some(read => !read.ended)) {
        const read = started.find(r => !r.ended);
        read.ended = true;
        read.resolve();
        await settle();
        assert.ok(queue.running <= 6);
    }
    assert.equal(most(), 6);
    assert.equal(started.length, 30);
    assert.deepEqual(started.map(read => read.file), Array.from({ length: 30 }, (_, i) => `f${i}`));
    assert.deepEqual(started.slice(20).map(read => read.again), Array(10).fill(true));
    assert.deepEqual(done, Array.from({ length: 20 }, (_, i) => i));
    assert.equal(queue.running, 0);
});

test('a file waiting its turn takes the masks asked of it later, and is read once', async () => {
    const { queue, started, settle } = harness(1);
    queue.request('busy', [0]);
    const first = queue.request('shared', [1, 2], true);
    const second = queue.request('shared', [2, 3], true);
    assert.equal(queue.queued, 1);
    started[0].resolve();
    await settle();
    assert.deepEqual(started.map(read => [read.file, read.indices]), [['busy', [0]], ['shared', [1, 2, 3]]]);
    started[1].resolve();
    await Promise.all([first, second]);
    // Asked while it is being read, a file is read again after (what that read took was fixed when it started), and
    // the read waiting takes what is asked of it meanwhile.
    const now = queue.request('shared', [4], true);
    assert.deepEqual([started.length, started[2].indices], [3, [4]]);
    const again = queue.request('shared', [5], true);
    const later = queue.request('shared', [6], true);
    assert.equal(queue.queued, 1);
    started[2].resolve();
    await now;
    await settle();
    assert.deepEqual(started[3].indices, [5, 6]);
    started[3].resolve();
    await Promise.all([again, later]);
    assert.equal(started.length, 4);
});

test('a loading read that a read again joins stays a loading read', async () => {
    const { queue, started, settle } = harness(1);
    queue.request('busy', [0]);
    queue.request('f', [1]);
    queue.request('f', [2], true);
    started[0].resolve();
    await settle();
    assert.deepEqual([started[1].indices, started[1].again], [[1, 2], false]);
});

test('a read that fails fails each request it took; closing drops what waits', async () => {
    const { queue, started, settle } = harness(1);
    const busy = queue.request('busy', [0]);
    const a = queue.request('f', [1]);
    const b = queue.request('f', [2]);
    started[0].reject(new Error('404'));
    await assert.rejects(busy, /404/);
    await settle();
    started[1].reject(new Error('500'));
    await assert.rejects(a, /500/);
    await assert.rejects(b, /500/);
    queue.request('g', [3]);
    const dropped = queue.request('h', [4]);
    queue.close(new Error('closed'));
    await assert.rejects(dropped, /closed/);
    started[2].resolve();
    await settle();
    assert.equal(started.length, 3);
    assert.equal(queue.queued, 0);
});

test('a refused request waits what its Retry-After names, brought into 1 to 300 seconds', () => {
    const now = Date.parse('2026-12-03T12:00:00Z');
    const cases = [
        ['10', 10_000],
        ['2.5', 2_500],
        ['0', 1_000],
        ['0.2', 1_000],
        ['-5', 1_000],
        ['86400', 300_000],
        ['301', 300_000],
        ['Thu, 03 Dec 2026 12:00:30 GMT', 30_000],
        ['Thu, 03 Dec 2026 11:00:00 GMT', 1_000],  // a date past
        ['Fri, 04 Dec 2026 12:00:00 GMT', 300_000],
        [null, 1_000],
        ['', 1_000],
        ['soon', 1_000],
        ['10s', 1_000],
    ];
    for (const [header, wanted] of cases) assert.equal(retryAfterMs(header, now), wanted, String(header));
});
