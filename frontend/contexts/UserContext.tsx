'use client';

import React, { createContext, useContext, useState, useEffect, useRef, useCallback } from 'react';
import { useRouter } from 'next/navigation';
import { useQueryClient } from '@tanstack/react-query';
import type { RevokedTokens } from '@/lib/password-reset';

interface User {
    id: number;
    username: string;
    email?: string;
    role: 'admin' | 'power_user' | 'guest';
    must_change_password: boolean;
    is_active: boolean;
    is_demo_account?: boolean;
    can_share_views?: boolean;
    // Whether this user could use each of the assistant's doors right now (docs/ASSISTANT.md).
    assistant?: { mcp: boolean };
}

interface UserContextType {
    user: User | null;
    isLoading: boolean;
    login: (username: string, password: string, next?: string) => Promise<void>;
    logout: () => Promise<void>;
    // revokeTokens: also revoke every API token of the account; answers how many of each scope were revoked.
    changePassword: (current: string, newPass: string, revokeTokens?: boolean) => Promise<RevokedTokens | undefined>;
    // fresh: ask GET /api/auth/me?fresh=1, which reads the MCP switch from the database for that request.
    // whenOpen: what becomes of a request already under way, which otherwise answers this call too. 'follow' (a
    // navigation): it finishes, then one more is sent. 'replace' (after signing in or changing the password): the new
    // request takes its place, since its answer may be from before that.
    checkAuth: (options?: { fresh?: boolean; whenOpen?: 'follow' | 'replace' }) => Promise<void>;
    isAuthenticated: boolean;
}

const UserContext = createContext<UserContextType | undefined>(undefined);

// The server's answer to every request of a session whose account an administrator deactivated (backend/routers/auth.py):
// the session is over, as after a 401. Any other 403 refuses one request and leaves the person signed in.
async function accountInactive(res: Response): Promise<boolean> {
    try {
        return (await res.json())?.detail === 'Account is inactive';
    } catch {
        return false;
    }
}

