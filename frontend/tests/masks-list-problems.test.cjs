// Run with: node --test tests/masks-list-problems.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
// Which masks of a list can be drawn (contract g13, rules 1.7, 9.4 and 9.7), the one function the sample view and the
// grid share, and the address each file is asked for under.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

require.extensions['.ts'] = (module, filename) => {
    const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, esModuleInterop: true },
        fileName: filename,
    }).outputText;
    module._compile(source, filename);
};
// The '@/' alias of the TS sources, for the Node loader.
const Module = require('node:module');
const resolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
    if (request.startsWith('@/')) request = path.join(__dirname, '..', request.slice(2));
    return resolve.call(this, request, ...rest);
};

const { maskProblems, maskFiles, maskElementUrl, maskPixelValue, maskIdText } = require('../lib/masks-list.ts');

test('each mask that cannot be drawn is named with why', () => {
    const list = [
        { maskPath: '/a.png', label: 'a', id: 'a' },
        { maskPath: '/b.png', label: 'b' },  // no id
        { maskPath: '/c.png', label: 'c', id: 7 },
        { maskPath: '/d.png', label: 'd', id: '7' },  // "7" as the page names 7: two of them
        { maskPath: '/e.png', label: 'e', id: 2 ** 53 + 2 },  // a number the page cannot hold exactly
        { maskPath: '/f.png', label: 'f', id: 7.5 },
        { maskPath: '/g.png', label: 'g', id: true },
        { maskPath: '/h.png', label: 'h', id: null },
        { maskPath: '/i.png', label: 'i', id: { x: 1 } },
        { maskPath: '/j.png', label: 'j', id: 'j', pixel_value: '3' },
        { maskPath: '/k.png', label: 'k', id: 'k', pixel_value: 0 },
        { maskPath: '/l.png', label: 'l', id: 'l', pixel_value: 256 },
        { maskPath: '/m.png', label: 'm', id: 'm', pixel_value: 2.5 },
        { maskPath: '/n.png', label: 'n', id: 'n', pixel_value: null },
        { label: 'o', id: 'o' },
        'p',
        { maskPath: '/q.png', id: '07' },  // no label: drawn, outside the promises
    ];
    assert.deepEqual(maskProblems(list), [
        null, 'no-id', 'duplicate-id', 'duplicate-id', 'inexact-id', 'bad-id', 'bad-id', 'bad-id', 'bad-id',
        'bad-pixel-value', 'bad-pixel-value', 'bad-pixel-value', 'bad-pixel-value', null, 'no-picture', 'no-picture', null,
    ]);
    assert.deepEqual([3, 3.0, 255, 1].map(v => maskPixelValue({ pixel_value: v })), [3, 3, 255, 1]);
    assert.equal(maskPixelValue({}), null);
    assert.deepEqual([7, '07', 7.5, 2 ** 53].map(maskIdText), ['7', '07', null, null]);
});

test('a box without a mask is no mask, and its id still counts for duplicates', () => {
    const boxes = [
        { label: 'car', bbox: [0, 0, 1, 1], id: 'x' },
        { label: 'car', bbox: [0, 0, 1, 1], id: 'x', maskPath: '/x.png' },
        { label: 'car', bbox: [0, 0, 1, 1], id: 'y', maskPath: '/y.png' },
    ];
    assert.deepEqual(maskProblems(boxes, true), [null, 'duplicate-id', null]);
    assert.deepEqual(maskFiles(boxes, maskProblems(boxes, true)), [{ path: '/y.png', address: 'y', elements: [2] }]);
});

test('a shared file is asked for once, under the first element that names it and can be drawn', () => {
    const list = [
        { maskPath: '/packed.png', label: 'a', pixel_value: 1 },  // no id: cannot be drawn
        { maskPath: '/own.png', label: 'b', id: 4 },
        { maskPath: '/packed.png', label: 'c', id: 'c', pixel_value: 2 },
        { maskPath: '/packed.png', label: 'd', id: 'd', pixel_value: 3 },
    ];
    assert.deepEqual(maskFiles(list, maskProblems(list)), [
        { path: '/own.png', address: '4', elements: [1] },
        { path: '/packed.png', address: 'c', elements: [2, 3] },
    ]);
    assert.equal(maskElementUrl(5, 'masks', 'c'), '/api/samples/5/media?field=masks.maskPath&element=c');
    assert.equal(maskElementUrl(5, 'masks', 'a b&c', 9), '/api/samples/5/media?version_id=9&field=masks.maskPath&element=a+b%26c');
});
