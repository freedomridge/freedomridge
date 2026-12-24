// Run with: node --test tests/scatter-camera.test.cjs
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
    cameraMatrix, toScreen, flatCamera, placeAt, turnedAround, zoomedToward, moved, seenFrom, depthUnder, sceneFrame,
    mixedCamera, wholeCamera, cameraForSize,
} = require('../lib/scatter-camera.ts');

const WIDTH = 913.5, HEIGHT = 640;  // a panel's size is often a fraction
const near = (actual, expected, tolerance, what) => {
    assert.ok(Math.abs(actual - expected) <= tolerance, `${what}: ${actual} is not within ${tolerance} of ${expected}`);
};
const screenOf = (camera, place) => toScreen(place, cameraMatrix(camera, WIDTH, HEIGHT), WIDTH, HEIGHT);

// The 2D drawing's place for a flat point (components/embeddings-panel.tsx): canvas px = flat px * k + pan.
const VIEWS = [{ k: 1, x: 0, y: 0 }, { k: 3.7, x: -812.25, y: 140.5 }, { k: 0.1, x: 400, y: 300 }, { k: 50, x: -20000, y: -9000.5 }];
const FLAT_POINTS = [[20, 20], [456.75, 320], [893.5, 620], [100.25, 599]];

test('the flat camera shows the map exactly where the 2D drawing has it', () => {
    for (const view of VIEWS) {
        const camera = flatCamera(view, WIDTH, HEIGHT);
        for (const [fx, fy] of FLAT_POINTS) {
            // The scene has y up: a flat point at canvas (fx, fy) is at (fx, -fy, 0).
            const [sx, sy] = screenOf(camera, [fx, -fy, 0]);
            // A hundredth of a pixel, at any zoom: the matrices are 32-bit.
            near(sx, fx * view.k + view.x, 0.01 * Math.max(1, view.k), `x at zoom ${view.k}`);
            near(sy, fy * view.k + view.y, 0.01 * Math.max(1, view.k), `y at zoom ${view.k}`);
        }
    }
});

test('the place under the pointer at a depth is the place the camera draws there', () => {
    const camera = { yaw: 0.7, pitch: -0.4, distance: 900, target: [400, -300, 50] };
    for (const place of [[400, -300, 50], [100, -80, -200], [650, -500, 300]]) {
        const [sx, sy, depth] = screenOf(camera, place);
        const found = placeAt(camera, sx, sy, depth, WIDTH, HEIGHT);
        for (let axis = 0; axis < 3; axis++) near(found[axis], place[axis], 0.05, `axis ${axis}`);
    }
});

test('turning keeps the place under the pointer where it is on the screen', () => {
    const camera = { yaw: 0.2, pitch: 0.1, distance: 700, target: [450, -320, 0] };
    const pivot = [610, -150, 90];
    const before = screenOf(camera, pivot);
    const seen = seenFrom(camera, pivot);
    let turned = camera;
    for (const [dx, dy] of [[40, 0], [0, -25], [300, 180], [-5, 2000]]) {
        turned = turnedAround(turned, pivot, seen, dx, dy);
        const after = screenOf(turned, pivot);
        near(after[0], before[0], 0.05, 'x');
        near(after[1], before[1], 0.05, 'y');
        near(after[2], before[2], 0.05, 'depth');
    }
    // It turned, and it cannot turn over the top.
    assert.notEqual(turned.yaw, camera.yaw);
    assert.ok(Math.abs(turned.pitch) <= 1.55);
});

test('zooming keeps the place under the pointer where it is on the screen, within the limits', () => {
    const camera = { yaw: -0.5, pitch: 0.3, distance: 800, target: [450, -320, 0] };
    const place = [200, -500, -60];
    const before = screenOf(camera, place);
    const closer = zoomedToward(camera, place, 0.25, HEIGHT);
    near(closer.distance, 200, 1e-9, 'distance');
    const after = screenOf(closer, place);
    near(after[0], before[0], 0.05, 'x');
    near(after[1], before[1], 0.05, 'y');
    // Held to the limits: no nearer than a few pixels of the scene across the panel, no farther than the map small.
    assert.ok(zoomedToward(camera, place, 1e-9, HEIGHT).distance > 0);
    assert.equal(zoomedToward(camera, place, 1e9, HEIGHT).distance, zoomedToward(camera, place, 1e12, HEIGHT).distance);
});

