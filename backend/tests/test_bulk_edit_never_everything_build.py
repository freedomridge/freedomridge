"""A bulk edit is never a silent "every sample" (backend/bulk_jobs.py): one function says whether a filter is complete,
for a tag, a set, a delete, a delete of vectors and a mirror's tag edit, asked where the request is accepted and where
the runner takes up a job that an earlier release queued. What is seen here is what no request shows: where it is asked
and where not, that it is told apart from the compiler's own refusals by kind, and that a refusal fits in what the SDK
shows of one."""

import itertools
from typing import Any

import asyncpg
import pytest
from fastapi import HTTPException

from backend import bulk_jobs, follower_sync
from backend.label_fields import DatasetArrayColumns
from backend.routers import datasets, followers
from backend.tests import test_bulk_delete_never_everything_build as deletes
from backend.tests import test_bulk_jobs, test_field_registry_postgres, test_follower_sync
from backend.tests.test_bulk_delete_never_everything_build import OPERATIONS, ask, bounded, fill, group, leaf, none
from backend.tests.test_bulk_never_silent_everything_spec import run_to_the_end
from backend.validation import KnownKeys

registry_database = test_field_registry_postgres.registry_database
USER, postgres = deletes.USER, deletes.postgres
UNFINISHED = leaf('score', '<', None)
NOTHING_LEFT_OUT = none(leaf('id', 'in', []))
ANY_SCORE = leaf('score', 'exists')
EVERY_SAMPLE = {
    'delete': 'to delete every sample of the dataset, send the filter {}',
    'delete_embeddings': "to delete the field's vectors of every sample, send the filter {}",
    'tag': 'to edit every sample of the dataset, send the filter {}',
    'set': 'to edit every sample of the dataset, send the filter {}',
}
SHOWN_BY_THE_SDK = 500  # characters of a refusal (python/fridge/core/client.py, _raise_for_status)


def refusal(filters, operation='tag', columns=frozenset({'tags'})):
    """The words a request by the filter is refused with, or None."""
    try:
        bulk_jobs._require_complete(filters, 1, columns, operation)
    except HTTPException as refused:
        assert refused.status_code == 400
        return refused.detail
    return None


def taken_up(filters, operation='tag', checkpoint=None, **carried):
    """The words a job of the filter is refused with where the runner takes it up, or None."""
    args = {'operation': operation, 'filters': filters, **carried}
    try:
        bulk_jobs._require_accepted({'dataset_id': 1, 'args': args, 'checkpoint': checkpoint or {}})
    except bulk_jobs.FilterNotComplete as refused:
        return str(refused)
    return None


@pytest.fixture
def asked(monkeypatch):
    """Each time the one function is asked: (operation, whether with the dataset's fields, whether complete)."""
    calls: list[tuple[str, bool, bool]] = []
    incomplete = bulk_jobs._incomplete

    def asking(filters, dataset_id, operation, array_columns=None):
        lacking = incomplete(filters, dataset_id, operation, array_columns)
        calls.append((operation, array_columns is not None, lacking is None))
        return lacking

    monkeypatch.setattr(bulk_jobs, '_incomplete', asking)
    return calls


# ---------------------------------------------------------------- the words


@pytest.mark.parametrize('operation', OPERATIONS)
def test_a_refusal_says_what_is_left_undone_and_what_to_write_instead(operation):
    undone = 'deleted' if operation.startswith('delete') else 'changed'
    lacks = (
        "The condition 'farm !=' has no value. To ask whether a sample has a value for a field, use exists or "
        'not_exists.'
    )
    mend = 'omplete the condition or take it out; ' + EVERY_SAMPLE[operation]
    absent = leaf('farm', '!=', None)
    assert refusal(absent, operation) == f'The filter is not complete, so nothing is {undone}. {lacks} C{mend}'
    for more, checkpoint in (('', {}), ('more ', {'affected': 3})):
        assert taken_up(absent, operation, checkpoint) == (
            f"This job's filter is not complete, so nothing {more}is {undone}. {lacks} Discard the job and ask again: "
            f'c{mend}'
        )


@pytest.mark.parametrize('operation', OPERATIONS)
def test_an_exclusion_that_leaves_nothing_out_is_to_be_left_out_of_an_edit(operation):
    for filters in (NOTHING_LEFT_OUT, leaf('farm', 'not in', []), group('AND', deletes.WEED, NOTHING_LEFT_OUT)):
        for said in (refusal(filters, operation), taken_up(filters, operation)):
            assert 'it leaves nothing out' in said and said.endswith(EVERY_SAMPLE[operation])
            # A delete's words are as they were: without the exclusion it would delete every sample.
            assert ('leave the exclusion out' in said) == (operation != 'delete')
    # What another condition lacks is said as ever, whatever stands beside it.
    assert 'leave the exclusion out' not in refusal(group('AND', UNFINISHED, NOTHING_LEFT_OUT), operation)


