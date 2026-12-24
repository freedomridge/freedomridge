// Run with: node --test tests/stale-lasso.test.cjs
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

const {
    lassoIsStale, staleLasso, lassoKey, lassoFilter, lassoCount, lassoWarning, STALE_LASSO_WARNING, NO_3D_LAYOUT_WARNING,
} = require('../lib/stale-lasso.ts');

const POLYGON = [[0, 0], [1, 0], [1, 1]];
const lasso = (layoutId, extra = {}) => ({
    field: 'clip', operator: 'embedding_polygon', value: POLYGON, ...(layoutId === undefined ? {} : { layout_id: layoutId }), ...extra,
});

test('a lasso is stale once its map has a layout it was not drawn on', () => {
    // id vs id
    assert.equal(lassoIsStale('a', 'a'), false);
    assert.equal(lassoIsStale('a', 'b'), true);
    // none vs none: a lasso saved before the upgrade, on a map not laid out again since
    assert.equal(lassoIsStale(undefined, undefined), false);
    assert.equal(lassoIsStale(null, null), false);
    assert.equal(lassoIsStale(undefined, null), false);
    // none vs id: the map was laid out again after the upgrade
    assert.equal(lassoIsStale(undefined, 'b'), true);
    assert.equal(lassoIsStale(null, 'b'), true);
    // id vs none: can't be told (a mirror that hasn't taken its primary's id yet)
    assert.equal(lassoIsStale('a', null), false);
    assert.equal(lassoIsStale('a', undefined), false);
});

test('a chip finds its stale lasso, nested or excluded, and nothing before the dataset answers', () => {
    const layouts = { clip: 'now', clip_patch_4x4: 'patch-now' };
    assert.equal(staleLasso(lasso('now'), layouts), null);
    assert.deepEqual(staleLasso(lasso('before'), layouts), lasso('before'));
    assert.deepEqual(staleLasso(lasso(undefined), layouts), lasso(undefined));
    assert.ok(staleLasso(lasso('before', { operator: 'embedding_polygon_exclude' }), layouts));
    assert.equal(staleLasso(lasso('before', { field: 'dino' }), layouts), null);  // a map with no id
    assert.ok(staleLasso(lasso('patch-before', { field: 'clip_patch_4x4' }), layouts));
    // Nested in a group, or in a cross-grain wrapper's value.
    assert.ok(staleLasso({ logic: 'AND', filters: [{ field: 'n', operator: '>', value: 1 }, lasso('before')] }, layouts));
    assert.ok(staleLasso({ field: '_cgself', operator: 'cg_self', value: { logic: 'AND', filters: [lasso('before')] } }, layouts));
    // Not a lasso, or the dataset's layouts not loaded yet.
    assert.equal(staleLasso({ field: 'n', operator: '>', value: 1, layout_id: 'x' }, layouts), null);
    assert.equal(staleLasso(lasso('before'), undefined), null);
    assert.equal(staleLasso(undefined, layouts), null);
});

test('one lasso is announced once, included or excluded, and each dataset on its own', () => {
    assert.equal(lassoKey(1, lasso('a')), lassoKey(1, lasso('a', { operator: 'embedding_polygon_exclude' })));
    assert.notEqual(lassoKey(1, lasso('a')), lassoKey(1, lasso('b')));
    assert.notEqual(lassoKey(1, lasso('a')), lassoKey(2, lasso('a')));
    assert.notEqual(lassoKey(1, lasso('a')), lassoKey(1, lasso('a', { value: [[0, 0], [2, 0], [2, 2]] })));
    assert.equal(lassoKey(1, lasso(undefined)), lassoKey(1, lasso(null)));
    assert.match(STALE_LASSO_WARNING, /laid out again after this selection was drawn/);
});

test('a new lasso records its layout and, until 2.12, the map model beside it', () => {
    // A follower on 2.10 or earlier refuses a relayed search holding a whole-image lasso without model_id on a
    // re-fitted map.
    assert.deepEqual(lassoFilter({ field: 'clip', polygon: POLYGON, layoutId: 'now', modelId: 'model' }), {
        field: 'clip', operator: 'embedding_polygon', value: POLYGON, layout_id: 'now', model_id: 'model',
    });
    // Drawn on a map with neither (not laid out again since the upgrade, never re-fitted): both null, and not stale.
    const plain = lassoFilter({ field: 'clip', polygon: POLYGON });
    assert.equal(plain.layout_id, null);
    assert.equal(plain.model_id, null);
    assert.equal(staleLasso(plain, {}), null);
});

