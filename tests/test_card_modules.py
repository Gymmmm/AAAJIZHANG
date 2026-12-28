"""Regression checks for the split card handlers."""
import ast
from graphlib import TopologicalSorter
from itertools import product
from pathlib import Path

from src.handlers import card_state as state, card_ux, group_sync


def test_card_modules_are_acyclic_and_do_not_depend_on_facade():
    graph = TopologicalSorter()
    for path in Path(group_sync.__file__).parent.glob('card_*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not isinstance(node, ast.ImportFrom):
                continue
            sources = [node.module] if node.module else [item.name for item in node.names]
            for source in sources:
                module = source.rsplit('.', 1)[-1]
                assert module != 'group_sync', path
                if module.startswith('card_'):
                    graph.add(path.stem, module)
    graph.prepare()


def test_original_entry_points_still_resolve_to_the_same_handlers():
    from src.handlers import card_collect, card_dispatch, card_panel, card_withdraw

    assert group_sync.start_collect_card is card_collect.start_collect_card
    assert group_sync.relay_b_card_reply is card_dispatch.relay_b_card_reply
    assert group_sync.show_arranged_today is card_panel.show_arranged_today
    assert group_sync.confirm_pause is card_withdraw.confirm_pause
    assert group_sync._card_status is card_ux.card_status is state.card_status


def test_status_precedence_for_stored_and_nested_flags():
    keys = ('voided', 'withdrawn', 'completed', 'pending_withdraw', 'dispatched')
    for flags in product((False, True), repeat=len(keys)):
        card = dict(zip(keys, flags))
        statuses = ('voided', 'withdrawn', 'completed', 'withdraw_pending', 'dispatched')
        expected = next((value for value, flag in zip(statuses, flags) if flag), 'arranged')
        assert state.card_status(card) == expected
        nested = {'voided': card.pop('voided'), 'data': card}
        pending = card.pop('pending_withdraw')
        assert state.card_status(nested, pending_withdraw=pending) == expected


def test_dispatch_preserves_first_timestamp_and_clears_priority():
    card = {'data': {'优先': True, '金额': '5万内'}}
    state.mark_dispatched(card, 100)
    state.mark_dispatched(card, 200)
    assert card['dispatched_at'] == 100
    assert card['dispatched'] and card['data']['dispatched']
    assert '优先' not in card['data']
    assert card['data']['金额'] == '5万内'


def test_withdrawal_preserves_dispatch_history_and_clears_pending():
    card = {}
    state.mark_dispatched(card, 10)
    state.set_pending_withdraw(card, True)
    assert state.card_status(card) == state.STATUS_WITHDRAW_PENDING
    state.mark_withdrawn(card, 20)
    assert state.card_status(card) == state.STATUS_WITHDRAWN
    assert card['closed_at'] == 20
    for record in (card, card['data']):
        assert record['withdrawn'] and record['dispatched']
        assert record['pending_withdraw'] is False


def test_expiry_drops_pending_flags_without_closing_the_card():
    card = {'data': {'金额': '3万内'}}
    state.set_pending_withdraw(card, True)
    state.mark_expired(card)
    assert card == {'expired_cut': True, 'data': {'金额': '3万内'}}


def test_card_storage_and_inline_keyboard_boundaries():
    renderers = {'card_buttons', 'card_face', 'card_panel', 'card_ux'}
    for path in Path(group_sync.__file__).parent.glob('card_*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if not isinstance(node, ast.Call):
                continue
            if getattr(node.func, 'id', None) == 'InlineKeyboardButton':
                assert path.stem in renderers, (path, node.lineno)
            if isinstance(node.func, ast.Attribute) and getattr(node.func.value, 'id', None) == 'db':
                if node.func.attr in {'scalar', 'scalars', 'execute', 'add', 'flush'}:
                    assert path.stem == 'card_store', (path, node.lineno)
