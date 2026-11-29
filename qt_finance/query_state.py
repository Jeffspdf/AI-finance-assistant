"""Canonical, local-only representation of a ledger query."""

from copy import deepcopy

from finance.categories import (
    CATEGORIES,
    EXPENSE_CATEGORIES,
    categories_in_question,
    normalize_category_terms,
)


QUERY_METRICS = {
    'expense', 'income', 'balance', 'count', 'top', 'share', 'budget',
    'compare', 'average_expense', 'average_income',
}
QUERY_PERIODS = {'this_month', 'last_month', 'all', 'last_3_complete_months'}
QUERY_MODES = {'single', 'separate', 'total'}


def empty_query_state():
    return {
        'task': 'ledger_query',
        'metric': 'expense',
        'period': 'all',
        'date_from': None,
        'date_to': None,
        'categories': [],
        'merchant': None,
        'category_mode': 'single',
        'basis': 'net',
        'exclude_categories': [],
        'exclude_merchant': None,
        'missing': [],
        'ambiguous': [],
    }


def _canonical_categories(values):
    result = []
    for value in values or ():
        if not isinstance(value, str) or not value.strip():
            continue
        canonical = normalize_category_terms(value.strip())
        if canonical in CATEGORIES and canonical not in result:
            result.append(canonical)
    return result


def normalize_query_state(state):
    """Return a validated, deduplicated and canonical query state."""
    result = empty_query_state()
    if not isinstance(state, dict):
        return result
    result.update({key: deepcopy(value) for key, value in state.items() if key in result})
    categories = _canonical_categories(result.get('categories'))
    if not categories and result.get('category'):
        categories = _canonical_categories([result['category']])
    result['categories'] = categories
    result.pop('category', None)

    if result.get('metric') not in QUERY_METRICS:
        result['metric'] = 'expense'
    if result.get('period') not in QUERY_PERIODS and not isinstance(result.get('period'), str):
        result['period'] = 'all'
    if result.get('category_mode') not in QUERY_MODES:
        result['category_mode'] = 'single' if len(categories) <= 1 else 'separate'
    if result.get('basis') not in ('net', 'gross'):
        result['basis'] = 'net'
    if not isinstance(result.get('missing'), list):
        result['missing'] = []
    if not isinstance(result.get('ambiguous'), list):
        result['ambiguous'] = []
    if not categories:
        result['category_mode'] = 'single'
    elif len(categories) > 1 and result['category_mode'] == 'single':
        result['missing'] = list(dict.fromkeys([*result['missing'], 'category_mode']))
    return result


def from_legacy_intent(intent):
    """Convert the existing intent dialects into QueryState."""
    if not isinstance(intent, dict):
        return None
    metric = intent.get('metric', 'expense')
    compare = intent.get('compare_categories')
    categories = intent.get('categories')
    if categories is None:
        categories = compare if compare is not None else (
            [intent['category']] if intent.get('category') else []
        )
    if metric == 'compare':
        category_mode = 'separate'
    elif metric == 'breakdown':
        category_mode = 'separate'
    elif categories and len(categories) > 1:
        category_mode = 'total'
    else:
        category_mode = 'single'
    state = dict(intent)
    state.update(
        task='ledger_query',
        metric=metric,
        categories=list(categories or ()),
        category_mode=category_mode,
        basis=intent.get('amount_basis', 'net'),
    )
    state.pop('category', None)
    state.pop('compare_categories', None)
    return normalize_query_state(state)


def merge_query_state(previous, patch):
    """Apply a bounded patch to a previous state without changing financial rules."""
    state = normalize_query_state(previous)
    if not isinstance(patch, dict):
        return state
    allowed = {
        'metric', 'period', 'date_from', 'date_to', 'categories', 'merchant',
        'category_mode', 'basis', 'exclude_categories', 'exclude_merchant',
    }
    for key, value in patch.items():
        if key not in allowed:
            continue
        if key == 'categories':
            value = _canonical_categories(value)
        state[key] = deepcopy(value)
    return normalize_query_state(state)


def query_state_to_legacy(state):
    """Translate QueryState into the intent shape consumed by finance.qa."""
    state = normalize_query_state(state)
    categories = list(state['categories'])
    metric = state['metric']
    legacy = {
        'metric': metric,
        'period': state['period'],
        'category': None,
        'merchant': state.get('merchant'),
    }
    if state.get('date_from'):
        legacy.update(period='all', date_from=state['date_from'], date_to=state['date_to'])
    if state.get('exclude_categories'):
        legacy['exclude_categories'] = list(state['exclude_categories'])
    if state.get('exclude_merchant'):
        legacy['exclude_merchant'] = state['exclude_merchant']
    if state.get('basis') == 'gross':
        legacy['amount_basis'] = 'gross'

    if len(categories) == 1:
        legacy['category'] = categories[0]
    elif categories and state['category_mode'] == 'separate':
        if len(categories) == 2:
            legacy['metric'] = 'compare'
            legacy['compare_categories'] = categories
        else:
            legacy['metric'] = 'breakdown'
            legacy['categories'] = categories
    elif categories and state['category_mode'] == 'total':
        legacy['metric'] = 'expense'
        legacy['categories'] = categories
    return legacy
