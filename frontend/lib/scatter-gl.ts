// Draws the embeddings scatter with WebGL2. The points are uploaded once per change of data, colour or selection,
// and a pan or zoom frame is then one draw call per layer in use, whatever the number of points.
// components/embeddings-panel.tsx keeps its Canvas 2D drawing for a browser that gives no WebGL2 context, or loses it.
//
// The layers, their order, sizes and colours are those of the Canvas 2D drawing:
//   background   a square of max(2, zoom) px in the point's colour, at 15% over the backdrop while a selection exists
//   highlighted  (grid checkboxes) a cyan disc of radius 8 px with a 2 px white ring
//   patch hits   an amber disc of radius 6 px with a 1.5 px white ring
//   selected     a 10 px square in the point's colour with a 1 px white outline
//
// The same drawer draws the map's 3D view (ScatterView.space): the points through a camera (lib/scatter-camera.ts),
// each on its way from its place on the flat map to its place in the 3D layout. There the plain points are discs sized
// by their depth, nearer ones cover farther ones and far ones are dimmed, and the marked points are drawn over all of
// them at the sizes above. A point with no place in the 3D layout is drawn only while the map is flat.

/** A point is drawn in each layer whose bit it has, in this order. */
export const LAYER_BACKGROUND = 1;
export const LAYER_HIGHLIGHT = 2;
export const LAYER_PATCH = 4;
export const LAYER_SELECTED = 8;

export interface ScatterMarks {
    /** The brushed samples. While there are any, the background is dimmed. */
    selectedIds: ReadonlySet<number>;
    /** On a patch map with patches selected: those patches, as `${sample_id}_${field_name}`. Otherwise empty. */
    selectedPatchKeys: ReadonlySet<string>;
    /** The samples ticked in the grid. */
    highlightedIds: ReadonlySet<number>;
    /** Patch search results, as `${sample_id}_${field_name}`. */
    patchHighlightKeys?: ReadonlySet<string>;
}

/** Which layers each point is drawn in: one byte of LAYER_ bits per point. Both drawings read these. `ids` are the
 * points' sample ids, `fieldNames` a patch map's tile for each point (lib/scatter-points.ts). */
export function scatterLayers(ids: ArrayLike<number>, fieldNames: ReadonlyArray<string> | undefined, marks: ScatterMarks): Uint8Array {
    const { selectedIds, selectedPatchKeys, highlightedIds, patchHighlightKeys } = marks;
    const hasSelection = selectedIds.size > 0;
    const byPatch = selectedPatchKeys.size > 0;
    const layers = new Uint8Array(ids.length);
    for (let i = 0; i < ids.length; i++) {
        const id = ids[i];
        const fieldName = fieldNames?.[i];
        const key = fieldName ? `${id}_${fieldName}` : null;
        const sampleSelected = hasSelection && selectedIds.has(id);
        const selected = byPatch && key !== null ? hasSelection && selectedPatchKeys.has(key) : sampleSelected;
        const highlighted = highlightedIds.has(id);
        let bits = 0;
        if (!selected && !highlighted) bits |= LAYER_BACKGROUND;
        if (highlighted && !sampleSelected) bits |= LAYER_HIGHLIGHT;
        if (key !== null && patchHighlightKeys?.has(key)) bits |= LAYER_PATCH;
        if (selected) bits |= LAYER_SELECTED;
        layers[i] = bits;
    }
    return layers;
}

/** The red, green and blue bytes of a colour the panel uses: `#rrggbb` or `rgb(r, g, b)`. */
export function cssColorBytes(color: string): [number, number, number] {
    const hex = /^#([0-9a-f]{6})$/i.exec(color);
    if (hex) {
        const value = parseInt(hex[1], 16);
        return [value >> 16, (value >> 8) & 255, value & 255];
    }
    const rgb = /^rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)$/.exec(color);
    if (rgb) return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3])];
    throw new Error(`Not a colour the scatter can draw: ${color}`);
}

export interface ScatterView {
    /** The canvas, in px. */
    width: number;
    height: number;
    zoom: number;
    panX: number;
    panY: number;
    /** A selection exists: the background is drawn at 15% over the backdrop. */
    dimmed: boolean;
    /** Present: the 3D view. The points are drawn through its camera, and zoom and pan are not read. */
    space?: ScatterSpace;
}