test('moving takes what is under the pointer along with it', () => {
    const camera = { yaw: 0.9, pitch: -0.2, distance: 600, target: [450, -320, 40] };
    const before = screenOf(camera, camera.target);
    const after = screenOf(moved(camera, 30, -12, HEIGHT), camera.target);
    near(after[0] - before[0], 30, 0.05, 'x');
    near(after[1] - before[1], -12, 0.05, 'y');
});

test('the depth under the pointer is that of the nearest point drawn there, or of what the camera looks at', () => {
    const camera = { yaw: 0, pitch: 0, distance: 500, target: [300, -200, 0] };
    const matrix = cameraMatrix(camera, WIDTH, HEIGHT);
    // Two points behind one another on the screen, one elsewhere, and one with no place.
    const places = {
        xs: new Float32Array([300, 300, 500, NaN]), ys: new Float32Array([-200, -200, -200, NaN]), zs: new Float32Array([-100, 150, 0, NaN]),
    };
    const asIs = { x: 0, y: 0, size: 1 };
    const [sx, sy] = toScreen([300, -200, 0], matrix, WIDTH, HEIGHT);
    near(depthUnder(matrix, places, asIs, sx, sy, WIDTH, HEIGHT), 350, 0.05, 'the nearer of the two');
    near(depthUnder(matrix, places, asIs, sx + 5, sy - 5, WIDTH, HEIGHT), 350, 0.05, 'within reach of it');
    assert.equal(depthUnder(matrix, places, asIs, 5, 5, WIDTH, HEIGHT), null);  // nothing there
    // The places as the panel keeps them, each axis from -0.5 to 0.5, set into the scene by a frame.
    const half = { xs: new Float32Array([0.5]), ys: new Float32Array([-0.5]), zs: new Float32Array([0.25]) };
    const frame = { x: 200, y: -100, size: 200 };  // the point is at (300, -200, 50)
    near(depthUnder(matrix, half, frame, sx, sy, WIDTH, HEIGHT), 450, 0.05, 'a framed place');
});

test('the frame sets the 3D layout in the middle of the drawing area, as large as its shorter side', () => {
    assert.deepEqual(sceneFrame(WIDTH, HEIGHT), { x: WIDTH / 2, y: -HEIGHT / 2, size: HEIGHT - 40 });
    assert.deepEqual(sceneFrame(400, 900), { x: 200, y: -450, size: 360 });
});

test('a camera on its way between two is the first at 0 and the second at 1', () => {
    const flat = flatCamera({ k: 2, x: -100, y: 50 }, WIDTH, HEIGHT);
    const deep = { yaw: 0.6, pitch: -0.4, distance: flat.distance * 16, target: [10, -20, 30] };
    assert.deepEqual(mixedCamera(flat, deep, 0), flat);
    assert.deepEqual(mixedCamera(flat, deep, 1), deep);
    const half = mixedCamera(flat, deep, 0.5);
    near(half.yaw, 0.3, 1e-12, 'yaw');
    near(half.pitch, -0.2, 1e-12, 'pitch');
    // The zoom goes evenly: halfway is 4 times the distance, not 8.5 times.
    near(half.distance, flat.distance * 4, 1e-9, 'distance');
    for (let axis = 0; axis < 3; axis++) near(half.target[axis], (flat.target[axis] + deep.target[axis]) / 2, 1e-9, `target ${axis}`);
});

test('the camera a 3D view starts with has the whole layout on the canvas, and no more room around it than it needs', () => {
    for (const [width, height] of [[WIDTH, HEIGHT], [400, 900], [1600, 500]]) {
        const frame = sceneFrame(width, height);
        // `reach` is how far the layout's farthest point is from its middle: a cube filled to its corners, or a
        // rounder cloud that stays well inside it.
        for (const reach of [Math.sqrt(0.75), 0.5, 0.2]) {
            const camera = wholeCamera(width, height, reach);
            assert.deepEqual(camera.target, [frame.x, frame.y, 0]);
            assert.ok(camera.yaw !== 0 && camera.pitch !== 0, 'turned, so the depth shows');
            const matrix = cameraMatrix(camera, width, height);
            // Every place that far from the middle, whichever way: on the canvas.
            let widest = 0;
            for (let i = 0; i < 400; i++) {
                const a = i * 2.399963, z = 1 - (2 * i + 1) / 400, r = Math.sqrt(1 - z * z);  // spread over a sphere
                const place = [frame.x + r * Math.cos(a) * reach * frame.size, frame.y + r * Math.sin(a) * reach * frame.size, z * reach * frame.size];
                const [sx, sy, depth] = toScreen(place, matrix, width, height);
                assert.ok(depth > 0 && sx >= 0 && sx <= width && sy >= 0 && sy <= height, `a place at ${sx}, ${sy} of ${width} x ${height}, reach ${reach}`);
                widest = Math.max(widest, Math.abs(sx - width / 2) / (width / 2), Math.abs(sy - height / 2) / (height / 2));
            }
            // And it fills the canvas along its tighter side: the farthest place is past four fifths of the way out.
            assert.ok(widest > 0.8, `reach ${reach} on ${width} x ${height} only gets ${widest} of the way out`);
        }
    }
    // A layout of one place still has a camera at a distance.
    assert.ok(wholeCamera(WIDTH, HEIGHT, 0).distance > 0);
});

