"""Exercise the native Qt screens with synthetic ledgers."""

import csv
from datetime import date
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialogButtonBox, QFrame, QLabel, QLineEdit, QListWidget, QMessageBox, QPlainTextEdit,
    QPushButton, QTableView,
)
import pandas as pd

from finance.m1a_demo import seed_six
from finance.analytics import yuan
from finance.llm import ModelClient
from finance.importer import parse_statement
from finance.model_settings import ModelSettings
from finance.qa import month_shift
from finance.storage import Store
from .services import guidance, query_ledger
from .session_history import SessionHistory
from .plan import ManualPlan
from . import updates
from .window import FinanceWindow


def wait(app, predicate, label, seconds=10):
    until = monotonic() + seconds
    while monotonic() < until:
        app.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError(f'Timed out: {label}')


def click(parent, text):
    QApplication.processEvents()
    widget = next(w for w in parent.findChildren(QPushButton) if w.text() == text and w.isVisible())
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)


def chat_and_plan(app, window, output):
    chat, plan = window.chat, window.plan
    ledger = Path(window.workspace.store.path)
    before = ledger.read_bytes()
    assert chat.snapshot.isVisible()
    assert {value.text() for value in chat.snapshot_values.values()} == {'¥100.00', '¥25.00', '¥75.00', '¥15.00'}
    click(chat, '打开财务概览')
    assert window.current == 'overview' and window.pages['overview'].month.currentData() == date.today().strftime('%Y-%m')
    assert window.pages['overview'].metrics['net_cents'].text() == chat.snapshot_values['net_cents'].text()
    if window.height() >= 650:
        assert window.mascot.isVisible()
        assert window.mascot.pixmap().deviceIndependentSize().height() >= 130
    else:
        # At 200% scaling on a short test desktop the compositor may clamp the
        # requested height; the product deliberately hides the portrait there.
        assert not window.mascot.isVisible()
    assert window.grab().save(str(output / 'qt-overview.png'))
    spin_checks = []

    def inspect_demo_form():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '生成演示账单':
            for name, expected in (('demoMonths', '3'), ('demoCount', '30')):
                editor = dialog.findChild(QLineEdit, name)
                spin_checks.append(editor.text() == expected and editor.height() >= editor.fontMetrics().height() + 4)
            count = dialog.findChild(QLineEdit, 'demoCount')
            count.setText('501')
            click(dialog, '预览生成')
            spin_checks.append(dialog.isVisible() and count.text() == '501' and not count.hasAcceptableInput())
            count.setText('30')
            dialog.grab().save(str(output / 'qt-demo-form.png'))
            dialog.reject()

    QTimer.singleShot(40, inspect_demo_form)
    click(window.pages['overview'], '生成演示账单')
    assert spin_checks == [True, True, True], spin_checks
    window.navigate('chat')
    shown = []

    def inspect_coverage():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '账本覆盖详情':
            shown.append(dialog.findChild(QPlainTextEdit).toPlainText())
            dialog.reject()

    QTimer.singleShot(40, inspect_coverage)
    click(chat, '数据覆盖详情')
    assert shown and '当前空间  演示空间' in shown[0] and '首末月之间无记录' in shown[0]
    window.space.showPopup()
    app.processEvents()
    popup = window.space.view()
    assert popup.isVisible() and popup.model().rowCount() == 2
    assert popup.window().grab().save(str(output / 'qt-dropdown.png'))
    QTest.keyClick(popup, Qt.Key.Key_Escape)
    assert not popup.isVisible() and window.workspace.mode == 'demo'
    assert window.grab().save(str(output / 'qt-welcome.png'))
    chat.input.setPlainText('上个月')
    chat.input.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(chat.input, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert chat.input.toPlainText() == '上个月\n'
    chat.input.insertPlainText('餐饮花了多少？')
    QTest.keyClick(chat.input, Qt.Key.Key_Return)
    wait(app, lambda: not chat.busy and chat.last_result is not None, 'ledger answer')
    assert not chat.snapshot.isVisible()
    assert '\n' not in window.chat_sessions.text()
    assert '123.45 元，共 1 笔' in chat.last_result['answer']
    assert chat.last_result['evidence'][0]['merchant'] == 'Qt 合成食堂'
    click(chat, '查看依据')
    assert chat.evidence.isVisible() and chat.evidence.tabs.count() == 3
    chat.evidence.close()
    assert window.grab().save(str(output / 'qt-answer.png'))
    chat.submit('帮我做一个储蓄计划')
    QTest.qWait(40)
    form = chat.findChildren(QFrame, 'savingsReply')[-1]
    target, term, saved = form.findChildren(QLineEdit)
    assert not target.text() and not term.text() and saved.text() == '0'
    click(form, '在对话中生成规划')
    assert window.current == 'chat' and form.findChild(QLabel, 'error').isVisible()
    target.setText('6000')
    term.setText('6')
    assert '1,000.00' in form.findChild(QLabel, 'savingsEstimate').text()
    click(form, '在对话中生成规划')
    wait(app, lambda: not chat.busy and 'savings_result' in chat.last_result, 'inline A/B/C')
    assert window.current == 'chat' and chat.last_result['savings_result']['model_calls'] == 0
    assert before == ledger.read_bytes()
    result_card = chat.findChildren(QFrame, 'savingsReply')[-1]
    title = result_card.findChild(QLabel, 'savingsTitle')
    def result_shown():
        return chat.scroll.viewport().rect().contains(title.mapTo(chat.scroll.viewport(), title.rect().center()))
    wait(app, result_shown, 'new planning result is in view')
    QTest.qWait(50)
    assert window.grab().save(str(output / 'qt-chat-savings.png'))

    class PlannerModel:
        def plan_savings_action(self, payload, *, timeout):
            assert {'merchant', 'source_file', 'source_row', 'transaction_id'}.isdisjoint(payload)
            stage = len(payload['facts'])
            tools = [dict(action='call_tool', tool='data_coverage', args=dict(months=3)),
                     dict(action='call_tool', tool='spending_overview', args=dict(period='last_3_months')),
                     dict(action='call_tool', tool='scenario_simulate_batch', args=dict(
                         target_cents={'$input': 'target_cents'}, months={'$input': 'months'}, saved_cents={'$input': 'saved_cents'},
                         base_income_cents={'$ref': 'S2.average_income_cents'}, base_spending_cents={'$ref': 'S2.average_expense_cents'},
                         category_spending_cents={'$ref': 'S2.category_spending_cents'},
                         scenarios=[dict(label='A', strategy='current'),
                                    dict(label='B', strategy='cut_categories', categories=['餐饮', '交通'], cut_pct=15),
                                    dict(label='C', strategy='required_cut')])),
                     dict(action='finish')]
            return dict(preview_steps=[], first_action=tools[stage]) if payload['first_turn'] else tools[stage]

        def explain_savings_claims(self, payload, *, timeout):
            return dict(claims=payload['allowed_claims'], suggestion='none')

    previous_client = window.client
    window.client = PlannerModel()
    try:
        chat.sync_controls()
        chat.use_model.setChecked(True)
        chat.submit('改成 8 个月，已存 1000 元')
        wait(app, lambda: not chat.busy and 'savings_result' in chat.last_result, 'authorized in-chat revision')
        model_result = chat.last_result['savings_result']
        assert model_result['planner'] == 'local_rules' and model_result['model_calls'] == 0
        assert model_result['simulation']['args']['months'] == 8
        assert model_result['simulation']['args']['saved_cents'] == 100000
        assert chat.use_model.isChecked() and chat.savings_consent is None
        chat.use_model.setChecked(False)
        assert window.current == 'chat' and before == ledger.read_bytes()
    finally:
        window.client = previous_client
        chat.sync_controls()

    chat.submit('我想用 7 个月存 6800 元')
    wait(app, lambda: not chat.busy and 'savings_result' in chat.last_result, 'complete chat request')
    result_card = chat.findChildren(QFrame, 'savingsReply')[-1]
    QTest.qWait(40)
    click(result_card, '打开规划详情')
    assert window.current == 'plan' and plan.inputs['target_cents'].text() == '6800'
    assert plan.inputs['months'].text() == '7'
    assert plan.result['status'] == 'ok' and plan.result['model_calls'] == 0
    assert len(plan.result['trace']) == 3
    assert all(amount.text().startswith('¥') for amount, _ in plan.cards.values())
    assert before == ledger.read_bytes()
    QTest.qWait(50)
    sizes = [(box.width(), box.height(), box.heightForWidth(box.width())) for _, box in plan.cards.values()]
    assert all(height >= needed for _, height, needed in sizes), sizes
    assert window.grab().save(str(output / 'qt-planner.png'))
    prefilled = []

    def inspect_prefill():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '新建储蓄目标':
            prefilled.extend(field.text() for field in dialog.findChildren(QLineEdit))
            dialog.reject()

    QTimer.singleShot(50, inspect_prefill)
    click(plan, '将所选方案填入储蓄目标')
    assert '6800.00' in prefilled and any(name.startswith('方案 A') for name in prefilled)
    assert ledger.read_bytes() == before
    manual = ManualPlan(window)
    manual.show()
    try:
        for key, value in {'start_date': '2026-01-31', 'deadline': '2026-07-31',
                           'income_cents': '5000', 'A': '4650', 'B': '4480'}.items():
            manual.inputs[key].setText(value)
        click(manual, '比较 A/B')
        assert '6 次存入' in manual.result.text()
        assert '2,100.00' in manual.result.text() and '3,120.00' in manual.result.text()
        assert ledger.read_bytes() == before
    finally:
        manual.close()
    for question in ('帮我写个储蓄计划', '帮我写个储蓄规划', '帮我生成一个存钱方案', '帮我安排攒钱方案'):
        assert guidance(question)[0] == 'plan'
    assert guidance('怎么管理银行卡')[0] == 'accounts'
    assert guidance('如何恢复备份')[0] == 'backup'
    assert guidance('本月餐饮预算还剩多少') is None
    assert guidance('我有多少退款待处理') is None


def space_isolation(app, window):
    window.navigate('chat')
    started, release = Event(), Event()

    def paused(*_):
        started.set()
        release.wait(5)
        return {'answer': '模拟迟到的演示数据'}

    with patch('qt_finance.chat.query_ledger', paused):
        window.chat.submit('上个月结余是多少？')
        try:
            wait(app, started.is_set, 'query thread')
            window.space.showPopup()
            app.processEvents()
            QTest.keyClick(window.space.view(), Qt.Key.Key_End)
            QTest.keyClick(window.space.view(), Qt.Key.Key_Return)
            assert window.workspace.mode == 'personal'
        finally:
            release.set()
        wait(app, lambda: window.jobs.pool.activeThreadCount() == 0, 'late result')
        app.processEvents()
        assert not window.chat.active_history('personal')
        assert any(widget.text() == '导入账单' for widget in window.chat.empty.findChildren(QPushButton))
        assert not any('餐饮花了多少' in widget.text() for widget in window.chat.empty.findChildren(QPushButton))
        assert not any(role == 'assistant' and value['answer'] == '模拟迟到的演示数据'
                       for role, value in window.chat.active_history('demo'))


def query_animation_lifecycle(app, directory):
    window = FinanceWindow(directory / 'query-animation-fixture')
    window.resize(1050, 700)
    window.show()
    app.processEvents()
    try:
        chat = window.chat
        callbacks = []

        def capture(channel, function, callback):
            callbacks.append(callback)
            return Event()

        with patch.object(window.jobs, 'start', side_effect=capture):
            chat.submit('餐饮花了多少')
            assert chat.busy and window.mascot.state == 'thinking'
            result = dict(answer='已计算合成餐饮结果', status='ok')
            callbacks[-1](result, '')
            assert chat.last_result is result and not chat.busy
            assert window.query_feedback == 'finishing' and window.mascot.state == 'thinking'
            assert window.mascot.caption == '已查询'
            wait(app, lambda: window.mascot.state == 'queried', 'visible query completion', seconds=4)
            wait(app, lambda: window.mascot.state == 'idle', 'return from query completion', seconds=4)

            chat.submit('上个月餐饮花了多少')
            late = callbacks[-1]
            chat.stop()
            late(result, '')
            assert window.query_feedback is None and window.mascot.state == 'idle'

            chat.submit('本月餐饮花了多少')
            callbacks[-1](dict(answer='没有匹配记录', status='no_match'), '')
            assert window.query_feedback is None and window.mascot.state == 'idle'
    finally:
        window.close()


def consent_revocation_isolation(app):
    with TemporaryDirectory(prefix='qt-consent-revocation-') as temporary:
        store = Store(Path(temporary) / 'demo.sqlite3')
        store.add_manual_transaction('2026-10-01', '合成地铁', 4500, '支出', '交通')
        window = FinanceWindow(Path(temporary))
        window.show()
        app.processEvents()
        chat = window.chat
        captured = []

        class Model:
            def analyze_finances(self, payload):
                return dict(analysis='未被调用的合成结果', follow_up_question='')

        window.client = Model()
        chat.sync_controls()
        chat.use_model.setChecked(True)

        def capture_start(channel, function, callback):
            captured.append(callback)
            return Event()

        try:
            with patch.object(window.jobs, 'start', side_effect=capture_start):
                chat.submit('我的交通开销偏高吗？')
            assert chat.busy and len(captured) == 1
            chat.change_online_consent(False)
            assert not chat.busy
            captured[0](dict(
                answer='撤回后不应出现的迟到分析',
                analysis_context=dict(category='交通', periods=['2026-10'], turns=[]),
            ), '')
            app.processEvents()
            assert not any(
                role == 'assistant' and '撤回后不应出现' in value.get('answer', '')
                for role, value in chat.active_history()
            )
        finally:
            window.close()
            window.jobs.pool.waitForDone()


def query_feedback(app, window, directory, output):
    window.navigate('chat')
    chat = window.chat
    assert '来源记录' in chat.coverage.text()
    existing = chat.last_result
    window.new_chat()
    assert len(chat.sessions[window.workspace.mode]) == 2 and not chat.active_history()
    picker_checks = []

    def choose_previous():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '历史会话':
            search = dialog.findChild(QLineEdit)
            listing = dialog.findChild(QListWidget)
            assert dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Cancel).text() == '取消'
            picker_checks.append(listing.count() == 2 and '当前会话' in listing.currentItem().text())
            search.setText('无匹配的搜索关键词')
            picker_checks.append(listing.count() == 0)
            search.setText(chat.sessions[window.workspace.mode][0][0][1].split()[0])
            picker_checks.append(listing.count() == 1)
            assert dialog.grab().save(str(output / 'qt-chat-history.png'))
            click(dialog, '打开会话')

    QTimer.singleShot(40, choose_previous)
    window.chat_sessions.click()
    assert picker_checks == [True, True, True]
    assert chat.last_result == existing and chat.active_history()
    window.select_chat(1)
    assert not chat.active_history()

    old_data = Path(window.workspace.store.path).read_bytes()
    for question, expected in (
        ('上个月餐饮和交通各花多少？', {'123.45 元', '45.00 元'}),
        (month_shift(date.today(), -1) + ' 的收入和净支出分别是多少？', {'5,200.00 元', '168.45 元'}),
    ):
        chat.submit(question)
        wait(app, lambda: not chat.busy and bool(chat.last_result.get('amounts')), 'paired amounts')
        QTest.qWait(20)
        texts = {widget.text() for widget in chat.findChildren(QLabel)
                 if widget.objectName() == 'amount' and widget.isVisible()}
        assert expected <= texts, (question, texts)
    assert Path(window.workspace.store.path).read_bytes() == old_data
    assert window.grab().save(str(output / 'qt-paired-amounts.png'))

    chat.submit('上个月餐饮、购物和交通各花多少？')
    wait(app, lambda: not chat.busy and bool((chat.last_result or {}).get('breakdown')), 'category breakdown')
    assert [row['cents'] for row in chat.last_result['breakdown']] == [12345, 0, 4500]
    assert any(widget.text() == '占本期净支出' for widget in chat.findChildren(QLabel))
    chat.submit('那交通呢？')
    wait(app, lambda: not chat.busy, 'category follow-up')
    assert chat.last_result['scope'] == month_shift(date.today(), -1)
    assert '45.00 元' in chat.last_result['answer']
    other_month = month_shift(date.today(), -2)
    chat.submit(f'那{other_month}呢？')
    wait(app, lambda: not chat.busy, 'changed month')
    assert chat.last_result['scope'] == other_month
    previous_client = window.client

    class FollowUpModel:
        calls = 0
        def plan_ledger_follow_up(self, payload):
            self.calls += 1
            assert set(payload) == {'question', 'period', 'metric'}
            return dict(action='merchant', value='Qt 合成地铁')

    # Test the disclosed session switch and keep the model path isolated from ledger details.
    window.client = FollowUpModel()
    try:
        chat.sync_controls()
        with patch('qt_finance.chat.confirm', return_value=True):
            chat.use_model.click()
        assert chat.use_model.isChecked()
        chat.submit('那我想只看Qt 合成地铁的记录')
        wait(app, lambda: not chat.busy, 'model follow-up')
        assert chat.use_model.isChecked() and window.client.calls == 1
        assert chat.last_result['parser'] == '模型理解追问 + 代码计算'
        chat.use_model.click()
        assert not chat.use_model.isChecked()
    finally:
        window.client = previous_client
        chat.sync_controls()
    assert Path(window.workspace.store.path).read_bytes() == old_data

    fixture = Store(directory / 'query-feedback.sqlite3')
    fixture.add_manual_transaction('2026-10-26', '星巴克', 3200, '支出', '餐饮')
    fixture.add_manual_transaction('2026-08-15', '食堂', 1000, '支出', '餐饮')
    fixture.add_manual_transaction('2026-08-16', '合成收入', 5000, '收入', '生活费')
    original = Path(fixture.path).read_bytes()
    cancel = Event()
    with patch.object(ModelClient, 'parse_question', side_effect=AssertionError('local intent must not call model')):
        model = ModelClient('https://example.invalid', 'fake', 'fake', enabled=True)
        october = query_ledger(fixture.path, '2026年10月星巴克花了多少？', model, cancel)
        august = query_ledger(fixture.path, '2026-08-01到2026-08-31之间星巴克花了多少？', model, cancel)
        missing = query_ledger(fixture.path, '2026-09星巴克花了多少？', model, cancel)
        for question, expected in (
            ('2026年8月的收入和净支出分别是多少？', '收入 50.00 元，净支出 10.00 元'),
            ('我想知道二〇二六年八月吃饭一共花掉多少钱，只告诉我金额。', '10.00 元'),
            ('把十月份吃饭相关的小票加在一起，总共花了多少钱？', '32.00 元'),
            ('请问十月份我花在吃饭上的钱累计是多少？只要数字。', '32.00 元'),
            ('帮我算算二〇二六年八月里，我为了吃吃喝喝总共掏了多少钱。', '10.00 元'),
            ('帮我算一下2026年8月份，我在吃饭喝饮料上一共花去多少钱？', '10.00 元'),
            ('请问2026-08我吃喝总计花了多少钱？', '10.00 元'),
        ):
            answer = query_ledger(fixture.path, question, model, cancel)
            assert answer['parser'] == '本地解析' and expected in answer['display_answer'], answer
            assert answer['status'] == 'ok' and answer['evidence']
    with patch.object(ModelClient, 'parse_question', return_value=None):
        qualified_dining = query_ledger(fixture.path, '2026-08 不含外卖的吃吃喝喝总共掏了多少钱？', model, cancel)
    assert qualified_dining['status'] == 'unsupported' and not qualified_dining['evidence']
    assert october['parser'] == '本地解析' and '32.00 元' in october['display_answer']
    assert october['scope'] == '2026-10' and october['evidence'][0]['merchant'] == '星巴克'
    assert august['status'] == 'no_match' and '没有符合条件' in august['answer']
    assert missing['status'] == 'missing' and '没有已导入' in missing['answer']
    qualified = query_ledger(fixture.path, '2026-10 商户：星巴克 分类：餐饮 净支出多少？', None, cancel)
    assert qualified['status'] == 'ok' and '32.00 元' in qualified['display_answer']
    with patch.object(ModelClient, 'parse_question', return_value={'metric': 'unknown'}):
        failed = query_ledger(fixture.path, '2026-10 星巴克这笔开销怎么核对？', model, cancel)
    assert failed['parser'] == '模型未完成条件解析'
    assert failed['clarify']['period'] == '2026-10' and failed['clarify']['merchant'] == '星巴克'
    assert Path(fixture.path).read_bytes() == original
    with patch.object(ModelClient, 'parse_question', side_effect=AssertionError('unsupported comparison called model')):
        comparison = query_ledger(fixture.path, '请比较八月和九月的餐饮净支出，告诉我哪个月更高、相差多少。', model, cancel)
    assert comparison['status'] == 'unsupported' and '分别查询两个单月' in comparison['answer']
    fixture.add_manual_transaction('2025-10-05', '食堂', 2000, '支出', '餐饮')
    ambiguous = query_ledger(fixture.path, '把十月份吃饭相关的小票加在一起，总共花了多少钱？', None, cancel)
    assert ambiguous['status'] == 'unsupported' and '请补充年份' in ambiguous['answer'] and not ambiguous['evidence']

    before_plan = Path(window.workspace.store.path).read_bytes()
    last_month = month_shift(date.today(), -1)
    goal_month = month_shift(date.today(), 0)
    target_year, target_number = goal_month.split('-')
    base_year, base_number = last_month.split('-')
    chat.submit(f'我计划在{target_year}年{int(target_number)}月比{base_year}年{int(base_number)}月多存1000元，收入不变的情况下，我的开支里面有哪些部分可以再优化')
    wait(app, lambda: not chat.busy, 'monthly savings answer')
    assert chat.last_result['parser'] == '本地储蓄试算', chat.last_result
    assert chat.last_result['route'] == 'plan' and chat.last_result['scope'] == f'{last_month} → {goal_month}'
    assert chat.last_result['trace']['inputs']['extra_cents'] == 100000
    assert Path(window.workspace.store.path).read_bytes() == before_plan
    assert chat.grab().save(str(output / 'qt-monthly-savings.png'))

    window.navigate('ledger')
    seen = []
    deadline = monotonic() + 4

    def help_window():
        help_dialog = app.activeModalWidget()
        if help_dialog and help_dialog.windowTitle() == '使用帮助':
            seen.append(True)
            help_dialog.accept()
        elif monotonic() < deadline:
            QTimer.singleShot(25, help_window)
        elif help_dialog:
            help_dialog.reject()

    def press_help():
        edit = app.activeModalWidget()
        if edit and edit.windowTitle() == '手工记账':
            field = edit.findChild(QLineEdit)
            field.setFocus()
            QTimer.singleShot(80, lambda: try_f1(edit, field))
        elif monotonic() < deadline:
            QTimer.singleShot(25, press_help)
        elif edit:
            edit.reject()

    def try_f1(edit, field):
        if not edit.isVisible():
            return
        QTimer.singleShot(25, help_window)
        QTest.keyClick(field, Qt.Key.Key_F1)
        if seen:
            edit.reject()

    action = next(control for control in window.pages['ledger'].findChildren(QPushButton)
                  if control.text() == '记一笔')
    QTimer.singleShot(0, press_help)
    action.click()
    assert seen == [True]


