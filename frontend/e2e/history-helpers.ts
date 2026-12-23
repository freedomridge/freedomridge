import { test, expect, type Page } from '@playwright/test';

/** Whether the app is served by its production build (`next start`), as the local CI's browser job serves it. */
export const PRODUCTION_BUILD = process.env.FRIDGE_E2E_PRODUCTION_BUILD === '1';

/**
 * A Back or Forward. Under the production build any error fails the test. Under the development server two of its
 * router's ways are allowed for, and nothing else:
 * - it may start, and at once cancel, a navigation of its own right after a traversal; the traversal still completes,
 *   but Playwright reports net::ERR_ABORTED;
 * - after a traversal that made it ask the server again, it may load the page anew (a browser navigation); a traversal
 *   asked for while that document loads fails with "Not attached to an active page". It is asked for once more when
 *   the new document has loaded, and a second error fails the test. Each retry is recorded in the test's annotations.
 * The checks after each traversal name that entry's own content (its history entry's key where it has one), so a
 * traversal made twice fails them.
 *
 * Returns whether the traversal was asked for again, on a new document of the page.
 */
export async function traverse(page: Page, direction: 'back' | 'forward'): Promise<boolean> {
    const move = () => (direction === 'back' ? page.goBack() : page.goForward());
    // Armed before the traversal: the page's load event comes only from a new document, never from a traversal within
    // one, so it cannot be answered by the document already shown.
    let loads = 0;
    const loaded = () => { loads += 1; };
    page.on('load', loaded);
    try {
        await move();
        return false;
    } catch (error) {
        if (PRODUCTION_BUILD || !(error instanceof Error)) throw error;
        if (error.message.includes('net::ERR_ABORTED')) return false;
        if (!error.message.includes('Not attached to an active page')) throw error;
        await expect.poll(() => loads, { message: 'the page\'s new document loaded' }).toBeGreaterThan(0);
        const description = `${direction} asked for again after: ${error.message.split('\n')[0]}`;
        test.info().annotations.push({ type: 'traversal retried', description });
        console.log(`traversal retried: ${description}`);
        await move();
        return true;
    } finally {
        page.off('load', loaded);
    }
}
