// Asking for one mask file (contract g13, rules 5.4, 9.13 and 10.12), the same in the sample view and in a cell: a 429
// or 503 is asked for again after the wait it names (brought into 1 to 300 seconds) up to 3 times, a network error
// once, and a request the page gave up itself never. Only then does a file count as failed.
import { retryAfterMs } from './mask-reads';

const REFUSAL_RETRIES = 3;
const NETWORK_RETRIES = 1;

function pause(ms: number, signal: AbortSignal): Promise<void> {
    return new Promise((resolve, reject) => {
        if (signal.aborted) {
            reject(signal.reason);
            return;
        }
        const timer = setTimeout(resolve, ms);
        signal.addEventListener('abort', () => { clearTimeout(timer); reject(signal.reason); }, { once: true });
    });
}

/** A mask's file, or a throw once the answer is no file after the asking again above. `fetchImpl` stands in for the
 * browser's fetch in a test. */
export async function fetchMask(
    url: string,
    signal: AbortSignal,
    cache?: RequestCache,
    fetchImpl: typeof fetch = fetch,
): Promise<Blob> {
    let refusals = 0;
    let errors = 0;
    for (;;) {
        let response: Response;
        let blob: Blob | null = null;
        try {
            response = await fetchImpl(url, { signal, cache });
            // The body read too: one cut in mid-read is a network error, asked for again once.
            if (response.ok) blob = await response.blob();
        } catch (error) {
            if (signal.aborted || errors++ >= NETWORK_RETRIES) throw error;
            continue;
        }
        if (blob) return blob;
        // A refused or failed answer's body is not read: let it go before the wait or the failure.
        await response.body?.cancel().catch(() => undefined);
        if ((response.status === 429 || response.status === 503) && refusals++ < REFUSAL_RETRIES) {
            await pause(retryAfterMs(response.headers.get('Retry-After')), signal);
            continue;
        }
        throw new Error(`The mask's file answered ${response.status}`);
    }
}
