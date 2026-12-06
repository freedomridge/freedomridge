// The masks of a list (contract g13): a field whose value is a list of {maskPath, label, id, pixel_value?, ...}, and
// the masks of a box field's boxes that name a maskPath. What can be drawn, and which file each mask is asked for
// under. No browser interface here: the sample view uses it, and the grid uses the very same functions.
import { getSampleMediaUrl } from './media-utils';

/** Why a mask of a list cannot be drawn (rule 1.7), or that the page's check of itself failed for a packed one. */
export type MaskProblem =
    | 'no-picture'
    | 'no-id'
    | 'duplicate-id'
    | 'inexact-id'
    | 'bad-id'
    | 'bad-pixel-value';

const PROBLEM_TEXT: Record<MaskProblem | 'failed' | 'unchecked', string> = {
    'no-picture': 'Cannot be drawn: no maskPath (it names no picture)',
    'no-id': 'Cannot be drawn: no id',
    'duplicate-id': 'Cannot be drawn: an id another element of the list has',
    'inexact-id': 'Cannot be drawn: an id the page cannot hold exactly (a number past 2^53)',
    'bad-id': 'Cannot be drawn: an id that is neither text nor a whole number',
    'bad-pixel-value': 'Cannot be drawn: a pixel_value that is no whole number from 1 to 255',
    failed: 'The file could not be loaded',
    unchecked: 'Packed: cannot be read exactly in this browser',
};

/** The plain words a mask's mark says: a problem of maskProblems, a file that failed, or a packed mask the page's check
 * of itself says this browser cannot read exactly. */
export function maskProblemText(problem: MaskProblem | 'failed' | 'unchecked'): string {
    return PROBLEM_TEXT[problem];
}

function asObject(element: unknown): Record<string, unknown> | null {
    return element !== null && typeof element === 'object' && !Array.isArray(element)
        ? element as Record<string, unknown> : null;
}

/** Whether an element of a list names a mask's picture (a mask of a masks list, or a box with a mask). */
export function hasMask(element: unknown): boolean {
    const object = asObject(element);
    return object !== null && 'maskPath' in object;
}

/** The id's text as the page names the element to the server (`element=`): text as it is, a whole number by String().
 * Null for an id that names no element exactly: none, a number past what the page holds exactly, anything else. */
export function maskIdText(id: unknown): string | null {
    if (typeof id === 'string') return id;
    if (typeof id === 'number' && Number.isSafeInteger(id)) return String(id);
    return null;
}

/** A packed mask's number: its `pixel_value`, a whole number from 1 to 255 (3.0 is 3). Null when it has none (or null):
 * the whole picture is the mask. Undefined when it is no such number (a text "3" included): it cannot be drawn. */
export function maskPixelValue(element: unknown): number | null | undefined {
    const value = asObject(element)?.pixel_value;
    if (value === undefined || value === null) return null;
    return typeof value === 'number' && Number.isInteger(value) && value >= 1 && value <= 255 ? value : undefined;
}

/**
 * Whether each element of a list can be drawn as a mask (rule 1.7): null when it can, else why not. The one function
 * that says it, in the sample view and in the grid. `boxes` is a box field's list, where an element without a maskPath
 * is a box with no mask, not a mask: its entry is null and the masks pass it by (maskFiles).
 */
export function maskProblems(elements: readonly unknown[], boxes = false): (MaskProblem | null)[] {
    const named = new Map<string, number>();
    for (const element of elements) {
        const text = maskIdText(asObject(element)?.id);
        if (text !== null) named.set(text, (named.get(text) ?? 0) + 1);
    }
    return elements.map(element => {
        const object = asObject(element);
        if (object === null || typeof object.maskPath !== 'string' || object.maskPath === '') {
            return boxes && (object === null || !('maskPath' in object)) ? null : 'no-picture';
        }
        if (!('id' in object)) return 'no-id';
        const id = object.id;
        if (typeof id === 'number' && Number.isInteger(id) && !Number.isSafeInteger(id)) return 'inexact-id';
        const text = maskIdText(id);
        if (text === null) return 'bad-id';
        if ((named.get(text) ?? 0) > 1) return 'duplicate-id';
        if (maskPixelValue(object) === undefined) return 'bad-pixel-value';
        return null;
    });
}

/** One picture file and the masks of the list it holds, asked for once under the address of the first element in the
 * list that names it and can be drawn (rules 4.4 and 9.7). */
export interface MaskFile {
    path: string;
    /** The id's text of the element whose address the file is asked for under. */
    address: string;
    /** The list positions of the drawable masks this file holds, in list order. */
    elements: number[];
}

/** The files of a list's drawable masks, in the order of the first drawable element naming each. */
export function maskFiles(elements: readonly unknown[], problems: readonly (MaskProblem | null)[]): MaskFile[] {
    const files = new Map<string, MaskFile>();
    elements.forEach((element, index) => {
        const object = asObject(element);
        if (problems[index] !== null || object === null || typeof object.maskPath !== 'string') return;
        const path = object.maskPath;
        const file = files.get(path);
        if (file) file.elements.push(index);
        else files.set(path, { path, address: maskIdText(object.id) as string, elements: [index] });
    });
    return [...files.values()];
}

/** Where one mask's file is asked for: the media route with `element`, a version's with its version_id. */
export function maskElementUrl(sampleId: number | string, field: string, address: string, versionId?: number): string {
    const url = getSampleMediaUrl(sampleId, `${field}.maskPath`, undefined, undefined, undefined, versionId);
    return `${url}&${new URLSearchParams({ element: address })}`;
}
