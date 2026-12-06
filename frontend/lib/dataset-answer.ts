// A dataset the user may not open, or one that doesn't exist, refuses every panel's request as it refuses its own
// record, and a panel's refusal can arrive first: the panel showed the server's words (the grid's "unavailable" panel,
// with its line about a job and its Retry) for a moment, until the page replaced everything with its one message. The
// panels go on asking at once, beside the record; what waits is the drawing: the page tells each panel whether the
// record has been answered (its `datasetAnswered`), and a panel shows a failure of its own only once it has. Until then
// a failed panel shows its loading state; then its failure as before, or the page's one message replaces it.

/** Whether the dataset page's own record (`status`: its query's) has been answered. With no id there is none to ask. */
export function datasetAnswered(datasetId: number | null | undefined, status: 'pending' | 'error' | 'success') {
    return !datasetId || status !== 'pending';
}