def expense_entry_chat(app, directory):
    window = FinanceWindow(directory / 'expense-entry-fixture')
    window.show()
    try:
        store = window.workspace.store
        path = Path(store.path)
        initial = path.read_bytes()
        question = '今天花了100元喝了杯星巴克'
        window.chat.submit(question)
        assert window.chat.expense_pending['merchant'] == '星巴克'
        assert app.activeModalWidget() is None and path.read_bytes() == initial
        QTimer.singleShot(40, lambda: app.activeModalWidget().reject())
        window.chat.review_expense(window.chat.expense_pending)
        assert path.read_bytes() == initial
        checks = []

        def fill():
            dialog = app.activeModalWidget()
            try:
                assert window.mascot.state == 'writing'
                payment = dialog.findChild(QComboBox, 'expenseChannel')
                ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
                ok.click()
                checks.append(dialog.isVisible() and path.read_bytes() == initial)
                payment.setCurrentText('支付宝')
                ok.click()
                ok.click()  # queued extra activation must not add a second record
            finally:
                if dialog.isVisible():
                    dialog.reject()

        before = len(store.source_transactions())
        window.chat.submit(question)
        QTimer.singleShot(40, fill)
        window.chat.review_expense(window.chat.expense_pending)
        rows = store.source_transactions()
        assert checks == [True] and len(rows) == before + 1
        assert len(rows[(rows.merchant == '星巴克') & (rows.amount_cents == 10000)
                        & (rows.channel == '支付宝') & (rows.category == '餐饮')]) == 1
        assert '已记支出' in window.chat.last_result['answer']
        receipt = window.chat.last_result['expense_receipt']

        def edit_to_duplicate():
            dialog = app.activeModalWidget()
            try:
                dialog.findChild(QComboBox, 'expenseChannel').setCurrentText('支付宝')
                amount = dialog.findChildren(QLineEdit)[3]
                amount.setText('100')
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()
                checks.append(dialog.isVisible())
            finally:
                dialog.reject()

        with patch('qt_finance.pages.confirm', return_value=False) as prompt:
            window.chat.submit('今天我花了99元喝星巴克')
            QTimer.singleShot(40, edit_to_duplicate)
            window.chat.review_expense(window.chat.expense_pending)
            assert prompt.call_count == 1 and checks == [True, True]
        assert len(store.source_transactions()) == before + 1

        with patch('qt_finance.chat.confirm', return_value=True):
            click(window.chat, '撤销这笔')
        assert receipt['undone'] and store.transaction_source(receipt['id'])['status'] == 'deleted'

        after_undo = path.read_bytes()
        class SyntheticModel:
            def understand_expense(self, text):
                if text.startswith('今天'):
                    return dict(intent='expense', amount_text='100元', merchant='杯星巴克', multiple=False)
                return dict(intent='expense', amount_text='', merchant='星巴克', multiple=False)

        model = SyntheticModel()
        window.client = model
        window.chat.use_model.setChecked(True)
        window.chat.submit(question)
        wait(app, lambda: not window.chat.busy, 'model used for complete draft')
        assert window.chat.last_result['parser'] == '模型理解 + 本地校验'
        stale = window.chat.expense_pending
        assert stale['merchant'] == '星巴克' and path.read_bytes() == after_undo
        window.ledger_changed('合成测试刷新账本')
        window.chat.review_expense(stale)
        assert '账本已变化' in window.chat.last_result['answer']
        assert window.chat.expense_pending is None and path.read_bytes() == after_undo
        window.chat.submit('昨晚我在星巴克，用微信结的')
        wait(app, lambda: not window.chat.busy, 'expense model draft')
        assert '实际付了多少' in window.chat.last_result['answer']
        window.chat.submit('三十八')
        window.chat.submit('刚才那笔改成支付宝。')
        draft = window.chat.expense_pending
        assert draft['amount_cents'] == '38.00' and draft['channel'] == '支付宝'
        assert path.read_bytes() == after_undo
        window.chat.submit('刚才那笔改成我想想。')
        assert window.chat.expense_pending is draft
        window.chat.submit('算了，不记了。')
        assert window.chat.expense_pending is None and path.read_bytes() == after_undo
        window.chat.use_model.setChecked(False)
        window.chat.submit('昨天停车五块，今天洗车四十，一起记了。')
        assert window.chat.expense_pending['multiple']
        app.processEvents()
        assert not any(control.isVisible() and control.property('reviewExpense') for control in
                       window.chat.findChildren(QPushButton, 'expenseReview'))
        next(control for control in window.chat.findChildren(QPushButton, 'expenseReview')
             if control.text() == '放弃草稿' and control.isVisible()).click()
        assert window.chat.expense_pending is None

        store.add_manual_transaction(month_shift(date.today(), -1) + '-09', '合成餐厅', 10000, '支出', '餐饮')
        before_analysis = path.read_bytes()
        window.chat.submit(month_shift(date.today(), -1) + ' 餐饮净支出多少？')
        wait(app, lambda: not window.chat.busy, 'initial spoken query')
        window.chat.submit('只看那家店。')
        wait(app, lambda: not window.chat.busy, 'unresolved merchant')
        assert '哪家商户' in window.chat.last_result['answer']
        assert not window.chat.last_result['evidence']
        window.chat.use_model.setChecked(True)
        calls = []

        def analyze(payload):
            calls.append(payload)
            return {'analysis': '可以先核对餐饮预算，再决定是否减少外卖。', 'follow_up_question': '主要买外卖还是自己做饭？'}

        model.analyze_finances = analyze
        window.chat.submit('你感觉我在餐饮上的开销会不会有点太大了')
        wait(app, lambda: not window.chat.busy, 'finance analysis')
        result = window.chat.last_result
        assert result['answer'] == '可以先核对餐饮预算，再决定是否减少外卖。'
        assert '餐饮净支出' in result['analysis_facts'] and result['analysis_context']['category'] == '餐饮'
        assert len(calls) == 1 and '合成餐厅' not in repr(calls)
        assert window.chat.expense_pending is None and path.read_bytes() == before_analysis

        chat = window.chat
        assert chat.last_result['analysis_context']['follow_up_question'] == '主要买外卖还是自己做饭？'
        chat.submit('平时主要点外卖')
        wait(app, lambda: not chat.busy, 'finance follow-up')
        assert calls[-1]['follow_up_answer'] == '平时主要点外卖'
        assert chat.last_result['analysis_context']['reused']

        previous = chat.last_result
        window.ledger_changed('合成账本更新')
        chat.submit('主要自己做饭')
        assert '账本已更新' in chat.last_result['answer'] and len(calls) == 2

        chat.reply(previous, '')
        chat.use_model.setChecked(False)
        chat.submit('那查一下上月的支出')
        wait(app, lambda: not chat.busy, 'query after ledger update')
        assert '账本已更新' not in chat.last_result['answer'] and len(calls) == 2

        chat.reply(previous, '')
        chat.submit('那我今天花了100元喝了杯星巴克')
        assert chat.expense_pending['merchant'] == '星巴克'
        chat.cancel_expense(chat.expense_pending)
        chat.reply(previous, '')
        chat.submit('取消')
        assert '已结束这轮理财分析' in chat.last_result['answer']
        assert path.read_bytes() == before_analysis

        window.chat.submit('我上个月的开销可以怎么优化？')
        wait(app, lambda: not chat.busy, 'all categories analysis')
        assert '支出分类排名' in chat.last_result['analysis_facts']
        assert window.mascot.state == 'idle'
        chat.submit('你不能帮我查看占比最大的类别吗')
        wait(app, lambda: not chat.busy, 'local share ranking follow-up')
        assert chat.last_result['parser'] == '本地分类统计'
        assert '占比最高' in chat.last_result['answer'] and path.read_bytes() == before_analysis
    finally:
        window.close()


