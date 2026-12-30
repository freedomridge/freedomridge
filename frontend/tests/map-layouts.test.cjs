// Run with: node --test tests/map-layouts.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
// The pure words of the layouts setting (map_dims): what a choice does, what a next fit removes, a flat map's label,
// and the embeddings panel's table of fitting words. The numbers are the rules of the panel's contract (rule 22).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { test } = require('node:test');
const ts = require('typescript');

require.extensions['.ts'] = (module, filename) => {
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
        fileName: filename,
    }).outputText;
    module._compile(source, filename);
};

const { choiceSentence, willRemoveWords, flatViewLabel, fitCell, missing3Title, has2dLassoOn, openingView } = require('../lib/map-layouts.ts');

const ID = 12;
const F = 'clip';
const state = (mapDims, flat = false, outside = false) => ({ mapDims, flat, outside });
const has = (text, ...wanted) => {
    for (const words of wanted) {
        if (words instanceof RegExp) assert.match(text, words);
        else assert.ok(text.includes(words), `"${words}" in: ${text}`);
    }
};
const lacks = (text, ...unwanted) => {
    for (const words of unwanted) assert.ok(!text.includes(words), `no "${words}" in: ${text}`);
};
const sdk = cell => cell.sdk.join('\n');

test('rule 2: each choice says what it does at a next fit', () => {
    has(choiceSentence('2d'), 'next fit', '2D layout', 'removes', '3D layout');
    has(choiceSentence('3d'), 'next fit', '3D layout', 'widest side', 'replaced');
    has(choiceSentence('both'), 'next fit', 'both', 'two fits', 'twice as long');
});

test('rule 4: each map a next fit removes a layout of is named, and nothing has been removed yet', () => {
    assert.equal(willRemoveWords(null), null);
    assert.equal(willRemoveWords(undefined), null);
    assert.equal(willRemoveWords({ '2d': [], '3d': [] }), null);
    const three = willRemoveWords({ '2d': [], '3d': ['clip', 'dino'] });
    assert.equal(three.maps.length, 2);
    has(three.maps[0], 'clip', /next fit/i, 'removes', '3D layout');
    has(three.maps[1], 'dino', /next fit/i, 'removes', '3D layout');
    has(three.note, /nothing has been removed/i);
    const two = willRemoveWords({ '2d': ['clip'], '3d': [] });
    assert.equal(two.maps.length, 1);
    has(two.maps[0], 'clip', /next fit/i, 'removes', '2D layout');
});

test('rule 10: a flat map is labelled, and a map that is not flat is not', () => {
    for (const dims of ['2d', '3d', 'both']) {
        assert.equal(flatViewLabel(dims, false), null);
        const label = flatViewLabel(dims, true);
        assert.equal(label.text, '2D view of the 3D layout');
        has(label.title, 'widest side', /lasso/i);
        if (dims === '3d') lacks(label.title, 'next fit');
        else has(label.title, 'next fit', '2D layout of its own');
    }
});

test('rule 11: a field with no map', () => {
    const both = fitCell('no-map', state('both'), ID, F);
    has(both.button, '2D, then 3D');
    assert.deepEqual(both.requests, [2, 3]);
    const two = fitCell('no-map', state('2d'), ID, F);
    assert.equal(two.button, 'Run UMAP reduction');
    assert.deepEqual(two.requests, [null]);
    const three = fitCell('no-map', state('3d'), ID, F);
    has(three.button, 'in 3D');
    assert.deepEqual(three.requests, [null]);
    for (const cell of [both, two, three]) {
        has(sdk(cell), `compute_visualization(field_name="${F}")`);
        lacks(sdk(cell), 'dims=');
        assert.equal(cell.allow3d, false);
    }
});

test('rule 11: the 3D view of a map with no 3D layout', () => {
    const both = fitCell('no-layout', state('both'), ID, F);
    assert.equal(both.button, 'Make 3D layout');
    assert.deepEqual(both.requests, [3]);
    has(both.sentence, 'Making it leaves the 2D map as it is');
    has(sdk(both), `compute_visualization(field_name="${F}", dims=3)`);
    const two = fitCell('no-layout', state('2d'), ID, F);
    assert.equal(two.button, null);
    assert.equal(two.allow3d, true);
    has(two.sentence, 'maps are 2D only');
    assert.equal(two.sdk.length, 2);
    has(two.sdk[0], `client.update_dataset(${ID}, map_dims="both")`);
    has(two.sdk[1], `compute_visualization(field_name="${F}", dims=3)`);
    const three = fitCell('no-layout', state('3d'), ID, F);
    assert.equal(three.button, 'Fit this map in 3D');
    assert.deepEqual(three.requests, [null]);
    has(three.sentence, 'replaced by the view of its 3D layout');
    has(sdk(three), `compute_visualization(field_name="${F}")`);
    lacks(sdk(three), 'dims=3');
});

