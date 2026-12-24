// The camera of the embeddings scatter's 3D view, as plain arithmetic: where a place of the scene is on the screen,
// and how the camera goes when the pointer turns, zooms or moves it. lib/scatter-gl.ts draws with it and
// components/embeddings-panel.tsx drives it.
//
// The scene is measured in the 2D drawing's pixels at zoom 1, with y up: a point the 2D drawing has at canvas
// (fx, fy) is at (fx, -fy, 0), the flat map. With yaw and pitch at 0 the camera looks at the flat map head-on, and
// flatCamera places it so that the map is on the screen exactly where the 2D drawing has it. So switching between
// the two views moves points, never the map.

export interface ScatterCamera {
    /** Turned around the scene's upright axis, and tilted, in radians. Both 0: head-on, as the 2D view. */
    yaw: number;
    pitch: number;
    /** From the camera to the place it looks at, in the scene's units. */
    distance: number;
    target: [number, number, number];
}

/** The 2D view: canvas px = flat px * k + (x, y). */
export interface FlatView {
    k: number;
    x: number;
    y: number;
}

/** Where the 3D layout sits in the scene: its middle, and the length its longest side is given. */
export interface SceneFrame {
    x: number;
    y: number;
    size: number;
}

type Place = [number, number, number];

/** The margin the 2D drawing keeps around the points (lib/scatter-gl.ts). */
export const MARGIN = 20;
const HALF_FOV = (35 * Math.PI / 180) / 2;
const TAN = Math.tan(HALF_FOV);
// The camera cannot be turned over the top: just short of straight down or up.
const STEEPEST = 1.55;
const TURN_PER_PIXEL = 0.006;

/** The 3D layout fills the shorter side of the drawing area, in its middle. */
export function sceneFrame(width: number, height: number): SceneFrame {
    return { x: width / 2, y: -height / 2, size: Math.min(width, height) - 2 * MARGIN };
}

// ---- matrices, column-major as WebGL takes them ----
function multiply(a: Float32Array | number[], b: Float32Array | number[]): Float32Array {
    const out = new Float32Array(16);
    for (let c = 0; c < 4; c++) {
        for (let r = 0; r < 4; r++) {
            out[c * 4 + r] = a[r] * b[c * 4] + a[4 + r] * b[c * 4 + 1] + a[8 + r] * b[c * 4 + 2] + a[12 + r] * b[c * 4 + 3];
        }
    }
    return out;
}

/** The camera's turn as three rows: its right, its up and its backward direction, in the scene's axes. */
function turn(camera: ScatterCamera): [Place, Place, Place] {
    const cy = Math.cos(camera.yaw), sy = Math.sin(camera.yaw), cp = Math.cos(camera.pitch), sp = Math.sin(camera.pitch);
    return [[cy, 0, sy], [sy * sp, cp, -cy * sp], [-cp * sy, sp, cp * cy]];
}
const turned = (rows: [Place, Place, Place], v: Place): Place =>
    [0, 1, 2].map(r => rows[r][0] * v[0] + rows[r][1] * v[1] + rows[r][2] * v[2]) as Place;
const turnedBack = (rows: [Place, Place, Place], v: Place): Place =>
    [0, 1, 2].map(k => rows[0][k] * v[0] + rows[1][k] * v[1] + rows[2][k] * v[2]) as Place;

/** Scene to clip space for a canvas of this size. The near plane follows the zoom, so the view can go deep into a
 * part of the cloud. */
export function cameraMatrix(camera: ScatterCamera, width: number, height: number): Float32Array {
    const { distance, target } = camera;
    const near = distance * 0.05, far = distance + 4 * (width + height);
    const f = 1 / TAN;
    const projection = [f / (width / height), 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) / (near - far), -1, 0, 0, 2 * far * near / (near - far), 0];
    const [right, up, back] = turn(camera);
    // The turn, then back by the distance: the camera sits `distance` behind what it looks at.
    const at = turned([right, up, back], target);
    const view = [right[0], up[0], back[0], 0, right[1], up[1], back[1], 0, right[2], up[2], back[2], 0, -at[0], -at[1], -at[2] - distance, 1];
    return multiply(projection, view);
}

