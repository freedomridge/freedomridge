import { test, expect, type Page } from '@playwright/test';
import { AUTH_STATE } from './helpers';

test.use({ storageState: AUTH_STATE });

// The dialog polls GET /api/datasets/creation every 3 s while it is open, so a route stood in here must be taken out
// before the context closes: a request still in flight at the end of the test would fail the whole suite.
test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: 'ignoreErrors' });
});

const BUSY = 'An index is being built on dataset \'spec-busy\', field \'license\' (waiting for other database work to finish, 2 min). A dataset can be created when it ends.';

async function openDialog(page: Page) {
    await page.goto('/');
    await page.getByRole('button', { name: 'New Dataset', exact: true }).click();
    const dialog = page.getByRole('dialog');
    return {
        dialog,
        nameInput: dialog.getByLabel('Name', { exact: true }),
        submit: dialog.getByRole('button', { name: 'Create Dataset', exact: true }),
    };
}

test('Create is disabled with the reason while something holds the locks, and comes back by itself', async ({ page }) => {
    let ready = false;
    await page.route('**/api/datasets/creation', route => route.fulfill({
        json: ready
            ? { ready: true, blockers: [], message: null }
            : {
                ready: false,
                blockers: [{ kind: 'index_build', description: BUSY, running_seconds: 120, progress: null }],
                message: BUSY,
            },
    }));
    const { dialog, nameInput, submit } = await openDialog(page);
    const note = dialog.getByRole('status');
    // Create is enabled until the first status answer arrives, so the note comes first.
    await expect(note).toContainText(BUSY);
    await expect(submit).toBeDisabled();
    // The name can be typed meanwhile.
    await nameInput.fill('typed while waiting');
    await expect(nameInput).toHaveValue('typed while waiting');
    await expect(submit).toBeDisabled();

    ready = true;
    await expect(submit).toBeEnabled({ timeout: 15_000 });
    await expect(note).toHaveCount(0);
    await expect(nameInput).toHaveValue('typed while waiting');
});

test('when the status can\'t be read the note says so and Create stays enabled', async ({ page }) => {
    let failing = false;
    let failed = 0;
    await page.route('**/api/datasets/creation', route => {
        if (!failing) {
            return route.fulfill({
                json: {
                    ready: false,
                    blockers: [{ kind: 'index_build', description: BUSY, running_seconds: 120, progress: null }],
                    message: BUSY,
                },
            });
        }
        failed += 1;
        return route.fulfill({ status: 500, json: { detail: 'spec: the status read failed' } });
    });
    const { dialog, nameInput, submit } = await openDialog(page);
    const note = dialog.getByRole('status');
    await nameInput.fill('typed anyway');
    // Not ready first: Create waits with the reason.
    await expect(note).toContainText(BUSY);
    await expect(submit).toBeDisabled();
    // Then the check fails: the last answer's reason doesn't hold Create, and the note says the check failed.
    failing = true;
    await expect(note).toContainText('Couldn\'t check whether a dataset can be created now.', { timeout: 15_000 });
    await expect(note).not.toContainText(BUSY);
    await expect(submit).toBeEnabled();
    // Over two more failed polls, no "Couldn't load data" toast: the note is the only word of it.
    const seen = failed;
    await expect.poll(() => failed, { timeout: 15_000 }).toBeGreaterThanOrEqual(seen + 2);
    await expect(page.getByText('Couldn\'t load data')).toHaveCount(0);
    await expect(submit).toBeEnabled();
});

test('a 503 from Create shows its detail in the alert and keeps the typed name', async ({ page }) => {
    const detail = 'The dataset wasn\'t created. ' + BUSY;
    await page.route('**/api/datasets/creation', route => route.fulfill({
        json: { ready: true, blockers: [], message: null },
    }));
    await page.route('**/api/datasets', route => {
        if (route.request().method() !== 'POST') return route.fallback();
        return route.fulfill({ status: 503, headers: { 'Retry-After': '5' }, json: { detail } });
    });
    const { dialog, nameInput, submit } = await openDialog(page);
    await nameInput.fill('keeps its name');
    await expect(submit).toBeEnabled();
    await submit.click();
    await expect(dialog.getByRole('alert')).toContainText(detail);
    await expect(nameInput).toHaveValue('keeps its name');
    await expect(dialog).toBeVisible();
});
