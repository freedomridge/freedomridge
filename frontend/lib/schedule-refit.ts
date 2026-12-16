// What the Schedules tab says about running a map re-fit (components/dataset-schedules.tsx): the server's warning while
// nothing can run one, and an administrator's "Run on this server" (backend/routers/schedules.py).

export const RUN_ON_SERVER_QUESTION =
    'Run this re-fit on this server? The fit runs in the server\'s job runner, beside its other work and within the '
    + 'memory the runner may use; a large map can take hours. A map too large for that memory is not run, and says '
    + 'why. A re-fit of this map that is waiting for a compute worker and has not started is cancelled.';

export const ADMIN_CAN_RUN_ON_SERVER = 'As an administrator you can run it on this server.';

export interface RefitWarningState {
    refit_warning?: string | null;
    can_run_on_server?: boolean;
    run_on_server_refusal?: string | null;
}

// The sentence at the top of the tab, for a user who can edit in the dataset: the server's warning, ending with the
// administrator's way out where the server offers it (never beside a refusal). None without a warning.
export function standingWarning(list: RefitWarningState, canEdit: boolean): string | null {
    if (!canEdit || !list.refit_warning) return null;
    const offered = list.can_run_on_server && !list.run_on_server_refusal;
    return offered ? `${list.refit_warning} ${ADMIN_CAN_RUN_ON_SERVER}` : list.refit_warning;
}

export interface RunAnswer {
    created: boolean;
    replaced_job_id?: string | null;
}

// The result line under a schedule's row after Run now, or after Run on this server (`onServer`).
export function runResult(answer: RunAnswer, { review, onServer }: { review: boolean; onServer: boolean }): string {
    if (!answer.created) {
        return review ? 'A review of this dataset is already queued or running.' : 'A re-fit of this map is already queued or running.';
    }
    if (!onServer) return 'Queued; it shows under Running.';
    return answer.replaced_job_id
        ? 'Queued on this server; it shows under Running. The re-fit that waited for a compute worker was cancelled.'
        : 'Queued on this server; it shows under Running.';
}
