"""A write keeps a field's type: the one function that judges every write (field_registry.judge), at the code's level.
Every row of the conversion table with the values it refuses beside it, the stored form of a converted number, what
a field with no type takes, a value sent back as stored, the refusal's body, and the 409 of two first writes at once.
The routes are the spec tests'."""

import json
from typing import Any

import pytest

from backend.api_errors import CodedHTTPException
from backend.field_registry import (
    NOT_CONVERTED,
    Judged,
    converted,
    fits,
    judge,
    refuse,
    refuse_type_just_set,
    sent_back,
)

# Texts a number field converts: the stored form is the one the same number sent as a JSON number is stored in.
NUMBER_TEXTS = [
    '4',
    '4.0',
    '4.50',
    '-0',
    '-0.0',
    '-3.5',
    '0',
    '0.1',
    '1000000000000000.0',
    '12345678901234567890',
    '3.14159265358979323846',
    '0.1000000000000000055511151231257827',
    '1' + '0' * 300,
    '1' + '0' * 308 + '.5',
]
REFUSED_BY_A_NUMBER_FIELD = [
    '07',
    ' 4',
    '4 ',
    '+4',
    '4.',
    '.5',
    '-.5',
    '1e3',
    '1E3',
    '1.5e-05',
    'NaN',
    'nan',
    'Infinity',
    '-Infinity',
    '',
    '1' + '0' * 400,  # past a float
    '1' + '0' * 400 + '.0',
    '9' * 5000,  # more digits than Python reads into an int
    '4\n',
    '٤',  # a digit of another script
    '4,5',
    '0x10',
    '1_000',
    'CC BY 2.0',
    True,
    False,
    [4],
    {'value': 4},
]


@pytest.mark.parametrize('text', NUMBER_TEXTS)
def test_a_number_field_converts_a_plain_decimal_text_to_the_number_sent_as_json(text):
    value = converted('number', text)
    assert value is not NOT_CONVERTED
    # json.loads is how the server decodes a number sent: the converted value is stored as that one is.
    sent = json.loads(text)
    assert json.dumps(value) == json.dumps(sent)
    assert type(value) is type(sent)
    assert not fits('number', text)


def test_the_stored_form_of_the_bands_the_contract_names():
    assert (converted('number', '4'), type(converted('number', '4'))) == (4, int)
    assert json.dumps(converted('number', '4.0')) == '4.0'
    assert json.dumps(converted('number', '4.50')) == '4.5'
    assert json.dumps(converted('number', '1000000000000000.0')) == '1000000000000000.0'
    assert converted('number', '12345678901234567890') == 12345678901234567890
    assert json.dumps(converted('number', '3.14159265358979323846')) == '3.141592653589793'


@pytest.mark.parametrize('value', REFUSED_BY_A_NUMBER_FIELD)
def test_a_number_field_refuses_everything_else(value):
    assert not fits('number', value)
    assert converted('number', value) is NOT_CONVERTED


def test_a_yes_no_field_converts_exactly_true_and_false():
    assert converted('boolean', 'true') is True
    assert converted('boolean', 'false') is False
    for value in ('True', 'TRUE', 'false ', 'yes', '1', '0', '', 1, 0, 1.0, ['true'], {'true': 1}):
        assert not fits('boolean', value)
        assert converted('boolean', value) is NOT_CONVERTED
    assert fits('boolean', True) and fits('boolean', False)


def test_what_fits_each_type():
    # A text field takes any single value, as sent; never a list or an object.
    for value in ('x', '', 4, 4.5, True, False, '2026-01-01'):
        assert fits('string', value)
    for container in ([1], [], {}, {'a': 1}):
        assert not fits('string', container) and converted('string', container) is NOT_CONVERTED
    assert fits('number', 4) and fits('number', -0.5) and not fits('number', True)
    assert fits('datetime', '2026-01-01') and fits('datetime', '2026-01-01T10:00:00+02:00')
    for other in ('', 'soon', '2026-02-30', 20260101, True, ['2026-01-01']):
        assert not fits('datetime', other) and converted('datetime', other) is NOT_CONVERTED
    assert fits('list', []) and fits('list', ['a']) and not fits('list', 'a') and not fits('list', {})
    assert fits('object', {}) and not fits('object', []) and not fits('object', 'a')
    # Nothing else converts: no list from one value, no date from a number, no number from true.
    assert converted('list', 'a') is NOT_CONVERTED
    assert converted('object', '{}') is NOT_CONVERTED
    assert converted('number', True) is NOT_CONVERTED
    assert converted('boolean', 1) is NOT_CONVERTED
    # null is no value: it fits every type. A field with no type yet takes anything.
    for field_type in ('number', 'boolean', 'string', 'datetime', 'list', 'object', 'unknown'):
        assert fits(field_type, None)
    assert fits('unknown', [1]) and fits('unknown', 'x')


