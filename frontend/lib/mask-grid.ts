// The grid's masks, page-wide (contract g13, section 5): every cell's mask requests through one queue of 16, and the
// decoding, counting and painting in a few workers (half the client's threads, 2 to 4), so the page's main thread only
// puts each changed piece of a cell's picture on its canvas. The version page's own grid draws through the same.
import { maskElementUrl, maskFiles, maskPixelValue, maskProblems, type MaskFile } from './masks-list';
import { maskSelfCheck } from './mask-read';
import { fetchMask } from './mask-fetch';
import { Dropped, MaskRequestQueue, gridRequestsHeld, gridWorkerCount } from './mask-requests';
import type { PixelBox } from './mask-order';
import type { FromWorker, ToWorker } from './mask-cell.worker';


type Painted = Extract<FromWorker, { type: 'painted' }>;

/** A worker and what it holds: the files it has in hand (sent, not answered) and the cells painting on it. */
interface Slot {
    worker: Worker;
    /** It took a lost worker's place (rule 13.8: a replacement lost before it answered its replay is not replaced). */
    replacement: boolean;
    /** Its replay: the files its cells read into it again when it took the place, and how many are not answered yet. */
    replayGiven: number;
    replayLeft: number;
    /** It has answered a file (not only its check of itself, whose report can come before or after a first file). */
    answeredFile: boolean;
    lost: boolean;
    files: Set<number>;
    cells: Set<() => void>;
}

class MaskGrid {
    // Held while an open sample asks for its masks (rule 11.9).
    readonly requests = new MaskRequestQueue(undefined, gridRequestsHeld);
    private slots: Slot[] = [];
    private turn = 0;
    private messages = 0;
    private readonly replies = new Map<number, (reply: FromWorker) => void>();

    private start(index: number, cells: Set<() => void> = new Set(), replacement = false): Slot {
        const slot: Slot = {
            worker: new Worker(new URL('./mask-cell.worker.ts', import.meta.url), { type: 'module' }),
            replacement,
            replayGiven: 0,
            replayLeft: 0,
            answeredFile: false,
            lost: false,
            files: new Set(),
            cells,
        };
        slot.worker.onmessage = (event: MessageEvent<FromWorker>) => {
            const reply = event.data;
            if (reply.type === 'checked') return;
            if (slot.files.has(reply.file)) slot.answeredFile = true;
            slot.files.delete(reply.file);
            const answer = this.replies.get(reply.file);
            this.replies.delete(reply.file);
            answer?.(reply);
        };
        slot.worker.onerror = () => this.lose(index, slot);
        slot.worker.onmessageerror = () => this.lose(index, slot);
        this.slots[index] = slot;
        return slot;
    }

    /**
     * A worker failed (rules 12.13, 13.6 and 13.8): the files it had in hand count as failed, so their cells mark them,
     * and a new worker takes its place, to which its cells move and read their painted files again (its replay). A lost
     * worker is always replaced, except a replacement lost before it has answered every file of its replay (the replay
     * is then the likely cause, and another would fail alike), or, with nothing to replay, before it has answered a
     * first file (its script does not run). Then its cells' files fail, marked, as they come.
     */
    private lose(index: number, slot: Slot): void {
        if (slot.lost) return;
        slot.lost = true;
        slot.worker.terminate();
        for (const file of slot.files) {
            const answer = this.replies.get(file);
            this.replies.delete(file);
            answer?.({ type: 'failed', cell: '', file, message: 'The worker painting this file stopped' });
        }
        slot.files.clear();
        if (slot.replacement && (slot.replayLeft > 0 || (slot.replayGiven === 0 && !slot.answeredFile))) return;
        const next = this.start(index, slot.cells, true);
        for (const rebind of [...next.cells]) rebind();
    }

    /** The workers, started once (they check themselves as they start). */
    startWorkers(): void {
        if (this.slots.length > 0) return;
        const count = gridWorkerCount(typeof navigator === 'undefined' ? 2 : navigator.hardwareConcurrency);
        for (let i = 0; i < count; i++) this.start(i);
    }