/** Where a place of the scene is on the canvas, in px, and how far in front of the camera it is. */
export function toScreen(place: ArrayLike<number>, matrix: Float32Array, width: number, height: number): Place {
    const x = place[0], y = place[1], z = place[2];
    const w = matrix[3] * x + matrix[7] * y + matrix[11] * z + matrix[15];
    return [
        ((matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12]) / w * 0.5 + 0.5) * width,
        (0.5 - (matrix[1] * x + matrix[5] * y + matrix[9] * z + matrix[13]) / w * 0.5) * height,
        w,
    ];
}

/** The camera that shows the flat map exactly as the 2D view does. */
export function flatCamera(view: FlatView, width: number, height: number): ScatterCamera {
    return {
        yaw: 0,
        pitch: 0,
        distance: height / (2 * view.k * TAN),
        target: [(width / 2 - view.x) / view.k, -(height / 2 - view.y) / view.k, 0],
    };
}

/** The place of the scene that is at canvas (sx, sy), `depth` in front of the camera. */
export function placeAt(camera: ScatterCamera, sx: number, sy: number, depth: number, width: number, height: number): Place {
    const reach = TAN * depth;
    const fromTarget: Place = [(2 * sx / width - 1) * reach * width / height, (1 - 2 * sy / height) * reach, camera.distance - depth];
    const back = turnedBack(turn(camera), fromTarget);
    return [back[0] + camera.target[0], back[1] + camera.target[1], back[2] + camera.target[2]];
}

/** How far in front of the camera the nearest point drawn within `reach` px of canvas (sx, sy) is, or null when none
 * is there. `places` are the points' 3D places, each axis from -0.5 to 0.5 (NaN: no place), set into the scene by
 * `frame`. One pass over the points, at the start of a turn or a zoom. */
export function depthUnder(
    matrix: Float32Array, places: { xs: Float32Array; ys: Float32Array; zs: Float32Array }, frame: SceneFrame,
    sx: number, sy: number, width: number, height: number, reach: number = 12,
): number | null {
    const { xs, ys, zs } = places;
    let nearest = Infinity;
    for (let i = 0; i < xs.length; i++) {
        const x = frame.x + xs[i] * frame.size, y = frame.y + ys[i] * frame.size, z = zs[i] * frame.size;
        const w = matrix[3] * x + matrix[7] * y + matrix[11] * z + matrix[15];
        if (!(w > 0) || w >= nearest) continue;  // behind the camera, farther than one found, or a point with no place
        const px = ((matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12]) / w * 0.5 + 0.5) * width;
        if (Math.abs(px - sx) > reach) continue;
        const py = (0.5 - (matrix[1] * x + matrix[5] * y + matrix[9] * z + matrix[13]) / w * 0.5) * height;
        if (Math.abs(py - sy) <= reach) nearest = w;
    }
    return nearest < Infinity ? nearest : null;
}

/** A place as the camera sees it, measured from what the camera looks at. Kept through a turn (turnedAround). */
export function seenFrom(camera: ScatterCamera, place: Place): Place {
    return turned(turn(camera), [place[0] - camera.target[0], place[1] - camera.target[1], place[2] - camera.target[2]]);
}

/** The camera turned by a drag of (dx, dy) px around `pivot`, which stays where it is on the screen: `seen` is the
 * pivot as the camera saw it when the drag began (seenFrom). */
export function turnedAround(camera: ScatterCamera, pivot: Place, seen: Place, dx: number, dy: number): ScatterCamera {
    const next = {
        ...camera,
        yaw: camera.yaw + dx * TURN_PER_PIXEL,
        pitch: Math.max(-STEEPEST, Math.min(STEEPEST, camera.pitch + dy * TURN_PER_PIXEL)),
    };
    const back = turnedBack(turn(next), seen);
    return { ...next, target: [pivot[0] - back[0], pivot[1] - back[1], pivot[2] - back[2]] };
}

