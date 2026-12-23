// Run with: node --test tests/scatter-gl.test.cjs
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

const { scatterLayers: layersOfColumns, cssColorBytes, LAYER_BACKGROUND, LAYER_HIGHLIGHT, LAYER_PATCH, LAYER_SELECTED } = require('../lib/scatter-gl.ts');

// The points are written here one object each, for reading; the function takes their columns.
const scatterLayers = (points, given) => layersOfColumns(
    Int32Array.from(points, (p) => p.sample_id),
    points.some((p) => p.field_name) ? points.map((p) => p.field_name ?? '') : undefined,
    given,
);

const marks = (given = {}) => ({ selectedIds: new Set(), selectedPatchKeys: new Set(), highlightedIds: new Set(), ...given });

test('a point is background until it is selected or ticked in the grid', () => {
    const points = [{ sample_id: 1 }, { sample_id: 2 }, { sample_id: 3 }];
    assert.deepEqual([...scatterLayers(points, marks())], [LAYER_BACKGROUND, LAYER_BACKGROUND, LAYER_BACKGROUND]);
    assert.deepEqual(
        [...scatterLayers(points, marks({ selectedIds: new Set([2]), highlightedIds: new Set([3]) }))],
        [LAYER_BACKGROUND, LAYER_SELECTED, LAYER_HIGHLIGHT],
    );
    // Ticked and selected: the selected marker alone, not a cyan disc under it.
    assert.deepEqual([...scatterLayers(points, marks({ selectedIds: new Set([2]), highlightedIds: new Set([2]) }))].slice(1, 2), [LAYER_SELECTED]);
});

test('on a patch map the selection is by patch, and a patch search result is marked whatever else it is', () => {
    const points = [
        { sample_id: 1, field_name: 'clip_patch_2x2_r0c0' },
        { sample_id: 1, field_name: 'clip_patch_2x2_r0c1' },
        { sample_id: 2, field_name: 'clip_patch_2x2_r0c0' },
    ];
    const layers = scatterLayers(points, marks({
        selectedIds: new Set([1]),
        selectedPatchKeys: new Set(['1_clip_patch_2x2_r0c1']),
        patchHighlightKeys: new Set(['1_clip_patch_2x2_r0c1', '2_clip_patch_2x2_r0c0']),
    }));
    assert.deepEqual([...layers], [LAYER_BACKGROUND, LAYER_SELECTED | LAYER_PATCH, LAYER_BACKGROUND | LAYER_PATCH]);
    // With no patch chosen, every patch of a selected sample is selected.
    assert.deepEqual([...scatterLayers(points, marks({ selectedIds: new Set([1]) }))], [LAYER_SELECTED, LAYER_SELECTED, LAYER_BACKGROUND]);
});

test('the colours the panel uses become bytes, and anything else is refused', () => {
    assert.deepEqual(cssColorBytes('#3b82f6'), [59, 130, 246]);
    assert.deepEqual(cssColorBytes('rgb(255, 128, 60)'), [255, 128, 60]);
    assert.throws(() => cssColorBytes('blue'), /Not a colour the scatter can draw: blue/);
});