    /** A worker for a cell (each of its files goes to the same one, which keeps the cell's picture): its slot. The
     * cell's `rebind` is called when that worker is replaced. */
    bind(rebind: () => void): number {
        this.startWorkers();
        let index = this.turn++ % this.slots.length;
        for (let tried = 1; tried < this.slots.length && this.slots[index].lost; tried++) index = this.turn++ % this.slots.length;
        this.slots[index].cells.add(rebind);
        return index;
    }

    unbind(index: number, rebind: () => void): void {
        this.slots[index]?.cells.delete(rebind);
    }

    /** One more file of the replay of the worker now at `index`: the function given back says it has settled. */
    replayFile(index: number): () => void {
        const slot = this.slots[index];
        slot.replayGiven++;
        slot.replayLeft++;
        let settled = false;
        return () => {
            if (settled) return;
            settled = true;
            slot.replayLeft--;
        };
    }

    post(index: number, message: ToWorker): void {
        const slot = this.slots[index];
        if (!slot.lost) slot.worker.postMessage(message);
    }

    /** Send a file to a cell's worker: settles with the worker's answer for it (failed, if the worker is lost). */
    paint(index: number, message: Omit<Extract<ToWorker, { type: 'file' }>, 'file'>): Promise<FromWorker> {
        const slot = this.slots[index];
        const file = ++this.messages;
        if (slot.lost) return Promise.resolve({ type: 'failed', cell: message.cell, file, message: 'No worker to paint this file' });
        return new Promise(resolve => {
            this.replies.set(file, resolve);
            slot.files.add(file);
            slot.worker.postMessage({ ...message, file } satisfies ToWorker);
        });
    }
}

let grid: MaskGrid | null = null;
let runs = 0;

/** Get the grid's queue and workers ready before the first cell asks (a cell with masks to show, its image loading). */
export function prepareCellMasks(): void {
    grid ??= new MaskGrid();
    grid.startWorkers();
}

export interface CellMasks {
    sampleId: number;
    versionId?: number;
    field: string;
    elements: readonly unknown[];
    /** A box field's list, where an element without a maskPath is a box with no mask. */
    boxes: boolean;
    /** The cell's picture: the size of its image as the cell shows it. */
    width: number;
    height: number;
    /** Each element's colour, RGB, in list order. */
    colors: [number, number, number][];
    alpha: number;
    /** 0 for a cell on the screen, more for one mounted beyond it: the lower is asked for first. */
    priority: () => number;
    /** A piece of the cell's picture changed: its box and RGBA, row by row. */
    onPaint: (box: PixelBox, pixels: Uint8ClampedArray) => void;
    /** The masks not drawn: their file failed, or they are packed and this browser can't read them exactly. */
    onMissing: (missing: { failed: number[]; unchecked: number[] }) => void;
    /** Every read of the cell has settled: its masks are drawn, but those onMissing names. */
    onDone: () => void;
}

/**
 * Draw a cell's masks (rules 5.2 to 5.4): each distinct file its list names asked for once, under the address of rule
 * 4.4, whole; painted by a worker, in rule 4.3's order. `stop()` when the cell goes: what it had waiting is dropped,
 * its requests running are given up, and its worker lets go of its picture.
 */