def session_persistence(app, directory, output):
    root = directory / 'history-fixture'
    window = FinanceWindow(root)
    window.show()
    try:
        chat = window.chat
        assert not window.save_chat_history.isChecked()
        ledger = Path(window.workspace.store.path)
        before = ledger.read_bytes()
        chat.append('user', '合成演示提问')
        chat.append('assistant', dict(answer='合成演示金额 32 元',
                    evidence=[dict(merchant='仅证据商户', source_file='synthetic-private.csv')],
                    trace={'source_row': 77}, details='仅完整依据'))
        assert not list(root.glob('chat-history-*.json'))
        with patch('qt_finance.chat.confirm', return_value=False):
            QTest.keyClick(window.save_chat_history, Qt.Key.Key_Space)
        assert not window.save_chat_history.isChecked() and not list(root.glob('chat-history-*.json'))
        with patch('qt_finance.chat.confirm', return_value=True):
            QTest.keyClick(window.save_chat_history, Qt.Key.Key_Space)
        assert window.save_chat_history.isChecked()
        assert window.save_chat_history.grab().save(str(output / 'qt-history-switch-on.png'))
        window.new_chat()
        chat.append('user', '合成演示第二会话')
        raw = (root / 'chat-history-demo.json').read_text(encoding='utf-8')
        assert '合成演示金额 32 元' in raw and '合成演示第二会话' in raw
        assert all(term not in raw for term in ('仅证据商户', 'synthetic-private.csv', 'source_row', '仅完整依据'))
        assert ledger.read_bytes() == before
        window.space.setCurrentIndex(window.space.findData('personal'))
        assert not window.save_chat_history.isChecked() and not chat.active_history()
        assert all(value.text() == '—' for value in chat.snapshot_values.values())
        assert '暂无账单' in chat.snapshot_title.text()
        with patch('qt_finance.chat.confirm', return_value=True):
            window.save_chat_history.click()
        chat.append('user', '合成个人提问')
        assert '合成个人提问' not in (root / 'chat-history-demo.json').read_text(encoding='utf-8')
    finally:
        window.close()
    first = SessionHistory(root, 'demo')
    stale = SessionHistory(root, 'demo')
    rows, active = first.load()
    stale.load()
    first.save(rows, 0)
    try:
        stale.save(rows, active)
    except ValueError:
        pass
    else:
        raise AssertionError('concurrent update was overwritten')

    reopened = FinanceWindow(root)
    reopened.show()
    try:
        assert reopened.save_chat_history.isChecked() and len(reopened.chat.sessions['demo']) == 2
        restored = reopened.chat.active_history()[-1][1]
        assert restored == {'answer': '合成演示金额 32 元', 'archived_text': True}
        reopened.space.setCurrentIndex(reopened.space.findData('personal'))
        assert reopened.chat.active_history() == [('user', '合成个人提问')]
        reopened.space.setCurrentIndex(reopened.space.findData('demo'))
        chat = reopened.chat
        checks = []

        def enter_name():
            editor = app.activeModalWidget()
            if editor and editor.windowTitle() == '重命名会话':
                editor.findChild(QLineEdit).setText('复测：本月餐饮')
                click(editor, '保存名称')

        def manage_history():
            dialog = app.activeModalWidget()
            if dialog and dialog.windowTitle() == '历史会话':
                QTimer.singleShot(40, enter_name)
                click(dialog, '重命名')
                listing = dialog.findChild(QListWidget)
                checks.append('复测：本月餐饮' in listing.currentItem().text())
                assert dialog.grab().save(str(output / 'qt-history-management.png'))
                listing.setCurrentRow(0)
                with patch('qt_finance.chat.confirm', side_effect=[False, True]):
                    click(dialog, '删除会话')
                    checks.append(listing.count() == 2)
                    click(dialog, '删除会话')
                    checks.append(listing.count() == 1)
                dialog.reject()

        QTimer.singleShot(40, manage_history)
        reopened.chat_sessions.click()
        assert checks == [True, True, True]
        saved_rows, saved_active, titles = SessionHistory(root, 'demo').load_with_titles()
        assert len(saved_rows) == 1 and saved_active == 0 and titles == ['复测：本月餐饮']
        chat.change_session(0, None)
        assert chat.active['demo'] == 0 and chat.sessions['demo'] == [[]]
        reopened.space.setCurrentIndex(reopened.space.findData('personal'))
        assert reopened.chat.active_history() == [('user', '合成个人提问')]
        with patch('qt_finance.chat.confirm', return_value=True):
            reopened.save_chat_history.click()
        assert not (root / 'chat-history-personal.json').exists()
    finally:
        reopened.close()

    bad = root / 'chat-history-demo.json'
    bad.write_text('{bad json', encoding='utf-8')
    broken = FinanceWindow(root)
    try:
        assert not broken.chat.active_history() and broken.chat.history_warning.text()
        broken.chat.append('user', '合成损坏后继续使用')
        assert bad.read_text(encoding='utf-8') == '{bad json'
    finally:
        broken.close()


