// Run with: node --test tests/patch-map-points.test.cjs
// A patch map's points, one for each sample and tile, read from the compact form and from a JSON answer, and which
// field names are a patch scale's.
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

const { parseEmbeddingsBinary } = require('../lib/api.ts');
const { pointsFromRows, valueAt, isPatchScale } = require('../lib/scatter-points.ts');

// The server's layout (backend/routers/embeddings.py, _embeddings_binary_response): a 4-byte length, a JSON header
// padded with spaces to a 4-byte boundary, then one column after another.
function answer(header, columns) {
    let text = JSON.stringify(header);
    text += ' '.repeat((4 - (Buffer.byteLength(text) % 4)) % 4);
    const head = Buffer.from(text);
    const length = Buffer.alloc(4);
    length.writeUInt32LE(head.length);
    const bytes = Buffer.concat([length, head, ...columns.map((c) => Buffer.from(c.buffer))]);
    return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.length);
}

const SCALE = 'clip_patch_2x2';
// The answer's tiles: those that occur, by row then column (here without r0c1).
const TILES = [`${SCALE}_r0c0`, `${SCALE}_r1c0`, `${SCALE}_r1c1`];
// The same five points as each form holds them, in another order in each: their order is not promised.
const ROWS = [
    { sample_id: 7, tile: 0, x: 0.5, y: -1, x3: 1, y3: 2, z3: 3, kind: 'soy' },
    { sample_id: 7, tile: 2, x: 1.5, y: 2, x3: null, y3: null, z3: null, kind: 'corn' },
    { sample_id: 9, tile: 1, x: 2.5, y: 3, x3: 4, y3: 5, z3: 6, kind: null },
    { sample_id: 9, tile: 0, x: 3.5, y: 4, x3: -1, y3: -2, z3: -3, kind: 'corn' },
    { sample_id: 11, tile: 2, x: 4.5, y: 5, x3: 7, y3: 8, z3: 9, kind: 'soy' },
];
const json = (include3d, withKind) => [3, 0, 4, 2, 1].map((i) => {
    const { sample_id, tile, x, y, x3, y3, z3, kind } = ROWS[i];
    return {
        sample_id, x, y, field_name: TILES[tile], patch_position: TILES[tile].slice(SCALE.length + 1),
        ...(include3d ? { x3, y3, z3 } : {}), ...(withKind ? { kind } : {}),
    };
});
const told = { total: 5, sampled: false, rank_stale: false, map_state: null, layout_id: 'L1', layout3_id: 'S1' };
function compact(include3d, value) {
    const floats = (name) => new Float32Array(ROWS.map((row) => row[name] ?? NaN));
    const names = ['x', 'y', ...(include3d ? ['x3', 'y3', 'z3'] : [])];
    const header = {
        count: ROWS.length, ...told, tiles: TILES,
        fields: ['sample_id', ...names, 'tile', ...(value ? ['value'] : [])],
        ...(value ? { value: value.header } : {}),
    };
    return answer(header, [
        new Int32Array(ROWS.map((row) => row.sample_id)), ...names.map(floats),
        new Uint32Array(ROWS.map((row) => row.tile)), ...(value ? [value.column] : []),
    ]);
}

// Every point by its sample and tile, with all the form says of it.
function byTile(points, withKind) {
    assert.equal(points.fieldNames?.length, points.count, 'every point has its tile');
    const out = {};
    for (let i = 0; i < points.count; i++) {
        const { places3 } = points;
        out[`${points.ids[i]}_${points.fieldNames[i]}`] = {
            x: points.xs[i], y: points.ys[i],
            ...(places3 ? { place: [places3.xs[i], places3.ys[i], places3.zs[i]] } : {}),
            ...(withKind ? { kind: valueAt(points, i) } : {}),
        };
    }
    assert.equal(Object.keys(out).length, points.count);
    return out;
}

// Rule 16. Holds today: a JSON answer's tiles.
test('a JSON answer gives each point its tile and its place', () => {
    const points = byTile(pointsFromRows(json(true, false)), false);
    assert.equal(Object.keys(points).length, 5);
    assert.deepEqual(points[`7_${SCALE}_r0c0`], { x: 0.5, y: -1, place: [1, 2, 3] });
    assert.deepEqual(points[`7_${SCALE}_r1c1`], { x: 1.5, y: 2, place: [NaN, NaN, NaN] });
    assert.deepEqual(points[`9_${SCALE}_r1c0`], { x: 2.5, y: 3, place: [4, 5, 6] });
});

// Rules 1, 2 and 16.
test('the compact form\'s tile column gives the points a JSON answer gives', () => {
    const read = parseEmbeddingsBinary(compact(false));
    assert.equal(read.rows, undefined);
    assert.equal(read.points.places3, undefined);
    assert.deepEqual(byTile(read.points, false), byTile(pointsFromRows(json(false, false)), false));
});

// Rules 2 and 16.
test('with 3D places the tile column comes after them', () => {
    const read = parseEmbeddingsBinary(compact(true));
    assert.equal(read.layout3_id, 'S1');
    assert.deepEqual(byTile(read.points, false), byTile(pointsFromRows(json(true, false)), false));
});

// Rules 3 and 16.
test('a value column follows the tile column, as codes or as numbers', () => {
    const codes = { header: { key: 'kind', values: ['soy', 'corn', null] }, column: new Uint32Array([0, 1, 2, 1, 0]) };
    for (const include3d of [false, true]) {
        const read = parseEmbeddingsBinary(compact(include3d, codes));
        assert.deepEqual(byTile(read.points, true), byTile(pointsFromRows(json(include3d, true), ['kind']), true));
    }
    const numbers = [0.25, NaN, -3, 1e6, 7];
    const column = { header: { key: 'lux', numbers: true }, column: new Float64Array(numbers) };
    const read = parseEmbeddingsBinary(compact(true, column));
    assert.deepEqual(Array.from({ length: 5 }, (_, i) => valueAt(read.points, i)), [0.25, null, -3, 1e6, 7]);
    assert.deepEqual(read.points.fieldNames, ROWS.map((row) => TILES[row.tile]));
});

// Rule 1.
test('a field is a patch scale by the end of its name', () => {
    assert.equal(typeof isPatchScale, 'function', 'lib/scatter-points.ts exports isPatchScale');
    for (const field of ['clip_patch_4x4', 'clip_patch_2x2', 'clip_patch_1x16', 'e2e_patch_patch_2x2']) {
        assert.equal(isPatchScale(field), true, field);
    }
    for (const field of ['clip_patch_4x4_r0c0', 'my_patch_model', 'clip', 'clip_patch_4x4_old', 'clip_patch_x4', 'patch_2x2model']) {
        assert.equal(isPatchScale(field), false, field);
    }
});
