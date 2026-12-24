// Run with: node --test tests/scatter-points.test.cjs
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
    pointsFromRows, appendPoints, valuesFor, colourStats, valueColours, pointColourBytes, valueAt, sortedIds, hasId, PALETTE,
    framedPlaces3,
} = require('../lib/scatter-points.ts');
const { cssColorBytes } = require('../lib/scatter-gl.ts');

// The panel's colouring as it was while it held one object a point (components/embeddings-panel.tsx at 3.2.0):
// what the columns must give for the same points.
function before(points, colorField, isNumber) {
    const finite = (value) => {
        if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return null;
        const numeric = Number(value);
        return Number.isFinite(numeric) ? numeric : null;
    };
    const alias = colorField.replace('.', '_');
    const values = points.map((p) => p[colorField] ?? p[alias]).filter((v) => v !== undefined && v !== null);
    let stats;
    if (isNumber) {
        let min = Infinity, max = -Infinity, hasRange = false;
        for (const value of values) {
            const numeric = finite(value);
            if (numeric === null) continue;
            hasRange = true;
            if (numeric < min) min = numeric;
            if (numeric > max) max = numeric;
        }
        stats = { min: hasRange ? min : 0, max: hasRange ? max : 0, hasRange, type: 'number', uniqueValues: [] };
    } else {
        const unique = new Set();
        values.forEach((v) => {
            if (Array.isArray(v)) { if (v.length > 0) unique.add(String(v[v.length - 1])); } else unique.add(String(v));
        });
        stats = { min: 0, max: 1, hasRange: false, type: 'string', uniqueValues: Array.from(unique).sort() };
    }
    const index = new Map(stats.uniqueValues.map((v, i) => [v, i]));
    const colourOf = (val) => {
        if (val === undefined || val === null) return '#52525b';
        if (stats.type === 'string') return PALETTE[index.get(String(val)) % PALETTE.length];
        const num = finite(val);
        if (num === null || !stats.hasRange) return '#52525b';
        const range = stats.max - stats.min || 1;
        const t = Math.max(0, Math.min(1, (num - stats.min) / range));
        const r = t < 0.5 ? 255 : Math.round(255 * (1 - (t - 0.5) * 2));
        const g = t < 0.5 ? Math.round(255 * t * 2) : 255;
        return `rgb(${r}, ${g}, 60)`;
    };
    const colours = points.map((point) => {
        let val = point[colorField] ?? point[alias];
        if (Array.isArray(val)) val = val.length > 0 ? val[val.length - 1] : null;
        return colourOf(val);
    });
    return { stats, colours };
}

// What the columns give for the same question: the stats, and each point's colour both as text and as bytes.
function now(points, isNumber) {
    const stats = colourStats(points, isNumber);
    const colours = valueColours(stats);
    const bytes = pointColourBytes(points, colours.bytes);
    return {
        stats,
        colours: Array.from({ length: points.count }, (_, i) => colours.css(valueAt(points, i))),
        bytes: Array.from({ length: points.count }, (_, i) => [...bytes.subarray(i * 3, i * 3 + 3)]),
    };
}

let seed = 7;
const random = () => (seed = (seed * 1664525 + 1013904223) >>> 0) / 4294967296;
const pick = (list) => list[Math.floor(random() * list.length)];
const rows = (count, key, valueOf) => Array.from({ length: count }, (_, i) => {
    const value = valueOf(i);
    return { sample_id: 1000 + i, x: i, y: -i, ...(value === undefined ? {} : { [key]: value }) };
});

function agrees(points, rowsOfThem, field, isNumber) {
    const was = before(rowsOfThem, field, isNumber);
    const is = now(points, isNumber);
    assert.deepEqual(is.stats, was.stats);
    assert.deepEqual(is.colours, was.colours);
    assert.deepEqual(is.bytes, was.colours.map((colour) => cssColorBytes(colour)));
}

test('a field of words, lists and gaps is coloured as the objects were', () => {
    const kinds = ['soy', 'corn', 'Corn', '12', 12, true, ['a', 'b'], ['b'], [], null, undefined, 'x'.repeat(30), ...Array.from({ length: 25 }, (_, i) => `v${i}`)];
    const given = rows(400, 'kind', () => pick(kinds));
    agrees(pointsFromRows(given, ['kind']), given, 'kind', false);
});

test('a dotted field is read under its alias', () => {
    const given = rows(50, 'detections_label', () => pick(['leaf', 'stem', null]));
    agrees(pointsFromRows(given, ['detections.label', 'detections_label']), given, 'detections.label', false);
});

