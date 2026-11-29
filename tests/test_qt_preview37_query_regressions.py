from threading import Event
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from finance.storage import Store
from qt_finance.services import query_ledger


@pytest.fixture
def ledger(tmp_path):
    store = Store(tmp_path / 'preview37-query.sqlite3')
    for date, merchant, category, cents in (
        ('2026-10-01', '地铁', '交通', 2200),
        ('2026-10-02', '商场', '购物', 3300),
        ('2026-10-03', '电影', '娱乐', 1550),
        ('2026-11-01', '公交', '交通', 9900),
    ):
        store.add_manual_transaction(date, merchant, cents, '支出', category)
    return store


@pytest.mark.parametrize(
    'question',
    (
        '10月份交通和购物合计花了多少钱',
        '10月份交通和购物一共花了多少钱',
        '10月份交通和购物加起来花了多少钱',
    ),
)
def test_multi_category_total_uses_selected_month(ledger, question):
    before = Path(ledger.path).read_bytes()
    result = query_ledger(ledger.path, question, None, Event())
    assert result['status'] == 'ok'
    assert result['scope'] == '2026-10'
    assert result['query_state']['categories'] == ['交通', '购物']
    assert result['amounts'] == [('交通、购物', 5500)]
    assert {row['category'] for row in result['evidence']} == {'交通', '购物'}
    assert Path(ledger.path).read_bytes() == before


def test_ambiguous_multi_category_question_asks_total_or_breakdown(ledger):
    result = query_ledger(ledger.path, '10月份交通和购物花了多少钱', None, Event())
    assert result['status'] == 'unsupported'
    assert '合计' in result['answer'] and '分别' in result['answer']
    assert result['choices']
    assert result['evidence'] == []


def test_multi_category_total_suggestions_keep_category_scope(ledger):
    result = query_ledger(ledger.path, '10月份交通和购物合计花了多少钱', None, Event())
    assert '查看分类构成' not in result['suggestions']
    assert '查看交易明细' not in result['suggestions']
    suggestion = '分别看交通和购物'
    assert suggestion in result['suggestions']

    follow = query_ledger(
        ledger.path,
        result['suggestion_labels'][suggestion],
        None,
        Event(),
        previous=result,
    )
    assert follow['status'] == 'ok'
    assert follow['scope'] == '2026-10'
    assert follow['query_state']['compare_categories'] == ['交通', '购物']
    assert {row['category'] for row in follow['evidence']} == {'交通', '购物'}


@pytest.mark.parametrize(
    'question, category, cents',
    (
        ('10月份在吃的上花了多少', '餐饮', 5000),
        ('10月份在住宿上花了多少', '居住', 6000),
        ('10月份出行花了多少', '交通', 7000),
        ('10月份买东西花了多少', '购物', 8000),
        ('10月份看病花了多少', '医疗', 9000),
        ('10月份水电花了多少', '生活缴费', 10000),
    ),
)
def test_colloquial_category_aliases_are_canonicalized(tmp_path, question, category, cents):
    path = tmp_path / f'{category}.sqlite3'
    store = Store(path)
    store.add_manual_transaction('2026-10-05', '合成记录', cents, '支出', category)
    result = query_ledger(path, question, None, Event())
    assert result['status'] == 'ok'
    assert result['scope'] == '2026-10'
    assert result['query_state']['category'] == category
    assert {row['category'] for row in result['evidence']} == {category}


def test_unfiltered_month_query_still_offers_category_breakdown(ledger):
    result = query_ledger(ledger.path, '10月份花了多少钱', None, Event())
    assert '查看分类构成' in result['suggestions']


@pytest.mark.parametrize(
    'question',
    (
        '在交通上呢',
        '交通上呢',
        '交通方面呢',
        '交通这一块呢',
        '那交通呢',
        '只看交通',
    ),
)
def test_category_follow_up_inherits_previous_month(ledger, question):
    first = query_ledger(ledger.path, '10月份花了多少钱', None, Event())
    assert first['scope'] == '2026-10'

    result = query_ledger(ledger.path, question, None, Event(), previous=first)
    assert result['status'] == 'ok'
    assert result['scope'] == '2026-10'
    assert result['query_state']['category'] == '交通'
    assert sum(row['amount_cents'] for row in result['evidence']) == 2200
    assert {row['category'] for row in result['evidence']} == {'交通'}


def test_cancelling_clarification_clears_old_interactive_choices():
    from qt_finance.chat import ChatPage

    class Control:
        enabled = True
        visible = True

        def setEnabled(self, enabled):
            self.enabled = enabled

        def hide(self):
            self.visible = False

    payload = {'choices': {'合计看': '合计查询', '分别看': '分别查询'}}
    controls = [Control(), Control(), Control()]
    page = SimpleNamespace(submit=Mock(), save_sessions=Mock())
    page.close_clarification = lambda result, widgets: ChatPage.close_clarification(page, result, widgets)

    ChatPage.cancel_clarification(page, payload, controls)

    page.submit.assert_called_once_with('取消', query_context=payload)
    assert payload == {'choices': {}, 'clarification_cancelled': True}
    assert all(not control.enabled and not control.visible for control in controls)
    page.save_sessions.assert_called_once()
