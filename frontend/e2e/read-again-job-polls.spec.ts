// A long action's job polls (contract g18, rule 4): a poll that gets a network error or a 5xx is no news; the page
// polls on at its own pace, one request a second, until the job ends, and the action fails only when the job does or
// on a 4xx. Written from the contract, not from the code. Its section 2's test 4.
//
// The long action: creating a concept from a selection (the Concepts panel), the cheapest one this suite runs. The
// 12-sample fixture always finishes inside five seconds, so the real endpoint is asked for its immediate 202
// (`wait=false`, as e2e/long-action-jobs.spec.ts does): the job is real, and only the page's polls of it
// (GET /api/jobs/<id>) are lost, refused or answered. A concept's job ends by refreshing every page open on its
// dataset, so the spec makes its own copy of the fixture.
//
// Pictures are not this spec's subject. The fixture's files are on no storage, so the server refuses them, and each
// grid tile would end "Unavailable" by itself 7.8 s after it mounts, whenever that falls: every picture is answered
// with a small one, and the check of what the page showed leaves `media-unavailable` out.
// The page polls as soon as the 202 has come, and a 404 fails the action at once: the first poll's answer is held
// until the test has seen the action in progress ("Creating…"), so that no state the test waits for lasts only
// milliseconds.
import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE, expandField, expectTotal, gotoDataset } from './helpers';
import { adminLogin, createFixtureDataset, deleteDatasetAndWait } from './api';
import {
    Gate, NO_FURTHER_ASK_MS, endRoutes, expectConsoleSilent, expectNothingShown, ignore, routePictures, watchPage,
    type PageWatch,
} from './read-again-helpers';

test.use({ storageState: AUTH_STATE });

let cookie = '';
let datasetId = 0;
let watch: PageWatch;

test.beforeAll(async () => {
    test.setTimeout(120_000);
    cookie = await adminLogin();
    datasetId = await createFixtureDataset(cookie, `e2e-read-again-polls-${Date.now()}`);
});

test.afterAll(async () => {
    test.setTimeout(120_000);
    if (datasetId) await deleteDatasetAndWait(cookie, datasetId, 90_000);
});

test.beforeEach(async ({ page }) => {
    watch = await watchPage(page);
    await routePictures(page, () => false, () => false);
});

test.afterEach(async ({ page }) => {
    await endRoutes(page);
});

const OUTAGE_MS = 10_000;
const RESTARTING = 'e2e: the server is restarting';
/** What the page shows today when a concept's job poll fails: the poll's error, or the action's own words. */
const ACTION_FAILED = new RegExp(`Failed to fetch|Could not read job status|Failed to create concept|${RESTARTING}`);

/** Selects the six train samples and opens the Concepts panel (as e2e/long-action-jobs.spec.ts). */
async function selectTrainAndOpenConcepts(page: Page) {
    await gotoDataset(page, datasetId);
    await expectTotal(page, 12);
    await expandField(page, 'split');
    await page.getByTestId('panel-filters').getByRole('checkbox', { name: 'train' }).check();
    await page.getByTestId('apply-filters').click();
    await expectTotal(page, 6);
    await page.getByTestId('grid-select-all').click();
    await page.getByTestId('panel-filters').getByTestId('panel-type-select').selectOption('concepts');
    await expect(page.getByTestId('concept-create')).toContainText('(6)');
}

interface Poll { at: number; answer: 'lost' | 'refused' | 'answered' | 'not found' }

interface Action { polls: Poll[]; firstPoll: Gate }

/** Routes the concept's create to its immediate 202 and each job poll to `answer` (given the milliseconds since the
 * first poll), counting the polls. The first poll's answer waits at `firstPoll` until the test opens it. */
async function routeAction(page: Page, answer: (sinceFirst: number) => Poll['answer']): Promise<Action> {
    await page.route('**/api/datasets/*/concepts', route => {
        if (route.request().method() !== 'POST') return route.continue().catch(ignore);
        return route.continue({ url: `${route.request().url()}?wait=false` }).catch(ignore);
    });
    const polls: Poll[] = [];
    const firstPoll = new Gate();
    await page.route(/\/api\/jobs\/[0-9a-f-]{36}$/, async route => {
        if (route.request().method() !== 'GET') return route.continue().catch(ignore);
        const at = Date.now();
        const given = answer(polls.length ? at - polls[0].at : 0);
        polls.push({ at, answer: given });
        if (polls.length === 1) await firstPoll.wait();
        const sent = given === 'lost' ? route.abort('failed')
            : given === 'refused' ? route.fulfill({ status: 503, json: { detail: RESTARTING } })
                : given === 'not found' ? route.fulfill({ status: 404, json: { detail: 'e2e: no such job' } })
                    : route.continue();
        return sent.catch(ignore);
    });
    return { polls, firstPoll };
}