def import_budget_backup(app, window, directory, output):
    ledger = window.pages['ledger']
    source = directory / 'synthetic.csv'
    when = date.today().replace(day=1)
    source.write_text(f'交易ID,日期,商户,描述,金额,类型,平台,币种\n'
                      f'QT-01,{when},Qt 导入商户,午餐,36.50,支出,样例,CNY\n'
                      f'QT-INVALID,错误日期,=公式文本,午餐,无效金额,支出,样例,CNY\n', encoding='utf-8-sig')
    window.navigate('ledger')
    path = Path(window.workspace.store.path)
    assert not any(control.isEnabled() for control in ledger.selected_actions)
    form_checks = []

    def invalid_amount():
        dialog = app.activeModalWidget()
        entries = dialog.findChildren(QLineEdit)
        entries[1].setText('保留商户')
        entries[2].setText('保留摘要')
        control = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        QTest.mouseClick(control, Qt.MouseButton.LeftButton)
        form_checks.append(dialog.isVisible() and entries[1].text() == '保留商户' and entries[2].text() == '保留摘要')
        dialog.reject()

    QTimer.singleShot(30, invalid_amount)
    click(ledger, '记一笔')
    assert form_checks == [True]
    before = path.read_bytes()
    preview = []
    deadline = monotonic() + 5

    def accept_preview():
        dialog = app.activeModalWidget()
        if not dialog or dialog.windowTitle() != '导入预览':
            if monotonic() < deadline:
                QTimer.singleShot(20, accept_preview)
            return
        preview.append(path.read_bytes() == before and not dialog.findChild(QCheckBox).isChecked())
        with patch('qt_finance.pages.QFileDialog.getSaveFileName', return_value=(str(directory / 'issues.csv'), '')):
            click(dialog, '导出解析异常 CSV')
        confirm = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        QTest.mouseClick(confirm, Qt.MouseButton.LeftButton)

    picked = []

    def add_account_in_import():
        nonlocal before
        options = app.activeModalWidget()
        if options is None or options.windowTitle() != '导入选项':
            return

        def enter_account():
            account = app.activeModalWidget()
            assert account.windowTitle() == '添加账户'
            name, channel, _ = account.findChildren(QLineEdit)
            name.setText('合成来源账户')
            controls = account.findChild(QDialogButtonBox)
            save = controls.button(QDialogButtonBox.StandardButton.Ok)
            QTest.mouseClick(save, Qt.MouseButton.LeftButton)
            assert account.isVisible() and name.text() == '合成来源账户'
            channel.setText('测试渠道')
            QTest.mouseClick(save, Qt.MouseButton.LeftButton)

        QTimer.singleShot(30, enter_account)
        click(options, '新建来源账户')
        before = path.read_bytes()
        adapters = options.findChild(QComboBox, 'importFormat')
        accounts = options.findChild(QComboBox, 'importAccount')
        picked.append(accounts.currentData())
        adapters.setCurrentIndex(adapters.findData('generic'))
        options.accept()

    QTimer.singleShot(30, add_account_in_import)
    with patch('qt_finance.pages.QFileDialog.getOpenFileName', return_value=(str(source), '')):
        ledger.choose_import()
    QTimer.singleShot(20, accept_preview)
    wait(app, lambda: bool(preview) and ledger.model.rowCount() == 1, 'preview and import')
    assert preview == [True]
    assert ledger.import_result.isVisible() and source.name in ledger.import_summary.text()
    with (directory / 'issues.csv').open(encoding='utf-8-sig', newline='') as exported:
        issues = list(csv.DictReader(exported))
    assert len(issues) == 1 and issues[0]['商户'] == "'=公式文本" and issues[0]['原因']
    imported = ledger.model.records[0]
    assert imported['merchant'] == 'Qt 导入商户' and imported['amount_cents'] == 3650
    batch = window.workspace.store.import_batches()[0]
    assert batch['added'] == 1 and batch['account_label'] == '合成来源账户'
    assert picked and picked[0] and imported['account_id'] == picked[0]
    from .services import preview_statement
    cancelled_preview = preview_statement(path, source, 'generic', picked[0])
    before_cancel = path.read_bytes()
    def reject_preview():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '导入预览':
            dialog.reject()

    QTimer.singleShot(30, reject_preview)
    ledger.finish_import(window.workspace.store.path, cancelled_preview, '')
    assert window.message.text() == '已取消导入。', window.message.text()
    assert path.read_bytes() == before_cancel
    ledger.search.setText('>40')
    assert ledger.model.rowCount() == 0
    ledger.search.setText('>=36.50')
    assert ledger.model.rowCount() == 1
    ledger.search.clear()
    ledger.apply_batch([imported], '交通')
    assert window.workspace.store.transaction_source(imported['id'])['category'] == '交通'
    with patch('qt_finance.pages.confirm', return_value=True):
        ledger.undo_batch()
    assert window.workspace.store.transaction_source(imported['id'])['category'] == imported['category']
    window.navigate('budget')
    budget = window.pages['budget']
    budget.category.setCurrentText('餐饮')
    original_month = budget.month.currentText()
    picker_checks = []

    def pick_next_year():
        dialog = app.activeModalWidget()
        if not dialog or dialog.windowTitle() != '选择预算月份':
            return
        months = [item for item in dialog.findChildren(QPushButton) if item.text().endswith(' 月')]
        picker_checks.append(len(months) == 12 and months[int(original_month[5:]) - 1].property('monthSelected'))
        click(dialog, '下一年')
        click(dialog, '1 月')

    QTimer.singleShot(40, pick_next_year)
    budget.month.click()
    assert picker_checks == [True] and budget.month.currentText() == f'{int(original_month[:4]) + 1}-01'
    budget.month.setCurrentText(original_month)
    budget.amount.setText('-1')
    click(budget, '保存预算')
    assert budget.amount.text() == '-1' and budget.amount.property('invalid') and budget.amount_error.isVisible()
    assert budget.amount_error.text() == '预算不能为负数。'
    assert not window.workspace.store.budgets(original_month)
    budget.amount.setText('200.00')
    assert not budget.amount_error.isVisible()
    click(budget, '保存预算')
    assert window.workspace.store.budgets(when.strftime('%Y-%m'))['餐饮'] == 20000
    budget.view.selectRow(0)
    click(budget, '查看选中预算的依据')
    evidence = budget.evidence_dialog
    assert evidence.isVisible() and evidence.tabs.count() == 3
    assert '163.50' in evidence.tabs.widget(0).toPlainText()
    assert 'budget.spent_minus_limit' in evidence.tabs.widget(2).toPlainText()
    assert 'Qt 导入商户' in evidence.tabs.widget(2).toPlainText()
    evidence.close()
    budget.category.setCurrentText('交通')
    budget.amount.setText('100.00')
    click(budget, '保存预算')
    budget.view.selectAll()
    with patch('qt_finance.pages.confirm', return_value=True):
        click(budget, '删除预算')
    assert '餐饮' not in window.workspace.store.budgets(original_month)
    assert '交通' not in window.workspace.store.budgets(original_month)
    budget.category.setCurrentText('餐饮')
    budget.amount.setText('200.00')
    click(budget, '保存预算')
    assert window.workspace.store.budgets(original_month)['餐饮'] == 20000
    click(budget, '查看对应账单')
    assert window.current == 'ledger' and ledger.month_filter.currentText() == when.strftime('%Y-%m')
    assert ledger.category_filter.currentText() == '餐饮' and ledger.model.rowCount() == 1
    other_month = month_shift(when, -1)
    window.workspace.store.add_manual_transaction(other_month + '-01', '合成上月流水', 1000, '支出', '餐饮')
    window.refresh()
    with patch('qt_finance.pages.QFileDialog.getSaveFileName', return_value=(str(directory / 'month-net.csv'), '')):
        click(ledger, '导出净额')
    with (directory / 'month-net.csv').open(encoding='utf-8-sig', newline='') as exported:
        rows = list(csv.DictReader(exported))
    assert rows and {row['date'][:7] for row in rows} == {when.strftime('%Y-%m')}
    window.navigate('backup')
    backup = window.pages['backup']
    click(backup, '创建备份')
    backup_path = backup.model.records[0]['path']
    assert backup.model.records[0]['purpose'] == '手动备份'
    assert backup.history.selectionModel().hasSelection()
    window.navigate('ledger')
    ledger.set_period((other_month, when.strftime('%Y-%m')))
    ledger.view.selectAll()
    chosen = {ledger.model.records[item.row()]['id'] for item in ledger.view.selectionModel().selectedRows()}
    assert imported['id'] in chosen and len(chosen) == 2
    assert ledger.delete_action.isEnabled() and not any(control.isEnabled() for control in ledger.selected_actions)
    before_cancel = path.read_bytes()
    with patch('qt_finance.pages.confirm', return_value=False) as confirmation:
        click(ledger, '删除选中')
    confirmation.assert_called_once()
    assert '2 笔' in confirmation.call_args.args[-1] and path.read_bytes() == before_cancel
    with patch('qt_finance.pages.confirm', return_value=True) as confirmation:
        click(ledger, '删除选中')
    confirmation.assert_called_once()
    assert all(window.workspace.store.transaction_source(item)['status'] == 'deleted' for item in chosen)
    window.navigate('backup')
    backup.history.selectRow(next(i for i, row in enumerate(backup.model.records) if row['path'] == backup_path))
    with patch('qt_finance.pages.confirm', return_value=True) as restore_prompt, \
         patch('qt_finance.pages.QFileDialog.getOpenFileName', side_effect=AssertionError('selected backup opened file picker')):
        click(backup, '恢复选中备份')
    assert any(row['purpose'] == '恢复前自动备份' for row in backup.model.records)
    assert Path(backup_path).name in restore_prompt.call_args.args[-1]
    assert window.workspace.store.transaction_source(imported['id'])['status'] != 'deleted'

    store = window.workspace.store
    store.import_statement(parse_statement(source.read_bytes(), source.name, adapter='generic',
                                           account_id=picked[0], retain_source=True))
    duplicate = next(row for row in store.import_batches() if row['duplicates'] == 1)
    assert store.preview_import_undo(duplicate['id']) == ()
    store.delete_import_batch(duplicate['id'], expected_ids=())
    assert store.transaction_source(imported['id'])['status'] != 'deleted'
    assert store.preview_import_undo(batch['id']) == (imported['id'],)
    window.navigate('ledger')

    batch_checks = []

    def inspect_batch():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '批次资料':
            values = {widget.text() for widget in dialog.findChildren(QLabel)}
            close = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Close)
            batch_checks.append({source.name, '部分导入', '导入时间（UTC）', '保持删除', '解析问题'} <= values
                                and not dialog.findChildren(QPlainTextEdit) and close.text() == '关闭')
            batch_checks.append(dialog.grab().save(str(output / 'qt-import-batch.png')))
            close.click()

    def undo_import():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '导入批次':
            view = dialog.findChild(QTableView)
            view.selectRow(next(i for i, row in enumerate(view.model().records) if row['id'] == batch['id']))
            before = path.read_bytes()
            QTimer.singleShot(40, inspect_batch)
            click(dialog, '查看批次')
            batch_checks.append(before == path.read_bytes())
            click(dialog, '撤销选中导入')
            dialog.accept()

    QTimer.singleShot(40, undo_import)
    with patch('qt_finance.pages.confirm', return_value=True) as undo_prompt:
        click(ledger, '导入批次')
    assert batch_checks == [True, True, True], batch_checks
    assert '1 笔' in undo_prompt.call_args.args[-1] and batch['id'] in undo_prompt.call_args.args[-1]
    assert store.transaction_source(imported['id'])['status'] == 'deleted'
    assert any(row['id'] == batch['id'] and row['status'] == 'deleted' for row in store.import_batches())


