import re

CATEGORIES = ['餐饮', '交通', '购物', '居住', '生活缴费', '教育', '医疗', '娱乐', '工资', '生活费', '其他收入', '转账', '其他支出']
INCOME_CATEGORIES = ['工资','生活费','其他收入']
EXPENSE_CATEGORIES = [c for c in CATEGORIES if c not in [*INCOME_CATEGORIES,'转账']]
CATEGORY_ALIASES = {
    '餐饮': (
        '吃饭', '饮食', '伙食', '吃的', '吃东西', '餐食', '用餐', '就餐',
        '早饭', '早餐', '午饭', '午餐', '晚饭', '晚餐', '夜宵', '宵夜',
        '外卖', '点外卖', '吃喝', '吃吃喝喝', '食堂', '奶茶', '咖啡', '聚餐',
    ),
    '交通': (
        '出行', '交通费', '出行费', '车费', '路费', '通勤', '坐车',
        '打车费', '打车', '公共交通',
    ),
    '购物': ('买东西', '网购', '采购', '日用品'),
    '居住': ('住的', '住宿', '住房', '居住费', '房租', '租金', '月供', '公寓', '物业', '物业费'),
    '生活缴费': ('生活交费', '水电', '水费', '电费', '水电费', '燃气', '燃气费', '话费', '网费', '宽带', '宽带费', '通信', '缴费'),
    '教育': ('学习支出', '教育费', '学费', '课程费', '培训费', '教材', '教材费', '图书', '书店', '培训', '考试'),
    '医疗': ('看病', '就医', '医疗费', '医药费', '药费', '买药', '医院', '药店', '药房', '挂号', '诊所'),
    '娱乐': ('玩乐', '游玩', '电影', '电影票', '影院', '游戏', '视频会员', '音乐会员', '演唱会', '健身', '游戏充值'),
    '工资': ('薪水', '薪资', '奖金'),
}
CATEGORY_ALIAS_ITEMS = tuple(
    (alias, category)
    for category, aliases in CATEGORY_ALIASES.items()
    for alias in aliases
)
CATEGORY_TERMS = tuple(sorted(
    [(category, category) for category in CATEGORIES] + list(CATEGORY_ALIAS_ITEMS),
    key=lambda item: len(item[0]),
    reverse=True,
))
CATEGORY_ALIAS_MAP = dict(CATEGORY_TERMS)
CATEGORY_ALIAS_PATTERN = re.compile('|'.join(map(re.escape, CATEGORY_ALIAS_MAP)))


def category_options(kind):
    return list({'收入':INCOME_CATEGORIES,'支出':EXPENSE_CATEGORIES,'转账':['转账']}.get(kind,[]))


def validate_kind_category(kind,category):
    if kind not in ('收入','支出','转账') or category not in CATEGORIES:raise ValueError('无效的收支类型或分类')
    if (kind=='转账')!=(category=='转账'):
        raise ValueError('转账类型必须使用转账分类；收入/支出不能使用转账分类。请在“编辑交易”中同时修改收支类型与分类。')
    if category not in category_options(kind):
        raise ValueError(f'分类“{category}”与{kind}类型冲突，请选择对应分类；需要改变收支类型时，请编辑交易。')
RULES = {
    '餐饮': ['餐', '饭', '食堂', '咖啡', '奶茶', '外卖', '美团', '饿了么', '面馆', '肯德基', '麦当劳', '星巴克', '便利店'],
    '交通': ['地铁', '公交', '打车', '滴滴', '铁路', '火车', '高铁', '机票', '加油', '停车', '共享单车'],
    '居住': ['房租', '租金', '公寓', '物业'],
    '生活缴费': ['水费', '电费', '燃气', '话费', '宽带', '通信'],
    '教育': ['学费', '课程', '教材', '图书', '书店', '培训', '考试'],
    '医疗': ['医院', '药店', '药房', '挂号', '诊所'],
    '娱乐': ['电影', '影院', '游戏', '视频会员', '音乐会员', '演唱会', '健身'],
    '购物': ['淘宝', '京东', '拼多多', '超市', '服装', '鞋', '数码', '购物'],
}

def classify(merchant: str, description: str, kind: str):
    text = f'{merchant} {description}'.lower()
    if kind == '转账':
        return '转账', '规则'
    if kind == '收入':
        if any(w in text for w in ['工资', '薪资', 'salary', '奖金']):
            return '工资', '规则'
        if any(w in text for w in ['生活费', '零花钱', '家人']):
            return '生活费', '规则'
        return '其他收入', '待确认'
    for category, words in RULES.items():
        if any(w in text for w in words):
            return category, '规则'
    return '其他支出', '待确认'

def category_in_question(text):
    for category in CATEGORIES:
        if category in text:
            return category
    for alias, category in CATEGORY_ALIAS_ITEMS:
        if alias in text:
            return category
    return None


def categories_in_question(text):
    """Return distinct canonical categories while preserving their text order."""
    found = []
    for category in CATEGORIES:
        position = text.find(category)
        if position >= 0:
            found.append((position, category))
    for alias, category in CATEGORY_ALIAS_ITEMS:
        position = text.find(alias)
        if position >= 0:
            found.append((position, category))
    ordered = []
    for _, category in sorted(found):
        if category not in ordered:
            ordered.append(category)
    return ordered


def normalize_category_terms(text):
    """Canonicalize colloquial category words before deterministic parsing."""
    return CATEGORY_ALIAS_PATTERN.sub(lambda match: CATEGORY_ALIAS_MAP[match.group()], text)