/** Names a new concept and presses "From selection"; once the job's 202 has come and the action shows in progress,
 * lets the first poll's answer go. */
async function createConcept(page: Page, name: string, action: Action) {
    const accepted = page.waitForResponse(response =>
        /\/api\/datasets\/\d+\/concepts\?wait=false$/.test(response.url()) && response.request().method() === 'POST');
    await page.getByTestId('concept-name-input').fill(name);
    await page.getByTestId('concept-create').click();
    expect((await accepted).status(), 'the action runs as a job').toBe(202);
    await expect(page.getByTestId('concept-create')).toContainText('Creating…');
    action.firstPoll.open();
}

/** Checks the action ended as it does when nothing is lost: no error, the name cleared, the concept's card shown. */
async function expectActionSucceeded(page: Page, name: string, since: number) {
    await expectNothingShown(watch, since, ACTION_FAILED, ['media-unavailable']);
    await expect(page.getByTestId('concept-name-input'), 'the name is cleared, as after a success').toHaveValue('');
    await expect(page.getByTestId('concept-card').filter({ hasText: name })).toBeVisible({ timeout: 15_000 });
    expectConsoleSilent(watch, since);
}

/** Rule 4's pace: during the outage the page kept polling, about once a second (not one long wait, nor a burst). */
function expectPolledOnThrough(polls: Poll[], failed: Poll['answer']) {
    const during = polls.filter(poll => poll.answer === failed).length;
    expect(during, `polls ${failed} during the ten seconds, at one a second`).toBeGreaterThanOrEqual(5);
    expect(during, `polls ${failed} during the ten seconds, at one a second`).toBeLessThanOrEqual(15);
    expect(polls.at(-1)?.answer, 'the last poll was answered').toBe('answered');
}

test('a long action whose job polls are lost for ten seconds ends as it does when nothing is lost', async ({ page }) => {
    // Test 4, rule 4: a lost poll is no news; the action lives through the outage while its job runs on.
    test.setTimeout(90_000);
    await selectTrainAndOpenConcepts(page);
    const action = await routeAction(page, sinceFirst => (sinceFirst < OUTAGE_MS ? 'lost' : 'answered'));
    const name = `lostpolls${Date.now()}`;
    const since = Date.now();
    await createConcept(page, name, action);
    await expect(page.getByTestId('concept-create')).not.toContainText('Creating…', { timeout: OUTAGE_MS + 30_000 });
    await expectActionSucceeded(page, name, since);
    expectPolledOnThrough(action.polls, 'lost');
});

test('a long action whose job polls are answered 503 for ten seconds ends as it does when nothing is lost', async ({ page }) => {
    // Test 4, rule 4: a 5xx (the proxy while the server restarts) is no news either.
    test.setTimeout(90_000);
    await selectTrainAndOpenConcepts(page);
    const action = await routeAction(page, sinceFirst => (sinceFirst < OUTAGE_MS ? 'refused' : 'answered'));
    const name = `refusedpolls${Date.now()}`;
    const since = Date.now();
    await createConcept(page, name, action);
    await expect(page.getByTestId('concept-create')).not.toContainText('Creating…', { timeout: OUTAGE_MS + 30_000 });
    await expectActionSucceeded(page, name, since);
    expectPolledOnThrough(action.polls, 'refused');
});

test('a long action whose job poll is answered 404 fails as it does today, and polls no more', async ({ page }) => {
    // Test 4, rule 4: a 4xx fails the action. Passes today: a pin.
    test.setTimeout(90_000);
    await selectTrainAndOpenConcepts(page);
    const action = await routeAction(page, () => 'not found');
    const name = `lostjob${Date.now()}`;
    await createConcept(page, name, action);
    await expect(page.getByTestId('panel-concepts').getByText('e2e: no such job', { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(page.getByTestId('concept-create')).not.toContainText('Creating…');
    await expect(page.getByTestId('concept-name-input'), 'the name stays, as after a failure').toHaveValue(name);
    await page.waitForTimeout(NO_FURTHER_ASK_MS);  // a further poll, if one came, would have come by now
    expect(action.polls.map(poll => poll.answer), 'one poll, answered 404').toEqual(['not found']);
});
