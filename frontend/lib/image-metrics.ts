// What Dataset Settings > Image metrics says from a run's job: while it waits for memory (contract g14, 10.17), and
// when it has ended (4.3), from its result.
import type { ImageMetricsCause, ImageMetricsResult } from './api';

export const CAUSES: Record<ImageMetricsCause, string> = {
    missing: 'the file is not there',
    refused: 'storage refused it',
    remote_path: 'an http(s) address, which the server never fetches',
    not_allowed: 'a place the server may not read',
    size_guard: 'larger than the image reader takes',
    undecodable: 'not decodable as an image',
};

const WAITING = 'waiting for memory';

/** While a run waits for memory (contract 10.1, 10.17 C), the job's own words for it from its message ("waiting for
 * memory for sample <id>: ..."); null when the message does not say it waits. */
export function memoryWait(message: string | null | undefined): string | null {
    const at = message ? message.indexOf(WAITING) : -1;
    return message && at >= 0 ? message.slice(at) : null;
}

/** What a run that ended did, from its result (4.3): how many it computed, and how many it left alone and why. */
export function runSummary(result: ImageMetricsResult): string {
    const unread = Object.values(result.could_not_be_read).reduce((sum, count) => sum + count, 0);
    const shortOfTime = result.short_of_time ?? 0;
    const left = result.holds_something_else + result.not_an_image + result.too_large + result.short_of_memory
        + shortOfTime + unread;
    const parts: string[] = [];
    if (result.holds_something_else) {
        parts.push(`${result.holds_something_else.toLocaleString()} hold something other than a number in a metric field (left as it is)`);
    }
    if (result.not_an_image) parts.push(`${result.not_an_image.toLocaleString()} are not images`);
    if (result.too_large) parts.push(`${result.too_large.toLocaleString()} are too large for this server`);
    if (result.short_of_memory) {
        // Contract 10.1: it promises only that a later run may take them, not that starting again will.
        parts.push(`${result.short_of_memory.toLocaleString()} waited, but there was not enough free memory for them `
            + '(a later run may take them when the server is less busy or the job runner has more memory)');
    }
    if (shortOfTime) {
        // No promise here either: where the machine stays busy, or the file never comes, a later run counts them again.
        parts.push(`${shortOfTime.toLocaleString()} ran out of time before they were computed, because the machine was `
            + 'busy or the file came slowly (a later run may take them)');
    }
    if (unread) {
        const causes = (Object.entries(result.could_not_be_read) as [ImageMetricsCause, number][])
            .filter(([, count]) => count > 0)
            .map(([cause, count]) => `${count.toLocaleString()} ${CAUSES[cause]}`);
        parts.push(`${unread.toLocaleString()} could not be read (${causes.join('; ')})`);
    }
    let text = `Computed ${result.computed.toLocaleString()}`;
    if (result.had_numbers) text += `; ${result.had_numbers.toLocaleString()} already had the numbers`;
    text += left ? `. Left alone: ${left.toLocaleString()}: ${parts.join('; ')}.` : '. Nothing was left alone.';
    if (result.gone) text += ` ${result.gone.toLocaleString()} were deleted while the run went on.`;
    if (result.video_or_audio) {
        text += ` ${result.video_or_audio.toLocaleString()} videos and audio files were not computed (not images).`;
    }
    if (result.ranges === 'next_pass') text += ' The filters show the new ranges after the next statistics pass.';
    return text;
}