@pytest.mark.parametrize('operation', OPERATIONS)
def test_a_whole_refusal_fits_in_what_the_sdk_shows(operation):
    long = 'field' * 100
    for filters in (
        leaf(long, '!=', None),
        leaf(long, 'in', ['x', None]),
        leaf(long, 'contains', ''),
        leaf(long, 'not in', []),
        leaf('score', '<', None),
        group('AND', 'x' * 1000),
    ):
        for said in (refusal(filters, operation), taken_up(filters, operation, {'affected': 1})):
            assert len(said) <= SHOWN_BY_THE_SDK and said.endswith(EVERY_SAMPLE[operation]), len(said)


# ---------------------------------------------------------------- not complete, and what the compiler refuses

# Fields that took a type, or became lists, since a job was queued, and a condition the compiler refuses on each now.
TODAY = DatasetArrayColumns({'tags'}, list_fields={'reviewers'}, datetime_fields={'seen_on'})
REFUSED_TODAY = {
    'a list': leaf('reviewers.rank', '>', 'gold'),
    'a date and time': leaf('seen_on', '>', 'spring'),
    'whatever the fields are': leaf('detections.confidence', '>', 'gold'),
}


@pytest.mark.parametrize('field', REFUSED_TODAY)
def test_a_job_from_before_is_not_refused_for_what_the_compiler_says_of_its_filter_today(field):
    today = REFUSED_TODAY[field]
    for filters in (today, none(today), group('OR', deletes.WEED, today), deletes.has(today)):
        assert 'not complete' not in refusal(filters, columns=TODAY), filters  # the compiler's words, at a request
        assert taken_up(filters) is None, filters


@pytest.mark.parametrize('field', REFUSED_TODAY)
def test_a_job_from_before_is_refused_for_what_is_not_complete_whichever_the_compiler_meets_first(field):
    for lacking, named in ((UNFINISHED, "'score <'"), (NOTHING_LEFT_OUT, "'id in'"), (group('OR'), '(OR) is empty')):
        for beside in itertools.permutations((lacking, REFUSED_TODAY[field])):
            for logic in ('AND', 'OR', 'NOT'):
                filters = group(logic, *beside)
                if logic == 'NOT' and lacking is NOTHING_LEFT_OUT:
                    filters = group('AND', filters, NOTHING_LEFT_OUT)  # turned around twice, it lists nothing
                assert named in taken_up(filters), filters


def test_the_two_are_told_apart_by_kind_and_not_by_their_words(monkeypatch):
    words = bulk_jobs._incomplete(UNFINISHED, 1, 'tag')[0]

    def refusing(*args, **options):
        raise HTTPException(400, words)

    monkeypatch.setattr(datasets, '_compile_filter_node', refusing)
    assert refusal(deletes.WEED) == words
    assert taken_up(deletes.WEED) is None


def test_a_job_from_before_is_judged_as_a_request_is():
    for filters in itertools.chain(*deletes.INCOMPLETE.values()):
        assert taken_up(filters) is not None, filters
    for filters in itertools.chain(*deletes.WHOLE.values(), deletes.COMPLETE.values()):
        assert taken_up(filters) is None, filters


def test_a_job_that_was_accepted_or_has_no_filter_is_not_asked(asked):
    assert taken_up(UNFINISHED, filter_accepted=True) is None
    assert taken_up({}) is None and taken_up(None) is None
    assert asked == []
    assert taken_up(UNFINISHED) and asked == [('tag', False, False)]


# ---------------------------------------------------------------- where it is asked


@postgres
@pytest.mark.parametrize('operation', OPERATIONS)
def test_a_job_accepted_here_is_asked_once_and_one_from_before_where_it_is_taken_up(
    registry_database,
    monkeypatch,
    asked,
    operation,
):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 2)

    async def scenario(database):
        await fill(database)
        test_bulk_jobs.submitted(await ask(operation, filters=ANY_SCORE))
        assert asked == [(operation, True, True)]
        assert (await database.fetchval('SELECT args FROM jobs'))['filter_accepted'] is True
        await test_bulk_jobs.finish(database)
        assert asked == [(operation, True, True)]

        await fill(database)
        asked.clear()
        test_bulk_jobs.submitted(await ask(operation, filters=ANY_SCORE))
        await database.execute("UPDATE jobs SET args = args - 'filter_accepted'")
        await test_bulk_jobs.finish(database)
        assert asked[0] == (operation, True, True) and set(asked[1:]) == {(operation, False, True)}

        # Without a filter there is nothing to ask, nor to note.
        await fill(database)
        asked.clear()
        by_no_filter: tuple[dict[str, Any], ...] = ({'filters': {}}, {'sample_ids': [1], 'background': True})
        for target in by_no_filter:
            test_bulk_jobs.submitted(await ask(operation, **target))
            assert 'filter_accepted' not in await database.fetchval('SELECT args FROM jobs')
            await test_bulk_jobs.finish(database)
            await fill(database)
        assert asked == []

    registry_database(bounded(scenario))