test('a number field with every kind of stored value is coloured as the objects were', () => {
    const kinds = ['0.5', '12', 12, -3, 0, '0', 'N/A', '', '  ', ' 7 ', 'Infinity', '0x10', true, null, undefined, '1e3', ['4']];
    const given = rows(300, 'lux', () => pick(kinds));
    agrees(pointsFromRows(given, ['lux']), given, 'lux', true);
    // No number at all: the legend has no range and every point is the colour of no value.
    const none = rows(5, 'lux', () => pick(['N/A', null, '']));
    agrees(pointsFromRows(none, ['lux']), none, 'lux', true);
    // One number: a range of nothing.
    const one = rows(4, 'lux', () => '3.5');
    agrees(pointsFromRows(one, ['lux']), one, 'lux', true);
});

test('a number column gives what the same numbers gave as text', () => {
    const numbers = Float64Array.from({ length: 200 }, () => (random() < 0.1 ? NaN : Math.round(random() * 1e6) / 1e3));
    const given = rows(200, 'lux', (i) => (Number.isNaN(numbers[i]) ? null : String(numbers[i])));
    const columns = { ...pointsFromRows(given), value: { key: 'lux', numbers } };
    agrees(columns, given, 'lux', true);
});

test('points looked up afterwards follow the others and are coloured with them', () => {
    // After a value list: a looked-up point may bring a value not met before.
    const base = rows(60, 'kind', () => pick(['soy', 'corn', null]));
    const extra = rows(5, 'kind', () => pick(['wheat', 'corn', null])).map((row, i) => ({ ...row, sample_id: 5000 + i }));
    const merged = appendPoints(pointsFromRows(base, ['kind']), pointsFromRows(extra, ['kind']));
    assert.equal(merged.count, 65);
    assert.deepEqual([...merged.ids], [...base, ...extra].map((row) => row.sample_id));
    assert.deepEqual([...merged.xs], [...base, ...extra].map((row) => row.x));
    agrees(merged, [...base, ...extra], 'kind', false);

    // After a number column: a looked-up point's value is a text, read as the panel reads a number.
    const numbers = Float64Array.from({ length: 60 }, (_, i) => i / 4);
    const numbered = { ...pointsFromRows(base), value: { key: 'lux', numbers } };
    // A list among them is coloured by its last item, held to the range, though it gives the range no number: one
    // inside the range, one far above it, and an empty one.
    const lookedUp = ['99.5', 'N/A', null, '-4', ['x', '7.5'], ['100000'], [], ['N/A']];
    const texts = rows(lookedUp.length, 'lux', (i) => lookedUp[i]).map((row, i) => ({ ...row, sample_id: 6000 + i }));
    const both = appendPoints(numbered, pointsFromRows(texts, ['lux']));
    agrees(both, [...base.map((row, i) => ({ ...row, lux: String(numbers[i]) })), ...texts], 'lux', true);

    // Nothing looked up: the same object, so nothing downstream is worked out again.
    assert.equal(appendPoints(numbered, pointsFromRows([], ['lux'])), numbered);
});

test('a patch map keeps each point\'s tile', () => {
    const given = [
        { sample_id: 1, x: 0, y: 0, field_name: 'clip_patch_2x2_r0c0', patch_position: 'r0c0' },
        { sample_id: 1, x: 1, y: 0, field_name: 'clip_patch_2x2_r0c1', patch_position: 'r0c1' },
    ];
    const points = pointsFromRows(given, ['patch_position']);
    assert.deepEqual(points.fieldNames, ['clip_patch_2x2_r0c0', 'clip_patch_2x2_r0c1']);
    agrees(points, given, 'patch_position', false);
    assert.equal(pointsFromRows([{ sample_id: 1, x: 0, y: 0 }]).fieldNames, undefined);
});

test('a sample is found among the points without a set of them', () => {
    const points = pointsFromRows([9, 3, 700000, 5, -2].map((id) => ({ sample_id: id, x: 0, y: 0 })));
    const sorted = sortedIds(points);
    assert.deepEqual([...points.ids], [9, 3, 700000, 5, -2]);  // the points keep their order
    for (const id of [9, 3, 700000, 5, -2]) assert.equal(hasId(sorted, id), true);
    for (const id of [0, 4, 6, 700001, -3]) assert.equal(hasId(sorted, id), false);
    assert.equal(hasId(sortedIds(pointsFromRows([])), 1), false);
});

