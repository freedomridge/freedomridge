// Run with: node --test tests/dataset-answer.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

require.extensions['.ts'] = (module, filename) => {
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS },
        fileName: filename,
    }).outputText;
    module._compile(source, filename);
};

const { datasetAnswered } = require(path.join(__dirname, '..', 'lib', 'dataset-answer.ts'));

test('until the dataset record answers, a panel waits to show a failure of its own', () => {
    assert.equal(datasetAnswered(7, 'pending'), false);
});

test('a record allowed, or refused (the page then shows its one message), has answered', () => {
    assert.equal(datasetAnswered(7, 'success'), true);
    assert.equal(datasetAnswered(7, 'error'), true);
});

test('with no dataset id there is no record to wait for', () => {
    // The record isn't asked for (its query is disabled), so it would stay pending for good.
    assert.equal(datasetAnswered(null, 'pending'), true);
    assert.equal(datasetAnswered(undefined, 'pending'), true);
    assert.equal(datasetAnswered(Number.NaN, 'pending'), true);  // /datasets/abc: parseInt gives NaN
});
