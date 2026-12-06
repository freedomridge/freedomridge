// The snapshot browser with a mocked API, for the builder's tests of the grid's masks (contract g13, section 5): a
// version's samples, each a cell of the version page's own grid (every overlay on, whole images), and their mask files.
import { expect, type Locator, type Page, type Request, type Route } from '@playwright/test';
import { png } from './masks-list-build-png';

export interface Saved { id: number; metadata: Record<string, unknown>; width?: number; height?: number }

/** A mask file by its path: its bytes, or a status to answer instead, or a function that answers the request. */
export type MaskAnswer = Buffer | number | ((route: Route, url: URL) => Promise<void>);

export interface Media {
    /** Every mask request made, as `<sample> <element>`, in order. */
    asked: string[];
    /** Mask requests the mock holds unanswered now (a held answer), the page not having given them up. */
    held: Route[];
    /** The most mask requests in flight at once: asked and not yet answered or given up by the page. */
    most: () => number;
    inFlight: () => number;
    /** Answer every held request, or those whose address `which` takes. */
    release: (which?: (url: URL) => boolean) => Promise<void>;
}

const OPAQUE = { opacity: 1 };

export async function mockVersion(
    page: Page,
    samples: Saved[],
    files: Record<string, MaskAnswer>,
    options: { colors?: Record<string, unknown>; hold?: boolean; total?: number; opacity?: Record<string, unknown> | null } = {},
): Promise<Media> {
    const asked: string[] = [];
    const held: Route[] = [];
    // A mask request is in flight from the moment the mock sees it until it is answered or the page gives it up.
    const flying = new Set<Request>();
    let most = 0;
    const images = new Map(samples.map(s => [s.id, png({ width: s.width ?? 40, height: s.height ?? 30, colorType: 2, samples: () => [90, 90, 90] })]));
    page.on('requestfinished', request => flying.delete(request));
    page.on('requestfailed', request => {
        // Given up by the page (its cell went): no longer in flight, nor held for an answer.
        flying.delete(request);
        const index = held.findIndex(route => route.request() === request);
        if (index >= 0) held.splice(index, 1);
    });
    await page.route('**/api/**', async route => {
        const url = new URL(route.request().url());
        const media = url.pathname.match(/^\/api\/samples\/(\d+)\/media$/);
        if (url.pathname === '/api/auth/me') {
            await route.fulfill({ json: { id: 1, username: 'viewer', role: 'guest' } });
        } else if (url.pathname === '/api/datasets/1/versions/41') {
            await route.fulfill({
                json: {
                    id: 41, name: 'masks', sample_count: samples.length, include_metadata: true, snapshot_format: 3,
                    created_at: '2026-12-05T12:00:00Z',
                    dataset_snapshot: {
                        name: 'Masks', media_fields: ['filepath'], grid_media_field: 'filepath', modal_media_field: 'filepath',
                        segmentation_config: { color_scheme: { fields: options.colors ?? {} } },
                        fields: ['instances', 'boxes', 'other'].map(name => ({
                            field_name: name, field_type: 'list', overlay_config: options.opacity === undefined ? OPAQUE : options.opacity,
                        })),
                    },
                },
            });
        } else if (url.pathname === '/api/datasets/1/versions/41/views') {
            await route.fulfill({ json: { views: [] } });
        } else if (url.pathname === '/api/datasets/1/versions/41/samples') {
            const offset = Number(url.searchParams.get('offset') ?? 0);
            const limit = Number(url.searchParams.get('limit') ?? 60);
            const items = samples.slice(offset, offset + limit)
                .map(s => ({ id: s.id, metadata: s.metadata, version_id: 41, filepath: `${s.id}.png`, media_type: 'image', tags: [] }));
            await route.fulfill({ json: { items, total: options.total ?? samples.length } });
        } else if (media) {
            const field = url.searchParams.get('field');
            const id = Number(media[1]);
            if (!field) {
                await route.fulfill({ contentType: 'image/png', body: images.get(id) as Buffer });
                return;
            }
            const element = url.searchParams.get('element');
            asked.push(`${id} ${element}`);
            flying.add(route.request());
            most = Math.max(most, flying.size);
            const sample = samples.find(s => s.id === id);
            const list = (sample?.metadata[field.replace(/\.maskPath$/, '')] ?? []) as Record<string, unknown>[];
            const named = list.filter(e => e && typeof e === 'object' && String(e.id) === element);
            const answer = named.length === 1 ? files[String(named[0].maskPath)] : undefined;
            if (options.hold) {
                held.push(route);
                return;
            }
            await answerWith(route, url, answer);
        } else {
            await route.fulfill({ status: 404, json: { detail: 'No live data in this test' } });
        }
    });
    const answerWith = async (route: Route, url: URL, answer: MaskAnswer | undefined) => {
        try {
            if (typeof answer === 'function') await answer(route, url);
            else if (answer === undefined || typeof answer === 'number') {
                await route.fulfill({ status: typeof answer === 'number' ? answer : 404, json: { detail: 'no value for field' } });
            } else await route.fulfill({ contentType: 'image/png', body: answer });
        } catch {
            // The page gave the request up meanwhile (its cell went): nothing to answer.
        }
    };
    return {
        asked,
        held,
        most: () => most,
        inFlight: () => flying.size,
        release: async (which?: (url: URL) => boolean) => {
            const answering = held.filter(route => !which || which(new URL(route.request().url())));
            for (const route of answering) held.splice(held.indexOf(route), 1);
            for (const route of answering) {
                const url = new URL(route.request().url());
                const id = Number(url.pathname.split('/')[3]);
                const field = url.searchParams.get('field') as string;
                const sample = samples.find(s => s.id === id);
                const list = (sample?.metadata[field.replace(/\.maskPath$/, '')] ?? []) as Record<string, unknown>[];
                const named = list.filter(e => e && typeof e === 'object' && String(e.id) === url.searchParams.get('element'));
                await answerWith(route, url, named.length === 1 ? files[String(named[0].maskPath)] : undefined);
            }
        },
    };
}

/** The version page with its grid of saved samples. */
export async function openVersion(page: Page) {
    await page.goto('/datasets/1/versions/41');
    await expect(page.getByRole('button', { name: /^Open saved sample / }).first()).toBeVisible({ timeout: 20_000 });
}

/** A saved sample's cell on the version page. */
export function cell(page: Page, id: number): Locator {
    return page.getByRole('button', { name: `Open saved sample ${id}`, exact: true });
}

export async function canvasPixels(canvas: Locator): Promise<number[]> {
    return canvas.evaluate((c: HTMLCanvasElement) => Array.from(c.getContext('2d')!.getImageData(0, 0, c.width, c.height).data));
}

export function rgb(hex: string): number[] {
    return [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
}
