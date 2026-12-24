// Run with: node --test tests/lasso-outline.test.cjs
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

const { goesAround, insideOutline } = require('../lib/lasso-outline.ts');

const at = (radius, degrees) => ({ x: 300 + radius * Math.cos(degrees * Math.PI / 180), y: 300 + radius * Math.sin(degrees * Math.PI / 180) });

test('a lasso that crosses itself takes everything its stroke goes around', () => {
    // A five-pointed star drawn in one stroke on the canvas. The stroke goes around the star's middle twice: counting
    // crossings (odd means inside) left the middle out, while the server took it (backend/tests/test_lasso_outline.py
    // has this star).
    const star = [0, 1, 2, 3, 4].map(i => at(200, 90 + 144 * i));
    const inside = (radius, degrees) => { const { x, y } = at(radius, degrees); return insideOutline(x, y, star); };
    assert.equal(inside(0, 0), true, 'the middle');
    for (const tip of [90, 162, 234, 306, 18]) assert.equal(inside(130, tip), true, `the tip at ${tip}`);
    for (const notch of [54, 126, 198, 270, 342]) assert.equal(inside(130, notch), false, `between the tips at ${notch}`);
    assert.equal(inside(260, 45), false, 'outside the star');
    // Drawn the other way round it takes the same.
    const reversed = [...star].reverse();
    assert.equal(insideOutline(300, 300, reversed), true);
    assert.equal(insideOutline(at(130, 54).x, at(130, 54).y, reversed), false);
});

test('a plain outline takes what is inside it, as before', () => {
    const box = [{ x: 10, y: 10 }, { x: 110, y: 10 }, { x: 110, y: 60 }, { x: 10, y: 60 }];
    assert.equal(insideOutline(50, 30, box), true);
    assert.equal(insideOutline(5, 30, box), false);
    assert.equal(insideOutline(50, 70, box), false);
    assert.equal(insideOutline(111, 30, box), false);
    // A dent: an L with the point in the cut-out corner.
    const dented = [{ x: 0, y: 0 }, { x: 100, y: 0 }, { x: 100, y: 40 }, { x: 40, y: 40 }, { x: 40, y: 100 }, { x: 0, y: 100 }];
    assert.equal(insideOutline(70, 70, dented), false);
    assert.equal(insideOutline(20, 70, dented), true);
    assert.equal(insideOutline(70, 20, dented), true);
});

test('an outline goes around something only with three different points', () => {
    const p = { x: 100, y: 100 }, q = { x: 101, y: 100 }, r = { x: 101, y: 140 };
    assert.equal(goesAround([p, q, r]), true);
    assert.equal(goesAround([p, q, r, p]), true);
    // A click, a click that slipped by a pixel and came back, and a line gone over twice.
    assert.equal(goesAround([]), false);
    assert.equal(goesAround([p]), false);
    assert.equal(goesAround([p, q]), false);
    assert.equal(goesAround([p, q, p]), false);
    assert.equal(goesAround([p, p, p]), false);
    assert.equal(goesAround([p, q, p, q, p]), false);
});
