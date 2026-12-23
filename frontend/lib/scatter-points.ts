// The embeddings scatter's points as columns: one typed array for each thing a point has, where the panel used to
// hold one object a point. At a few million points the objects were the page's memory (about 120 bytes a point before
// its colour value, against 12 here) and every pass over them a walk through the heap.
//
// The colour-by value of a point is either a number (a number field asked as numbers: NaN where there is none) or an
// index into `values`, the different values met, each kept exactly as the server gave it.

export type ScatterValue =
    | { key: string; numbers: Float64Array }
    | { key: string; codes: Uint32Array; values: unknown[] };

export interface ScatterPoints {
    count: number;
    ids: Int32Array;
    xs: Float32Array;
    ys: Float32Array;
    /** Patch maps only: the tile each point is (`clip_patch_4x4_r0c1`), else absent. */
    fieldNames?: string[];
    /** The values of the field the points were asked with (the colour-by), and under which key the server gave them:
     * the field's name, or a dotted name's alias. */
    value?: ScatterValue;
}

/** A point as the JSON answers give it (a patch map's points, a looked-up point, an older server's answer). */
export interface ScatterRow {
    sample_id: number;
    x: number;
    y: number;
    field_name?: string;
    [key: string]: unknown;
}

export const NO_POINTS: ScatterPoints = { count: 0, ids: new Int32Array(0), xs: new Float32Array(0), ys: new Float32Array(0) };

/** What the panel takes for a number when it colours by a number field: a number, or a non-blank text that reads as
 * one, if finite. */
export function finiteNumericValue(value: unknown): number | null {
    if (typeof value !== 'number' && (typeof value !== 'string' || !value.trim())) return null;
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
}

/** A row's value for the colour field: under the field's name, or under a dotted name's alias (`a.b` as `a_b`). */
function rowValue(row: ScatterRow, keys: readonly string[]): unknown {
    for (const key of keys) {
        const value = row[key];
        if (value !== undefined && value !== null) return value;
    }
    return null;
}

/** Tells values apart as the server's list does: by kind and content, a list by its items. */
const mark = (value: unknown): string => `${typeof value}:${typeof value === 'object' ? JSON.stringify(value) : String(value)}`;

/** The columns of JSON rows. `valueKeys` names where a row keeps the colour field's value; without it there is none. */
export function pointsFromRows(rows: readonly ScatterRow[], valueKeys?: readonly string[]): ScatterPoints {
    const count = rows.length;
    const ids = new Int32Array(count), xs = new Float32Array(count), ys = new Float32Array(count);
    const patch = count > 0 && typeof rows[0].field_name === 'string';
    const fieldNames = patch ? new Array<string>(count) : undefined;
    const codes = valueKeys ? new Uint32Array(count) : undefined;
    const values: unknown[] = [];
    const seen = new Map<string, number>();
    for (let i = 0; i < count; i++) {
        const row = rows[i];
        ids[i] = row.sample_id;
        xs[i] = row.x;
        ys[i] = row.y;
        if (fieldNames) fieldNames[i] = row.field_name ?? '';
        if (codes && valueKeys) {
            const value = rowValue(row, valueKeys);
            const key = mark(value);
            let code = seen.get(key);
            if (code === undefined) {
                code = values.length;
                seen.set(key, code);
                values.push(value);
            }
            codes[i] = code;
        }
    }
    return { count, ids, xs, ys, ...(fieldNames ? { fieldNames } : {}), ...(codes && valueKeys ? { value: { key: valueKeys[0], codes, values } } : {}) };
}

/** `points` if their values are those of the field now coloured by (`keys`: its name and alias), else the same points
 * without values. Points kept on screen while another field's are on their way must not be coloured by the old one. */
export function valuesFor(points: ScatterPoints, keys: readonly string[] | undefined): ScatterPoints {
    if (!points.value || (keys && keys.includes(points.value.key))) return points;
    const rest = { ...points };
    delete rest.value;
    return rest;
}

/** The value of point `i`, as a JSON answer would hold it: null where it has none. */
export function valueAt(points: ScatterPoints, i: number): unknown {
    const value = points.value;
    if (!value) return null;
    if ('numbers' in value) return Number.isNaN(value.numbers[i]) ? null : value.numbers[i];
    return value.values[value.codes[i]] ?? null;
}

/** `base` with `extra` after it. Both must hold the colour value the same way or not at all, except that looked-up
 * rows (a value list) may follow a number column: their values are read as the panel reads a number, a list by its
 * last item. */
