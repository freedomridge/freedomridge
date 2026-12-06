// Run with: node --test tests/mask-order.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- Uses the Node CommonJS loader to transpile local TS. */
// Rule 4.4's step with rule 4.3's order (contract g13, 9.14), with no page: every order of arrival gives the same
// picture, no pixel ever changes back, and a pixel two masks of the same count claim waits until both shares are known.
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

const { MaskTops } = require('../lib/mask-order.ts');

const W = 8;
const H = 6;

/** A mask on the W x H grid from a picture of rows ('#' inside), with its count and share. */
function mask(rows, count, share) {
    const pixels = [];
    rows.forEach((row, y) => [...row].forEach((c, x) => { if (c === '#') pixels.push([x, y]); }));
    const xs = pixels.map(p => p[0]), ys = pixels.map(p => p[1]);
    const box = { x0: Math.min(...xs), y0: Math.min(...ys), x1: Math.max(...xs), y1: Math.max(...ys) };
    const width = box.x1 - box.x0 + 1;
    const inside = new Uint8Array(width * (box.y1 - box.y0 + 1));
    for (const [x, y] of pixels) inside[(y - box.y0) * width + (x - box.x0)] = 1;
    return { box, inside, count, share, pixels: new Set(pixels.map(([x, y]) => y * W + x)) };
}

// 0: a whole; 1: its part; 2 and 3: the same count and different shares; 4: the same count and share as 3 (the later
// in the list on top); 5: a count of 0 (too small for the grid), on top of everything where it has a pixel.
const MASKS = [
    mask(['########', '########', '########', '########', '........', '........'], 32, 0.5),
    mask(['........', '.####...', '.####...', '........', '........', '........'], 8, 0.2),
    mask(['........', '........', '...####.', '...####.', '...####.', '........'], 12, 0.25),
    mask(['........', '........', '.....###', '.....###', '.....###', '.....###'], 12, 0.3),
    mask(['........', '........', '......##', '......##', '......##', '......##'], 12, 0.3),
    mask(['........', '..#.....', '........', '........', '........', '........'], 0, 0.001),
];

/** Rule 4.3's order with every share known: does mask a come before (lie on) mask b? */
function before(a, b, masks = MASKS) {
    if (masks[a].count !== masks[b].count) return masks[a].count < masks[b].count;
    if (masks[a].share !== masks[b].share) return masks[a].share < masks[b].share;
    return a > b;
}

/** What each pixel must end with: the mask that comes first among those inside and not hidden. */
function expected(hidden = new Set()) {
    const top = new Array(W * H).fill(0);
    for (let pixel = 0; pixel < W * H; pixel++) {
        let best = -1;
        MASKS.forEach((m, i) => {
            if (hidden.has(i) || !m.pixels.has(pixel)) return;
            if (best < 0 || before(i, best)) best = i;
        });
        top[pixel] = best + 1;
    }
    return top;
}

function* permutations(items) {
    if (items.length <= 1) {
        yield items;
        return;
    }
    for (let i = 0; i < items.length; i++) {
        for (const rest of permutations([...items.slice(0, i), ...items.slice(i + 1)])) yield [items[i], ...rest];
    }
}

/** Runs the events, checking after each that every pixel that changed went to a mask coming before the one it had
 * (so never back, and never one painted first and corrected after). */
function run(events) {
    const tops = new MaskTops(W, H, MASKS.length);
    let last = Array.from(tops.top);
    for (const [kind, index] of events) {
        const m = MASKS[index];
        if (kind === 'arrive') tops.arrive(index, m.count, m.box, m.inside, m.sharedAtArrival ? m.share : undefined);
        else tops.giveShare(index, m.share);
        const now = Array.from(tops.top);
        now.forEach((value, pixel) => {
            if (value === last[pixel]) return;
            assert.ok(last[pixel] === 0 || before(value - 1, last[pixel] - 1),
                `pixel ${pixel} went from mask ${last[pixel] - 1} to ${value - 1} after ${kind} ${index}`);
        });
        last = now;
    }
    return { tops, top: last };
}

