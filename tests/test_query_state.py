from datetime import date

from qt_finance.query_state import (
    from_legacy_intent,
    merge_query_state,
    query_state_to_legacy,
)
from qt_finance.query_state_parser import parse_query_state


MONTHS = {'2026-08', '2026-09', '2026-10', '2026-11'}
TODAY = date(2026, 11, 27)


def state_of(text, previous=None, merchants=()):
    result = parse_query_state(text, previous=previous, months=MONTHS, today=TODAY, merchants=merchants)
    assert result is not None
    return result['state']


def test_equivalent_category_phrases_produce_same_state():
    states = [
        state_of('10月份餐饮花了多少'),
        state_of('10月份吃饭花了多少'),
        state_of('10月份在吃的上花了多少'),
        state_of('10月份餐饮这一块花了多少'),
    ]
    expected = {
        'metric': 'expense',
        'period': '2026-10',
        'categories': ['餐饮'],
        'category_mode': 'single',
    }
    for state in states:
        assert {key: state[key] for key in expected} == expected


def test_multi_category_modes_are_explicit():
    separate = state_of('10月份交通和购物分别花了多少')
    total = state_of('10月份交通和购物合计花了多少')
    ambiguous = state_of('10月份交通和购物花了多少')
    assert separate['category_mode'] == 'separate'
    assert total['category_mode'] == 'total'
    assert 'category_mode' in ambiguous['ambiguous']


def test_follow_up_merges_previous_period_and_replaces_category():
    previous = state_of('10月份花了多少钱')
    follow = state_of('在交通上呢', previous=previous)
    assert follow['period'] == '2026-10'
    assert follow['categories'] == ['交通']
    assert follow['category_mode'] == 'single'


def test_explicit_merchant_takes_precedence_over_category_alias():
    result = parse_query_state(
        '10月份在麦当劳花了多少钱',
        months=MONTHS,
        today=TODAY,
        merchants=['麦当劳'],
    )
    assert result is None


def test_query_state_legacy_round_trip_keeps_category_mode():
    state = state_of('10月份交通和购物分别花了多少')
    legacy = query_state_to_legacy(state)
    restored = from_legacy_intent(legacy)
    assert restored['categories'] == ['交通', '购物']
    assert restored['category_mode'] == 'separate'


def test_merge_query_state_rejects_unbounded_patch():
    state = state_of('10月份餐饮花了多少')
    merged = merge_query_state(state, {'amount_cents': 1, 'category_mode': 'total'})
    assert 'amount_cents' not in merged
    assert merged['category_mode'] == 'total'


def test_model_can_fill_slots_but_unknown_merchant_is_rejected():
    class Model:
        def parse_query_state(self, text):
            return {
                'task': 'ledger_query',
                'metric': 'expense',
                'period': 'last_month',
                'categories': ['餐饮'],
                'category_mode': 'single',
                'merchant': None,
            }

    result = parse_query_state(
        '帮我搞一下上个月的吃东西情况',
        months=MONTHS,
        today=TODAY,
        client=Model(),
    )
    assert result['source'] == 'model_slots'
    assert result['state']['categories'] == ['餐饮']

    class BadModel:
        def parse_query_state(self, text):
            return {
                'task': 'ledger_query',
                'metric': 'expense',
                'period': 'last_month',
                'categories': ['餐饮'],
                'category_mode': 'single',
                'merchant': '编造商户',
            }

    assert parse_query_state(
        '帮我搞一下上个月的吃东西情况',
        months=MONTHS,
        today=TODAY,
        client=BadModel(),
    ) is None
