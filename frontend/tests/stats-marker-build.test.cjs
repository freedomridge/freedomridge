// Run with node --test tests/stats-marker-build.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS/TSX. */
// An open page follows the statistics count (the builder's own tests): DatasetJobs compares each active-jobs poll's
// stats_marker with the marker the sidebar's fields came with, while they show a field as "Statistics pending", and
// asks again for what a field's kind feeds, once for each polled marker; getDatasetSchema hands the marker over from
// the answer's X-Stats-Marker header. The harness is fields-digest-build.test.cjs's.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { test } = require('node:test');
const ts = require('typescript');
const root = path.resolve(__dirname, '..');
const parsedConfig = ts.parseJsonConfigFileContent(ts.readConfigFile(path.join(root, 'tsconfig.json'), ts.sys.readFile).config, ts.sys, root);
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (specifier, parent, ...args) {
    const resolved = ts.resolveModuleName(specifier, parent?.filename || __filename, parsedConfig.options, ts.sys).resolvedModule;
    if (resolved && !resolved.isExternalLibraryImport && !resolved.resolvedFileName.endsWith('.d.ts')) {
        specifier = resolved.resolvedFileName;
    }
    return originalResolve.call(this, specifier, parent, ...args);
};
let refs = [];
let cursor = 0;
let active = {};
const invalidations = [];
const fakes = {
    react: { useEffect: fn => fn(), useRef: value => refs[cursor++] ?? (refs[cursor - 1] = { current: value }), useState: value => [value, () => {}] },
    '@tanstack/react-query': {
        keepPreviousData: {},
        useQueryClient: () => ({ invalidateQueries: options => invalidations.push(options) }),
        useQuery: options => (options.queryKey[0] === 'dataset-job-history' ? { data: { items: [] } } : { data: active, isSuccess: true }),
        useMutation: () => ({}),
    },
    'lucide-react': { Activity: () => null },
    '@/hooks/useSampleCount': { SAMPLE_COUNT_KEY: 'samples-count' },
    '@/contexts/ToastContext': { useToast: () => ({ addToast() {} }) },
    '@/lib/api': { ApiError: class {}, notifySamplesMutated() {} },
    'react/jsx-runtime': { jsx: () => null, jsxs: () => null, Fragment: 'f' },
};
const originalLoad = Module._load;
Module._load = function (request, ...args) {
    return Object.hasOwn(fakes, request) ? fakes[request] : originalLoad.call(this, request, ...args);
};
for (const extension of ['.ts', '.tsx']) {
    require.extensions[extension] = (module, filename) => {
        module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
            compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true }, fileName: filename,
        }).outputText, filename);
    };
}
const { DatasetJobs } = require(path.join(root, 'components/dataset-jobs.tsx'));
const api = require(path.join(root, 'lib/api.ts'));

// One render of the page's DatasetJobs after a poll whose answer had `polled` as its stats_marker (undefined: no key),
// while the sidebar's fields came with `shown` (undefined: none read yet; null: no header) and `pending` says whether
// they show a field as "Statistics pending". The digests agree throughout. Returns what it asked for again.
function poll(polled, shown, pending = true, digest = 'd', datasetId = 7) {
    active = { running: [], resuming: [], waiting: [], next_cursor: null, fields_digest: 'd', ...(polled === undefined ? {} : { stats_marker: polled }) };
    cursor = 0;
    DatasetJobs({ datasetId, fieldsDigest: digest, statsMarker: shown, showsPending: pending });
    return invalidations.splice(0);
}
const ASKED = datasetId => [{ queryKey: ['schema', datasetId] }, { queryKey: ['dataset-schema', datasetId] }];
function leave() {
    refs = [];
}

test('a run finished while a field shows as pending: one asking per polled marker', () => {
    leave();
    assert.deepEqual(poll('m1', 'm1'), []);
    assert.deepEqual(poll('m2', 'm1'), ASKED(7));
    assert.deepEqual(poll('m2', 'm1'), []);  // its answer has not come yet
    assert.deepEqual(poll('m2', 'm2'), []);  // it came, still pending (the run under way)
    assert.deepEqual(poll('m3', 'm2'), ASKED(7));  // the next run
    assert.deepEqual(poll('m3', 'm3', false), []);  // counted
});

test('while no field shows as pending, finished runs ask for nothing', () => {
    leave();
    for (const marker of ['m1', 'm2', 'm3', 'm4', 'm5', 'm6']) assert.deepEqual(poll(marker, 'm0', false), []);
});

test('a poll without the key is not compared; fields not read yet are not either', () => {
    leave();
    for (let i = 0; i < 3; i++) {
        assert.deepEqual(poll(undefined, 'm1'), []);
        assert.deepEqual(poll(undefined, null), []);
        assert.deepEqual(poll('m2', undefined), []);
    }
});

test('fields without the header are compared as null: the first run is followed, a dropped header asks once a run', () => {
    leave();
    assert.deepEqual(poll(null, null), []);  // no run ever finished
    assert.deepEqual(poll('m1', null), ASKED(7));  // the first one did
    assert.deepEqual(poll('m1', null), []);
    assert.deepEqual(poll('m2', null), ASKED(7));  // a proxy drops the header: one asking a finished run
    assert.deepEqual(poll('m3', null, false), []);  // and none once nothing shows as pending
});

test('one poll that moved both the digest and the marker asks once', () => {
    leave();
    assert.deepEqual(poll('m1', 'm1'), []);
    active = { running: [], resuming: [], waiting: [], next_cursor: null, fields_digest: 'e', stats_marker: 'm2' };
    cursor = 0;
    DatasetJobs({ datasetId: 7, fieldsDigest: 'd', statsMarker: 'm1', showsPending: true });
    assert.deepEqual(invalidations.splice(0), ASKED(7));
});

test('getDatasetSchema hands over the marker its answer came with, and null without the header', async () => {
    const original = global.fetch;
    try {
        global.fetch = async () => new Response('[]', { headers: { 'X-Fields-Digest': 'abc', 'X-Stats-Marker': '2026-12-20 12:00:00.5' } });
        assert.equal((await api.getDatasetSchema(3)).statsMarker, '2026-12-20 12:00:00.5');
        global.fetch = async () => new Response('[]', { headers: { 'X-Fields-Digest': 'abc' } });
        assert.equal((await api.getDatasetSchema(3)).statsMarker, null);
    } finally {
        global.fetch = original;
    }
});
