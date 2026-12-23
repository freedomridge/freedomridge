// Run with: node --test tests/fields-digest-spec.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS/TSX. */
// Piece g26 (an open page follows a field's kind), written from the contract, not from the code: what the page's job
// watcher (components/dataset-jobs.tsx, DatasetJobs, as tests/bulk-jobs-refresh.test.cjs renders it) keeps.
// - Rule 12: the end of each refreshing kind refreshes the dataset's views as today (every query of the dataset but
//   its counts and jobs, and the samples' version moved, once), a map re-fit's end its map, and nothing else does.
// - Rule 10: a statistics end asks for nothing (continuous ingest into a fixed set of fields causes no fields request
//   at any statistics end); neither do the other routine kinds.
// The digest's own rules for the page (6 and 9: the four unit tests the contract lists) are held in
// e2e/fields-digest-spec.spec.ts: the page's reference digest comes from its fields answer, and how that reaches the
// active-jobs poll is the builder's choice (a prop, a query's data, a module); a unit test would have to name it.
// The fakes answer any hook or client method a component may call, so a watcher that reads more still renders here.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const { test } = require('node:test');
const ts = require('typescript');

const root = path.resolve(__dirname, '..');
const config = ts.readConfigFile(path.join(root, 'tsconfig.json'), ts.sys.readFile);
if (config.error) throw new Error(ts.flattenDiagnosticMessageText(config.error.messageText, '\n'));
const parsedConfig = ts.parseJsonConfigFileContent(config.config, ts.sys, root);
const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (specifier, parent, ...args) {
    const resolved = ts.resolveModuleName(specifier, parent?.filename || __filename, parsedConfig.options, ts.sys).resolvedModule;
    if (resolved && !resolved.isExternalLibraryImport && !resolved.resolvedFileName.endsWith('.d.ts')) {
        specifier = resolved.resolvedFileName;
    }
    return originalResolve.call(this, specifier, parent, ...args);
};
for (const extension of ['.ts', '.tsx']) {
    require.extensions[extension] = (module, filename) => {
        module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
            compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true }, fileName: filename,
        }).outputText, filename);
    };
}

const ID = 7;
const ENDED = ['succeeded', 'failed', 'cancelled'];
// The kinds whose end refreshes the dataset's views today (dataset-jobs.tsx), and routine kinds whose end does not.
const REFRESHING = ['bulk_mutation', 'concept_rescore', 'field_index_build', 'ann_index_build', 'duplicate_maintenance', 'index_drop', 'list_field_registration', 'field_type_change', 'image_metrics'];
const ROUTINE = ['statistics', 'field_kinds', 'concept_scoring', 'map_place'];

const refs = [];
let cursor = 0;
let history = { items: [], next_cursor: null };
let active = { running: [], resuming: [], waiting: [], next_cursor: null };
const calls = { invalidations: [], refetches: [], resets: [], notifications: [] };
const recorded = { invalidateQueries: 'invalidations', refetchQueries: 'refetches', resetQueries: 'resets' };
const client = new Proxy({}, {
    get: (_target, key) => {
        if (recorded[key]) return options => { calls[recorded[key]].push(options); return Promise.resolve(); };
        if (key === 'getQueriesData') return () => [];
        if (key === 'getQueryCache') return () => ({ find: () => undefined, findAll: () => [], subscribe: () => () => {} });
        if (key === 'cancelQueries') return () => Promise.resolve();
        return () => undefined;
    },
});
const answer = options => {
    const kind = options.queryKey[0];
    if (kind === 'dataset-job-history') return { data: history, isSuccess: true, isPlaceholderData: false };
    if (kind === 'dataset-active-jobs') return { data: active, isSuccess: true, isPlaceholderData: false };
    return { data: undefined, isSuccess: false, isPlaceholderData: false };
};
const realApi = require(path.join(root, 'lib/api.ts'));
const fakes = {
    react: {
        useEffect: fn => { fn(); },
        useLayoutEffect: fn => { fn(); },
        useRef: value => refs[cursor++] ?? (refs[cursor - 1] = { current: value }),
        useState: value => [typeof value === 'function' ? value() : value, () => {}],
        useMemo: fn => fn(),
        useCallback: fn => fn,
        useContext: () => undefined,
        useReducer: (_reducer, initial) => [initial, () => {}],
        useId: () => 'id',
        useSyncExternalStore: (_subscribe, snapshot) => snapshot(),
    },
    '@tanstack/react-query': {
        keepPreviousData: {},
        useQueryClient: () => client,
        useQuery: answer,
        useQueries: ({ queries }) => queries.map(answer),
        useMutation: () => ({}),
        useIsFetching: () => 0,
    },
    'lucide-react': new Proxy({}, { get: () => () => null }),
    '@/hooks/useSampleCount': { SAMPLE_COUNT_KEY: 'samples-count' },
    '@/contexts/ToastContext': { useToast: () => ({ addToast() {} }) },
    '@/lib/api': { ...realApi, notifySamplesMutated: id => calls.notifications.push(id) },
    'react/jsx-runtime': { jsx: () => null, jsxs: () => null, Fragment: 'f' },
};
const originalLoad = Module._load;
Module._load = function (request, ...args) {
    return Object.hasOwn(fakes, request) ? fakes[request] : originalLoad.call(this, request, ...args);
};
const { DatasetJobs } = require(path.join(root, 'components/dataset-jobs.tsx'));