def test_judge_converts_in_place_and_reports_what_does_not_fit():
    declared = {'n': 'number', 'b': 'boolean', 's': 'string', 'd': 'datetime', 'l': 'list'}
    first = {'n': '4.50', 'b': 'true', 's': 5, 'd': '2026-01-01', 'l': ['x'], 'new': 'x'}
    second = {'n': 'CC BY 2.0', 'b': 'yes', 's': [1], 'd': '', 'l': 'x', 'new': 3}
    third = {'n': 'cheap', 'n2': None}
    judged = judge(declared, [('a.jpg', first), ('b.jpg', second), ('c.jpg', third)])
    assert first == {'n': 4.5, 'b': True, 's': 5, 'd': '2026-01-01', 'l': ['x'], 'new': 'x'}
    assert [(sample, name, sent) for sample, _, name, sent in judged.converted] == [
        ('a.jpg', 'n', '4.50'),
        ('a.jpg', 'b', 'true'),
    ]
    assert judged.misfits == [
        ('b.jpg', 'n', 'number', 'CC BY 2.0'),
        ('b.jpg', 'b', 'boolean', 'yes'),
        ('b.jpg', 's', 'string', [1]),
        ('b.jpg', 'd', 'datetime', ''),
        ('b.jpg', 'l', 'list', 'x'),
        ('c.jpg', 'n', 'number', 'cheap'),
    ]
    # A field with no type takes the request's: a number and a text make a text field, no mix.
    assert judged.mixed == {}
    assert second['n'] == 'CC BY 2.0'


def test_a_new_field_never_converts_and_refuses_a_list_or_an_object_beside_other_kinds():
    texts: list[tuple[str, dict[str, Any]]] = [('a', {'f': '4'}), ('b', {'f': 4})]
    assert judge({}, texts) == Judged([], [], {})
    assert texts[0][1]['f'] == '4'
    # The record says unknown (a type set to unknown by hand): the same.
    assert judge({'f': 'unknown'}, [('a', {'f': [1]}), ('b', {'f': [2]})]) == Judged([], [], {})
    mixed = judge({}, [('a', {'f': 'x'}), ('b', {'f': None}), ('c', {'f': ['x']}), ('d', {'f': '2026-01-01'})])
    assert mixed.mixed == {'f': ['datetime', 'list', 'string']}
    assert judge({}, [('a', {'f': [1]}), ('b', {'f': {'x': 1}})]).mixed == {'f': ['list', 'object']}


def test_names_that_are_no_fields_are_not_judged_but_a_mirrors_own_are():
    declared = {'id': 'number', 'tags': 'number', 'detections.label': 'number', '@local.x': 'number'}
    rows = [('a', {'id': 'x', 'tags': 'x', 'detections.label': 'x', '@local.x': 'x'})]
    assert judge(declared, rows) == Judged([], [], {})
    # A mirror's own fields come without their prefix, and every name is one: `@local.tags` too.
    local = judge({'tags': 'number', 'w': 'number'}, [(7, {'tags': 'x', 'w': '3'})], local=True)
    assert local.misfits == [(7, '@local.tags', 'number', 'x')]
    assert [name for _, _, name, _ in local.converted] == ['w']
    assert judge({}, [(1, {'w': [1]}), (2, {'w': 1})], local=True).mixed == {'@local.w': ['list', 'number']}


def test_a_value_sent_back_as_stored_is_not_judged():
    declared = {'license': 'number', 'n': 'number'}
    sent: dict[str, Any] = {'license': 'CC BY 2.0', 'n': '4'}
    judged = sent_back(judge(declared, [(17, sent)]), {(17, 'license'): 'CC BY 2.0', (17, 'n'): '4'})
    # Neither refused nor converted: both stay as stored.
    assert judged == Judged([], [], {}) and sent == {'license': 'CC BY 2.0', 'n': '4'}
    # Equal as the server decodes JSON: the number 4 stored is not the text "4" sent, which converts.
    sent = {'license': 'CC BY 4.0', 'n': '4'}
    judged = sent_back(judge(declared, [(17, sent)]), {(17, 'license'): 'CC BY 2.0', (17, 'n'): 4})
    assert [misfit[3] for misfit in judged.misfits] == ['CC BY 4.0'] and sent['n'] == 4
    # Another sample's stored value is not this one's.
    judged = sent_back(judge(declared, [(18, {'license': 'CC BY 2.0'})]), {(17, 'license'): 'CC BY 2.0'})
    assert len(judged.misfits) == 1


def body(call):
    with pytest.raises(CodedHTTPException) as refused:
        call()
    error = refused.value
    assert (error.status_code, error.code) == (422, 'value_does_not_fit')
    return error


