// How a picture is asked for again after a failed load (contract g18, rule 5): as a grid tile always was (RetryImg),
// 3 more times after 0.8, 2 and 5 seconds, each try with `retry=N` on the address (the media route ignores it, and a
// new address asks the network in every browser whatever its picture cache does). Only then is the picture failed.
// A try is not made for a picture no longer wanted: an element gone from the page, a renderer unmounted.

/** The wait before each further try. After the last one the picture has failed. */
export const PICTURE_TRY_DELAYS_MS = [800, 2000, 5000] as const;

/** The address of try `attempt` (0: the first load). */
export function pictureTryUrl(src: string, attempt: number): string {
    return attempt === 0 ? src : `${src}${src.includes('?') ? '&' : '?'}retry=${attempt}`;
}

interface Timers {
    set: (run: () => void, ms: number) => unknown;
    clear: (timer: unknown) => void;
}

const browserTimers: Timers = {
    set: (run, ms) => setTimeout(run, ms),
    clear: timer => clearTimeout(timer as ReturnType<typeof setTimeout>),
};

/**
 * After try `attempt` failed (0: the first load): with a try left, waits and calls `again` if the picture is
 * `stillWanted` then; with none left, calls `gaveUp` at once. Answers a cancel for the wait.
 */
export function afterPictureFailure(
    attempt: number,
    stillWanted: () => boolean,
    again: () => void,
    gaveUp: () => void,
    timers: Timers = browserTimers,
): () => void {
    if (attempt >= PICTURE_TRY_DELAYS_MS.length) {
        gaveUp();
        return () => undefined;
    }
    const timer = timers.set(() => {
        if (stillWanted()) again();
    }, PICTURE_TRY_DELAYS_MS[attempt]);
    return () => timers.clear(timer);
}

/**
 * A picture made by script (`new Image()`, never in the page): loaded, and asked for again as above. `onLoad` hears the
 * loaded image; `onGiveUp` hears the last failure, after the last try (and only then may the page write to the
 * console). Answers a cancel: no further try, and nothing heard after it. `makeImage` and `timers` stand in for the
 * browser's in a test.
 */
export function loadScriptPicture(
    src: string,
    { crossOrigin, onLoad, onGiveUp }: {
        crossOrigin?: string;
        onLoad: (image: HTMLImageElement) => void;
        onGiveUp: (event: Event | string) => void;
    },
    makeImage: () => HTMLImageElement = () => new Image(),
    timers: Timers = browserTimers,
): () => void {
    let attempt = 0;
    let cancelled = false;
    let cancelWait: () => void = () => undefined;
    const load = () => {
        const image = makeImage();
        if (crossOrigin) image.crossOrigin = crossOrigin;
        image.onload = () => {
            if (!cancelled) onLoad(image);
        };
        image.onerror = event => {
            if (cancelled) return;
            cancelWait = afterPictureFailure(attempt, () => !cancelled, () => {
                attempt += 1;
                load();
            }, () => onGiveUp(event), timers);
        };
        image.src = pictureTryUrl(src, attempt);
    };
    load();
    return () => {
        cancelled = true;
        cancelWait();
    };
}