function render() { cursor = 0; DatasetJobs({ datasetId: ID }); }
function clear() { for (const list of Object.values(calls)) list.length = 0; }
/** A page opened on the dataset: its history's first answer, `seen`, only seeds what it has seen. */
function open(seen = [{ id: 'old', kind: 'bulk_mutation', state: 'succeeded', finished_at: '2026-12-19T00:00:00Z' }]) {
    refs.length = 0;
    history = { items: seen, next_cursor: null };
    active = { running: [], resuming: [], waiting: [], next_cursor: null };
    render();
    render();
    assert.deepEqual(calls, { invalidations: [], refetches: [], resets: [], notifications: [] }, 'opening asked for something');
}
let jobs = 0;
/** A job of `kind` that ended in `state`, put first in the history as the next answer, and the page rendered with it. */
function ends(kind, state = 'succeeded', startedBy = 'admin') {
    jobs += 1;
    const job = { id: `job-${jobs}`, kind, state, started_by: startedBy, finished_at: `2026-12-19T00:00:${String(jobs % 60).padStart(2, '0')}Z` };
    history = { items: [job, ...history.items], next_cursor: null };
    render();
}

test('the loader renders the job watcher with the fakes', () => {
    clear();
    open();
    assert.equal(typeof DatasetJobs, 'function');
});

test("rule 12: each refreshing kind's end refreshes the dataset's views as today, once", () => {
    for (const kind of REFRESHING) {
        for (const state of ENDED) {
            clear();
            open();
            ends(kind, state);
            assert.deepEqual(calls.notifications, [ID], `${kind} ${state}: the samples' version`);
            assert.equal(calls.invalidations.length, 1, `${kind} ${state}: ${JSON.stringify(calls.invalidations)}`);
            assert.deepEqual([calls.refetches, calls.resets], [[], []], `${kind} ${state}`);
            const { predicate } = calls.invalidations[0];
            assert.equal(typeof predicate, 'function', `${kind} ${state}: refreshed by key, not as today`);
            for (const key of [['schema', ID, null, true], ['schema', ID, 'facet', null, 'note'], ['dataset-schema', ID], ['samples', ID], ['embeddings', ID]]) {
                assert.equal(predicate({ queryKey: key }), true, `${kind} ${state}: ${JSON.stringify(key)} not refreshed`);
            }
            for (const key of [['samples-count', ID], ['dataset-active-jobs', ID], ['dataset-job-history', ID], ['schema', 17], ['samples', 17, ID]]) {
                assert.equal(predicate({ queryKey: key }), false, `${kind} ${state}: ${JSON.stringify(key)} refreshed`);
            }
            render();
            assert.equal(calls.invalidations.length, 1, `${kind} ${state}: refreshed again on the next render`);
        }
    }
});

test("rule 12: a map re-fit's end refreshes the map and the dataset's layout ids, as today", () => {
    for (const state of ['succeeded', 'failed']) {
        clear();
        open();
        ends('map_refit', state);
        assert.deepEqual(calls.invalidations, [{ queryKey: ['embeddings', ID] }, { queryKey: ['dataset', ID] }], state);
        assert.deepEqual([calls.notifications, calls.refetches, calls.resets], [[], [], []], state);
    }
});

test('rule 10: a statistics end, by System or by a person, and the other routine ends ask for nothing', () => {
    for (const kind of ROUTINE) {
        for (const startedBy of ['System', 'admin']) {
            for (const state of ENDED) {
                clear();
                open();
                ends(kind, state, startedBy);
                ends(kind, state, startedBy);
                render();
                assert.deepEqual(calls, { invalidations: [], refetches: [], resets: [], notifications: [] }, `${kind} by ${startedBy} ${state}`);
            }
        }
    }
});