/** The camera `factor` times as far from what it looks at, with `place` staying where it is on the screen. Held
 * between a distance at which a few of the scene's pixels fill the panel and one at which the map is small. */
export function zoomedToward(camera: ScatterCamera, place: Place, factor: number, height: number): ScatterCamera {
    const distance = Math.max(height * 0.0015, Math.min(height * 6, camera.distance * factor));
    const by = distance / camera.distance;
    return {
        ...camera,
        distance,
        target: camera.target.map((v, axis) => place[axis] + (v - place[axis]) * by) as Place,
    };
}

/** The camera moved so that what it shows goes (dx, dy) px across the screen, at the depth of what it looks at. */
export function moved(camera: ScatterCamera, dx: number, dy: number, height: number): ScatterCamera {
    const perPixel = 2 * camera.distance * TAN / height;
    const [right, up] = turn(camera);
    return {
        ...camera,
        target: camera.target.map((v, axis) => v + (-dx * right[axis] + dy * up[axis]) * perPixel) as Place,
    };
}

/** The camera `t` of the way from `from` to `to`: its turn and what it looks at go evenly, and so does the zoom (the
 * distance goes by ratio). The flight between the 2D view and the 3D one. */
export function mixedCamera(from: ScatterCamera, to: ScatterCamera, t: number): ScatterCamera {
    if (t <= 0) return from;
    if (t >= 1) return to;
    return {
        yaw: from.yaw + (to.yaw - from.yaw) * t,
        pitch: from.pitch + (to.pitch - from.pitch) * t,
        distance: from.distance * Math.pow(to.distance / from.distance, t),
        target: from.target.map((v, axis) => v + (to.target[axis] - v) * t) as Place,
    };
}

/** How far back a camera stands to have on the canvas everything within one frame unit of the layout's middle,
 * however it is turned. The narrower of the two angles of view decides. */
function wholeDistance(width: number, height: number): number {
    return sceneFrame(width, height).size / Math.sin(Math.atan(TAN * Math.min(1, width / height)));
}

/** The camera a 3D view starts with: turned a little so the depth shows, and just far enough that the whole layout
 * is on the canvas however it is turned. `reach` is how far the layout's farthest point is from its middle, in the
 * frame's units (framedPlaces3): a round cloud is then as large on the canvas as it can be, where a cube's corners
 * would have set every layout a long way back. */
export function wholeCamera(width: number, height: number, reach: number): ScatterCamera {
    const frame = sceneFrame(width, height);
    return {
        yaw: 0.65,
        pitch: -0.45,
        // A little room around it, and a layout of one place still gets a camera at a distance.
        distance: Math.max(reach, 0.02) * 1.04 * wholeDistance(width, height),
        target: [frame.x, frame.y, 0],
    };
}

/** The camera for a canvas of another size that keeps its look at the layout. The scene is measured in the canvas's
 * pixels, so in a panel of another size the layout is at another place and of another size (sceneFrame): a camera
 * left as it was would look past it. What the camera looks at stays the same place of the layout, and its distance
 * the same share of the distance that shows the whole layout, so a first look stays a first look and a camera gone
 * into a part of the cloud stays in that part. */
export function cameraForSize(camera: ScatterCamera, fromWidth: number, fromHeight: number, width: number, height: number): ScatterCamera {
    const from = sceneFrame(fromWidth, fromHeight), to = sceneFrame(width, height);
    if ((fromWidth === width && fromHeight === height) || from.size <= 0 || to.size <= 0) return camera;
    const scale = to.size / from.size;
    return {
        ...camera,
        distance: camera.distance * wholeDistance(width, height) / wholeDistance(fromWidth, fromHeight),
        target: [to.x + (camera.target[0] - from.x) * scale, to.y + (camera.target[1] - from.y) * scale, camera.target[2] * scale],
    };
}
