// Draws the embeddings scatter with WebGL2. The points are uploaded once per change of data, colour or selection,
// and a pan or zoom frame is then one draw call per layer in use, whatever the number of points.
// components/embeddings-panel.tsx keeps its Canvas 2D drawing for a browser that gives no WebGL2 context, or loses it.
//
// The layers, their order, sizes and colours are those of the Canvas 2D drawing:
//   background   a square of max(2, zoom) px in the point's colour, at 15% over the backdrop while a selection exists
//   highlighted  (grid checkboxes) a cyan disc of radius 8 px with a 2 px white ring
//   patch hits   an amber disc of radius 6 px with a 1.5 px white ring
//   selected     a 10 px square in the point's colour with a 1 px white outline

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
}

export interface ScatterGl {
    /** Each point's place in the drawing area, 0 to 1 on both axes. */
    setPositions(x: Float32Array, y: Float32Array): void;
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

const VERTEX = `#version 300 es
in float aX;
in float aY;
in vec3 aColor;
in uint aLayers;
uniform vec2 uDraw;
uniform vec3 uView;
uniform vec2 uViewport;
uniform uint uLayer;
uniform float uSize;
out vec3 vColor;
void main() {
    vColor = aColor;
    if ((aLayers & uLayer) == 0u) {
        gl_Position = vec4(2.0, 2.0, 2.0, 1.0);  // outside the clip volume: not drawn
        gl_PointSize = 0.0;
        return;
    }
    vec2 px = (vec2(aX, aY) * uDraw + ${MARGIN}.0) * uView.x + uView.yz;  // canvas px, y down
    vec2 clip = (px + ${PAD}.0) / uViewport * 2.0 - 1.0;
    gl_Position = vec4(clip.x, -clip.y, 0.0, 1.0);
    gl_PointSize = uSize;
}`;

const FRAGMENT = `#version 300 es
precision highp float;
in vec3 vColor;
uniform int uShape;
uniform float uSize;
uniform vec3 uFill;
uniform float uRing;
uniform float uDim;
out vec4 color;
const vec3 BACKDROP = vec3(24.0, 24.0, 27.0) / 255.0;
void main() {
    vec2 p = (gl_PointCoord - 0.5) * uSize;  // px from the marker's centre
    if (uShape == ${SQUARE}) {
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
    const gl = canvas.getContext('webgl2', { alpha: false, antialias: false, depth: false, stencil: false });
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
    const uniform = (name: string) => gl.getUniformLocation(program, name);
    const uDraw = uniform('uDraw'), uView = uniform('uView'), uViewport = uniform('uViewport'), uLayer = uniform('uLayer');
    const uSize = uniform('uSize'), uShape = uniform('uShape'), uFill = uniform('uFill'), uRing = uniform('uRing'), uDim = uniform('uDim');
    const largestPoint = (gl.getParameter(gl.ALIASED_POINT_SIZE_RANGE) as Float32Array)[1];

    canvas.addEventListener('webglcontextlost', onLost);

    const counts = { positions: 0, colors: 0, layers: 0 };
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
        draw({ width, height, zoom, panX, panY, dimmed }) {
            if (gl.isContextLost()) return;
            // A canvas holds whole pixels, and the panel's size is often a fraction (resizable panels): compared as
            // given, the canvas would be resized, and its drawing buffer made anew, on every frame.
            const pixelsWide = Math.floor(width), pixelsHigh = Math.floor(height);
            if (canvas.width !== pixelsWide) canvas.width = pixelsWide;
            if (canvas.height !== pixelsHigh) canvas.height = pixelsHigh;
            gl.viewport(-PAD, -PAD, pixelsWide + 2 * PAD, pixelsHigh + 2 * PAD);
            gl.clearColor(24 / 255, 24 / 255, 27 / 255, 1);  // the backdrop, #18181b
            gl.clear(gl.COLOR_BUFFER_BIT);
            // The three uploads of one change arrive together, before the frame that draws them.
            const count = Math.min(counts.positions, counts.colors, counts.layers);
            if (count === 0) return;

            gl.useProgram(program);
            gl.bindVertexArray(vao);
            gl.enable(gl.BLEND);
            gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
            // The drawing area is the panel's size less its margins, fraction and all, as the Canvas 2D drawing and the
            // lasso's hit test take it: a point is at the same canvas pixel in all three.
            gl.uniform2f(uDraw, width - 2 * MARGIN, height - 2 * MARGIN);
            gl.uniform3f(uView, zoom, panX, panY);
            gl.uniform2f(uViewport, pixelsWide + 2 * PAD, pixelsHigh + 2 * PAD);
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
            layer(LAYER_BACKGROUND, SQUARE, Math.max(2, zoom), 0, [0, 0, 0], dimmed ? 0.15 : 1);
            layer(LAYER_HIGHLIGHT, RINGED_DISC, 18, 2, [0, 255, 255], 1);       // radius 8, and half of the 2 px ring outside it
            layer(LAYER_PATCH, RINGED_DISC, 13.5, 1.5, [245, 158, 11], 1);     // radius 6, and half of the 1.5 px ring outside it
            layer(LAYER_SELECTED, OUTLINED_SQUARE, 11, 1, [0, 0, 0], 1);       // 10 px, and half of the 1 px outline outside it
        },
        destroy() {
            canvas.removeEventListener('webglcontextlost', onLost);
            for (const buffer of [xBuffer, yBuffer, colorBuffer, layerBuffer]) gl.deleteBuffer(buffer);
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
