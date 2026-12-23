"""The index review's bounded re-read (index_advisor.collect around _read), without a database: which errors read the
catalog again, how many reads at most, and what reaches the job queue. The builder's own check of the loop; the
drops it exists for are forced against PostgreSQL elsewhere."""

import asyncpg
import pytest

from backend import index_advisor

SNAPSHOT: dict = {'indexes': []}


def reads_that(monkeypatch, *outcomes):
    """_read answers each outcome in turn (an exception is raised); the calls made are counted."""
    calls = []

    async def read(pool, dataset_id):
        calls.append(dataset_id)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(index_advisor, '_read', read)
    return calls


def internal(n):
    return asyncpg.InternalServerError(f'could not open relation with OID {n}')


@pytest.mark.parametrize('failures', [0, 1, 2])
async def test_a_database_error_the_queue_would_not_retry_is_read_again(monkeypatch, failures):
    calls = reads_that(monkeypatch, *[internal(n) for n in range(failures)], SNAPSHOT)
    assert await index_advisor.collect(None, 7) is SNAPSHOT
    assert calls == [7] * (failures + 1)


async def test_after_three_reads_the_last_error_fails_the_review(monkeypatch):
    calls = reads_that(monkeypatch, internal(1), internal(2), internal(3), SNAPSHOT)
    with pytest.raises(asyncpg.InternalServerError, match='OID 3'):
        await index_advisor.collect(None, None)
    assert len(calls) == index_advisor.CATALOG_READS == 3


@pytest.mark.parametrize(
    'error',
    [
        asyncpg.LockNotAvailableError('canceling statement due to lock timeout'),
        asyncpg.SerializationError('could not serialize access'),
        TypeError('a bug'),
    ],
)
async def test_an_error_the_queue_retries_and_a_python_error_are_not_read_again(monkeypatch, error):
    calls = reads_that(monkeypatch, error, SNAPSHOT)
    with pytest.raises(type(error)):
        await index_advisor.collect(None, None)
    assert len(calls) == 1
