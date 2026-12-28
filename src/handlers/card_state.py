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


def mark_dispatched(card, now):
    """Preserve the first dispatch time even when a later reply clears priority."""
    data = dict(card.get('data') or {})
    data['dispatched'] = True
    data.pop('优先', None)
    card['data'] = data
    card['dispatched'] = True
    card['dispatched_at'] = card.get('dispatched_at') or now


def mark_completed(card, now):
    card['data'] = dict(card.get('data') or {}, completed=True)
    card['completed'] = True
    card['closed_at'] = now


def set_pending_withdraw(card, pending):
    data = dict(card.get('data') or {})
    if pending:
        data['pending_withdraw'] = card['pending_withdraw'] = True
    else:
        data.pop('pending_withdraw', None)
        card.pop('pending_withdraw', None)
    card['data'] = data


def mark_withdrawn(card, now, *, clear_pending=True):
    data = dict(card.get('data') or {})
    data['withdrawn'] = card['withdrawn'] = True
    if clear_pending:
        data['pending_withdraw'] = card['pending_withdraw'] = False
    card['data'] = data
    card['closed_at'] = now


def mark_expired(card):
    set_pending_withdraw(card, False)
    card['expired_cut'] = True


def mark_voided(card):
    card['voided'] = True


def mark_arranged(card, note_id, note_media, now):
    card['arranged'] = True
    card['record_only'] = False
    card['note'] = note_id
    notes = [n for n in (card.get('notes') or []) if n]
    if note_id not in notes:
        notes.append(note_id)
    card['notes'] = notes
    card['arranged_at'] = now
    card['note_media'] = note_media


def is_received(card) -> bool:
    """True once the arranged card was marked as taken by the receiving side."""
    if not isinstance(card, dict):
        return False
    return bool(card.get('received') or (card.get('data') or {}).get('received'))


def mark_received(card, now):
    card['data'] = dict(card.get('data') or {}, received=True)
    card['received'] = True
    card['received_at'] = card.get('received_at') or now
