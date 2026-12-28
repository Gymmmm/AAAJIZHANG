"""TG official card style: bold title + blank line + <blockquote>, no <code> amounts,
blank line under 当日排卡 confirmation titles, and toast copy without trailing '。'."""
import re

from src.handlers import card_ux, group_sync


def _dispatch(region, amount):
    return f'<b>派单通知</b>\n\n地区：{region}\n金额：<b>{amount}</b>'


def test_dispatch_notice_region_and_amount():
    for text, region, amount in (
        ('吉林 20000', '吉林', '20000'),
        ('山西 23800', '山西', '23800'),
        ('南京 2.5万', '南京', '2.5万'),
        ('襄阳市 10万', '襄阳', '10万'),
    ):
        out = group_sync._relay_text(text)
        assert out == _dispatch(region, amount), (text, out)
        assert '<code>' not in out


def test_dispatch_notice_amount_only():
    for text in ('35000', '3万内', '派单35000'):
        out = group_sync._relay_text(text)
        assert out.startswith('<b>派单通知</b>\n\n内容：<b>'), (text, out)
        assert '<code>' not in out
    assert group_sync._relay_text('35000') == '<b>派单通知</b>\n\n内容：<b>35000</b>'
    assert group_sync._relay_text('3万内') == '<b>派单通知</b>\n\n内容：<b>3万内</b>'


def test_check_account_notice_template_source():
    from src.handlers.card_messages import check_notice

    src = check_notice('50000')
    assert check_notice('50000', 'A&B') == src + '\nA&amp;B'
    assert '<b>查账通知</b>' in src
    assert '入账金额：<b>' in src
    assert '<blockquote>请核实到账，水单稍后补发</blockquote>' in src
    assert '<code>' not in src
    assert '📢' not in src


def test_withdraw_family_uses_blockquote_without_title_emoji():
    cases = [
        card_ux.WITHDRAW_SENT_HTML,
        card_ux.WITHDRAW_NOTICE_HTML,
        card_ux.withdraw_notice_html(),
        card_ux.withdraw_notice_html(dispatched=True),
        card_ux.withdraw_notice_html(dispatched=True, followed_up=True),
        card_ux.withdraw_sent_html(),
        card_ux.withdraw_sent_html(dispatched=True),
        card_ux.withdraw_sent_html(dispatched=True, followed_up=True),
        card_ux.withdraw_done_html(),
        group_sync.WITHDRAW_FOLLOWED_TEXT,
        group_sync._withdraw_nudge_text({}, True),
        group_sync._withdraw_nudge_text({}, False),
    ]
    for text in cases:
        assert '<blockquote>' in text and '</blockquote>' in text, text
        assert re.match(r'^<b>[^<]*</b>\n\n<blockquote>', text), text
        title = re.match(r'^<b>([^<]*)</b>', text).group(1)
        assert not re.search(r'[\U0001F300-\U0001FAFF\u2600-\u27BF]', title), title
        assert '<code>' not in text

    assert card_ux.WITHDRAW_SENT_HTML == '<b>撤卡申请已发送</b>\n\n<blockquote>等待确认</blockquote>'
    assert card_ux.WITHDRAW_NOTICE_HTML == '<b>撤卡通知</b>\n\n<blockquote>请求撤卡，请核实后点击下方确认</blockquote>'
    assert group_sync.WITHDRAW_FOLLOWED_TEXT == '<b>拉停跟进中</b>\n\n<blockquote>等待确认已拉停</blockquote>'
    assert card_ux.withdraw_done_html() == '<b>已撤卡</b>\n\n<blockquote>撤卡已确认</blockquote>'
    assert group_sync._withdraw_nudge_text({}, True) == (
        '<b>拉停提醒</b>\n\n<blockquote>该卡已派单，请尽快核实能否拉停</blockquote>')
    assert group_sync._withdraw_nudge_text({}, False) == (
        '<b>撤卡提醒</b>\n\n<blockquote>请尽快确认撤卡</blockquote>')


def test_fallback_ident_appended_after_blockquote_only_when_given():
    ident = '杨麒麟 · 工行'
    for fn in (
        lambda **kw: card_ux.withdraw_notice_html(**kw),
        lambda **kw: card_ux.withdraw_sent_html(**kw),
        lambda **kw: card_ux.withdraw_done_html(**kw),
        lambda **kw: group_sync._withdraw_nudge_text({}, False, **kw),
    ):
        plain = fn()
        assert not plain.endswith(ident)
        fb = fn(fallback_ident=ident)
        assert fb == plain + '\n' + ident, fb
        assert '</blockquote>\n' + ident == fb[fb.index('</blockquote>'):]


def test_day_panels_have_blank_line_after_title():
    item = {'data': {'姓名': '杨麒麟', '银行': '工行', '金额': '10万内'}, 'status': card_ux.STATUS_DISPATCHED}
    menu = group_sync._day_amount_text(item)
    assert menu.startswith('<b>✏️ 修改额度</b>\n\n'), menu
    for kind in ('prio', 'unprio', 'resend', 'done', 'rearr', 'wd'):
        text = group_sync._day_confirm_view('p', 1, item, kind)[0]
        assert re.match(r'^<b>[^<]+</b>\n\n', text), (kind, text)
    undispatched = dict(item, status=card_ux.STATUS_ARRANGED)
    text = group_sync._day_confirm_view('p', 1, undispatched, 'wd')[0]
    assert text.startswith('<b>🛑 撤卡确认</b>\n\n'), text
    from src.handlers.card_messages import custom_amount_prompt

    assert custom_amount_prompt('测试').startswith('<b>✏️ 自定义额度</b>\n\n测试\n请回复本条输入新额度')


def test_status_toasts_have_no_trailing_period():
    for text in list(card_ux.CARD_STATUS_TOASTS.values()) + [card_ux.CARD_STATUS_TOAST_FALLBACK]:
        assert not text.endswith('。'), text
    assert card_ux.card_status_toast({'arranged': True}, pending_withdraw=True) == '撤卡申请已发送，等待确认'
    assert card_ux.card_status_toast(
        {'arranged': True}, pending_withdraw=True, followed_up=True) == '拉停已跟进，等待确认撤卡'


def test_all_callback_toasts_have_no_trailing_period_and_no_remark_amount_wording():
    import ast
    import pathlib
    root = pathlib.Path(group_sync.__file__).parent
    sources = []
    for path in [root / 'group_sync.py', *sorted(root.glob('card_*.py'))]:
        name = path.name
        src = path.read_text()
        sources.append(src)
        assert '备注额度' not in src or all(
            '备注额度' in line and line.strip().startswith('#') or '"""' in line
            for line in src.splitlines() if '备注额度' in line), name
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', None)
                if fn == '_safe_answer_query' and len(node.args) > 1:
                    for sub in ast.walk(node.args[1]):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            assert not sub.value.endswith('。'), (name, node.lineno, sub.value)
    src = '\n'.join(sources)
    assert "f'额度：{amount}'" not in src
    assert "f'已改为 {amount}'" in src
