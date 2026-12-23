// Run with: node --test tests/scatter-binary.test.cjs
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

// lib/api.ts imports nothing at run time, so it loads here as it is.
const { parseEmbeddingsBinary } = require('../lib/api.ts');
const { valueAt } = require('../lib/scatter-points.ts');

// The server's layout (backend/routers/embeddings.py, _embeddings_binary_response): a 4-byte length, a JSON header
// padded with spaces to a 4-byte boundary, then one column after another.
function answer(header, ids, xs, ys, codes, numbers) {
    let text = JSON.stringify(header);
    text += ' '.repeat((4 - (Buffer.byteLength(text) % 4)) % 4);
    const head = Buffer.from(text);
    const length = Buffer.alloc(4);
    length.writeUInt32LE(head.length);
    const columns = [
        new Int32Array(ids), new Float32Array(xs), new Float32Array(ys),
        ...(codes ? [new Uint32Array(codes)] : []), ...(numbers ? [new Float64Array(numbers)] : []),
    ];
    const bytes = Buffer.concat([length, head, ...columns.map((c) => Buffer.from(c.buffer))]);
    return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.length);
}

const told = { total: 9, sampled: true, rank_stale: false, map_state: null, layout_id: 'L1' };

test('the plain answer gives each point its id and place', () => {
    const read = parseEmbeddingsBinary(answer({ count: 2, ...told, fields: ['sample_id', 'x', 'y'] }, [7, 9], [0.5, 1.5], [-1, 2]));
    assert.equal(read.points.count, 2);
    assert.deepEqual([[...read.points.ids], [...read.points.xs], [...read.points.ys]], [[7, 9], [0.5, 1.5], [-1, 2]]);
    assert.equal(read.points.value, undefined);
    assert.equal(read.rows, undefined);
    assert.deepEqual(
        { total: read.total, sampled: read.sampled, rank_stale: read.rank_stale, map_state: read.map_state, layout_id: read.layout_id },
        told,
    );
});

test('with a value column each point has its value, and the columns say under which key the JSON answer has it', () => {
    const header = {
        count: 5, ...told, fields: ['sample_id', 'x', 'y', 'value'],
        value: { key: 'detections_label', values: ['leaf', null, ['a', 'b'], '1.5'] },
    };
    const read = parseEmbeddingsBinary(answer(header, [1, 2, 3, 4, 5], [0, 1, 2, 3, 4], [0, 0, 0, 0, 0], [0, 1, 2, 0, 3]));
    assert.equal(read.points.value.key, 'detections_label');
    assert.deepEqual(Array.from({ length: 5 }, (_, i) => valueAt(read.points, i)), ['leaf', null, ['a', 'b'], 'leaf', '1.5']);
    assert.deepEqual([...read.points.ids], [1, 2, 3, 4, 5]);
    assert.equal(read.points.xs[4], 4);
});

test('a number column gives each point its number, and nothing where it has none', () => {
    // An odd count: the float64 column then starts 4 bytes off an 8-byte boundary, where no Float64Array can look.
    for (const count of [3, 4]) {
        const numbers = [0.1, NaN, -325, 1e21].slice(0, count);
        const header = { count, ...told, fields: ['sample_id', 'x', 'y', 'value'], value: { key: 'lux', numbers: true } };
        const ids = [1, 2, 3, 4].slice(0, count);
        const read = parseEmbeddingsBinary(answer(header, ids, ids, ids, null, numbers));
        assert.equal(read.points.value.key, 'lux');
        assert.deepEqual(Array.from({ length: count }, (_, i) => valueAt(read.points, i)), [0.1, null, -325, 1e21].slice(0, count));
        assert.deepEqual([...read.points.ids], ids);
    }
});