@postgres
@pytest.mark.parametrize('began', [False, True], ids=['not begun', 'part way'])
def test_a_job_from_before_by_an_incomplete_filter_ends_refused_and_is_discarded(registry_database, monkeypatch, began):
    monkeypatch.setattr(bulk_jobs, 'BATCH_SIZE', 2)

    async def changed(database):
        rows = await database.fetch("SELECT id FROM samples WHERE 'done' = ANY(tags) ORDER BY id")
        return [row['id'] for row in rows]

    async def scenario(database):
        await fill(database)
        with monkeypatch.context() as before_this_release:
            before_this_release.setattr(bulk_jobs, '_require_complete', lambda *_: None)
            job_id = test_bulk_jobs.submitted(await ask('tag', filters=UNFINISHED))
        if began:
            job = await test_bulk_jobs.claim(database)
            await test_bulk_jobs.step(database, job, release=True)
        done = await changed(database)
        assert done == ([1, 2] if began else [])
        await database.execute("UPDATE jobs SET args = args - 'filter_accepted'")
        for _ in range(2):
            job = await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
            assert (job['state'], job['error']['type']) == ('failed', 'FilterNotComplete')
            assert job['error']['message'] == taken_up(UNFINISHED, checkpoint=job['checkpoint'])
            assert ('nothing more is changed' in job['error']['message']) == began
            assert await changed(database) == done
            await bulk_jobs.resume(database.pool, job_id)  # it ends the same way
        await run_to_the_end(database, bulk_jobs.KIND, bulk_jobs.handler)
        assert (await bulk_jobs.discard(database.pool, job_id, USER))['discarded']

    registry_database(bounded(scenario))


async def mirrored(database, monkeypatch):
    """Dataset 1 with three images, and its mirror, whose tags go both ways: its id, and {primary's sample: its own}."""
    _, link = await test_follower_sync.setup(monkeypatch, database)
    await test_follower_sync.ingest([{'score': n} for n in (1, 2, 3)], dataset_id=1, prefix='s3://images/a')
    lab = await database.fetchval('SELECT id FROM followers')
    await followers.follow_dataset(lab, 1, followers.FollowOptions(tags='both'), user=USER)
    await test_follower_sync.sync(database, link)
    mirror = await test_follower_sync.mirror_of(database)
    copies = await test_follower_sync.copied(database, mirror)
    return mirror['dataset_id'], {origin: row['id'] for origin, row in copies.items()}


async def tagged(database):
    """The primary's samples that were tagged."""
    return {row['id'] for row in await database.fetch("SELECT id FROM samples WHERE dataset_id = 1 AND tags <> '{}'")}


@postgres
def test_a_mirrors_tag_edit_asks_for_its_filter_and_sends_nothing_that_is_refused(
    registry_database,
    monkeypatch,
    asked,
):
    async def scenario(database):
        mirror, own = await mirrored(database, monkeypatch)
        sent: list[tuple[str, int]] = []
        call = follower_sync.call

        async def counted(client, method, path, body=None):
            sent.append((method, len((body or {}).get('sample_ids', []))))
            return await call(client, method, path, body=body)

        monkeypatch.setattr(follower_sync, 'call', counted)

        async def tag(**target):
            return await datasets.bulk_tag_samples(mirror, datasets.BulkTagRequest(**target, add_tags=['x']), USER)

        for filters in (UNFINISHED, NOTHING_LEFT_OUT):
            with pytest.raises(HTTPException) as refused:
                await tag(filters=filters)
            assert (refused.value.status_code, refused.value.detail) == (400, refusal(filters))
            asked.pop()  # refusal's
            assert asked.pop() == ('tag', True, False) and asked == []
        assert sent == [] and await tagged(database) == set()

        # The same account of the follower's at the primary for {} as for ids, and its same refusal there.
        first = min(own)
        await database.execute("UPDATE follower_datasets SET tags = 'primary'")
        refusals = []
        everyone: dict[str, Any] = {'filters': {}}
        for target in ({'sample_ids': [own[first]]}, everyone):
            with pytest.raises(HTTPException) as refused:
                await tag(**target)
            refusals.append((refused.value.status_code, refused.value.detail))
        assert refusals[0] == refusals[1] and refusals[0][0] == 403
        await database.execute("UPDATE follower_datasets SET tags = 'both'")
        assert await tagged(database) == set()

        sent.clear()
        await tag(filters=leaf('score', '<', 3), sample_ids=[own[first]])
        assert asked == [('tag', True, True)] and sent == [('POST', 1)] and await tagged(database) == {first}
        await tag(filters={})
        assert asked == [('tag', True, True)] and sent[1:] == [('POST', 3)] and await tagged(database) == set(own)

    registry_database(bounded(scenario))


