'use client';

import type { ImgHTMLAttributes } from 'react';
import { PICTURE_TRY_DELAYS_MS } from '@/lib/picture-tries';
import { usePictureTries } from './use-picture-tries';

/** Backoff before each retry. After the last one the tile gives up and reports the failure. */
export const RETRY_DELAYS_MS = PICTURE_TRY_DELAYS_MS;

/**
 * An <img> that retries a failed load instead of staying blank.
 *
 * A grid tile's load fails transiently all the time: a lazy load the browser cancelled mid-scroll,
 * a VPN hiccup, a cold S3 fetch that took too long. A plain <img> then shows nothing until the tile
 * is unmounted and remounted — users discovered that "switching the view fixes it". This retries
 * up to RETRY_DELAYS_MS.length times; each retry carries a `retry=N` query param so the browser
 * issues a fresh request (the media endpoint ignores unknown params, so the server-side cache key
 * is unchanged). Only when the last retry has failed does the caller's onError run — a failure that
 * survives retries is the one worth a session check, and one event per tile instead of one per blip
 * keeps the /api/auth/me storm away.
 */
export function RetryImg({ src, alt = '', onError, ...rest }: Omit<ImgHTMLAttributes<HTMLImageElement>, 'src'> & { src: string }) {
    const { src: trySrc, attempt, failed, setElement, onError: onTryError } = usePictureTries(src, onError);
    if (failed) {
        // Retries exhausted: say so. It was a blank square with the browser's 16 px broken-image
        // glyph, indistinguishable from a tile still loading.
        return (
            <div
                className={`${rest.className ?? ''} flex items-center justify-center bg-zinc-900 text-[11px] text-zinc-500`}
                style={rest.style}
                data-testid="media-unavailable"
                title="This sample's media could not be loaded"
            >
                Unavailable
            </div>
        );
    }
    return (
        // eslint-disable-next-line @next/next/no-img-element -- authenticated media proxy, next/image not applicable
        <img
            {...rest}
            ref={setElement}
            alt={alt}
            src={trySrc}
            data-retry-attempt={attempt || undefined}
            onError={onTryError}
        />
    );
}