test('points asked with one field are not coloured by it once another field is chosen', () => {
    const given = rows(6, 'kind', () => pick(['soy', 'corn']));
    const points = pointsFromRows(given, ['kind']);
    assert.equal(points.value.key, 'kind');
    assert.equal(valuesFor(points, ['kind', 'kind']), points);
    assert.equal(valuesFor(points, ['detections.label', 'detections_label']).value, undefined);
    assert.equal(valuesFor(points, undefined).value, undefined);
    assert.equal(valuesFor(points, ['other']).ids, points.ids);  // the same points, not a copy
    // The alias a dotted field's values come under is one of its keys.
    const aliased = { ...pointsFromRows(given), value: { key: 'detections_label', codes: new Uint32Array(6), values: ['leaf'] } };
    assert.equal(valuesFor(aliased, ['detections.label', 'detections_label']), aliased);
});

test('rows with 3D places give them as columns, and appended points keep theirs', () => {
    const asked = pointsFromRows([
        { sample_id: 1, x: 0, y: 0, x3: 1, y3: 2, z3: 3 },
        { sample_id: 2, x: 1, y: 1, x3: null, y3: null, z3: null },
    ]);
    assert.deepEqual([[...asked.places3.xs], [...asked.places3.ys], [...asked.places3.zs]], [[1, NaN], [2, NaN], [3, NaN]]);
    // Rows that were not asked with 3D places have no such columns.
    const flat = pointsFromRows([{ sample_id: 3, x: 2, y: 2 }]);
    assert.equal(flat.places3, undefined);

    // Looked-up points follow the loaded ones with their places; a side without any has none for its points.
    const both = appendPoints(asked, pointsFromRows([{ sample_id: 4, x: 3, y: 3, x3: 7, y3: 8, z3: 9 }]));
    assert.deepEqual([...both.places3.xs], [1, NaN, 7]);
    assert.deepEqual([...both.places3.zs], [3, NaN, 9]);
    const mixed = appendPoints(asked, flat);
    assert.deepEqual([[...mixed.ids], [...mixed.places3.ys]], [[1, 2, 3], [2, NaN, NaN]]);
    assert.equal(appendPoints(flat, flat).places3, undefined);
    // Dropping another field's values keeps the places.
    assert.deepEqual([...valuesFor({ ...asked, value: { key: 'crop', codes: new Uint32Array(2), values: ['corn'] } }, ['lux']).places3.xs], [1, NaN]);
});

test('3D places are set into one frame: the longest axis from -0.5 to 0.5, the others to the same scale', () => {
    const base = pointsFromRows([
        { sample_id: 1, x: 0, y: 0, x3: 0, y3: 10, z3: -1 },
        { sample_id: 2, x: 0, y: 0, x3: 8, y3: 12, z3: 1 },
        { sample_id: 3, x: 0, y: 0, x3: null, y3: null, z3: null },
    ]);
    // A looked-up point outside the loaded points' extent is set by the same frame, and may lie outside it.
    const all = appendPoints(base, pointsFromRows([{ sample_id: 4, x: 0, y: 0, x3: 12, y3: 11, z3: 0 }]));
    const framed = framedPlaces3(all, base);
    // x spans 8 (the longest), y 2, z 2: one scale, each axis about its own middle.
    assert.deepEqual([...framed.xs], [-0.5, 0.5, NaN, 1]);
    assert.deepEqual([...framed.ys], [-0.125, 0.125, NaN, 0]);
    assert.deepEqual([...framed.zs], [-0.125, 0.125, NaN, 0]);
    assert.equal(framed.missing, 1);
    // The frame itself, for what must go from a stored place to the drawing (a lasso's cut): framed = (stored - middle) * scale.
    assert.deepEqual([[...framed.middle], framed.scale], [[4, 11, 0], 1 / 8]);
    // How far the farthest loaded point is from the middle: here the two ends of the long axis.
    assert.ok(Math.abs(framed.reach - Math.hypot(0.5, 0.125, 0.125)) < 1e-6);
    // Points that came without 3D places: nothing to frame.
    assert.equal(framedPlaces3(pointsFromRows([{ sample_id: 1, x: 0, y: 0 }]), base), null);
    // No point has a place, or every place is the same one: in the middle, not divided by nothing.
    const none = pointsFromRows([{ sample_id: 1, x: 0, y: 0, x3: null, y3: null, z3: null }]);
    assert.deepEqual([[...framedPlaces3(none, none).xs], framedPlaces3(none, none).missing, framedPlaces3(none, none).reach], [[NaN], 1, 0]);
    const one = pointsFromRows([{ sample_id: 1, x: 0, y: 0, x3: 5, y3: 5, z3: 5 }]);
    assert.deepEqual([...framedPlaces3(one, one).xs, ...framedPlaces3(one, one).ys], [0, 0]);
});