export interface ScatterSpace {
    /** The camera's matrix for this canvas, and its distance to what it looks at (lib/scatter-camera.ts). */
    matrix: Float32Array;
    distance: number;
    /** 0: every point at its place on the flat map. 1: at its place in the 3D layout. Between: on its way. */
    blend: number;
    /** Where the 3D layout sits in the scene: its middle, and the length of its longest side (sceneFrame). */
    frame: { x: number; y: number; size: number };
}

export interface ScatterGl {
    /** Each point's place in the drawing area, 0 to 1 on both axes. */
    setPositions(x: Float32Array, y: Float32Array): void;
    /** Each point's place in the 3D layout, -0.5 to 0.5 on its longest axis, NaN where it has none; null when the
     * points came without (the 2D view). */
    setPlaces3(places: { xs: Float32Array; ys: Float32Array; zs: Float32Array } | null): void;
    /** Three bytes per point. */
    setColors(rgb: Uint8Array): void;
    /** One byte of LAYER_ bits per point (scatterLayers). */
    setLayers(layers: Uint8Array): void;
    draw(view: ScatterView): void;
    destroy(): void;
}

// A point is clipped by its centre. The viewport reaches this far past the canvas on every side, so a marker whose
// centre has just left the canvas still shows the part that is inside. More than half the largest marker (50 px).
const PAD = 32;
// The margin the Canvas 2D drawing keeps around the points.
const MARGIN = 20;
const SQUARE = 0;
const RINGED_DISC = 1;
const OUTLINED_SQUARE = 2;
// The 3D view: a plain point's size in px at the depth of what the camera looks at. Nearer points are larger.
const SPACE_POINT = 3;

const VERTEX = `#version 300 es
in float aX;
in float aY;
in vec3 aColor;
in uint aLayers;
in float aX3;
in float aY3;
in float aZ3;
in uint aHas3;
uniform vec2 uDraw;
uniform vec3 uView;
uniform vec2 uViewport;
uniform uint uLayer;
uniform float uSize;
uniform float uSpace;      // 1: the 3D view
uniform mat4 uMatrix;
uniform float uDistance;
uniform float uBlend;
uniform vec3 uFrame;
uniform vec4 uFit;         // from the camera's clip space to this viewport, which reaches past the canvas
uniform float uDepthSized; // 1: the plain points, sized and dimmed by their depth
uniform float uLargest;
out vec3 vColor;
void main() {
    vColor = aColor;
    if ((aLayers & uLayer) == 0u || (uSpace > 0.5 && uBlend > 0.0 && aHas3 == 0u)) {
        gl_Position = vec4(2.0, 2.0, 2.0, 1.0);  // outside the clip volume: not drawn
        gl_PointSize = 0.0;
        return;
    }
    if (uSpace < 0.5) {
        vec2 px = (vec2(aX, aY) * uDraw + ${MARGIN}.0) * uView.x + uView.yz;  // canvas px, y down
        vec2 clip = (px + ${PAD}.0) / uViewport * 2.0 - 1.0;
        gl_Position = vec4(clip.x, -clip.y, 0.0, 1.0);
        gl_PointSize = uSize;
        return;
    }
    // The scene: the 2D drawing's px at zoom 1 with y up, the flat map at depth 0.
    vec3 place = vec3(aX * uDraw.x + ${MARGIN}.0, -(aY * uDraw.y + ${MARGIN}.0), 0.0);
    if (uBlend > 0.0) place = mix(place, vec3(uFrame.xy, 0.0) + vec3(aX3, aY3, aZ3) * uFrame.z, uBlend);
    gl_Position = uMatrix * vec4(place, 1.0);
    float depth = gl_Position.w;
    gl_Position.xy = gl_Position.xy * uFit.xy + uFit.zw * depth;
    gl_PointSize = uSize;
    if (uDepthSized > 0.5) {
        gl_PointSize = clamp(mix(uSize, ${SPACE_POINT}.0 * uDistance / depth, uBlend), 1.0, uLargest);
        // Points beyond what the camera looks at get darker, over a depth that shrinks with the zoom, so a part of
        // the cloud one is inside stays lit.
        float far = clamp((depth - uDistance) / clamp(uDistance * 0.5, 0.04 * uFrame.z, 0.8 * uFrame.z) + 0.5, 0.0, 1.0);
        vColor = aColor * (1.0 - uBlend * 0.65 * far);
    }
}`;