@postgres
@pytest.mark.parametrize('where', ['in the filter', 'beside a filter'])
def test_a_selection_that_expires_while_a_mirror_reads_its_samples_sends_nothing(registry_database, monkeypatch, where):
    """A NOT of a selection that has expired is every sample: so the selections are found alive after the read."""

    async def scenario(database):
        mirror, own = await mirrored(database, monkeypatch)
        chosen = datasets.SelectionTokenRequest(filters=leaf('id', '=', min(own.values())))
        token = (await datasets.create_selection_token(mirror, chosen, USER))['token']
        by = none(leaf('id', 'in_selection', token)) if where == 'in the filter' else leaf('score', '<', 3)
        target: dict[str, Any] = {'filters': by, 'selection_token': None if where == 'in the filter' else token}
        fetch = database.fetch
        reads: list[Any] = []

        async def slow(query, *args):
            if 'SELECT origin_id FROM mirror_samples' in query:
                await database.execute("UPDATE region_selections SET created_at = now() - interval '3 hours'")
                reads.append(await fetch(query, *args))
                return reads[-1]
            return await fetch(query, *args)

        monkeypatch.setattr(database, 'fetch', slow)
        with pytest.raises(HTTPException) as refused:
            await datasets.bulk_tag_samples(mirror, datasets.BulkTagRequest(**target, add_tags=['x']), USER)
        assert refused.value.status_code == 410 and len(reads) == 1
        assert await tagged(database) == set()

    registry_database(bounded(scenario))


@postgres
@pytest.mark.parametrize('when', ['before the read', 'after the read'])
def test_a_selection_that_expires_while_a_select_all_token_is_made_leaves_none(registry_database, monkeypatch, when):
    """Before the samples are read, while the request waits for a connection, or between that and the look: refused, and
    the rows that were written for the token go with it."""

    async def scenario(database):
        await fill(database)
        chosen = await deletes.token_of({1})
        execute = asyncpg.Connection.execute
        read: list[str] = []

        async def slow(connection, query, *args, **options):
            if not query.startswith('INSERT INTO region_selections'):
                return await execute(connection, query, *args, **options)
            time_over = "UPDATE region_selections SET created_at = now() - interval '3 hours'"
            if when == 'before the read':
                await database.execute(time_over)
            read.append(await execute(connection, query, *args, **options))
            if when == 'after the read':
                await database.execute(time_over)
            return read[-1]

        monkeypatch.setattr(asyncpg.Connection, 'execute', slow)
        everything_but = datasets.SelectionTokenRequest(filters=none(leaf('id', 'in_selection', chosen)))
        with pytest.raises(HTTPException) as refused:
            await datasets.create_selection_token(1, everything_but, USER)
        assert refused.value.status_code == 410
        # A NOT of the selection once its time was over had taken every sample.
        taken = len(deletes.EVERYTHING) - (when == 'after the read')
        assert read == [f'INSERT 0 {taken}']
        kept = await database.fetch('SELECT token, sample_id FROM region_selections')
        assert [tuple(row) for row in kept] == [(chosen, 1)]

    registry_database(bounded(scenario))


# ---------------------------------------------------------------- the keys


