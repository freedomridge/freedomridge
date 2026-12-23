// Run with node --test tests/fields-digest-build.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS/TSX. */
// An open page follows a field's kind (the builder's own tests): DatasetJobs compares each active-jobs poll's
// fields_digest with the digest the sidebar's fields came with, and asks again for what a field's kind feeds, once for
// each new digest; getDatasetSchema hands that digest over from the answer's X-Fields-Digest header.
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

// One render of the page's DatasetJobs, after a poll that answered `polled`, while the sidebar's fields came with
// `shown`; returns what it asked for again.
function poll(polled, shown, datasetId = 7) {
    active = { running: [], resuming: [], waiting: [], next_cursor: null, ...(polled === undefined ? {} : { fields_digest: polled }) };
    cursor = 0;
    DatasetJobs({ datasetId, fieldsDigest: shown });
    return invalidations.splice(0);
}
const ASKED = datasetId => [{ queryKey: ['schema', datasetId] }, { queryKey: ['dataset-schema', datasetId] }];
function leave() {
    refs = [];
}

test('a poll that agrees with the fields shown asks for nothing', () => {
    leave();
    for (let i = 0; i < 3; i++) assert.deepEqual(poll('a', 'a'), []);
});

test('a poll that differs asks again for the fields and the settings field list, of this dataset only, once', () => {
    leave();
    assert.deepEqual(poll('a', 'a'), []);
    assert.deepEqual(poll('b', 'a'), ASKED(7));
    assert.deepEqual(poll('b', 'a'), []);  // the answer has not come yet
    assert.deepEqual(poll('b', 'b'), []);  // it came, and agrees
});

test('answers that keep disagreeing: one asking over ten polls; a further polled digest one more; the first again none', () => {
    leave();
    const asked = [];
    for (let i = 0; i < 10; i++) asked.push(...poll('P', 'S'));
    assert.deepEqual(asked, ASKED(7));
    assert.deepEqual(poll('Q', 'S'), ASKED(7));
    assert.deepEqual(poll('Q', 'S'), []);
    assert.deepEqual(poll('P', 'S'), []);
});

test('agreement forgets what was asked for: S, T, S, T, each answered with the polled digest, are each asked for once', () => {
    leave();
    const asked = [];
    for (const [polled, before] of [['T', 'S'], ['S', 'T'], ['T', 'S'], ['S', 'T']]) {
        asked.push(poll(polled, before).length);  // the poll brings the change
        asked.push(poll(polled, polled).length);  // the answer agrees
    }
    assert.deepEqual(asked, [2, 0, 2, 0, 2, 0, 2, 0]);
});

test('agreement is noticed when the fields answer comes, before any agreeing poll is answered', () => {
    leave();
    const asked = [];
    for (const [polled, before] of [['T', 'S'], ['S', 'T'], ['T', 'S'], ['S', 'T']]) {
        asked.push(poll(polled, before).length);  // the poll brings the change
        asked.push(poll(polled, undefined).length);  // the asking is on its way: the page gives no digest meanwhile
        // Its answer agrees with the poll that asked for it, and the next poll already brings the next change.
        asked.push(poll(polled, polled).length);
    }
    assert.deepEqual(asked, [2, 0, 0, 2, 0, 0, 2, 0, 0, 2, 0, 0]);
});

test('nothing is asked without both digests: fields not read yet (or a page without them), or a poll without one', () => {
    leave();
    for (let i = 0; i < 3; i++) {
        assert.deepEqual(poll('a', undefined), []);
        assert.deepEqual(poll('a', null), []);  // an answer without the header
        assert.deepEqual(poll(undefined, 'b'), []);  // a poll without the digest
    }
    assert.deepEqual(poll('a', 'b'), ASKED(7));  // once both are there
});

test('leaving the page forgets what was asked for', () => {
    leave();
    assert.deepEqual(poll('b', 'a'), ASKED(7));
    assert.deepEqual(poll('b', 'a'), []);
    leave();  // DatasetJobs is keyed by its dataset: a new page mounts a new one
    assert.deepEqual(poll('b', 'a', 8), ASKED(8));
});

test('getDatasetSchema hands over the digest its answer came with, and null from a server without one', async () => {
    const original = global.fetch;
    try {
        global.fetch = async () => new Response('[{"name":"score","type":"number"}]', { headers: { 'X-Fields-Digest': 'abc' } });
        assert.deepEqual(await api.getDatasetSchema(3), { fields: [{ name: 'score', type: 'number' }], digest: 'abc', statsMarker: null });
        global.fetch = async () => new Response('[]');
        assert.deepEqual(await api.getDatasetSchema(3), { fields: [], digest: null, statsMarker: null });
    } finally {
        global.fetch = original;
    }
});