test('rule 11: the 3D view of a map with a 3D layout that no point shown has a place in', () => {
    const both = fitCell('none-placed', state('both'), ID, F);
    assert.equal(both.button, 'Make the 3D layout again');
    assert.deepEqual(both.requests, [3]);
    has(both.sentence, 'The 2D map stays as it is');
    const flat = fitCell('none-placed', state('both', true), ID, F);
    assert.equal(flat.button, 'Make the 3D layout again');
    assert.deepEqual(flat.requests, [3]);
    has(flat.sentence, 'seen from one side', 'follows it');
    lacks(flat.sentence, 'The 2D map stays');
    for (const cell of [both, flat]) has(sdk(cell), `compute_visualization(field_name="${F}", dims=3)`);
    const two = fitCell('none-placed', state('2d'), ID, F);
    assert.equal(two.button, null);
    assert.equal(two.allow3d, true);
    has(two.sentence, 'maps are 2D only', /removed at (its|the map.s) next fit/);
    has(two.sdk[0], `client.update_dataset(${ID}, map_dims="both")`);
    has(two.sdk[1], 'dims=3');
    const three = fitCell('none-placed', state('3d'), ID, F);
    assert.equal(three.button, 'Fit this map in 3D');
    assert.deepEqual(three.requests, [null]);
    has(three.sentence, 'widest side');
    has(sdk(three), `compute_visualization(field_name="${F}")`);
    lacks(sdk(three), 'dims=3');
});

test('rule 11: the title of "N not in the 3D layout"', () => {
    has(missing3Title(state('both'), ID, F), 'They are on the 2D map', `compute_visualization(field_name="${F}", dims=3)`);
    const flat = missing3Title(state('both', true), ID, F);
    has(flat, /placed at the map.s next fit/);
    lacks(flat, 'They are on the 2D map');
    const two = missing3Title(state('2d'), ID, F);
    has(two, 'on the 2D map', /removed at the map.s next fit/);
    lacks(two, 'dims=3');
    const three = missing3Title(state('3d'), ID, F);
    has(three, /fitting the map again places them/i, `compute_visualization(field_name="${F}")`);
    lacks(three, 'dims=3');
});

test('rule 21: a patch map and a mirror\'s map are as before under every value', () => {
    for (const mapDims of ['2d', '3d', 'both']) {
        const outside = state(mapDims, false, true);
        const noMap = fitCell('no-map', outside, ID, F);
        assert.equal(noMap.button, 'Run UMAP reduction');
        assert.deepEqual(noMap.requests, [null]);
        const noLayout = fitCell('no-layout', outside, ID, F);
        assert.equal(noLayout.button, 'Make 3D layout');
        assert.deepEqual(noLayout.requests, [3]);
        assert.equal(noLayout.allow3d, false);
        has(noLayout.sentence, 'Making it leaves the 2D map as it is');
        has(sdk(noLayout), `compute_visualization(field_name="${F}", dims=3)`);
        const again = fitCell('none-placed', outside, ID, F);
        assert.equal(again.button, 'Make the 3D layout again');
        has(again.sentence, 'The 2D map stays as it is');
        has(missing3Title(outside, ID, F), 'They are on the 2D map', 'dims=3');
    }
});

test('rule 14: a flat map opens in 3D, unless the filter holds a 2D lasso on it', () => {
    assert.equal(openingView(true, false), '3d');
    assert.equal(openingView(true, true), '2d');
    assert.equal(openingView(false, false), '2d');
    assert.equal(openingView(false, true), '2d');
    const lasso = { field: 'clip', operator: 'embedding_polygon', value: [[0, 0], [1, 0], [1, 1]] };
    assert.equal(has2dLassoOn(null, 'clip'), false);
    assert.equal(has2dLassoOn(undefined, 'clip'), false);
    assert.equal(has2dLassoOn({ logic: 'AND', filters: [] }, 'clip'), false);
    assert.equal(has2dLassoOn({ logic: 'AND', filters: [{ field: 'farm', operator: '=', value: 'a' }, lasso] }, 'clip'), true);
    assert.equal(has2dLassoOn(lasso, 'clip'), true);
    // One inside another group, and one that takes its points out, are outlines in the 2D view too.
    assert.equal(has2dLassoOn({ logic: 'AND', filters: [{ logic: 'OR', filters: [lasso] }] }, 'clip'), true);
    assert.equal(has2dLassoOn({ logic: 'AND', filters: [{ ...lasso, operator: 'embedding_polygon_exclude' }] }, 'clip'), true);
    // A lasso on another field's map is no reason.
    assert.equal(has2dLassoOn({ logic: 'AND', filters: [lasso] }, 'dino'), false);
});