def reconciliation(window, directory):
    window.navigate('backup')
    fixture = Store(directory / 'cross-source.sqlite3')
    seed_six(fixture)
    with patch('qt_finance.pages.confirm', return_value=True):
        window.pages['backup'].restore(fixture.path)
    window.navigate('accounts')
    accounts = window.pages['accounts']
    assert accounts.model.rowCount() == 2 and accounts.links.records[0]['wallet_label'] == '示例微信'
    window.navigate('overview')
    summary = window.pages['overview']
    summary.month.setCurrentIndex(0)
    assert summary.metrics['net_cents'].text() == '¥120.00'
    summary.month.setCurrentIndex(summary.month.findData('2026-09'))
    assert summary.metrics['net_cents'].text() == '¥120.00' and summary.monthly.rowCount() == 1
    assert summary.trend_chart.points == [('2026-09', 120.0)] and summary.category_chart.points
    store = window.workspace.store
    store.save_budget('2026-09', '餐饮', 1000)
    store.save_goal(dict(name='合成目标提醒', target_cents=600000, saved_cents=0,
                         start_date='2026-01-01', deadline='2027-01-01', income_cents=10000, budget_cents=10000))
    summary.refresh()
    assert {row['type'] for row in summary.reminders.records} == {'预算超支', '储蓄目标'}
    summary.tabs.setCurrentIndex(summary.reminder_tab)
    summary.reminder_view.selectRow(0)
    click(summary, '本次隐藏')
    assert {row['type'] for row in summary.reminders.records} == {'储蓄目标'}
    summary.reminder_view.selectRow(0)
    with patch.object(window.plan, 'open_goals') as open_goals:
        click(summary, '查看选中提醒')
    open_goals.assert_called_once_with(store.goals().iloc[0]['id'])
    assert window.current == 'plan'
    window.navigate('overview')
    summary.tabs.setCurrentIndex(0)
    summary.custom_period = ('2026-08', '2026-10')
    summary.refresh()
    summary.month.setCurrentIndex(summary.month.findData(summary.custom_period))
    assert summary.selected_period() == summary.custom_period
    assert summary.metrics['net_cents'].text() == '¥120.00'
    assert '缺月：2026-08、2026-10' in summary.basis.text()
    summary.tabs.setCurrentIndex(1)
    summary.category_view.selectRow(0)
    click(summary, '查看选中分类的账单')
    assert window.current == 'ledger'
    assert window.pages['ledger'].month_filter.currentData() == ('2026-08', '2026-10')
    window.navigate('overview')
    summary.tabs.setCurrentIndex(0)
    if date.today().strftime('%Y-%m') != '2026-09':
        summary.month.setCurrentIndex(summary.month.findData(date.today().strftime('%Y-%m')))
        assert '暂无账单记录' in summary.basis.text() and summary.monthly.rowCount() == 0
    summary.month.setCurrentIndex(0)
    window.navigate('review')
    review = window.pages['review']
    click(review, '生成候选')
    identifiers = [row['id'] for row in review.groups.records if row['confidence'] == 'A']
    assert len(identifiers) == 2
    with patch('qt_finance.pages.confirm', return_value=True):
        for identifier in identifiers:
            index = next(i for i, row in enumerate(review.groups.records) if row['id'] == identifier)
            review.groups_view.selectRow(index)
            click(review, '确认')
    window.navigate('overview')
    assert summary.metrics['net_cents'].text() == '¥60.00'
    window.navigate('review')
    assert review.refunds.rowCount() == 1 and review.refunds.records[0]['amount_cents'] == 1000
    review.refunds_view.selectRow(0)

    def choose_purchase():
        dialog = QApplication.activeModalWidget()
        if dialog is None or dialog.windowTitle() != '选择原消费':
            return
        view = dialog.findChild(QTableView)
        index = next(i for i, row in enumerate(view.model().records) if row['merchant'] == '校园书店')
        view.selectRow(index)
        ok = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        QTest.mouseClick(ok, Qt.MouseButton.LeftButton)

    QTimer.singleShot(30, choose_purchase)
    with patch('qt_finance.pages.confirm', return_value=True):
        review.associate_refund()
    window.navigate('overview')
    assert summary.metrics['net_cents'].text() == '¥50.00'
    store = window.workspace.store
    bank_id = next(row['id'] for row in store.accounts() if row['type'] == 'debit')
    sheet = pd.DataFrame(
        [['DEMO-BR10', '2026-09-03 10:00:15', '', '10.00', '财付通', '校园书店部分退款', 'CNY', '退款']],
        columns=['流水号', '交易时间', '借方发生额', '贷方发生额', '对方名称', '摘要', '币种', '业务类型'],
    )
    stream = BytesIO()
    sheet.to_excel(stream, index=False, engine='openpyxl')
    store.import_statement(parse_statement(stream.getvalue(), '合成银行退款.xlsx', adapter='bank_template_v1', account_id=bank_id))
    window.navigate('review')
    assert review.refunds.rowCount() == 2
    groups = []

    def choose_refunds():
        dialog = QApplication.activeModalWidget()
        if dialog and dialog.windowTitle() == '建立退款重复组':
            view = dialog.findChild(QTableView)
            groups.append(view.model().rowCount())
            view.selectAll()
            dialog.findChild(QLineEdit).setText('合成测试同一笔书店退款')
            dialog.accept()

    QTimer.singleShot(50, choose_refunds)
    review.create_refund_group()
    assert groups == [2]
    with patch('qt_finance.pages.confirm', return_value=True):
        click(review, '确认')
    assert review.refunds.rowCount() == 1
    assert len(review.refunds.records[0]['member_ids']) == 2
    assert review.refunds.records[0]['association_status'] == 'needs_review'