export function appendPoints(base: ScatterPoints, extra: ScatterPoints): ScatterPoints {
    if (extra.count === 0) return base;
    const count = base.count + extra.count;
    const ids = new Int32Array(count), xs = new Float32Array(count), ys = new Float32Array(count);
    ids.set(base.ids); ids.set(extra.ids, base.count);
    xs.set(base.xs); xs.set(extra.xs, base.count);
    ys.set(base.ys); ys.set(extra.ys, base.count);
    const merged: ScatterPoints = { count, ids, xs, ys };
    if (base.fieldNames || extra.fieldNames) {
        merged.fieldNames = [...(base.fieldNames ?? new Array<string>(base.count).fill('')), ...(extra.fieldNames ?? new Array<string>(extra.count).fill(''))];
    }
    const key = (base.value ?? extra.value)?.key ?? '';
    if (base.value && 'numbers' in base.value) {
        const numbers = new Float64Array(count).fill(NaN);
        numbers.set(base.value.numbers);
        const lists: Array<[number, number]> = [];
        for (let i = 0; i < extra.count; i++) {
            const value = valueAt(extra, i);
            if (Array.isArray(value)) {
                const last = value.length > 0 ? finiteNumericValue(value[value.length - 1]) : null;
                if (last !== null) lists.push([base.count + i, last]);
            } else {
                numbers[base.count + i] = finiteNumericValue(value) ?? NaN;
            }
        }
        if (lists.length > 0) {
            // A list gives the range no number, yet its point is coloured by its last item, held to the range
            // (colourStats, valueColours). The column has one number a point, so the point gets the number it is
            // coloured as: the item held to the range the other points make. Same colour, same range. With no other
            // number there is no range, and the point has no colour either.
            let min = Infinity, max = -Infinity;
            for (let i = 0; i < count; i++) {
                if (Number.isNaN(numbers[i])) continue;
                if (numbers[i] < min) min = numbers[i];
                if (numbers[i] > max) max = numbers[i];
            }
            if (min <= max) for (const [at, last] of lists) numbers[at] = Math.max(min, Math.min(max, last));
        }
        merged.value = { key, numbers };
    } else if (base.value || extra.value) {
        const values = base.value && 'values' in base.value ? [...base.value.values] : [];
        const seen = new Map(values.map((value, code) => [mark(value), code]));
        const codeOf = (value: unknown) => {
            const key = mark(value);
            let code = seen.get(key);
            if (code === undefined) {
                code = values.length;
                seen.set(key, code);
                values.push(value);
            }
            return code;
        };
        const codes = new Uint32Array(count);
        if (base.value && 'codes' in base.value) codes.set(base.value.codes);
        else codes.fill(codeOf(null), 0, base.count);
        for (let i = 0; i < extra.count; i++) codes[base.count + i] = codeOf(valueAt(extra, i));
        merged.value = { key, codes, values };
    }
    return merged;
}

export interface ColourStats {
    min: number;
    max: number;
    hasRange: boolean;
    type: 'string' | 'number';
    /** The different values of a field that is not a number, as text, in order: a value's place picks its colour. */
    uniqueValues: string[];
}

export const NO_COLOUR_STATS: ColourStats = { min: 0, max: 1, hasRange: false, type: 'string', uniqueValues: [] };

/** What a value of a field that is not a number is coloured by: itself as text, a list by its last item (the most
 * specific tag), nothing for no value or an empty list. */
export function categoryOf(value: unknown): string | null {
    if (value === undefined || value === null) return null;
    if (Array.isArray(value)) return value.length > 0 ? String(value[value.length - 1]) : null;
    return String(value);
}

/** The range of a number field's values, or the different values of another field: what the legend shows and what
 * each point's colour is worked out from. */
export function colourStats(points: ScatterPoints, isNumber: boolean): ColourStats {
    const value = points.value;
    if (!value) return isNumber ? { min: 0, max: 0, hasRange: false, type: 'number', uniqueValues: [] } : NO_COLOUR_STATS;
    if (isNumber) {
        let min = Infinity, max = -Infinity, hasRange = false;
        const take = (numeric: number | null) => {
            if (numeric === null) return;
            hasRange = true;
            if (numeric < min) min = numeric;
            if (numeric > max) max = numeric;
        };
        if ('numbers' in value) {
            for (let i = 0; i < points.count; i++) if (!Number.isNaN(value.numbers[i])) take(value.numbers[i]);
        } else {
            for (const each of value.values) take(finiteNumericValue(each));
        }
        return { min: hasRange ? min : 0, max: hasRange ? max : 0, hasRange, type: 'number', uniqueValues: [] };
    }
    const unique = new Set<string>();
    if ('numbers' in value) {
        for (let i = 0; i < points.count; i++) if (!Number.isNaN(value.numbers[i])) unique.add(String(value.numbers[i]));
    } else {
        for (const each of value.values) {
            const category = categoryOf(each);
            if (category !== null) unique.add(category);
        }
    }
    return { min: 0, max: 1, hasRange: false, type: 'string', uniqueValues: Array.from(unique).sort() };
}

/** Red, green and blue for each point, three bytes a point: `colourOf` gives a value's colour (the panel's own rule),
 * asked once for each different value, or for each point of a number column. */
