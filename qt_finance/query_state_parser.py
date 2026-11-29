"""Bounded local parser that produces QueryState before legacy parsing."""

from datetime import date
import re

from finance.categories import categories_in_question, normalize_category_terms
from finance.qa import month_shift, parse_question
from .query_state import (
    from_legacy_intent,
    merge_query_state,
    normalize_query_state,
)


MONTH = r'20\d{2}-(?:0[1-9]|1[0-2])'
MONTH_TOKEN = r'(1[0-2]|0?[1-9]|十[一二]?|[一二三四五六七八九])'
MONTH_NUMBERS = {name: number for number, name in enumerate('一 二 三 四 五 六 七 八 九 十 十一 十二'.split(), 1)}
TOTAL_MARKERS = r'(?:合计|总共|一共|共计|统共|加起来|一起)'
SEPARATE_MARKERS = r'(?:各自?|分别)'
CATEGORY_END = r'(?:上|方面|这(?:一)?块(?:儿)?|这边)?'


def _normalize_bare_months(text, months):
    def replace(match):
        token = match.group(1)
        number = MONTH_NUMBERS.get(token)
        if number is None and token.isdigit():
            number = int(token)
        if number is None:
            return match.group(0)
        matches = sorted(month for month in (months or ()) if month.endswith(f'-{number:02d}'))
        return matches[0] if len(matches) == 1 else match.group(0)

    return re.sub(rf'(?<![\d年月]){MONTH_TOKEN}\s*月(?:份)?', replace, text)


def _period_from_text(text, previous):
    match = re.search(MONTH + r'(?![-\d])', text)
    if match:
        return match.group(0)
    if any(word in text for word in ('上个月', '上月')):
        return 'last_month'
    if any(word in text for word in ('这个月', '本月')):
        return 'this_month'
    if previous and previous.get('period'):
        return previous['period']
    if '全部' in text or '所有' in text:
        return 'all'
    return None


def _known_merchant(text, merchants):
    names = sorted(
        {str(name) for name in (() if merchants is None else merchants) if name},
        key=len,
        reverse=True,
    )
    return next((name for name in names if name in text), None)


def _category_only(text):
    compact = normalize_category_terms(text.strip(' ？?。！!'))
    categories = categories_in_question(compact)
    if len(categories) != 1:
        return None
    category = categories[0]
    patterns = (
        rf'(?:(?:那|那么)\s*)?(?:在\s*)?{re.escape(category)}\s*{CATEGORY_END}\s*(?:呢|怎么样)?',
        rf'(?:(?:那|那么)\s*)?(?:只看|只查|想看|看)\s*{re.escape(category)}\s*(?:呢|怎么样)?',
    )
    return category if any(re.fullmatch(pattern, compact) for pattern in patterns) else None


def _multi_category_state(text, previous):
    canonical = normalize_category_terms(text)
    categories = categories_in_question(canonical)
    if len(categories) < 2:
        return None
    if re.search(TOTAL_MARKERS, canonical):
        mode = 'total'
    elif re.search(SEPARATE_MARKERS, canonical):
        mode = 'separate'
    else:
        mode = 'single'
    period = _period_from_text(canonical, previous)
    state = normalize_query_state(dict(
        metric='expense',
        period=period or (previous or {}).get('period') or 'all',
        categories=categories,
        category_mode=mode,
        missing=[] if period else ['period'],
        ambiguous=[] if mode != 'single' else ['category_mode'],
    ))
    return state


def _from_model(client, text, cancelled):
    if client is None or cancelled is not None and cancelled.is_set():
        return None
    parser = getattr(client, 'parse_query_state', None)
    if parser is None:
        return None
    try:
        raw = parser(text)
    except Exception:
        return None
    if not isinstance(raw, dict) or raw.get('task') not in (None, 'ledger_query'):
        return None
    state = normalize_query_state(raw)
    if state.get('merchant') and state['merchant'] not in text:
        return None
    return state if state.get('metric') in {
        'expense', 'income', 'balance', 'count', 'top', 'share', 'budget',
        'compare', 'average_expense', 'average_income',
    } else None


def parse_query_state(text, *, previous=None, months=(), today=None, merchants=(), client=None, cancelled=None):
    """Return a QueryState, or None when legacy specialized parsing should handle it."""
    today = today or date.today()
    raw_text = text.strip()
    if re.fullmatch(r'(?:那|那么)?\s*外卖\s*呢[？?。！!]*', raw_text):
        return None
    normalized = normalize_category_terms(raw_text)
    normalized = _normalize_bare_months(normalized, months)
    normalized = (
        normalized
        .replace('上上个月', month_shift(today, -2))
        .replace('上上月', month_shift(today, -2))
        .replace('前两个月', month_shift(today, -2))
        .replace('前一个月', '上个月')
    )
    # Preserve the existing clarification paths for ambiguous follow-ups and
    # rolling-three-month requests; they have stricter UX than a generic state.
    if re.fullmatch(r'(?:那|那么)?\s*外卖\s*呢[？?。！!]*', normalized):
        return None
    if re.search(r'最近\s*(?:三|3)\s*个?月|近\s*(?:三|3)\s*个?月', normalized):
        return None
    prior = normalize_query_state(previous) if isinstance(previous, dict) and previous.get('task') == 'ledger_query' else None
    if prior is None and previous and isinstance(previous.get('query_state'), dict):
        prior = from_legacy_intent(previous['query_state'])

    category = _category_only(normalized)
    if category is not None:
        state = normalize_query_state(dict(
            metric=(prior or {}).get('metric', 'expense'),
            period=(prior or {}).get('period'),
            categories=[category],
            category_mode='single',
            merchant=(prior or {}).get('merchant'),
            missing=[] if prior and prior.get('period') else ['period'],
        ))
        return {'state': state, 'source': 'category_follow_up'}

    if _known_merchant(normalized, merchants):
        return None

    multi = _multi_category_state(normalized, prior)
    if multi is not None:
        return {'state': multi, 'source': 'multi_category'}

    parsed = parse_question(normalized)
    if parsed:
        return {'state': from_legacy_intent(parsed), 'source': 'local_slots'}

    modeled = _from_model(client, normalized, cancelled)
    if modeled is not None:
        return {'state': modeled, 'source': 'model_slots'}
    return None
