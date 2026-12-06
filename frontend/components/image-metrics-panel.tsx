'use client';

import { useId, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { getImageMetrics, getJob, startImageMetrics, type ImageMetricsResult, type JobRecord } from '@/lib/api';
import { memoryWait, runSummary } from '@/lib/image-metrics';

// Dataset Settings > Image metrics: the eight numbers of each image computed by a job on the server
// (backend/image_metrics.py). The counts are read when the tab opens and when a run ends, never on a timer: they read
// every sample. A run's progress and Cancel are in the Jobs indicator too.

const ENDED = ['succeeded', 'failed', 'cancelled'];

function RunProgress({ job }: { job: JobRecord | undefined }) {
    if (!job) return <p className="text-sm text-zinc-400" role="status">Reading the run&apos;s progress…</p>;
    const total = job.progress.total;
    // While the run waits for memory (contract 10.17 C), a line of its own in the job's words, under the progress.
    const waiting = memoryWait(job.progress.message);
    return (
        <>
            <p className="text-sm text-cyan-300" role="status" data-testid="image-metrics-progress">
                {job.state === 'queued' && !job.started_at ? 'Waiting to start: ' : 'Computing: '}
                {total != null
                    ? `${job.progress.done.toLocaleString()} / ${total.toLocaleString()} samples examined`
                    : `${job.progress.done.toLocaleString()} samples examined`}
                {job.cancel_requested && ' (stopping)'}
                <span className="text-zinc-500"> · Progress and Cancel are in Jobs too.</span>
            </p>
            {waiting && (
                <p className="text-sm text-amber-300" data-testid="image-metrics-waiting">The run is {waiting}.</p>
            )}
        </>
    );
}

/** What the tab says when the run it followed has ended. */
function endedText(job: JobRecord): string {
    if (job.state === 'cancelled') {
        return 'The run was cancelled; the numbers it wrote stay. Start again to go on where it stopped.';
    }
    if (job.state === 'failed') {
        const error = job.error as { message?: string } | null | undefined;
        return `The run failed: ${error?.message ?? 'see Jobs'}`;
    }
    const result = job.result as ImageMetricsResult | null | undefined;
    // Its result is for its starter and administrators; anyone else sees the counts above.
    return result ? runSummary(result) : 'The run has ended.';
}

export function ImageMetricsPanel({ datasetId, readOnly, editRefusal }: {
    datasetId: number; readOnly: boolean; editRefusal?: string;
}) {
    const queryClient = useQueryClient();
    const optionId = useId();
    const [recompute, setRecompute] = useState(false);
    // The run this tab follows, kept once seen (contract 10.8): one started (or joined) here, or the unfinished one the
    // counts name. Kept after it ends, when the counts no longer name it, so its end is shown.
    const [following, setFollowing] = useState<string | null>(null);
    const overview = useQuery({
        queryKey: ['image-metrics', datasetId],
        queryFn: () => getImageMetrics(datasetId),
        staleTime: 0,
        meta: { errorHandledLocally: true },
    });
    const named = overview.data?.run?.job_id ?? null;
    const job = useQuery({
        queryKey: ['image-metrics-run', following],
        queryFn: async () => {
            const current = await getJob(following as string);
            // Its end changes the counts: read them again, once (the polling stops at the end).
            if (ENDED.includes(current.state)) queryClient.invalidateQueries({ queryKey: ['image-metrics', datasetId] });
            return current;
        },
        enabled: following !== null,
        refetchInterval: query => (query.state.data && ENDED.includes(query.state.data.state) ? false : 2000),
        meta: { errorHandledLocally: true },
    });
    const start = useMutation({
        mutationFn: () => startImageMetrics(datasetId, recompute),
        onSuccess: jobId => setFollowing(jobId),
    });
    const finished = job.data && job.data.id === following && ENDED.includes(job.data.state) ? job.data : undefined;
    // A run the counts name is taken up when the tab follows none, or the one it follows has ended.
    if (named && named !== following && (following === null || finished)) setFollowing(named);
    const running = following !== null && !finished;
    const counts = overview.data;

    return (
        <div className="space-y-4" data-testid="image-metrics-panel">
            <p className="text-sm text-zinc-400">
                Eight numbers about each image (brightness, blurriness, contrast, entropy, salt_and_pepper, saturation,
                pct_underexposed, pct_overexposed), computed on the server from the image files of this dataset&apos;s
                images and objects, each from its own file, and stored as fields you can filter and sort by. Videos and
                audio files are left alone. By default a run fills in only what is missing, so a later run after new
                samples arrive is quick.
            </p>
            {overview.isError && <p role="alert" className="text-sm text-red-400">{overview.error.message}</p>}
            {!counts && !overview.isError && <p className="text-sm text-zinc-500">Counting the samples…</p>}
            {counts && (
                <dl className="grid grid-cols-[1fr_auto] gap-x-6 gap-y-1 text-sm max-w-md" data-testid="image-metrics-counts">
                    <dt className="text-zinc-400">Images, objects and other files</dt>
                    <dd className="text-zinc-200 text-right">{counts.samples.toLocaleString()}</dd>
                    <dt className="text-zinc-400">Have the eight numbers</dt>
                    <dd className="text-zinc-200 text-right">{counts.with_numbers.toLocaleString()}</dd>
                    <dt className="text-zinc-400">Lack them</dt>
                    <dd className="text-zinc-200 text-right">{counts.without_numbers.toLocaleString()}</dd>
                    <dt className="text-zinc-400">Videos and audio files (not computed)</dt>
                    <dd className="text-zinc-200 text-right">{counts.video_or_audio.toLocaleString()}</dd>
                </dl>
            )}
            {running ? <RunProgress job={job.data?.id === following ? job.data : undefined} /> : !readOnly && (
                <div className="space-y-3">
                    <div>
                        <label className="flex items-center gap-2 text-sm text-zinc-200">
                            <input type="checkbox" checked={recompute} onChange={event => setRecompute(event.target.checked)}
                                aria-describedby={optionId} />
                            Compute again for all
                        </label>
                        <p id={optionId} className={`text-xs mt-1 ml-6 ${recompute ? 'text-amber-300' : 'text-zinc-500'}`}>
                            This will overwrite the eight numbers on every sample, numbers someone typed or imported
                            included: nothing records where a stored number came from.
                        </p>
                    </div>
                    <button onClick={() => start.mutate()} disabled={start.isPending || !counts}
                        className="px-4 py-2 text-sm bg-cyan-700 hover:bg-cyan-600 text-white rounded disabled:opacity-50">
                        {start.isPending ? 'Starting…' : recompute ? 'Start computing again for all' : 'Start computing image metrics'}
                    </button>
                    {start.isError && <p role="alert" className="text-sm text-red-400">{start.error.message}</p>}
                </div>
            )}
            {readOnly && !running && (
                <p className="text-sm text-zinc-500">{editRefusal || 'Starting a run needs edit access to the dataset.'}</p>
            )}
            {finished && (
                <p role="status" data-testid="image-metrics-ended"
                    className={`text-sm ${finished.state === 'succeeded' ? 'text-zinc-200' : 'text-red-400'}`}>
                    {endedText(finished)}
                </p>
            )}
        </div>
    );
}