test('a camera keeps its look at the layout when the panel changes size', () => {
    // The scene is measured in the panel's pixels, so the layout is somewhere else and another size in a panel of
    // another size. A camera left as it was then looks past the layout (review of #591: 1400 x 800 to 450 x 800 left
    // none of the cloud on the canvas).
    const sizes = [[1400, 800, 450, 800], [600, 500, 600, 900], [1200, 500, 600, 500], [450, 800, 1400, 800]];
    for (const [w0, h0, w1, h1] of sizes) {
        // The first look stays the first look.
        for (const reach of [0.5, Math.sqrt(0.75)]) {
            const moved = cameraForSize(wholeCamera(w0, h0, reach), w0, h0, w1, h1);
            const fresh = wholeCamera(w1, h1, reach);
            near(moved.distance, fresh.distance, 1e-9 * fresh.distance, `distance ${w0}x${h0} to ${w1}x${h1}`);
            for (let axis = 0; axis < 3; axis++) near(moved.target[axis], fresh.target[axis], 1e-9, `target ${axis}`);
            assert.deepEqual([moved.yaw, moved.pitch], [fresh.yaw, fresh.pitch]);
        }
        // A camera gone into a part of the layout: what it looks at is the same place of the layout, as far away in
        // the layout's own measure, so the place stays in the middle of the canvas.
        const before = sceneFrame(w0, h0), after = sceneFrame(w1, h1);
        const part = [0.2, -0.1, 0.3];  // a place of the layout, in the frame's units
        const scene = (frame) => [frame.x + part[0] * frame.size, frame.y + part[1] * frame.size, part[2] * frame.size];
        const camera = { yaw: 1.1, pitch: 0.4, distance: 0.3 * before.size, target: scene(before) };
        const moved = cameraForSize(camera, w0, h0, w1, h1);
        const [sx, sy] = toScreen(scene(after), cameraMatrix(moved, w1, h1), w1, h1);
        near(sx, w1 / 2, 0.01, 'x of the place looked at');
        near(sy, h1 / 2, 0.01, 'y of the place looked at');
        assert.deepEqual([moved.yaw, moved.pitch], [1.1, 0.4]);
        // And back again is the camera it was.
        const back = cameraForSize(moved, w1, h1, w0, h0);
        near(back.distance, camera.distance, 1e-9 * camera.distance, 'distance there and back');
        for (let axis = 0; axis < 3; axis++) near(back.target[axis], camera.target[axis], 1e-6, `target ${axis} there and back`);
    }
    // The same size: the same camera.
    const same = { yaw: 0.3, pitch: 0.2, distance: 500, target: [1, 2, 3] };
    assert.deepEqual(cameraForSize(same, 800, 600, 800, 600), same);
    // A panel squeezed to no room for the layout (40 px or less on its shorter side) is no size to convert to or
    // from: the camera is left as it is, with no number gone wrong, and the panel keeps the last size that had room,
    // so opening it again converts from there (602 to 30 to 900 high is 602 to 900).
    for (const [width, height] of [[600, 30], [600, 40], [20, 600], [0, 0]]) {
        assert.equal(sceneFrame(width, height).size <= 0, true);
        assert.deepEqual(cameraForSize(same, 600, 602, width, height), same);
        assert.deepEqual(cameraForSize(same, width, height, 600, 602), same);
    }
    const opened = cameraForSize(wholeCamera(600, 602, 0.5), 600, 602, 600, 900);
    near(opened.distance, wholeCamera(600, 900, 0.5).distance, 1e-9 * opened.distance, 'opened again');
});
