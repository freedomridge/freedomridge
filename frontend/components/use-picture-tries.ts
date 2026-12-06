'use client';

import { useCallback, useEffect, useRef, useState, type SyntheticEvent } from 'react';
import { afterPictureFailure, pictureTryUrl } from '@/lib/picture-tries';

/**
 * A picture element's tries (lib/picture-tries.ts), for RetryImg and every other picture of the page that is asked for
 * again: the address of the current try, whether it has failed for good, a ref for the element (a try is not made
 * once it is gone from the page), and the element's error handler, which calls `onGiveUp` after the last try only.
 */
export function usePictureTries(src: string, onGiveUp?: (event: SyntheticEvent<HTMLImageElement>) => void) {
    const [attempt, setAttempt] = useState(0);
    const [attemptSrc, setAttemptSrc] = useState(src);
    const [failed, setFailed] = useState(false);
    const element = useRef<HTMLImageElement | null>(null);
    const setElement = useCallback((image: HTMLImageElement | null) => { element.current = image; }, []);
    const cancel = useRef<(() => void) | null>(null);
    // A new source is a new image: start the attempt count over (state adjusted during render,
    // the React-recommended form of "reset state when a prop changes").
    if (src !== attemptSrc) {
        setAttemptSrc(src);
        setAttempt(0);
        setFailed(false);
    }
    // Cancel a pending retry when the source changes or the tile unmounts.
    useEffect(() => () => cancel.current?.(), [src]);
    const onError = (event: SyntheticEvent<HTMLImageElement>) => {
        cancel.current?.();
        cancel.current = afterPictureFailure(
            attempt,
            () => element.current?.isConnected === true,
            () => setAttempt(a => a + 1),
            () => {
                setFailed(true);
                onGiveUp?.(event);
            },
        );
    };
    return { src: pictureTryUrl(src, attempt), attempt, failed, setElement, onError };
}
