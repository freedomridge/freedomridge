// The grid's mask requests, page-wide (contract g13, rule 5.4): at most 16 at once across every cell of the page,
// the cells on the screen first, and what a cell had waiting dropped when it goes (a request of its already made is
// given up). No browser interface but AbortController, so a test drives it without a page.

/** Mask requests at once across all the page's cells (rule 5.4: 6 is too few; 32 and 64 finish no sooner and push the
 * images back). */
export const GRID_MASK_REQUESTS = 16;

/** Workers for the grid's masks: half the client's threads, at least 2 and at most 4 (rule 5.4). */
export function gridWorkerCount(threads: number): number {
    return Math.min(4, Math.max(2, Math.floor((threads || 2) / 2)));
}

interface Entry {
    owner: string;
    priority: () => number;
    run: (signal: AbortSignal) => Promise<unknown>;
    controller: AbortController;
    resolve: (value: unknown) => void;
    reject: (error: unknown) => void;
    order: number;
}

/** The reason a request of a cell that went is given up with: never asked again, never a failed file. */
export class Dropped extends Error {
    constructor() {
        super('The cell that asked for this mask is gone');
        this.name = 'AbortError';
    }
}

// An open sample goes first (contract g13, rule 11.9): from the moment the sample view starts asking for a sample's
// masks until each is drawn or has failed, the grid starts no further mask request; those on their way finish.
let samplesOpen = 0;
const resumes = new Set<() => void>();

/** The sample view holds the grid's mask requests while it asks for its own; the release lets the grid go on where it
 * was (once every hold is released). */
export function holdGridRequests(): () => void {
    samplesOpen++;
    let released = false;
    return () => {
        if (released) return;
        released = true;
        samplesOpen--;
        if (samplesOpen === 0) for (const resume of [...resumes]) resume();
    };
}

/** Whether an open sample holds the grid's mask requests now. */
export function gridRequestsHeld(): boolean {
    return samplesOpen > 0;
}

export class MaskRequestQueue {
    private readonly waiting: Entry[] = [];
    private readonly active = new Set<Entry>();
    private made = 0;

    /** `heldBy` (the grid's: gridRequestsHeld) holds the start of further requests while it answers true. */
    constructor(private readonly limit = GRID_MASK_REQUESTS, private readonly heldBy: () => boolean = () => false) {
        resumes.add(() => this.next());
    }

    get running(): number {
        return this.active.size;
    }

    get queued(): number {
        return this.waiting.length;
    }

    /**
     * Ask for one request of a cell (`owner`): `run` is started when a slot is free, with a signal that aborts when the
     * cell goes, and the slot is held until it settles. Of the waiting requests the one with the lowest `priority()`
     * (read when a slot frees: 0 for a cell on the screen) goes first, then the oldest.
     */
    request<T>(owner: string, priority: () => number, run: (signal: AbortSignal) => Promise<T>): Promise<T> {
        return new Promise<T>((resolve, reject) => {
            this.waiting.push({
                owner,
                priority,
                run,
                controller: new AbortController(),
                resolve: resolve as (value: unknown) => void,
                reject,
                order: this.made++,
            });
            this.next();
        });
    }

    /** A cell goes: what it had waiting is dropped, and its requests running are given up. Each settles rejected with
     * Dropped. */
    drop(owner: string): void {
        for (let i = this.waiting.length - 1; i >= 0; i--) {
            if (this.waiting[i].owner !== owner) continue;
            const [entry] = this.waiting.splice(i, 1);
            entry.reject(new Dropped());
        }
        for (const entry of this.active) {
            if (entry.owner === owner) entry.controller.abort(new Dropped());
        }
    }

    private next(): void {
        while (this.active.size < this.limit && this.waiting.length > 0 && !this.heldBy()) {
            let best = 0;
            let bestPriority = this.waiting[0].priority();
            for (let i = 1; i < this.waiting.length; i++) {
                const priority = this.waiting[i].priority();
                if (priority < bestPriority || (priority === bestPriority && this.waiting[i].order < this.waiting[best].order)) {
                    best = i;
                    bestPriority = priority;
                }
            }
            const [entry] = this.waiting.splice(best, 1);
            this.active.add(entry);
            let started: Promise<unknown>;
            try {
                started = entry.run(entry.controller.signal);
            } catch (error) {
                started = Promise.reject(error);
            }
            started.then(
                value => entry.resolve(value),
                error => entry.reject(entry.controller.signal.aborted ? new Dropped() : error),
            ).finally(() => {
                this.active.delete(entry);
                this.next();
            });
        }
    }
}