export function UserProvider({ children }: { children: React.ReactNode }) {
    const [user, setUser] = useState<User | null>(null);
    const [isLoading, setIsLoading] = useState(true);
    const isAuthenticated = !!user;
    const router = useRouter();
    const queryClient = useQueryClient();
    const authRetry = useRef<ReturnType<typeof setTimeout> | null>(null);
    const authRequest = useRef<Promise<void> | null>(null);
    const authController = useRef<AbortController | null>(null);
    const authRequestFresh = useRef(false);  // whether the request under way asked ?fresh=1
    const authFollow = useRef(false);  // whether the person navigated while it was under way: one more follows it

    // Named so the retry timer can call it: the hook's own `checkAuth` isn't declared yet here.
    // `fresh` (the API Tokens page, as it opens): GET /api/auth/me?fresh=1, which reads the MCP switch from the
    // database instead of a server process's few-second memory of it. It never reuses an ordinary request under way:
    // it takes that request's place, so the older answer can't land after its own. A request that follows a fresh one
    // or takes its place is fresh too, or its answer could undo what the fresh one read.
    const checkAuth = useCallback(function check(options?: { fresh?: boolean; whenOpen?: 'follow' | 'replace' }): Promise<void> {
        const fresh = options?.fresh === true || (authRequest.current !== null && authRequestFresh.current);
        if (authRequest.current && options?.whenOpen !== 'replace' && (authRequestFresh.current || !fresh)) {
            if (options?.whenOpen === 'follow') authFollow.current = true;
            return authRequest.current;
        }
        if (authRequest.current) authController.current?.abort();
        if (authRetry.current !== null) clearTimeout(authRetry.current);
        authRetry.current = null;
        authFollow.current = false;
        const controller = new AbortController();
        authController.current = controller;
        authRequestFresh.current = fresh;
        // Whether another request took this one's place or the person signed out: its answer then changes nothing. The
        // signal can't say it: the time limit aborts it too, and a request that ended there is asked again.
        const dropped = () => authController.current !== controller;
        const limit = setTimeout(() => controller.abort(), 30000);
        const retry = () => {
            if (!dropped()) {
                authRetry.current = setTimeout(() => { void check({ fresh }); }, 5000);
            }
        };
        authRequest.current = (async () => {
            try {
                const res = await fetch(fresh ? '/api/auth/me?fresh=1' : '/api/auth/me', { signal: controller.signal });
                if (res.ok) {
                    const userData = await res.json();
                    if (dropped()) return;
                    // Keep the same object when nothing changed: the session watchdog runs this on
                    // a timer, and a new identity re-renders every user consumer (the grid then
                    // reloads its thumbnails).
                    setUser(previous => (previous && JSON.stringify(previous) === JSON.stringify(userData) ? previous : userData));
                    setIsLoading(false);
                } else if (res.status === 401 || (res.status === 403 && await accountInactive(res))) {
                    if (dropped()) return;
                    authFollow.current = false;  // the session is over: nothing more to ask
                    setUser(null);
                    setIsLoading(false);
                    window.dispatchEvent(new Event('fridge:unauthorized'));
                } else {
                    // Busy/unreachable is not logged out. Keep the current user;
                    // on first load keep AuthGuard waiting until identity is known.
                    retry();
                }
            } catch {
                retry();
            } finally {
                clearTimeout(limit);
                if (!dropped()) {
                    authRequest.current = null;
                    if (authFollow.current) void check({ fresh });  // at once, in place of the retry if this one failed
                }
            }
        })();
        return authRequest.current;
    }, []);

    // Check auth status on mount
    useEffect(() => {
        void checkAuth();
        return () => {
            authController.current?.abort();
            authController.current = null;
            authRequest.current = null;
            if (authRetry.current !== null) clearTimeout(authRetry.current);
        };
    }, [checkAuth]);

    // Session watchdog: once logged in, detect an expired session promptly so the
    // app logs out instead of silently failing. This covers the case where only
    // media `<img>` requests are 401ing (native image loads bypass react-query and
    // ApiError, so nothing else would notice). Checks on tab focus, on a slow
    // interval, and on demand via the `fridge:check-session` event (which the grid
    // fires from an <img> onError, and SessionCheck from a failed request of a page's
    // own). Debounced so a burst of failures = one check.
    useEffect(() => {
        if (!isAuthenticated) return;
        let inFlight = false;
        let lastCheck = 0;
        const verify = async () => {
            const now = Date.now();
            // Throttle to once per 30s: the `fridge:check-session` trigger fires on every grid
            // image onError, so a broken/aborted-image burst (or a slow scroll) must not turn into
            // a /api/auth/me storm. 30s still detects an expired session promptly (and tab-focus +
            // the 60s interval back it up) without the noise. While the last check's quiet retry is
            // due (the server busy or out of reach), that retry asks: a check now would only add one.
            if (inFlight || now - lastCheck < 30000 || authRetry.current !== null) return;
            inFlight = true;
            lastCheck = now;
            try {
                // Share the signed-out decision (a 401, or a deactivated account's 403) and quiet retry with the initial check.
                await checkAuth();
            } finally {
                inFlight = false;
            }
        };
        const onVisible = () => { if (document.visibilityState === 'visible') verify(); };
        const interval = setInterval(verify, 60000);
        document.addEventListener('visibilitychange', onVisible);
        window.addEventListener('fridge:check-session', verify);
        return () => {
            clearInterval(interval);
            document.removeEventListener('visibilitychange', onVisible);
            window.removeEventListener('fridge:check-session', verify);
        };
    }, [isAuthenticated, checkAuth]);

    // `next`: where to go once signed in, a page of this app (the login page checks it).
    async function login(username: string, password: string, next = '/') {
        const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username, password }),
        });

        if (!res.ok) {
            const error = await res.json();
            throw new Error(error.detail || 'Login failed');
        }

        await checkAuth({ whenOpen: 'replace' });
        // Auth identity changed — drop any cache from the logged-out/previous session so
        // queries (e.g. ['datasets']) refetch authenticated instead of showing the stale
        // empty result that survived the client-side navigation. (A full refresh "worked"
        // only because it reset the cache; this makes client-side login behave the same.)
        queryClient.clear();
        router.push(next);
    }

    async function logout() {
        try {
            await fetch('/api/auth/logout', { method: 'POST' });
            authController.current?.abort();
            authController.current = null;
            authRequest.current = null;
            if (authRetry.current !== null) clearTimeout(authRetry.current);
            setUser(null);
            queryClient.clear();  // don't leak the previous user's cached data into the next session
            router.push('/login');
        } catch (err) {
            console.error('Logout failed:', err);
        }
    }

    async function changePassword(current: string, newPass: string, revokeTokens = false) {
        const wasRequired = !!user?.must_change_password;
        const res = await fetch('/api/auth/change-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                current_password: current,
                new_password: newPass,
                revoke_tokens: revokeTokens,
            }),
        });

        if (!res.ok) {
            const error = await res.json();
            throw new Error(error.detail || 'Password change failed');
        }
        const { revoked_tokens: revoked } = (await res.json()) as { revoked_tokens?: RevokedTokens };

        // Optimistically clear the must_change_password flag so the modal can close
        setUser((prev) => prev ? { ...prev, must_change_password: false } : prev);

        // Refresh user to clear must_change_password flag
        await checkAuth({ whenOpen: 'replace' });
        // While the change was required every API but auth answered 403, so the open page's queries
        // (the home page's dataset list) failed. Refetch them now that they can succeed.
        if (wasRequired) void queryClient.resetQueries();
        return revoked;
    }

    return (
        <UserContext.Provider value={{
            user,
            isLoading,
            login,
            logout,
            changePassword,
            checkAuth,
            isAuthenticated
        }}>
            {children}
        </UserContext.Provider>
    );
}

export function useUser() {
    const context = useContext(UserContext);
    if (context === undefined) {
        throw new Error('useUser must be used within a UserProvider');
    }
    return context;
}