const FRAGMENT = `#version 300 es
precision highp float;
in vec3 vColor;
uniform int uShape;
uniform float uSize;
uniform vec3 uFill;
uniform float uRing;
uniform float uDim;
uniform float uRound;  // 1: a plain point is a disc (the 3D view, where a near point is large)
out vec4 color;
const vec3 BACKDROP = vec3(24.0, 24.0, 27.0) / 255.0;
void main() {
    vec2 p = (gl_PointCoord - 0.5) * uSize;  // px from the marker's centre
    if (uShape == ${SQUARE}) {
        vec2 c = gl_PointCoord - 0.5;
        if (uRound > 0.5 && dot(c, c) > 0.25) discard;
        color = vec4(mix(BACKDROP, vColor, uDim), 1.0);
    } else if (uShape == ${RINGED_DISC}) {
        float d = length(p);
        float cover = clamp(uSize * 0.5 - d + 0.5, 0.0, 1.0);
        if (cover <= 0.0) discard;
        float ring = clamp(d - (uSize * 0.5 - uRing) + 0.5, 0.0, 1.0);
        color = vec4(mix(uFill, vec3(1.0), ring), cover);
    } else {
        float d = max(abs(p.x), abs(p.y));
        color = vec4(d >= uSize * 0.5 - uRing ? vec3(1.0) : vColor, 1.0);
    }
}`;

function compile(gl: WebGL2RenderingContext, type: number, source: string): WebGLShader {
    const shader = gl.createShader(type);
    if (!shader) throw new Error('WebGL gave no shader');
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(shader) ?? 'A shader did not compile');
    return shader;
}

/** The drawer for this canvas, or null when the browser gives it no usable WebGL2: the caller then draws with Canvas 2D.
 * `onLost` is called if the context is lost later. */
