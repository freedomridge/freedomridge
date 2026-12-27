"""Request-scoped database budgets without reducing the rows a guest can see."""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps

import asyncpg
from fastapi import HTTPException
from starlette.responses import JSONResponse

from . import public_settings
from .security import private_guest, public_mode

# Deliberate allowlist of database-intensive reads: route handlers marked @guest_heavy.
# It covers sample
# queries/counts, facets/histograms, spatial queries, vector search/scatter, bulk
# exports and sparse sampling. These can scan whole datasets; no row cap is added.
# Schema/stats/coverage, autocomplete, duplicate and selection queries also scan.
# Media (including crop/composite/patch variants), auth/session/config/health,
# dataset metadata, single-sample reads and private views NEVER take these slots.
# Add new expensive routes explicitly; do not turn this into an /api-wide gate.
# The mark is on the handler, not the route template: FastAPI 0.137+ reports an included
# route's path without its /api prefix, which would silently turn a template list off.
GUEST_HEAVY_ENDPOINTS: set = set()


def guest_heavy(endpoint):
    """Mark a route handler as a heavy query: a guest waits for one of their slots before it runs."""
    GUEST_HEAVY_ENDPOINTS.add(endpoint)
    return endpoint


@dataclass
class GuestSlots:
    semaphore: asyncio.Semaphore
    requests: int = 0  # Holders AND waiters; retain the shared semaphore until both leave.


@dataclass
class RequestContext:
    scope: dict = field(default_factory=dict)
    user: dict | None = None
    failure: HTTPException | None = None
    slots: GuestSlots | None = None
    semaphore: asyncio.Semaphore | None = None
    disconnected: asyncio.Event = field(default_factory=asyncio.Event)


request_context: ContextVar[RequestContext | None] = ContextVar('database_request', default=None)
# Every statement run for a request made for one of the assistant's tools (docs/ASSISTANT.md) has this limit, for every
# user, so a slow count ends as the tool's too_slow, with its advice, before the door's own limit. People's own
# requests keep theirs (a guest's, or none).
ASSISTANT_STATEMENT_SECONDS = 45.0


def statement_seconds(context: 'RequestContext | None') -> float | None:
    """The time limit of each statement this request runs: a guest's, a tool's, the smaller of both; None for any
    other request."""
    from .assistant.identity import SCOPE_KEY

    if context is None:
        return None
    limits = []
    if private_guest(context.user or {}):
        limits.append(public_settings.settings.guest_statement_seconds)
    if context.scope.get(SCOPE_KEY) is not None:
        limits.append(ASSISTANT_STATEMENT_SECONDS)
    return min(limits) if limits else None


_guest_slots: dict[int, GuestSlots] = {}


async def set_request_user(user):
    context = request_context.get()
    if context is None:
        return
    context.user = user
    if private_guest(user) and context.scope.get('endpoint') in GUEST_HEAVY_ENDPOINTS and context.slots is None:
        if context.disconnected.is_set():
            raise asyncio.CancelledError
        slots = _guest_slots.setdefault(
            user['id'],
            GuestSlots(asyncio.Semaphore(public_settings.settings.guest_concurrency)),
        )
        context.slots = slots
        slots.requests += 1
        # Authentication's DB checkout has already been released. Wait BEFORE
        # route dependencies/handlers can acquire a connection, so queued guests
        # cannot hold the pool needed by slot holders. This queue deadline and the
        # later DB acquire deadline are independent (10s and 5s by default).
        try:
            await asyncio.wait_for(slots.semaphore.acquire(), timeout=public_settings.settings.guest_queue_seconds)
        except asyncio.TimeoutError as error:
            raise unavailable(503, 'Too many simultaneous guest queries. Please try again shortly.') from error
        context.semaphore = slots.semaphore


def unavailable(status, detail):
    error = HTTPException(status_code=status, detail=detail, headers={'Retry-After': '5'})
    context = request_context.get()
    if context is not None:
        context.failure = error
    return error


class RequestLimitsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        # Routing fills in scope['endpoint'] before authentication runs.
        context = RequestContext(scope=scope)
        token = request_context.set(context)
        replaced = False
        started = False
        app_task = None
        receiver = None

        async def send_response(message):
            nonlocal replaced, started
            if message['type'] == 'http.response.start':
                started = True
                # Preserve successful partial/cached results when a route handles a timeout.
                # Routes that translate the unhandled error to another HTTP error still get 504.
                if message['status'] >= 400 and context.failure is not None:
                    error = context.failure
                    replaced = True
                    await JSONResponse({'detail': error.detail}, error.status_code, headers=error.headers)(
                        scope,
                        receive,
                        send,
                    )
            if not replaced:
                await send(message)

        # One reader owns ASGI receive. Backpressure bounds body buffering; after the final body
        # chunk we can watch for disconnect even when a route never reads request.receive().
        messages: asyncio.Queue = asyncio.Queue(maxsize=1)

        async def receive_messages():
            while True:
                message = await receive()
                if message['type'] == 'http.disconnect':
                    context.disconnected.set()
                    if app_task is not None and private_guest(context.user or {}):
                        app_task.cancel()
                    # Never wait here: the cancel below can be absorbed by an outer
                    # BaseHTTPMiddleware's receive, and a handler that never read its body
                    # leaves the queue full, so a blocking put kept the request (and its guest
                    # slot) forever. The client is gone; an unread body chunk no longer matters.
                    while messages.full():
                        messages.get_nowait()
                    messages.put_nowait(message)
                    return
                await messages.put(message)

        try:
            if public_mode():
                app_task = asyncio.create_task(self.app(scope, messages.get, send_response))
                receiver = asyncio.create_task(receive_messages())
                await app_task
            else:
                await self.app(scope, receive, send_response)
        except (asyncpg.QueryCanceledError, asyncio.TimeoutError):
            if context.failure is None or started:
                raise
            error = context.failure
            await JSONResponse({'detail': error.detail}, error.status_code, headers=error.headers)(scope, receive, send)
        except asyncio.CancelledError:
            if not context.disconnected.is_set():
                raise
        finally:
            if receiver is not None:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
            if context.semaphore is not None:
                context.semaphore.release()
            if context.slots is not None:
                context.slots.requests -= 1
                if context.slots.requests == 0:
                    assert context.user is not None
                    _guest_slots.pop(context.user['id'], None)
            request_context.reset(token)


def guest_query(method):
    @wraps(method)
    async def bounded(connection, *args, **kwargs):
        budget = statement_seconds(request_context.get())
        if budget is None:
            return await method(connection, *args, **kwargs)
        # The session default set at checkout lets routes use a tighter SET LOCAL. An asyncpg
        # deadline also enforces the ceiling if a route raises/disables the server timeout.
        timeout = kwargs.get('timeout')
        kwargs['timeout'] = budget if timeout is None else min(timeout, budget)
        try:
            return await method(connection, *args, **kwargs)
        except (asyncpg.QueryCanceledError, asyncio.TimeoutError):
            unavailable(504, 'This query took too long. Please try again with narrower filters.')
            # Keep the original exception type for sidebar/field-discovery fallback handlers.
            raise

    return bounded


# The mark of a statement that asks about the points of an embedding map (a lasso, a 3D region). It is written by the
# one place that writes such a condition (routers.datasets._point_on_map_sql) and acted on by planned_for_a_map below.
ON_A_MAP = '/* on the points of a map */'
# Until the end of the transaction, or until it is put back; answers what it was.
_NO_MATERIALIZE = """WITH was AS MATERIALIZED (SELECT current_setting('enable_material') AS setting)
    SELECT setting, set_config('enable_material', 'off', TRUE) FROM was"""
_MATERIALIZE_AS_BEFORE = "SELECT set_config('enable_material', $1, TRUE)"