@postgres
@pytest.mark.parametrize('background', [False, True], ids=['at once', 'as a job'])
def test_what_is_sent_for_a_spared_sample_is_neither_judged_nor_staged(registry_database, background):
    async def scenario(database):
        await fill(database)
        await database.execute(
            "INSERT INTO dataset_fields (dataset_id, field_name, field_type) VALUES (1, 'score', 'number') "
            "ON CONFLICT (dataset_id, field_name) DO UPDATE SET field_type = 'number'",
        )
        sent = {1: {'score': 7}, 2: {'score': 'no number'}}
        updates = [datasets.BulkSetUpdate(sample_id=key, metadata=metadata) for key, metadata in sent.items()]
        for spared, scores in (([2], {1: 7, 2: 1}), ([1, 2], {1: 7, 2: 1})):
            request = datasets.BulkSetRequest(updates=updates, excluded_ids=spared, background=background)
            answer = await datasets.bulk_set_metadata(1, request, USER)
            if background:
                job_id = test_bulk_jobs.submitted(answer)
                staged = 'SELECT sample_id FROM bulk_job_targets WHERE job_id = $1'
                assert {row['sample_id'] for row in await database.fetch(staged, job_id)} == {1, 2} - set(spared)
                answer = (await test_bulk_jobs.finish(database))['result']
            assert answer['updated_count'] == 2 - len(spared)
            rows = await database.fetch("SELECT id, metadata->'score' AS score FROM samples WHERE id <= 2")
            assert {row['id']: row['score'] for row in rows} == scores

    registry_database(bounded(scenario))


@postgres
@pytest.mark.parametrize('operation', OPERATIONS)
def test_ids_that_are_all_spared_leave_nothing_and_not_everything(registry_database, operation):
    async def scenario(database):
        await fill(database)
        before = await database.fetch('SELECT id, tags, metadata FROM samples ORDER BY id')
        token = await deletes.token_of({1, 2, 3})
        targets: tuple[dict[str, Any], ...] = (
            {},
            {'filters': {}},
            {'filters': ANY_SCORE},
            {'selection_token': token},
        )
        for beside in targets:
            answer = await ask(operation, sample_ids=[1, 2], excluded_ids=[2, 1], **beside)
            if not isinstance(answer, dict):
                test_bulk_jobs.submitted(answer)
                answer = (await test_bulk_jobs.finish(database))['result']
            assert answer[bulk_jobs._count_key(operation)] == 0, beside
            assert await database.fetch('SELECT id, tags, metadata FROM samples ORDER BY id') == before, beside

    registry_database(bounded(scenario))


TARGET = 'sample_ids, selection_token, excluded_ids, filters, background'
BODIES: dict[str, tuple[type[KnownKeys], dict[str, Any], str]] = {
    'delete': (datasets.BulkTargetRequest, {}, f'deleted. It takes {TARGET}'),
    'tag': (datasets.BulkTagRequest, {}, f'changed. It takes {TARGET}, add_tags, remove_tags, field_name'),
    'set': (datasets.BulkSetRequest, {}, f'changed. It takes {TARGET}, metadata, remove_metadata_keys, updates'),
    'an item': (datasets.BulkSetUpdate, {'sample_id': 1}, 'changed. It takes sample_id, metadata'),
}


@pytest.mark.parametrize('body', BODIES)
def test_a_key_that_is_not_taken_is_named_with_those_that_are(body):
    model, needed, taken = BODIES[body]
    called = 'An item of updates' if body == 'an item' else 'This request'

    def said(**keys):
        with pytest.raises(HTTPException) as refused:
            model(**needed, **keys)
        assert refused.value.status_code == 400
        return refused.value.detail

    assert said(excluded_id=[1]) == f"{called} does not take 'excluded_id', so nothing is {taken}"
    assert "does not take 'a', 'b', 'c' and 2 more, so" in said(a=1, b=1, c=1, d=1, e=1)
    long = said(**{letter * 1000: 1 for letter in 'abcde'})
    assert len(long) <= SHOWN_BY_THE_SDK and long.endswith(taken)
    model(**needed)  # what it needs alone is taken


def test_an_item_of_updates_is_checked_in_its_request():
    body: dict[str, Any] = {'updates': [{'sample_id': 1, 'metdata': {'a': 1}}]}
    with pytest.raises(HTTPException) as refused:
        datasets.BulkSetRequest(**body)
    assert (refused.value.status_code, "'metdata'" in refused.value.detail) == (400, True)


@pytest.mark.parametrize('body', ['delete', 'tag', 'set'])
def test_an_empty_token_is_refused_and_null_is_no_token(body):
    model, _, taken = BODIES[body]
    targets: tuple[dict[str, Any], ...] = ({}, {'sample_ids': [1]}, {'filters': {}})
    for beside in targets:
        with pytest.raises(HTTPException) as refused:
            model(selection_token='', **beside)
        assert refused.value.status_code == 400
        undone = taken.split('.')[0]
        assert refused.value.detail.startswith(f'The selection_token is empty, so nothing is {undone}. ')
        model(selection_token=None, **beside)


def test_a_followers_tag_edit_may_hold_a_key_of_a_later_release():
    body: dict[str, Any] = {'sample_ids': [1], 'add_tags': ['x'], 'a_later_key': True}
    assert followers.TagRequest(**body).sample_ids == [1]