def model_and_updates(app, window, directory):
    window.navigate('settings')
    settings = window.pages['settings']
    base, model, secret = 'https://example.invalid/v1', 'qt-synthetic-model', 'qt-synthetic-key'
    settings.base.setText(base)
    settings.model.setText(model)
    settings.secret.setText(secret)
    settings.enabled.setChecked(True)
    settings.remember.setChecked(True)

    def probe(client):
        assert client.model == model and client.api_key == secret

    with patch.object(ModelClient, 'test_connection', autospec=True, side_effect=probe) as test:
        click(settings, '测试连接')
        wait(app, lambda: settings.tested is not None, 'current model form test')
        assert test.call_count == 1
        assert not window.model_settings.path.exists()
    click(settings, '保存配置')
    assert window.client is settings.tested[1]
    assert secret not in window.model_settings.path.read_text(encoding='utf-8')
    restored = ModelSettings(directory).load()
    assert (restored.base_url, restored.model, restored.api_key, restored.enabled) == (base, model, secret, True)
    settings.base.setText('https://different.invalid/v1')
    assert not settings.secret.text() and settings.tested is None
    with patch('qt_finance.pages.confirm', return_value=True):
        click(settings, '清除密钥')
    assert window.client is None and not ModelSettings(directory).load().api_key

    content = b'qt update fixture'
    tag, name = 'qt-v0.10.1', 'AIFinanceHelperQt-0.10.1-Windows-x64.zip'
    asset = dict(name=name, state='uploaded', browser_download_url=f'{updates.RELEASES}/download/{tag}/{name}',
                 size=len(content), digest='sha256:' + sha256(content).hexdigest())
    stable_setup = 'AIFinanceHelperQt-0.10.1-Setup-x64.exe'
    stable_setup_asset = dict(asset, name=stable_setup,
                              browser_download_url=f'{updates.RELEASES}/download/{tag}/{stable_setup}')
    release = dict(tag_name=tag, draft=False, prerelease=False, assets=[asset, stable_setup_asset])
    assert updates.select_release([dict(release, tag_name='v0.10.1')]) is None
    assert updates.select_release([dict(release, prerelease=True)]) is None
    preview_tag = 'qt-v0.10.0-preview.22'
    setup_name = 'AIFinanceHelperQt-0.10.0-preview.22-Setup-x64.exe'
    setup_asset = dict(asset, name=setup_name, browser_download_url=f'{updates.RELEASES}/download/{preview_tag}/{setup_name}')
    preview = dict(tag_name=preview_tag, draft=False, prerelease=True, assets=[setup_asset])
    assert updates.select_release([preview], current='0.10.0-preview.21') is None
    assert updates.select_release([preview], current='0.10.0', installed=True) is None
    assert updates.select_release([preview], current='0.10.0-preview.22', installed=True) is None
    setup = updates.select_release([preview], current='0.10.0-preview.21', installed=True)
    assert setup.name == setup_name
    installer = directory / setup.name
    installer.write_bytes(content)
    with patch('qt_finance.updates.subprocess.Popen') as launch:
        updates.launch_installer(setup, installer, directory, 'standalone')
        launch.assert_called_once()
        runner, install_dir, flag = launch.call_args.args[0]
        assert Path(runner) == installer and install_dir == f'/DIR={directory}' and flag == '/NOREGISTRATION=1'
        launch.reset_mock()
        updates.launch_installer(setup, installer, directory, 'windows')
        launch.assert_called_once()
        runner, install_dir, flag = launch.call_args.args[0]
        assert Path(runner) == installer and install_dir == f'/DIR={directory}' and flag == '/MERGETASKS=!noregistration'
        installer.write_bytes(b'modified')
        try:
            updates.launch_installer(setup, installer, directory, 'standalone')
        except ValueError:
            assert launch.call_count == 1
        else:
            raise AssertionError('modified installer accepted')
    with patch('qt_finance.updates._open_download', return_value=BytesIO(json.dumps([release]).encode())):
        click(settings, '检查 Qt 更新')
        wait(app, lambda: settings.download_button.isEnabled(), 'Qt release discovery')
    assert settings.release.name == (stable_setup if settings.install_mode else name)
    target = directory / settings.release.name
    with patch('qt_finance.updates._open_download', return_value=BytesIO(content)):
        assert updates.download(settings.release, target, Event()).read_bytes() == content
    with patch('qt_finance.updates._open_download', return_value=BytesIO(b'tampered')):
        try:
            updates.download(settings.release, target, Event())
        except ValueError:
            assert target.read_bytes() == content and not list(directory.glob('.qt-update-*.part'))
        else:
            raise AssertionError('corrupt download accepted')


def pet_animation(app, window):
    click(window, '桌面小助手')
    app.processEvents()
    assert window.pet.isVisible() and window.pet.timer.isActive()
    window.set_companion_state('thinking')
    assert window.pet.state == window.mascot.state == 'thinking'
    QTest.mouseClick(window.pet, Qt.MouseButton.LeftButton)
    assert window.pet.frame_index == 0 and window.pet.timer.isActive()
    window.set_companion_state('idle')
    window.pet.toggle_pause()
    assert not window.pet.timer.isActive()
    click(window, '桌面小助手')
    assert not window.pet.isVisible()


def restore_tk_backup(app, window, backup_path):
    source = Path(backup_path)
    before = source.read_bytes()
    assert window.workspace.mode == 'demo'
    demo = Path(window.workspace.store.path)
    demo_before = demo.read_bytes()
    window.space.setCurrentIndex(window.space.findData('personal'))
    assert window.workspace.mode == 'personal'
    window.navigate('backup')
    prompts = []

    def confirm_restore():
        dialog = app.activeModalWidget()
        if isinstance(dialog, QMessageBox) and dialog.windowTitle() == '确认恢复':
            prompts.append(dialog.text())
            assert dialog.button(QMessageBox.StandardButton.Yes).text() == '确认恢复'
            assert dialog.button(QMessageBox.StandardButton.No).text() == '暂不恢复'
            dialog.button(QMessageBox.StandardButton.Yes).click()

    with patch('qt_finance.pages.QFileDialog.getOpenFileName', return_value=(str(source), '')):
        QTimer.singleShot(50, confirm_restore)
        click(window.pages['backup'], '从文件恢复')

    store = window.workspace.store
    assert len(prompts) == 1 and '交易 2 条' in prompts[0] and '我的账本' in prompts[0]
    assert sorted(store.source_transactions().amount_cents) == [4200, 520000]
    assert store.budgets('2026-10') == {'餐饮': 20000}
    goals = store.goals().to_dict('records')
    assert len(goals) == 1 and goals[0]['target_cents'] == 600000 and goals[0]['saved_cents'] == 5000
    contributions = store.contributions(goals[0]['id'])
    assert contributions.amount_cents.tolist() == [10000]
    assert store.managed_backups()
    assert demo.read_bytes() == demo_before and source.read_bytes() == before
    return dict(transactions=2, budget_cents=20000, goals=1, target_cents=600000,
                contribution_cents=10000, source_unchanged=True, demo_unchanged=True, rollback_snapshot=True)