test('masks that arrive with their shares give the same picture in every order of arrival', () => {
    const want = expected();
    let orders = 0;
    for (const order of permutations(MASKS.map((_, i) => i))) {
        for (const m of MASKS) m.sharedAtArrival = true;
        const { tops, top } = run(order.map(index => ['arrive', index]));
        assert.deepEqual(top, want, `order ${order}`);
        assert.equal(tops.waits, false);
        orders++;
    }
    assert.equal(orders, 720);
    // The part lies on its whole, the count of 0 on top, and of the two with one count and share the later.
    assert.equal(want[1 * W + 1], 2);
    assert.equal(want[1 * W + 2], 6);
    assert.equal(want[5 * W + 7], 5);
    assert.equal(want[3 * W + 4], 3);
});

test('a pixel two masks of the same count claim waits until both shares are given, in every order of events', () => {
    // Masks 2, 3 and 4 (one count) arrive without their shares, which come later, in every order that gives a share
    // after its mask's arrival: 6! / 2^3 = 90 orders.
    const tied = [2, 3, 4];
    const events = tied.flatMap(index => [['arrive', index], ['share', index]]);
    const want = expected(new Set([0, 1, 5]));
    let orders = 0;
    for (const order of permutations(events.map((_, i) => i))) {
        const sequence = order.map(i => events[i]);
        const valid = tied.every(index => sequence.findIndex(e => e[0] === 'arrive' && e[1] === index)
            < sequence.findIndex(e => e[0] === 'share' && e[1] === index));
        if (!valid) continue;
        const key = sequence.map(e => e.join()).join(' ');
        for (const m of MASKS) m.sharedAtArrival = false;
        const { tops, top } = run(sequence);
        assert.deepEqual(top, want, key);
        assert.equal(tops.waits, false, key);
        orders++;
    }
    assert.equal(orders, 90);
});

test('the pixel shared by two tied masks keeps the first one until both shares are known', () => {
    for (const m of MASKS) m.sharedAtArrival = false;
    const shared = 3 * W + 5;  // inside masks 2 and 3
    for (const [first, second, shareFirst] of [[2, 3, 3], [3, 2, 2], [2, 3, 2], [3, 2, 3]]) {
        const tops = new MaskTops(W, H, MASKS.length);
        tops.arrive(first, MASKS[first].count, MASKS[first].box, MASKS[first].inside);
        tops.arrive(second, MASKS[second].count, MASKS[second].box, MASKS[second].inside);
        assert.equal(tops.topAt(shared), first, 'the later of two tied masks takes nothing while it waits');
        assert.equal(tops.waits, true);
        tops.giveShare(shareFirst, MASKS[shareFirst].share);
        assert.equal(tops.topAt(shared), first, 'one share is not enough: it still waits');
        const other = shareFirst === first ? second : first;
        tops.giveShare(other, MASKS[other].share);
        assert.equal(tops.topAt(shared), 2, 'mask 2 has the smaller share');
        assert.equal(tops.waits, false);
    }
});

test('hiding a mask gives its pixels to the next one there, reading again only the masks whose boxes meet', () => {
    for (const m of MASKS) m.sharedAtArrival = true;
    const { tops } = run(MASKS.map((_, i) => ['arrive', i]));
    const reread = [];
    const hide = index => {
        const meeting = tops.meeting(index);
        tops.hide(index);
        for (const other of meeting) {
            reread.push(other);
            const m = MASKS[other];
            tops.arrive(other, m.count, m.box, m.inside, m.share);
        }
        return meeting;
    };
    assert.deepEqual(hide(1), [0, 2, 5]);  // the boxes that meet the part's; never masks 3 and 4, off to the side
    assert.deepEqual(Array.from(tops.top), expected(new Set([1])));
    assert.deepEqual(hide(3), [0, 2, 4]);
    assert.deepEqual(Array.from(tops.top), expected(new Set([1, 3])));
    tops.show(1);
    tops.arrive(1, MASKS[1].count, MASKS[1].box, MASKS[1].inside, MASKS[1].share);
    assert.deepEqual(Array.from(tops.top), expected(new Set([3])));
    assert.ok(!reread.includes(1) && !reread.includes(3));
});

test('a field of more than 255 masks keeps their positions', () => {
    const tops = new MaskTops(2, 1, 300);
    tops.arrive(299, 1, { x0: 0, y0: 0, x1: 0, y1: 0 }, [1], 0.5);
    tops.arrive(256, 2, { x0: 0, y0: 0, x1: 1, y1: 0 }, [1, 1], 0.9);
    assert.deepEqual([tops.topAt(0), tops.topAt(1)], [299, 256]);
});