def test_the_refusal_names_each_field_at_fault_in_name_order():
    rows: list[tuple[str, dict[str, Any]]] = [
        ('a.jpg', {'when': '', 'license': 'CC BY 2.0'}),
        ('b.jpg', {'license': 'CC BY 4.0'}),
        ('c.jpg', {'license': 3, 'photo': ['x']}),
        ('d.jpg', {'photo': 'y'}),
    ]
    error = body(lambda: refuse(judge({'license': 'number', 'when': 'datetime'}, rows), 'filepath'))
    assert error.body['fields'] == [
        {'field': 'license', 'type': 'number', 'count': 2, 'sample': {'filepath': 'a.jpg'}, 'value': 'CC BY 2.0'},
        {'field': 'photo', 'type': None, 'kinds': ['list', 'string']},
        {'field': 'when', 'type': 'datetime', 'count': 1, 'sample': {'filepath': 'a.jpg'}, 'value': ''},
    ]
    assert error.detail.startswith('Nothing was written: values of 3 fields do not fit their types. ')
    assert 'photo (no type yet): its values mix list and string' in error.detail
    assert "license (number): 2 values, e.g. sample 'a.jpg' sent \"CC BY 2.0\"" in error.detail
    assert error.detail.endswith("Change the field's type, or clear the field. Retrying won't pass.")
    one = body(lambda: refuse(judge({'n': 'number'}, [(17, {'n': 'cheap'})]), 'id'))
    assert one.body['fields'] == [{'field': 'n', 'type': 'number', 'count': 1, 'sample': {'id': 17}, 'value': 'cheap'}]
    assert one.detail.startswith("Nothing was written: a value does not fit its field's type. n (number): 1 value")


def test_the_refusal_cuts_a_long_value_and_names_at_most_five_fields():
    long = 'é' * 300
    error = body(lambda: refuse(judge({'n': 'number'}, [(1, {'n': long})]), 'id'))
    (entry,) = error.body['fields']
    assert entry['value_shortened'] is True and entry['value'] == json.dumps(long, ensure_ascii=False)[:200]
    short = body(lambda: refuse(judge({'n': 'number'}, [(1, {'n': 'x' * 198})]), 'id'))
    assert 'value_shortened' not in short.body['fields'][0] and short.body['fields'][0]['value'] == 'x' * 198
    names = [f'f{index}' for index in range(7)]
    error = body(lambda: refuse(judge(dict.fromkeys(names, 'number'), [(1, dict.fromkeys(names, 'x'))]), 'id'))
    assert [entry['field'] for entry in error.body['fields']] == names
    assert 'f4 (number)' in error.detail and 'f5 (number)' not in error.detail
    assert 'and 2 more fields (see fields)' in error.detail


def test_one_value_set_on_many_counts_each_sample_named_and_none_found_by_a_filter():
    judged = judge({'n': 'number'}, [(5, {'n': 'cheap'})])
    error = body(lambda: refuse(judged, 'id', each=40))
    assert error.body['fields'] == [
        {'field': 'n', 'type': 'number', 'count': 40, 'sample': {'id': 5}, 'value': 'cheap'},
    ]
    assert 'n (number): 40 values, e.g. sample 5 sent "cheap"' in error.detail
    # Samples a filter finds: no count, no sample.
    error = body(lambda: refuse(judged, 'id', each=None))
    assert error.body['fields'] == [{'field': 'n', 'type': 'number', 'value': 'cheap'}]
    assert 'n (number): sent "cheap"' in error.detail
    refuse(judge({'n': 'number'}, [(5, {'n': '4'})]), 'id')


def test_two_first_writes_at_once_the_other_is_refused_to_retry():
    # This write gave `price` the type string, judged as if it had none; another made it a number meanwhile.
    with pytest.raises(CodedHTTPException) as refused:
        refuse_type_just_set({'price': 'string', 'other': 'number'}, {'other': 'number'}, {'price': 'number'})
    error = refused.value
    assert (error.status_code, error.code, error.headers) == (409, 'field_type_just_set', {'Retry-After': '1'})
    assert "'price' (number)" in error.detail and 'retry passes' not in error.detail
    # The same type, a field judged by its type, or values all null: nothing to refuse.
    refuse_type_just_set({'price': 'number'}, {}, {'price': 'number'})
    refuse_type_just_set({'price': 'string'}, {'price': 'number'}, {'price': 'number'})
    refuse_type_just_set({'price': 'unknown'}, {}, {'price': 'number'})
    refuse_type_just_set({'price': 'string'}, {'price': 'unknown'}, {'price': 'string'})
    with pytest.raises(CodedHTTPException) as local:
        refuse_type_just_set({'w': 'list'}, {}, {'w': 'number'}, '@local.')
    assert "'@local.w' (number)" in local.value.detail