export function drawCellMasks(cell: CellMasks): { stop: () => void } {
    const { elements, boxes } = cell;
    const problems = maskProblems(elements, boxes);
    const files = maskFiles(elements, problems);
    if (files.length === 0) {
        cell.onDone();
        return { stop: () => undefined };
    }
    grid ??= new MaskGrid();
    const page = grid;
    const id = `${cell.field}:${cell.sampleId}:${++runs}`;
    const begin: ToWorker = {
        type: 'begin', cell: id, width: cell.width, height: cell.height, masks: elements.length,
        colors: cell.colors.flat(), alpha: cell.alpha,
    };
    // The files the worker holds the masks of: read again into a worker that takes a lost one's place.
    const painted = new Map<MaskFile, number[]>();
    const rebind = () => {
        if (stopped) return;
        // The picture shown is the new worker's (rule 13.8): the lost one's is cleared, then the replay paints.
        cell.onPaint({ x0: 0, y0: 0, x1: cell.width - 1, y1: cell.height - 1 }, new Uint8ClampedArray(cell.width * cell.height * 4));
        // The new worker holds no share: those a tie needs are asked for again (rule 13.8).
        sharesAsked.clear();
        page.post(slot, begin);
        const again = [...painted];
        painted.clear();
        for (const [file, indices] of again) read(file, indices, false, page.replayFile(slot));
    };
    const slot = page.bind(rebind);
    page.post(slot, begin);
    let stopped = false;
    const failed = new Set<number>();
    const unchecked = new Set<number>();
    const report = () => {
        if (!stopped) cell.onMissing({ failed: [...failed].sort((a, b) => a - b), unchecked: [...unchecked].sort((a, b) => a - b) });
    };
    const fileOf = new Map<number, MaskFile>(files.flatMap(file => file.elements.map(index => [index, file] as const)));
    const valueOf = (index: number) => maskPixelValue(elements[index]) ?? null;
    const sharesAsked = new Set<number>();
    const reads = new Set<Promise<void>>();
    const finish = () => {
        page.post(slot, { type: 'end', cell: id });
        page.unbind(slot, rebind);
        cell.onDone();
    };

    const read = (file: MaskFile, indices: number[], sharesOnly: boolean, replayed?: () => void) => {
        const url = maskElementUrl(cell.sampleId, cell.field, file.address, cell.versionId);
        const done: Promise<void> = page.requests
            .request(id, cell.priority, signal => fetchMask(url, signal, sharesOnly ? 'force-cache' : undefined))
            .then(blob => (stopped ? null : page.paint(slot, {
                type: 'file', cell: id, blob, masks: indices.map(index => ({ index, value: valueOf(index) })), sharesOnly,
            })))
            .then(reply => {
                if (!reply || stopped) return;
                if (reply.type === 'failed') throw new Error(reply.message);
                if (!sharesOnly) painted.set(file, indices);
                answer(reply as Painted);
            })
            .catch(error => {
                if (stopped || error instanceof Dropped) return;
                if (!sharesOnly) {
                    for (const index of indices) failed.add(index);
                    report();
                }
            })
            .finally(() => {
                replayed?.();
                reads.delete(done);
                if (reads.size === 0 && !stopped) finish();
            });
        reads.add(done);
    };

    const answer = (reply: Painted) => {
        if (reply.box && reply.pixels) cell.onPaint(reply.box, reply.pixels);
        if (reply.unchecked.length > 0) {
            for (const index of reply.unchecked) unchecked.add(index);
            report();
        }
        // A tie waits on the share of masks read before: their files are read again (from the browser's kept answer).
        const byFile = new Map<MaskFile, number[]>();
        for (const index of reply.needShares) {
            const file = fileOf.get(index);
            if (sharesAsked.has(index) || !file) continue;
            sharesAsked.add(index);
            byFile.set(file, [...(byFile.get(file) ?? []), index]);
        }
        for (const [file, indices] of byFile) read(file, indices, true);
    };

    void (async () => {
        // A packed mask is drawn only where the page reads its picture's numbers exactly (rule 1.3), and its worker too.
        const packed = files.some(file => file.elements.some(index => valueOf(index) !== null));
        const exact = packed ? await maskSelfCheck() : true;
        if (stopped) return;
        for (const file of files) {
            const indices = file.elements.filter(index => exact || valueOf(index) === null);
            for (const index of file.elements) if (!indices.includes(index)) unchecked.add(index);
            if (indices.length > 0) read(file, indices, false);
        }
        if (unchecked.size > 0) report();
        if (reads.size === 0) finish();
    })();

    return {
        stop: () => {
            if (stopped) return;
            stopped = true;
            page.requests.drop(id);
            page.post(slot, { type: 'end', cell: id });
            page.unbind(slot, rebind);
        },
    };
}