def planned_for_a_map(method):
    """Runs a statement marked ON_A_MAP without the planner's Materialize step, and any other as it is.

    PostgreSQL takes the outline's test for one point in 10,000, whatever was drawn. For the few points it expects it
    could read the points inside once, keep them (that step), and compare every sample with every one of them: 86
    million pairs to count a lasso around a quarter of 10,000 images' 4x4 patch map, 3.3 seconds. Without the step it
    counts a new read of the points for each sample, and takes another plan: no pairs, 0.03 seconds.

    What it leaves as it was (10,000 images' 4x4 map beside a dataset of a million, unless it says otherwise):
    - statistics that have not seen the dataset: up to 3.8 seconds, and over 4 where they know no map of its map's name
      or the lasso lies outside the coordinates they know;
    - the first look for a lasso on a whole-image map, which reads the dataset's first 4,096 samples again for each
      point inside. In a dataset of 40,000 images: 1.6 to 1.8 million pairs and 0.4 seconds with some 400 points
      inside, 8 to 13 million and 1.3 to 2.1 seconds with some 3,200. In one of a million: 10 million and 1.6 to 1.8
      seconds with some 2,500 (each the only dataset there);
    - the samples of an older, larger dataset, read by the count, the pages and the map's request: 2 million rows, 0.2
      to 0.4 seconds.
    What it makes slower: a page for which the step had few pairs to compare, by 0.14 seconds at most (0.22 for 0.08; a
    page of 200 with a thin strip left out: 0.11 for 0.05, and 79,000 blocks for 2,800). It looks each image's points up
    instead, and through the index by place: the planner charges ST_Contains for all of an image's points where they are
    found by their key, and for one where they are found by place.

    The mark counts anywhere in the text (after an EXPLAIN too), on every connection of the class below.

    The setting is the transaction's, never the session's, so that a statement that fails or is cancelled takes it
    back with its transaction and a pooled connection never keeps it. A statement outside a transaction gets one of
    its own; inside the caller's, the setting is put back after it; one that asyncpg refuses before it is sent (a
    wrong argument) leaves it off until that transaction's end, where the caller goes on with it. It counts because
    the app plans each statement when it is sent, a prepared one too (database.PLANNING): a plan kept from before
    could be one made with the step. So no marked statement belongs inside database.planned_for_any_values, which
    keeps plans on purpose."""

    @wraps(method)
    async def planned(connection, query, *args, **kwargs):
        if ON_A_MAP not in query:
            return await method(connection, query, *args, **kwargs)
        if not connection.is_in_transaction():
            async with connection.transaction():
                await connection.execute(_NO_MATERIALIZE)
                return await method(connection, query, *args, **kwargs)
        before = await connection.fetchval(_NO_MATERIALIZE)
        answer = await method(connection, query, *args, **kwargs)
        await connection.execute(_MATERIALIZE_AS_BEFORE, before)
        return answer

    return planned


def _asyncpgs(name):
    """asyncpg's own method of that name, looked up at each call: what a test puts in its place on asyncpg.Connection is
    then called on the app's connections too."""

    async def method(connection, query, *args, **kwargs):
        return await getattr(asyncpg.Connection, name)(connection, query, *args, **kwargs)

    return method


class RequestConnection(asyncpg.Connection):
    """Every connection of the app's pool and the job runner's: whatever leaves by these five methods is under the
    request's time limit, and planned for a map where it asks about one. No filter leaves by another way (a cursor, a
    prepared statement, a copy): backend/tests/test_statements_on_a_map_build.py says so."""

    fetch = guest_query(planned_for_a_map(_asyncpgs('fetch')))
    fetchrow = guest_query(planned_for_a_map(_asyncpgs('fetchrow')))
    fetchval = guest_query(planned_for_a_map(_asyncpgs('fetchval')))
    execute = guest_query(planned_for_a_map(_asyncpgs('execute')))
    executemany = guest_query(planned_for_a_map(_asyncpgs('executemany')))


class _Acquire:
    def __init__(self, pool, timeout):
        self.pool = pool
        self.timeout = timeout
        self.connection = None

    async def __aenter__(self):
        timeout = self.timeout
        if public_mode():
            budget = public_settings.settings.acquire_seconds
            timeout = budget if timeout is None else min(timeout, budget)
        try:
            self.connection = await self.pool.acquire(timeout=timeout)
        except asyncio.TimeoutError as error:
            if not public_mode():
                raise
            raise unavailable(503, 'The database is busy. Please try again shortly.') from error
        limit = statement_seconds(request_context.get())
        if limit is not None:
            try:
                # One setting per checkout, no per-statement BEGIN/SET/COMMIT for it. asyncpg's reset
                # on release clears the session setting before a privileged caller can reuse it. A statement
                # on a map's points has a transaction of its own (planned_for_a_map): this limit is the
                # session's, so it covers each of that transaction's statements too.
                await self.connection.execute(
                    "SELECT set_config('statement_timeout', CASE "
                    "WHEN current_setting('statement_timeout')::interval = interval '0' "
                    "OR current_setting('statement_timeout')::interval > $1::text::interval "
                    "THEN $1 ELSE current_setting('statement_timeout') END, false)",
                    f'{max(1, int(limit * 1000))}ms',
                )
            except BaseException:
                await self.pool.release(self.connection)
                raise
        return self.connection

    def __await__(self):
        return self.__aenter__().__await__()

    async def __aexit__(self, *exc):
        await self.pool.release(self.connection)


class RequestPool:
    """Keep asyncpg's await/context-manager acquire API, with a finite public-mode wait."""

    def __init__(self, pool):
        self.pool = pool

    def __getattr__(self, name):
        return getattr(self.pool, name)

    def acquire(self, *, timeout=None):
        return _Acquire(self.pool, timeout)

    fetch = asyncpg.Pool.fetch
    fetchrow = asyncpg.Pool.fetchrow
    fetchval = asyncpg.Pool.fetchval
    execute = asyncpg.Pool.execute
    executemany = asyncpg.Pool.executemany
