"""Card lifecycle predicates, independent of Telegram and storage."""

# ---------- Business statuses ----------
STATUS_ARRANGED = 'arranged'                  # ⌛ 排卡中
STATUS_DISPATCHED = 'dispatched'              # 🔵 已派单
STATUS_WITHDRAW_PENDING = 'withdraw_pending'  # 🛑 撤卡待确认（业务状态，卡面按钮保留原卡态）
STATUS_WITHDRAWN = 'withdrawn'                # 🔴 已撤卡
STATUS_COMPLETED = 'completed'                # 🟣 已完结
STATUS_VOIDED = 'voided'                      # 🚫 已作废


def is_withdrawn(card) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))


def is_completed(card) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(card.get('completed') or (card.get('data') or {}).get('completed'))


def is_dispatched(card) -> bool:
    if not isinstance(card, dict):
        return False
    return bool(card.get('dispatched') or (card.get('data') or {}).get('dispatched'))


def is_closed(card) -> bool:
    return is_withdrawn(card) or is_completed(card)


def card_status(card, *, pending_withdraw: bool = False) -> str:
    return resolve_status(
        voided=isinstance(card, dict) and card.get('voided'),
        withdrawn=is_withdrawn(card),
        completed=is_completed(card),
        pending=pending_withdraw or (isinstance(card, dict) and card.get('pending_withdraw')),
        dispatched=is_dispatched(card),
    )


def resolve_status(*, withdrawn, completed, pending, dispatched, voided=False) -> str:
    """Use one precedence order for stored flags and the day list's joined records."""
    if voided:
        return STATUS_VOIDED
    if withdrawn:
        return STATUS_WITHDRAWN
    if completed:
        return STATUS_COMPLETED
    if pending:
        return STATUS_WITHDRAW_PENDING
    if dispatched:
        return STATUS_DISPATCHED
    return STATUS_ARRANGED