export function createScatterGl(canvas: HTMLCanvasElement, onLost: () => void): ScatterGl | null {
    // A depth buffer for the 3D view, where nearer points cover farther ones. The 2D view neither reads nor writes it.
    const gl = canvas.getContext('webgl2', { alpha: false, antialias: false, depth: true, stencil: false });
    if (!gl || gl.isContextLost()) return null;

    let program: WebGLProgram;
    try {
        program = gl.createProgram();
        gl.attachShader(program, compile(gl, gl.VERTEX_SHADER, VERTEX));
        gl.attachShader(program, compile(gl, gl.FRAGMENT_SHADER, FRAGMENT));
        gl.linkProgram(program);
        if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program) ?? 'The program did not link');
    } catch (error) {
        // A driver that gives a context but cannot build the program: said in the console, and drawn with Canvas 2D.
        console.error('The embeddings scatter cannot draw with WebGL here and uses Canvas 2D:', error);
        // The caller swaps this canvas for a Canvas 2D one. Its context is given back now, not when the canvas is
        // collected: a page may hold only so many (see destroy).
        gl.getExtension('WEBGL_lose_context')?.loseContext();
        return null;
    }

    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const attribute = (name: string, bind: (location: number) => void): WebGLBuffer => {
        const buffer = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
        const location = gl.getAttribLocation(program, name);
        gl.enableVertexAttribArray(location);
        bind(location);
        return buffer;
    };
    const xBuffer = attribute('aX', location => gl.vertexAttribPointer(location, 1, gl.FLOAT, false, 0, 0));
    const yBuffer = attribute('aY', location => gl.vertexAttribPointer(location, 1, gl.FLOAT, false, 0, 0));
    const colorBuffer = attribute('aColor', location => gl.vertexAttribPointer(location, 3, gl.UNSIGNED_BYTE, true, 0, 0));
    const layerBuffer = attribute('aLayers', location => gl.vertexAttribIPointer(location, 1, gl.UNSIGNED_BYTE, 0, 0));
    // The 3D places: read only while there are any (setPlaces3). Without, each of these is the one value given here.
    const places3 = [
        { location: gl.getAttribLocation(program, 'aX3'), buffer: gl.createBuffer() },
        { location: gl.getAttribLocation(program, 'aY3'), buffer: gl.createBuffer() },
        { location: gl.getAttribLocation(program, 'aZ3'), buffer: gl.createBuffer() },
    ];
    const has3 = { location: gl.getAttribLocation(program, 'aHas3'), buffer: gl.createBuffer() };
    for (const { location } of places3) gl.vertexAttrib1f(location, 0);
    gl.vertexAttribI4ui(has3.location, 0, 0, 0, 0);
    const uniform = (name: string) => gl.getUniformLocation(program, name);
    const uDraw = uniform('uDraw'), uView = uniform('uView'), uViewport = uniform('uViewport'), uLayer = uniform('uLayer');
    const uSize = uniform('uSize'), uShape = uniform('uShape'), uFill = uniform('uFill'), uRing = uniform('uRing'), uDim = uniform('uDim');
    const uSpace = uniform('uSpace'), uMatrix = uniform('uMatrix'), uDistance = uniform('uDistance'), uBlend = uniform('uBlend');
    const uFrame = uniform('uFrame'), uFit = uniform('uFit'), uDepthSized = uniform('uDepthSized'), uLargest = uniform('uLargest');
    const uRound = uniform('uRound');
    const largestPoint = (gl.getParameter(gl.ALIASED_POINT_SIZE_RANGE) as Float32Array)[1];

    canvas.addEventListener('webglcontextlost', onLost);

    const counts = { positions: 0, colors: 0, layers: 0, places3: 0 };
    let layersInUse = 0;
    const upload = (buffer: WebGLBuffer, data: ArrayBufferView) => {
        gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
        gl.bufferData(gl.ARRAY_BUFFER, data, gl.DYNAMIC_DRAW);
    };

    return {
        setPositions(x, y) {
            upload(xBuffer, x);
            upload(yBuffer, y);
            counts.positions = Math.min(x.length, y.length);
        },
        setPlaces3(places) {
            gl.bindVertexArray(vao);
            if (!places) {
                for (const { location, buffer } of [...places3, has3]) {
                    gl.disableVertexAttribArray(location);
                    upload(buffer, new Uint8Array(0));
                }
                counts.places3 = 0;
                return;
            }
            const columns = [places.xs, places.ys, places.zs];
            const has = new Uint8Array(places.xs.length);
            for (let i = 0; i < has.length; i++) has[i] = Number.isNaN(places.xs[i]) ? 0 : 1;
            places3.forEach(({ location, buffer }, axis) => {
                upload(buffer, columns[axis]);
                gl.enableVertexAttribArray(location);
                gl.vertexAttribPointer(location, 1, gl.FLOAT, false, 0, 0);
            });
            upload(has3.buffer, has);
            gl.enableVertexAttribArray(has3.location);
            gl.vertexAttribIPointer(has3.location, 1, gl.UNSIGNED_BYTE, 0, 0);
            counts.places3 = has.length;
        },
        setColors(rgb) {
            upload(colorBuffer, rgb);
            counts.colors = Math.floor(rgb.length / 3);
        },
        setLayers(layers) {
            upload(layerBuffer, layers);
            counts.layers = layers.length;
            layersInUse = 0;
            for (let i = 0; i < layers.length; i++) layersInUse |= layers[i];
        },
        draw({ width, height, zoom, panX, panY, dimmed, space }) {
            if (gl.isContextLost()) return;
            // A canvas holds whole pixels, and the panel's size is often a fraction (resizable panels): compared as
            // given, the canvas would be resized, and its drawing buffer made anew, on every frame.
            const pixelsWide = Math.floor(width), pixelsHigh = Math.floor(height);
            if (canvas.width !== pixelsWide) canvas.width = pixelsWide;
            if (canvas.height !== pixelsHigh) canvas.height = pixelsHigh;
            gl.viewport(-PAD, -PAD, pixelsWide + 2 * PAD, pixelsHigh + 2 * PAD);
            gl.clearColor(24 / 255, 24 / 255, 27 / 255, 1);  // the backdrop, #18181b
            gl.depthMask(true);  // or the depth buffer is not cleared
            gl.clear(space ? gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT : gl.COLOR_BUFFER_BIT);
            // The three uploads of one change arrive together, before the frame that draws them.
            const count = Math.min(counts.positions, counts.colors, counts.layers);
            if (count === 0) return;
            // The points on their way to places that have not arrived for all of them stay on the flat map.
            const blend = space && counts.places3 >= count ? space.blend : 0;

            gl.useProgram(program);
            gl.bindVertexArray(vao);
            gl.enable(gl.BLEND);
            gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
            // The drawing area is the panel's size less its margins, fraction and all, as the Canvas 2D drawing and the
            // lasso's hit test take it: a point is at the same canvas pixel in all three.
            gl.uniform2f(uDraw, width - 2 * MARGIN, height - 2 * MARGIN);
            gl.uniform3f(uView, zoom, panX, panY);
            gl.uniform2f(uViewport, pixelsWide + 2 * PAD, pixelsHigh + 2 * PAD);
            gl.uniform1f(uSpace, space ? 1 : 0);
            gl.uniform1f(uRound, blend > 0 ? 1 : 0);
            gl.uniform1f(uDepthSized, 0);
            if (space) {
                gl.uniformMatrix4fv(uMatrix, false, space.matrix);
                gl.uniform1f(uDistance, space.distance);
                gl.uniform1f(uBlend, blend);
                gl.uniform3f(uFrame, space.frame.x, space.frame.y, space.frame.size);
                gl.uniform1f(uLargest, largestPoint);
                // The camera's matrix is for the canvas (its size as given, fraction and all); the viewport reaches
                // PAD px past it on every side. A point is then at the canvas pixel lib/scatter-camera.ts says.
                const wide = pixelsWide + 2 * PAD, high = pixelsHigh + 2 * PAD;
                gl.uniform4f(uFit, width / wide, height / high, (width - pixelsWide) / wide, (pixelsHigh - height) / high);
            }
            const layer = (bit: number, shape: number, size: number, ring: number, fill: [number, number, number], dim: number) => {
                if (!(layersInUse & bit)) return;
                gl.uniform1ui(uLayer, bit);
                gl.uniform1i(uShape, shape);
                gl.uniform1f(uSize, Math.min(size, largestPoint));
                gl.uniform1f(uRing, ring);
                gl.uniform3f(uFill, fill[0] / 255, fill[1] / 255, fill[2] / 255);
                gl.uniform1f(uDim, dim);
                gl.drawArrays(gl.POINTS, 0, count);
            };
            if (space) {
                // Nearer points cover farther ones. On the flat map every point is at one depth, and a later point
                // covers an earlier one, as in the 2D view.
                gl.enable(gl.DEPTH_TEST);
                gl.depthFunc(gl.LEQUAL);
                gl.uniform1f(uDepthSized, 1);
            }
            layer(LAYER_BACKGROUND, SQUARE, Math.max(2, zoom), 0, [0, 0, 0], dimmed ? 0.15 : 1);
            // The marked points over all the others, whatever their depth: a mark behind the cloud still shows.
            gl.disable(gl.DEPTH_TEST);
            gl.uniform1f(uDepthSized, 0);
            gl.uniform1f(uRound, 0);
            layer(LAYER_HIGHLIGHT, RINGED_DISC, 18, 2, [0, 255, 255], 1);       // radius 8, and half of the 2 px ring outside it
            layer(LAYER_PATCH, RINGED_DISC, 13.5, 1.5, [245, 158, 11], 1);     // radius 6, and half of the 1.5 px ring outside it
            layer(LAYER_SELECTED, OUTLINED_SQUARE, 11, 1, [0, 0, 0], 1);       // 10 px, and half of the 1 px outline outside it
        },
        destroy() {
            canvas.removeEventListener('webglcontextlost', onLost);
            for (const buffer of [xBuffer, yBuffer, colorBuffer, layerBuffer, has3.buffer, ...places3.map(p => p.buffer)]) gl.deleteBuffer(buffer);
            gl.deleteVertexArray(vao);
            gl.deleteProgram(program);
            // A page may hold only so many WebGL contexts (16 in Chrome): one more, and the browser takes the oldest
            // away, which could be the map's. So this one is given back, once its canvas has left the page. Not while
            // the canvas is still there: it hands back the same context when asked again (React's Strict Mode runs the
            // effect that calls this twice on one canvas), and a context given up stays lost.
            setTimeout(() => {
                if (!canvas.isConnected) gl.getExtension('WEBGL_lose_context')?.loseContext();
            }, 0);
        },
    };
}