export function pointColourBytes(
    points: ScatterPoints,
    colourOf: (value: unknown) => readonly [number, number, number],
): Uint8Array {
    const colours = new Uint8Array(points.count * 3);
    const value = points.value;
    if (!value || 'numbers' in value) {
        const none = colourOf(null);
        for (let i = 0; i < points.count; i++) {
            const number = value ? value.numbers[i] : NaN;
            const [r, g, b] = Number.isNaN(number) ? none : colourOf(number);
            colours[i * 3] = r; colours[i * 3 + 1] = g; colours[i * 3 + 2] = b;
        }
        return colours;
    }
    const table = new Uint8Array(value.values.length * 3);
    value.values.forEach((each, code) => table.set(colourOf(each), code * 3));
    for (let i = 0; i < points.count; i++) {
        const from = value.codes[i] * 3;
        colours[i * 3] = table[from]; colours[i * 3 + 1] = table[from + 1]; colours[i * 3 + 2] = table[from + 2];
    }
    return colours;
}

/** A sorted copy of the ids, to ask whether a sample is among the points without a set of millions of numbers. */
export function sortedIds(points: ScatterPoints): Int32Array {
    return Int32Array.from(points.ids).sort();
}

export function hasId(sorted: Int32Array, id: number): boolean {
    let low = 0, high = sorted.length - 1;
    while (low <= high) {
        const middle = (low + high) >> 1;
        if (sorted[middle] === id) return true;
        if (sorted[middle] < id) low = middle + 1;
        else high = middle - 1;
    }
    return false;
}

// ---- a value's colour ----

export const PALETTE = [
    '#e6194b', '#3cb44b', '#ffe119', '#4363d8', '#f58231', '#911eb4', '#46f0f0', '#f032e6', '#bcf60c', '#fabebe',
    '#008080', '#e6beff', '#9a6324', '#fffac8', '#800000', '#aaffc3', '#808000', '#ffd8b1', '#000075', '#808080',
];
/** A point with no value, or a number field's point with no number. */
export const NO_VALUE_COLOUR = '#52525b';
/** Every point when the map is not coloured by a field. */
export const PLAIN_COLOUR = '#3b82f6';

const hexBytes = (hex: string): [number, number, number] => {
    const value = parseInt(hex.slice(1), 16);
    return [value >> 16, (value >> 8) & 255, value & 255];
};
const PALETTE_BYTES = PALETTE.map(hexBytes);
const NO_VALUE_BYTES = hexBytes(NO_VALUE_COLOUR);

/** The colour rule of the panel, for one value: where it falls in the palette or on the red-yellow-green scale. */
export interface ValueColours {
    /** As the legend and the Canvas 2D drawing take it: `#rrggbb` or `rgb(r, g, b)`. */
    css: (value: unknown) => string;
    /** The same colour as three bytes, for the WebGL drawing. */
    bytes: (value: unknown) => readonly [number, number, number];
}

export function valueColours(stats: ColourStats): ValueColours {
    if (stats.type === 'number') {
        // Red (low) → Yellow (mid) → Green (high)
        const scale = (value: unknown): [number, number, number] | null => {
            // A list is coloured by its last item here too, though the range above takes no number from a list.
            const single = Array.isArray(value) ? (value.length > 0 ? value[value.length - 1] : null) : value;
            const number = finiteNumericValue(single);
            if (number === null || !stats.hasRange) return null;
            const range = stats.max - stats.min || 1;
            const t = Math.max(0, Math.min(1, (number - stats.min) / range));
            return [t < 0.5 ? 255 : Math.round(255 * (1 - (t - 0.5) * 2)), t < 0.5 ? Math.round(255 * t * 2) : 255, 60];
        };
        return {
            css: (value) => { const rgb = scale(value); return rgb ? `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})` : NO_VALUE_COLOUR; },
            bytes: (value) => scale(value) ?? NO_VALUE_BYTES,
        };
    }
    // The value's place among the sorted different values picks its palette slot: deterministic, and the legend
    // agrees with the points.
    const place = new Map(stats.uniqueValues.map((value, index) => [value, index]));
    const slot = (value: unknown): number | null => {
        const category = categoryOf(value);
        if (category === null) return null;
        const index = place.get(category);
        if (index !== undefined) return index % PALETTE.length;
        // A value that is not among them takes a slot by its text.
        let hash = 0;
        for (let i = 0; i < category.length; i++) hash = category.charCodeAt(i) + ((hash << 5) - hash);
        return Math.abs(hash) % PALETTE.length;
    };
    return {
        css: (value) => { const at = slot(value); return at === null ? NO_VALUE_COLOUR : PALETTE[at]; },
        bytes: (value) => { const at = slot(value); return at === null ? NO_VALUE_BYTES : PALETTE_BYTES[at]; },
    };
}
