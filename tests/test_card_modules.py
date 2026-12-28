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