test('a region of the 3D layout records that layout, and is stale once it was made again', () => {
    const cuts = [{ matrix: Array.from({ length: 16 }, (_, i) => i), polygon: [[0, 0], [1, 0], [1, 1]] }];
    const region = lassoFilter({ field: 'clip', polygon: [], cuts, layout3Id: 'S1', layoutId: 'L1' });
    // The lassos drawn on the 3D view, each with its view, and the 3D layout's id: nothing of the 2D map.
    assert.deepEqual(region, { field: 'clip', operator: 'embedding_region_3d', value: cuts, layout3_id: 'S1' });
    assert.equal(lassoCount(region), 1);
    assert.equal(lassoCount({ ...region, value: [...cuts, ...cuts, ...cuts] }), 3);

    // Stale by the map's 3D layout (the dataset's map_layouts3), wherever it sits in the filter. The two layouts
    // are made apart: a new 2D layout leaves a region as it was drawn, and a new 3D layout a lasso.
    assert.equal(staleLasso(region, { clip: 'L2' }, { clip: 'S1' }), null);
    assert.equal(staleLasso(region, { clip: 'L1' }, { clip: 'S2' }), region);
    assert.equal(staleLasso({ logic: 'NOT', filters: [region] }, {}, { clip: 'S2' }), region);
    assert.equal(staleLasso(lasso('L1'), { clip: 'L1' }, { clip: 'S2' }), null);
    // A dataset answer from a server without 3D ids, or not loaded yet: nothing to tell.
    assert.equal(staleLasso(region, { clip: 'L1' }, undefined), null);
    assert.equal(staleLasso(region, { clip: 'L1' }, null), null);
    // Announced once: by its field, the layout it was drawn on and its cuts.
    assert.equal(lassoKey(1, region), lassoKey(1, { ...region }));
    assert.notEqual(lassoKey(1, region), lassoKey(1, { ...region, layout3_id: 'S2' }));
    assert.notEqual(lassoKey(1, region), lassoKey(1, lasso('L1')));
});

test('a region on a map with no 3D layout warns that it selects nothing, in words of its own', () => {
    // Not the 2D rule's "can't be told": the dataset names every map that has a 3D layout, so a map it leaves out has
    // none, no point of it has a 3D place, and the region selects no samples whatever it records. A mirror's map is
    // one (it does not carry its primary's 3D layout), and a map whose field was deleted as a whole.
    const cuts = [{ matrix: Array.from({ length: 16 }, (_, i) => i), polygon: [[0, 0], [1, 0], [1, 1]] }];
    const region = lassoFilter({ field: 'clip', polygon: [], cuts, layout3Id: 'S1' });
    const unrecorded = { ...region, layout3_id: null };
    for (const held of [region, unrecorded]) {
        assert.equal(staleLasso(held, { clip: 'L1' }, {}), held);
        assert.equal(staleLasso(held, {}, { dino: 'S9' }), held);
        assert.equal(staleLasso({ logic: 'NOT', filters: [held] }, {}, {}), held);
    }
    // A lasso of the 2D map is not concerned: a map without a 2D id is still on the layout the lasso was drawn on.
    const flat = lassoFilter({ field: 'clip', polygon: [[0, 0], [1, 0], [1, 1]], layoutId: 'L1' });
    assert.equal(staleLasso(flat, {}, {}), null);

    // The words say which it is: there is nothing to redraw the region on until the map has a 3D layout.
    assert.equal(lassoWarning(region, {}), NO_3D_LAYOUT_WARNING);
    assert.match(NO_3D_LAYOUT_WARNING, /^This map has no 3D layout here, so this selection takes no samples\./);
    assert.doesNotMatch(NO_3D_LAYOUT_WARNING, /laid out again|Redraw/);
    assert.equal(lassoWarning(region, { clip: 'S2' }), STALE_LASSO_WARNING);
    assert.equal(lassoWarning(flat, {}), STALE_LASSO_WARNING);
    // From a saved view the viewer may update: the same way out, then the view saved.
    assert.match(lassoWarning(region, {}, true), /once the map has one, then use Update this view to save it\.$/);
    assert.match(lassoWarning(flat, {}, true), /Redraw it or remove it, then use Update this view to save it\.$/);
});

test('a region with no cut is no 3D region: the lasso of the 2D map is made as before', () => {
    const flat = lassoFilter({ field: 'clip', polygon: POLYGON, layoutId: 'L1', modelId: null, cuts: [] });
    assert.equal(flat.operator, 'embedding_polygon');
    assert.equal(lassoCount(flat), 1);
});
