// How a field's mask files are read in the sample view (contract g13, rules 4.4, 5.4 and 10.6, 10.12), with no
// browser interface, so a test drives it without a page: one limiter for every read of the field, loading and reading
// again alike, and the wait a refused request names.

/** Reads at once for one field's masks: each holds its whole decoded picture until its masks are painted, so this is
 * also the most pictures held at any moment (rules 4.4, 10.6). */
export const MASK_READS = 6;

/** One file to read and the masks wanted of it (list positions); `again` when they are read again from the
 * browser's kept answer (hiding or showing a mask). */
export interface MaskRead<F> {
    file: F;
    indices: number[];
    again: boolean;
}

interface Entry<F> extends MaskRead<F> {
    settle: { resolve: () => void; reject: (error: unknown) => void };
    done: Promise<void>;
}

/**
 * At most `limit` reads run at once, in the order asked for; the rest wait their turn. A read counts from its start
 * until `run` settles, which for the sample view is once its masks are painted and its picture let go. A file already
 * waiting takes the masks asked of it later (each once), and is read once; a file being read now is asked again after.
 */
export class MaskReadQueue<F> {
    private readonly waiting: Entry<F>[] = [];
    private active = 0;
    private closed = false;

    constructor(private readonly run: (read: MaskRead<F>) => Promise<void>, private readonly limit = MASK_READS) {}

    /** Reads now running. */
    get running(): number {
        return this.active;
    }

    /** Reads waiting their turn. */
    get queued(): number {
        return this.waiting.length;
    }

    /** Ask for the masks `indices` of `file`: settles when the read that takes them has settled. */
    request(file: F, indices: number[], again = false): Promise<void> {
        const waiting = this.waiting.find(entry => entry.file === file);
        if (waiting) {
            for (const index of indices) if (!waiting.indices.includes(index)) waiting.indices.push(index);
            waiting.again &&= again;  // a loading read stays one, asked of the network as loading reads are
            return waiting.done;
        }
        let settle!: Entry<F>['settle'];
        const done = new Promise<void>((resolve, reject) => { settle = { resolve, reject }; });
        this.waiting.push({ file, indices: [...indices], again, settle, done });
        this.next();
        return done;
    }

    /** Drops what waits (each settles rejected) and starts nothing more; reads running end as `run` lets them. */
    close(reason: unknown = new Error('Mask reads closed')): void {
        this.closed = true;
        for (const entry of this.waiting.splice(0)) entry.settle.reject(reason);
    }

    private next(): void {
        while (!this.closed && this.active < this.limit && this.waiting.length > 0) {
            const entry = this.waiting.shift() as Entry<F>;
            this.active++;
            let started: Promise<void>;
            try {
                started = this.run({ file: entry.file, indices: entry.indices, again: entry.again });
            } catch (error) {
                started = Promise.reject(error);
            }
            started.then(entry.settle.resolve, entry.settle.reject).finally(() => {
                this.active--;
                this.next();
            });
        }
    }
}

/** The longest a refused mask request waits before it is asked again (rule 10.12, as contract g16 for a mirror's). */
const RETRY_AFTER_MAX_S = 300;

/** The wait a 429 or 503 names (`Retry-After`: seconds, or an HTTP date), brought into 1 to 300 seconds: less than one
 * (0, a date past) is one, more than 300 is 300, none or one that can't be read is one. In milliseconds. */
export function retryAfterMs(header: string | null, now = Date.now()): number {
    const text = header?.trim() ?? '';
    let seconds = 1;
    if (/^[+-]?\d+(\.\d+)?$/.test(text)) {
        seconds = Number(text);
    } else if (text) {
        const date = Date.parse(text);
        if (!Number.isNaN(date)) seconds = (date - now) / 1000;
    }
    return Math.min(RETRY_AFTER_MAX_S, Math.max(1, seconds)) * 1000;
}
