// Run with: node --test tests/image-metrics.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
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

const { memoryWait, runSummary } = require('../lib/image-metrics.ts');

const NONE = { missing: 0, refused: 0, remote_path: 0, not_allowed: 0, size_guard: 0, undecodable: 0 };

function result(counts) {
    return {
        computed: 0, had_numbers: 0, holds_something_else: 0, not_an_image: 0, too_large: 0, short_of_memory: 0, gone: 0,
        video_or_audio: 0, named: {}, ranges: 'ready', ...counts,
        could_not_be_read: { ...NONE, ...(counts.could_not_be_read || {}) },
    };
}

test('the message names every count that is not zero, and "could not be read" when some could not', () => {
    const text = runSummary(result({
        computed: 7, had_numbers: 3, holds_something_else: 2, not_an_image: 4, too_large: 5, gone: 6,
        video_or_audio: 8, could_not_be_read: { missing: 9, remote_path: 11 },
    }));
    for (const count of [7, 3, 2, 4, 5, 6, 8, 9, 11, 20]) assert.match(text, new RegExp(`\\b${count}\\b`), `${count}: ${text}`);
    assert.match(text, /could not be read/);
    assert.match(text, /Left alone: 31/);  // 2 + 4 + 5 + 20
    assert.match(text, /5 are too large for this server\b/);
    assert.doesNotMatch(text, /memory/);  // too large for its memory or its time (contract 10.6)
});

test('a run that left nothing alone says so, without "could not be read"', () => {
    const text = runSummary(result({ computed: 12 }));
    assert.match(text, /Computed 12/);
    assert.match(text, /Nothing was left alone/);
    assert.doesNotMatch(text, /could not be read/);
});

test('ranges that come with the next statistics pass are said', () => {
    assert.match(runSummary(result({ computed: 1, ranges: 'next_pass' })), /next statistics pass/);
});

test('samples short of memory are left alone, with "not enough free memory" and no promise beyond a later run', () => {
    const text = runSummary(result({ computed: 4, too_large: 1, short_of_memory: 3 }));
    assert.match(text, /Left alone: 4\b/);  // 1 + 3
    assert.match(text, /\b3 waited, but there was not enough free memory\b/);
    assert.match(text, /a later run may take them/);
    assert.doesNotMatch(text, /start(ing)? again/i);
});

test('samples short of time are left alone, with why and no promise beyond a later run', () => {
    const text = runSummary(result({ computed: 4, too_large: 1, short_of_time: 3 }));
    assert.match(text, /Left alone: 4: /);
    assert.match(text, /\b1 are too large for this server; /);  // the two are told apart
    assert.match(text, /\b3 ran out of time before they were computed, because the machine was busy or the file came slowly \(a later run may take them\)/);
    assert.doesNotMatch(text, /start(ing)? again|will take/i);
});

test('the result of a run that ended before short of time was counted reads as none', () => {
    const older = result({ computed: 4, too_large: 2 });
    assert.ok(!('short_of_time' in older));
    const text = runSummary(older);
    assert.equal(text, 'Computed 4. Left alone: 2: 2 are too large for this server.');
    assert.equal(runSummary({ ...older, short_of_time: 0 }), text);
});

test('the tab\'s waiting line is the job\'s own words while it waits for memory, and absent otherwise', () => {
    const waiting = 'Image metrics: 4 of 9 samples examined; waiting for memory for sample 1234: it needs 2 MiB; '
        + '1 MiB were free when it began to wait';
    assert.equal(memoryWait(waiting),
        'waiting for memory for sample 1234: it needs 2 MiB; 1 MiB were free when it began to wait');
    for (const message of ['Image metrics: 4 of 9 samples examined',
        'Image metrics: every sample examined; waiting for the statistics of the new numbers', '', null, undefined]) {
        assert.equal(memoryWait(message), null, String(message));
    }
});