def exercise_live_model(app, output, settings_directory):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = dict(platform=app.platformName(), scale=app.primaryScreen().devicePixelRatio(),
                  case='L1', data='synthetic only')
    config = ModelSettings(settings_directory).load()
    if not config.enabled:
        report.update(status='blocked', reason='未找到已启用且可读取的模型配置', model_calls=0)
    else:
        with TemporaryDirectory(prefix='qt-live-') as temporary:
            root = Path(temporary)
            demo = Store(root / 'demo.sqlite3')
            for offset in (-3, -2, -1):
                day = month_shift(date.today(), offset) + '-15'
                for merchant, cents, kind, category in (
                    ('合成公司', 520000, '收入', '工资'), ('合成餐厅', 100000, '支出', '餐饮'),
                    ('合成地铁', 70000, '支出', '交通'), ('合成房东', 315000, '支出', '居住'),
                ):
                    demo.add_manual_transaction(day, merchant, cents, kind, category)
            window = FinanceWindow(root)
            try:
                window.configure_model(config)
                window.show()
                window.navigate('plan')
                plan = window.plan
                app.processEvents()
                before = Path(demo.path).read_bytes()
                plan.confirmed.click()
                plan.authorized.click()
                assert plan.confirmed.isChecked() and plan.authorized.isChecked()
                started = monotonic()
                click(plan, '生成规划')
                wait(app, plan.generate.isEnabled, 'real-model L1', seconds=68)
                result = plan.result or {}
                scenarios = result.get('simulation') or {}
                cents = {row['label']: row.get('projected_cents') for row in scenarios.get('facts', {}).get('scenarios', ())}
                expected = {'A': 210000, 'B': 312000, 'C': 600000}
                cards = all(plan.cards[key][0].text() == '¥' + yuan(value) for key, value in expected.items())
                claims = len(result.get('claims') or ())
                trace = len(result.get('model_trace') or ())
                read_only = Path(demo.path).read_bytes() == before
                passed = (result.get('planner') == 'model_tools' and result.get('model_status') == 'verified'
                          and cents == expected and cards and claims and trace and read_only)
                report.update(status='passed' if passed else 'failed', model_status=result.get('model_status'),
                              model_calls=result.get('model_calls', 0), fallback=result.get('planner') == 'local_rules',
                              seconds=round(monotonic() - started, 3), scenarios_cents=cents, cards_match=cards,
                              claims=claims, trace=trace, source_unchanged=read_only)
                window.navigate('chat')
                chat = window.chat
                chat.use_model.setChecked(True)
                chat.submit('我想半年存6000，房租不能动，周末聚餐尽量保留。帮我看看怎么安排。')
                wait(app, lambda: not chat.busy and chat.last_result is not None, 'live planning understanding', seconds=25)
                draft = chat.last_result.get('savings_state', {})
                draft_ok = ('模型理解草稿' in draft.get('interpretation', '') and draft.get('months') == '6'
                            and draft.get('target_cents') == '6000'
                            and set(draft.get('protected_categories', [])) == {'居住', '餐饮'})
                assert draft_ok, 'live model draft did not pass validation'
                form = chat.findChildren(QFrame, 'savingsReply')[-1]
                next(box for box in form.findChildren(QCheckBox) if box.text() == '允许模型使用本次汇总').setChecked(True)
                click(form, '在对话中生成规划')
                wait(app, lambda: not chat.busy and 'savings_result' in (chat.last_result or {}),
                     'live constrained plan', seconds=68)
                constrained = chat.last_result['savings_result']
                projected = {r['label']: r.get('projected_cents') for r in constrained['simulation']['facts']['scenarios']}
                chat_ok = (constrained['planner'] == 'model_tools' and projected == {'A':210000, 'B':252000, 'C':600000}
                           and Path(demo.path).read_bytes() == before)
                report['dialogue'] = dict(draft_verified=draft_ok, model_calls=constrained['model_calls'],
                    model_status=constrained['model_status'], scenarios_cents=projected,
                    fallback=constrained['planner']=='local_rules', source_unchanged=Path(demo.path).read_bytes()==before)
                report['status'] = 'passed' if passed and chat_ok else 'failed'
                QTest.qWait(300)
                window.grab().save(str(output / 'qt-live-constrained-plan.png'))
                window.new_chat()
                chat.use_model.setChecked(True)
                query_cases = []
                for question, merchant, period in (
                    (month_shift(date.today(), -1) + ' 餐饮净支出多少？', '', month_shift(date.today(), -1)),
                    ('那我想只看合成餐厅的记录', '合成餐厅', month_shift(date.today(), -1)),
                    ('换个观察月份用' + month_shift(date.today(), -2) + '看看', '合成餐厅', month_shift(date.today(), -2)),
                ):
                    started = monotonic()
                    chat.submit(question)
                    wait(app, lambda: not chat.busy, 'live query context', seconds=25)
                    reply = chat.last_result or {}
                    state = reply.get('query_state', {})
                    ok = reply.get('status') == 'ok' and reply.get('scope') == period and (state.get('merchant') or '') == merchant
                    query_cases.append(dict(passed=ok, parser=reply.get('parser'), scope=reply.get('scope'),
                                            seconds=round(monotonic()-started, 3), receipt=reply.get('privacy_receipt')))
                report['query_context'] = query_cases
                report['status'] = 'passed' if report['status'] == 'passed' and all(row['passed'] for row in query_cases) else 'failed'
                assert Path(demo.path).read_bytes() == before
            finally:
                window.close()
                window.jobs.pool.waitForDone()
    (output / 'results.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


def reimport_after_edit(app, window, directory):
    window.space.setCurrentIndex(window.space.findData('personal'))
    window.navigate('ledger')
    store = window.workspace.store
    source = directory / 'repeat.csv'
    with source.open('w', encoding='utf-8-sig', newline='') as stream:
        csv.writer(stream).writerows([
            ('交易ID', '日期', '商户', '描述', '金额', '类型', '平台', '币种'),
            ('REPEAT-ONE', '2026-08-05 11:00:00', '星巴克', '咖啡', '32.00', '支出', '样例', 'CNY'),
        ])
    from .services import preview_statement
    parsed, _ = preview_statement(store.path, source, 'generic', None)
    assert len(parsed.rows) == 1, parsed.issues
    assert parsed.rows[0]['date'] == '2026-08-05 11:00:00'
    from .chat import EVIDENCE_COLUMNS
    assert EVIDENCE_COLUMNS[0][1](parsed.rows[0]) == '2026-08-05'
    store.import_statement(parsed)
    row = parsed.rows[0]
    ledger = window.pages['ledger']
    dates = []

    def edit_description():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '编辑交易':
            entries = dialog.findChildren(QLineEdit)
            dates.append((entries[0].text(), any(w.text() == '本地日期或日期时间' for w in dialog.findChildren(QLabel))))
            entries[2].setText('咖啡（复测）')
            click(dialog, '保存交易')

    QTimer.singleShot(40, edit_description)
    ledger.edit(row)
    assert dates == [('2026-08-05 11:00:00', True)]
    assert store.transaction_source(row['id'])['date'] == row['date']
    store.soft_delete_transaction(row['id'], confirmed=True)
    checks = []

    def select_restore(restore):
        dialog = app.activeModalWidget()
        if not dialog or dialog.windowTitle() != '导入预览':
            return
        checkbox = dialog.findChild(QCheckBox)
        checks.append(checkbox.isEnabled() and not checkbox.isChecked())
        checkbox.setChecked(restore)
        click(dialog, '确认导入')

    for restore in (False, True):
        result = preview_statement(store.path, source, 'generic', None)
        QTimer.singleShot(30, lambda restore=restore: select_restore(restore))
        ledger.finish_import(store.path, result, '')
        assert f'保持删除 {int(not restore)} · 冲突 0' in ledger.import_summary.text()
        record = store.transaction_source(row['id'])
        assert record['description'] == ('咖啡' if restore else '咖啡（复测）')
        assert record['status'] == ('normal' if restore else 'deleted')
    assert checks == [True, True]

    refund_source = directory / 'wechat-refund.csv'
    refund_source.write_text('交易时间,交易类型,交易对方,商品,收/支,金额(元),当前状态,交易单号\n'
                             '2026-08-06,退款,星巴克,退款到账,收入,12.00,支付成功,REFUND',
                             encoding='utf-8-sig')
    parsed, preview = preview_statement(store.path, refund_source, 'auto', None)
    before = Path(store.path).read_bytes()
    observed = []

    def inspect_refund():
        dialog = app.activeModalWidget()
        if dialog and dialog.windowTitle() == '导入预览':
            view = dialog.findChild(QTableView)
            model = view.model()
            observed.append(model.data(model.index(0, model.columnCount() - 1)))
            dialog.reject()

    QTimer.singleShot(40, inspect_refund)
    ledger.finish_import(store.path, (parsed, preview), '')
    assert observed == ['退款待处理'] and Path(store.path).read_bytes() == before


def constrained_dialogue(app, output):
    with TemporaryDirectory(prefix='qt-dialogue-') as temporary:
        root = Path(temporary)
        store = Store(root / 'demo.sqlite3')
        for offset in (-3, -2, -1):
            when = month_shift(date.today(), offset) + '-08'
            for kind, category, cents in (('收入', '工资', 520000), ('支出', '居住', 315000),
                                           ('支出', '餐饮', 100000), ('支出', '交通', 70000)):
                store.add_manual_transaction(when, '合成' + category, cents, kind, category)
        window = FinanceWindow(root)
        window.resize(1100, 760)
        window.show()
        app.processEvents()
        chat = window.chat
        path = Path(store.path)
        before = path.read_bytes()
        class DraftModel:
            calls = 0
            def understand_savings(self, payload):
                self.calls += 1
                assert set(payload) == {'question', 'previous'}
                return dict(target_cents='6000', months='6', protected_categories=['居住', '餐饮'])
        model = DraftModel()
        window.client = model
        chat.sync_controls()
        chat.use_model.setChecked(True)
        try:
            chat.submit('我想半年存6000，房租不能动，周末聚餐尽量保留。帮我看看怎么安排。')
            wait(app, lambda: not chat.busy and chat.last_result is not None, 'model condition draft')
            assert model.calls == 1 and chat.use_model.isChecked()
            chat.use_model.setChecked(False)
            assert chat.last_result['savings_state']['protected_categories'] == ['居住', '餐饮']
            assert '模型理解草稿' in chat.last_result['savings_state']['interpretation']
            form = chat.findChildren(QFrame, 'savingsReply')[-1]
            assert {w.text() for w in form.findChildren(QCheckBox) if w.isChecked()} == {'居住', '餐饮'}
            assert window.grab().save(str(output / 'qt-constraints-confirm.png'))
            click(form, '在对话中生成规划')
            wait(app, lambda: not chat.busy and 'savings_result' in chat.last_result, 'constrained plan')
            result = chat.last_result['savings_result']
            assert result['simulation']['facts']['scenarios'][1]['projected_cents'] == 252000
            chat.submit('那晚两个月，聚餐还是保留')
            wait(app, lambda: not chat.busy and 'savings_result' in chat.last_result, 'constraint revision')
            assert chat.last_result['savings_state']['months'] == '8'
            assert 'savings_form' not in chat.last_result
            assert chat.last_result['savings_result']['simulation']['facts']['scenarios'][1]['projected_cents'] == 336000
            assert path.read_bytes() == before
            QTest.qWait(80)
            assert window.grab().save(str(output / 'qt-constraints-result.png'))
            result_card = chat.findChildren(QFrame, 'savingsReply')[-1]
            with patch('qt_finance.chat.confirm', return_value=False):
                click(result_card, '确认保存所选方案')
            assert path.read_bytes() == before
            with patch('qt_finance.chat.confirm', return_value=True):
                click(result_card, '确认保存所选方案')
            assert len(store.goals()) == 1 and window.current == 'chat'
            assert '居住' in store.goals().iloc[0]['name']
            # Old result cannot create another goal after the ledger generation changed.
            assert chat.last_result.get('saved_goal_id')
        finally:
            window.close()
            window.jobs.pool.waitForDone()


def query_context_ui(app, output):
    with TemporaryDirectory(prefix='qt-query-context-') as temporary:
        store = Store(Path(temporary) / 'demo.sqlite3')
        for month, cents in (('08', 182060), ('09', 205261), ('10', 97299)):
            store.add_manual_transaction(f'2026-{month}-01', '星巴克', cents, '支出', '餐饮')
        window = FinanceWindow(Path(temporary))
        window.resize(1120, 760)
        window.show()
        app.processEvents()
        before = Path(store.path).read_bytes()
        try:
            chat = window.chat
            def ask(text):
                chat.submit(text)
                wait(app, lambda: not chat.busy, 'query context: ' + text)
                return chat.last_result
            first = ask('十月份的餐饮花了多少钱？')
            assert first['scope'] == '2026-10' and sum(r['amount_cents'] for r in first['evidence']) == 97299
            analysis = ask('那餐饮开销算偏高吗？')
            assert analysis['analysis_context']['category'] == '餐饮'
            assert analysis['analysis_context']['periods'] == ['2026-10']
            assert ask('那2026-11呢？')['status'] == 'missing'
            assert ask('那九月呢？')['scope'] == '2026-09'
            assert ask('只看星巴克')['query_state']['merchant'] == '星巴克'
            delta = ask('这两个月差多少？')
            assert sum(row['delta'] for row in delta['contributions']) == 107962
            assert '未调用模型' in delta['privacy_receipt']
            QTest.qWait(400)
            chat.scroll.verticalScrollBar().setValue(chat.scroll.verticalScrollBar().maximum())
            QTest.qWait(100)
            window.grab().save(str(output / 'qt-query-contributions.png'))
            clarified = ask('我在星巴克上一共花了多少钱')
            assert clarified['scope'] == '2026-09'
            window.new_chat()
            choices = ask('我在星巴克上一共花了多少钱')
            assert '2026-09' in choices['choices']
            click(chat, '2026-09')
            wait(app, lambda: not chat.busy, 'month clarification button')
            assert chat.last_result['query_state']['merchant'] == '星巴克'
            assert chat.last_result['scope'] == '2026-09'
            first = ask('十月份的餐饮花了多少钱？')
            ranking = ask('十月餐饮里哪家店最多')
            assert ranking['merchant_leaders'] == ['星巴克']
            details = ask('把这几笔列给我')
            assert details['detail_rows'][0]['merchant'] == '星巴克'
            assert chat.findChildren(QTableView)

            # Buttons on earlier answers use that answer's conditions, not the latest turn.
            chat.submit('只看星巴克', query_context=first)
            wait(app, lambda: not chat.busy, 'anchored suggestion')
            assert chat.last_result['scope'] == '2026-10'
            def close_receipt():
                dialog = app.activeModalWidget()
                assert dialog.windowTitle() == '本次数据使用'
                click(dialog, '关闭')
            QTimer.singleShot(50, close_receipt)
            chat.show_data_use(chat.last_result)
            # Editable card retains the merchant while changing only the month.
            def edit_query():
                dialog = app.activeModalWidget()
                dialog.findChildren(QComboBox)[0].setEditText('2026-09')
                click(dialog, '查询净支出')
            QTimer.singleShot(50, edit_query)
            chat.clarify(dict(period='2026-10', category='餐饮', merchant='星巴克', metric='expense'))
            wait(app, lambda: not chat.busy, 'edited query')
            assert chat.last_result['query_state']['merchant'] == '星巴克'
            assert chat.last_result['scope'] == '2026-09'
            window.new_chat()
            assert ask('2026-10餐饮花了多少？')['scope'] == '2026-10'
            assert ask('这个算高吗？')['analysis_context']['periods'] == ['2026-10']
            ask('2026-10餐饮花了多少？')
            assert ask('只看那家店')['awaiting_merchant']
            assert ask('星巴克')['query_state']['merchant'] == '星巴克'
            window.new_chat()
            plan = ask('每月少花300元，房租不能动，先按半年。')
            assert '1,800.00' in plan['answer'] and '居住' in plan['answer']
            assert ask('顺便查下2026-10交通花了多少')['status'] in ('ok', 'missing', 'no_match')
            revised = ask('回到计划，改成八个月。')
            assert '2,400.00' in revised['answer'] and '居住' in revised['answer']
            window.new_chat()
            draft = ask('昨天喝咖啡花了一百，不对，是八十。')['expense_draft']
            assert draft['amount_cents'] == '80.00'
            assert ask('改成支付宝')['expense_draft']['channel'] == '支付宝'
            assert '尚未保存' in ask('今天先聊到这')['answer']
            assert Path(store.path).read_bytes() == before
            mascot = window.mascot
            mascot.toggle_pause()
            for state in ('idle', 'thinking', 'writing'):
                window.set_companion_state(state)
                initial = mascot.grab().toImage()
                movable = False
                for _ in range(3):
                    mascot.advance()
                    if initial != mascot.grab().toImage():
                        movable = True
                        break
                assert movable and not mascot.timer.isActive()
                assert mascot.grab().save(str(output / f'qt-companion-{state}.png'))
            window.set_companion_state('idle')
            window.new_chat()
            assert ask('那九月呢')['status'] == 'unsupported'
        finally:
            window.close()
            window.jobs.pool.waitForDone()


def exercise(app, output, tk_backup=None, return_fixture=None):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    migration = None
    with TemporaryDirectory(prefix='qt-ledgers-') as temporary:
        root = Path(temporary)
        demo = Store(root / 'demo.sqlite3')
        for offset in (-3, -2, -1):
            when = month_shift(date.today(), offset) + '-08'
            demo.add_manual_transaction(when, 'Qt 合成食堂', 12345, '支出', '餐饮')
            demo.add_manual_transaction(when, 'Qt 合成地铁', 4500, '支出', '交通')
            demo.add_manual_transaction(when, 'Qt 合成工资', 520000, '收入', '工资')
        current = date.today().replace(day=1).isoformat()
        demo.add_manual_transaction(current, 'Qt 本月收入', 10000, '收入', '工资')
        demo.add_manual_transaction(current, 'Qt 本月餐饮', 2500, '支出', '餐饮')
        demo.save_budget(current[:7], '餐饮', 4000)
        window = FinanceWindow(root)
        window.resize(1020, 660)
        window.show()
        app.processEvents()
        try:
            assert window.current == 'chat'
            chat_and_plan(app, window, output)
            query_feedback(app, window, root, output)
            expense_entry_chat(app, root)
            session_persistence(app, root, output)
            space_isolation(app, window)
            consent_revocation_isolation(app)
            query_animation_lifecycle(app, root)
            import_budget_backup(app, window, root, output)
            reconciliation(window, root)
            model_and_updates(app, window, root)
            pet_animation(app, window)
            reimport_after_edit(app, window, root)
            for name, navigation in window.nav.items():
                navigation.click()
                app.processEvents()
                assert window.current == name and not window.message.text(), (name, window.message.text())
            if tk_backup:
                window.space.setCurrentIndex(window.space.findData('demo'))
                migration = restore_tk_backup(app, window, tk_backup)
                if return_fixture:
                    window.navigate('budget')
                    budget = window.pages['budget']
                    budget.month.setCurrentText('2026-10')
                    budget.category.setCurrentText('餐饮')
                    budget.amount.setText('225')
                    click(budget, '保存预算')
                    assert window.workspace.store.budgets('2026-10') == {'餐饮': 22500}
                    window.workspace.store.backup(return_fixture)
            window.navigate('chat')
            window.resize(760, 480)
            app.processEvents()
            assert window.chat.input.isVisible() and window.chat.send.isVisible()
            assert window.chat.send.width() == window.chat.send.height() == 38
            assert window.chat.send.mapTo(window, window.chat.send.rect().bottomRight()).y() < window.height()
            assert not window.mascot.isVisible()
            for key in ('plan', 'accounts', 'review'):
                control = window.nav[key]
                point = control.mapTo(window, control.rect().center())
                assert control.isVisible() and window.rect().contains(point) and window.childAt(point) == control
        finally:
            window.close()
            window.jobs.pool.waitForDone()
    constrained_dialogue(app, output)
    query_context_ui(app, output)
    (output / 'results.json').write_text(json.dumps({
        'platform': app.platformName(), 'scale': app.primaryScreen().devicePixelRatio(),
        'pages': list(FinanceWindow.page_labels),
        'tk_migration': migration,
        'checks': ['month scope, clarification recovery, editable filters, exact contributions, privacy receipt and animated companion', 'protected-category dialogue, relative revision, cancel and confirmed save', 'chat and sources, local snapshot, coverage disclosure', 'merchant dates, Chinese month, combined net and model fallback',
                   'searchable session list, session switch and dialog F1',
                   'exact reimport after edit and delete, default skip and explicit restore',
                   'dropdown keyboard navigation and opt-in switch, history restart, isolation and recovery',
                   'read-only A/B/C', 'multi-category and contextual queries, session network consent',
                   'late result, consent revocation and space isolation', 'query animation completes without delaying answer', 'import preview and commit',
                   'budget month grid, inline validation, evidence and ledger drill-down', 'overview month scope, chart, reminders and companion bust',
                   'import account selection, issues, audited undo and scoped net CSV',
                   'batch category undo', 'soft delete and backup restore',
                   'cross-source reconciliation and refund 120 to 60 to 50', 'refund source grouping and link invalidation',
                   'read-only scenario prefill and manual A/B', 'amount search', 'synthetic model probe and Windows DPAPI reload',
                   'Qt-only release check, installed preview upgrade and SHA256 rejection', 'floating sprite and pause',
                   'minimum-size send button'],
    }, ensure_ascii=False, indent=2), encoding='utf-8')
