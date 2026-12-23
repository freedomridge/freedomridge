// Runs once in each document, before React hydrates (Next's instrumentation-client file). Only synchronous code here is
// sure to run before the app does: Next's own patch of history.replaceState, installed when its router mounts, must
// find this wrapper in place to call it (lib/history-keep.ts says why).
import { announceNavigationStart, keepAppHistoryState, type NavigationStart } from './lib/history-keep';

keepAppHistoryState(window.history, window.location);

// Next calls this as each of its router's navigations starts, before the router acts on it.
export function onRouterTransitionStart(url: string, navigationType: NavigationStart['type']): void {
    announceNavigationStart(url, navigationType);
}
