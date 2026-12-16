// Run with: node --test tests/schedule-refit.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Transpile the real module for Node tests. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { test } = require('node:test');
const ts = require('typescript');

require.extensions['.ts'] = (module, filename) => {
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }, fileName: filename,
    }).outputText;
    module._compile(source, filename);
};
const { ADMIN_CAN_RUN_ON_SERVER, RUN_ON_SERVER_QUESTION, runResult, standingWarning } = require('../lib/schedule-refit.ts');

const WARNING = 'Nothing can run a map re-fit now: no compute worker is connected and on-demand workers are off. '
    + 'A re-fit queued now waits for a compute worker, and is cancelled if none starts it within 12 hours.';

test('the standing sentence is the server\'s, for who can edit, and only while the list has it', () => {
    assert.equal(standingWarning({ refit_warning: WARNING, can_run_on_server: false, run_on_server_refusal: null }, true), WARNING);
    assert.equal(standingWarning({ refit_warning: WARNING }, false), null);  // a viewer sees none of it
    assert.equal(standingWarning({ refit_warning: null, can_run_on_server: true }, true), null);
    assert.equal(standingWarning({}, true), null);  // an answer without the fields
});

test('it ends with the administrator\'s way out only where the server is offered, never beside a refusal', () => {
    assert.equal(ADMIN_CAN_RUN_ON_SERVER, 'As an administrator you can run it on this server.');
    assert.equal(
        standingWarning({ refit_warning: WARNING, can_run_on_server: true, run_on_server_refusal: null }, true),
        `${WARNING} As an administrator you can run it on this server.`,
    );
    const refused = { refit_warning: WARNING, can_run_on_server: true, run_on_server_refusal: 'This server cannot run a map re-fit: x' };
    assert.equal(standingWarning(refused, true), WARNING);
});

test('the question before it queues has its four sentences', () => {
    assert.equal(RUN_ON_SERVER_QUESTION, [
        'Run this re-fit on this server?',
        'The fit runs in the server\'s job runner, beside its other work and within the memory the runner may use; a '
            + 'large map can take hours.',
        'A map too large for that memory is not run, and says why.',
        'A re-fit of this map that is waiting for a compute worker and has not started is cancelled.',
    ].join(' '));
});

test('the result lines of Run now and of Run on this server', () => {
    const plain = { review: false, onServer: false };
    const server = { review: false, onServer: true };
    assert.equal(runResult({ created: true }, plain), 'Queued; it shows under Running.');
    assert.equal(runResult({ created: true, replaced_job_id: null }, server), 'Queued on this server; it shows under Running.');
    assert.equal(
        runResult({ created: true, replaced_job_id: 'b1c0' }, server),
        'Queued on this server; it shows under Running. The re-fit that waited for a compute worker was cancelled.',
    );
    assert.equal(runResult({ created: false }, server), 'A re-fit of this map is already queued or running.');
    assert.equal(runResult({ created: false }, plain), 'A re-fit of this map is already queued or running.');
    assert.equal(runResult({ created: false }, { review: true, onServer: false }), 'A review of this dataset is already queued or running.');
});
