"""Process linked +amount replies, ledger receipts and reconciliation notices."""
import re
from telegram.error import TelegramError
from . import card_messages as messages
from .card_common import logger
from .card_day import _card_withdraw_pending
from .card_messages import check_notice
from .card_panel import _refresh_day_lists
from .card_state import is_completed as _is_completed, is_withdrawn as _is_withdrawn_state
from .card_store import _key, _read, _write, billing_group
from .card_ux import HTML, card_ident_line as _card_ident_line


# B-group reply `+<amount>` / `＋ <amount>` to a synced card: record in A, keeping the card open until manual completion.
_B_PLUS_LEDGER_RE = re.compile(r'^[+＋]\s*(\d+(?:\.\d+)?)\s*$')
_B_PLUS_PREFIX_RE = re.compile(r'^\s*[+＋]')


def _b_plus_amount(text: str):
    """Strict `+<amount>`: leading +/＋, optional spaces, positive number, nothing else. None otherwise."""
    from decimal import Decimal, InvalidOperation
    m = _B_PLUS_LEDGER_RE.match((text or '').strip())
    if not m:
        return None
    try:
        value = Decimal(m.group(1))
    except InvalidOperation:
        return None
    if value <= 0 or value >= Decimal('1000000000000'):
        return None
    if value != value.quantize(Decimal('0.01')):
        return None
    return value


def _fmt_plus_amount(value) -> str:
    text = format(value.normalize(), 'f')
    return text


async def _b_plus_ledger(db, context, msg, bid, gid, pair, a_gid, original_id, card, card_key, amount):
    """Record the deposit and send bill + 查账通知. Completion remains a separate action."""
    from decimal import Decimal
    from ..services.billing_service import BillingService
    from ..services.exchange_service import ExchangeService
    from .billing import current_bill
    from .help_menu import bill_keyboard

    async def _say(text):
        try:
            await msg.reply_text(text)
        except TelegramError:
            pass

    if card.get('peer') not in (None, gid):
        return
    if not card.get('arranged') or card.get('voided'):
        if card.get('voided'):
            await _say(messages.ALREADY_VOIDED)
        return
    if _is_completed(card):
        await _say(messages.ALREADY_COMPLETED)
        return
    if _is_withdrawn_state(card):
        await _say(messages.ALREADY_WITHDRAWN)
        return
    if (card.get('data') or {}).get('pending_withdraw') or card.get('pending_withdraw') \
            or await _card_withdraw_pending(db, bid, a_gid, pair['id'], original_id):
        await _say(messages.WITHDRAW_BLOCKS_BILLING)
        return
    receipt = _key(bid, 'bautobill', gid, msg.message_id)
    prev_receipt = await _read(db, receipt)
    if (isinstance(prev_receipt, dict) and prev_receipt.get('state') != 'notice_failed') \
            or await _read(db, _key(bid, 'brelay', gid, msg.message_id)):
        return
    group = await billing_group(db, a_gid)
    if not group or not group.is_active:
        await _say(messages.BILLING_CLOSED)
        return
    name = str((card.get('data') or {}).get('姓名') or '').strip() or '卡片'
    existing_tx_id = (prev_receipt.get('transaction')
                      if isinstance(prev_receipt, dict) and prev_receipt.get('state') == 'notice_failed'
                      else None)
    trans = None
    if not existing_tx_id:
        rate = group.exchange_rate
        if group.real_time_rate:
            live = await ExchangeService.get_okex_usdt_price()
            if live is None:
                await _say(messages.RATE_UNAVAILABLE)
                return
            rate = Decimal(str(live))
        # Claim this message first so redelivery can never bill twice.
        await _write(db, receipt, {'id': pair['id'], 'card': original_id, 'amount': str(amount), 'state': 'pending'})
        await db.commit()
        try:
            # Strict dual-group privacy: NEVER store or expose peer operator name/username/ID/group note.
            trans = await BillingService.create_transaction(
                db=db, group_id=a_gid,
                user_id=0, username=None, first_name='系统',
                operator_id=0, operator_username=None, operator_first_name='系统',
                transaction_type='deposit', amount=amount, currency='CNY',
                exchange_rate=rate, fee_rate=group.fee_rate,
                note=f'排卡入账 {name}', message_id=None, is_correction=False)
        except Exception:
            logger.exception('Auto +amount ledger failed')
            trans = None
        if trans is None:
            await _write(db, receipt, None)
            await db.commit()
            await _say(messages.DEPOSIT_FAILED)
            return
        card = await _read(db, card_key) or card
        card['billed_tx_id'] = trans.id
        card['billed_amount'] = str(amount)
        await _write(db, card_key, card)
        await _write(db, receipt, {'id': pair['id'], 'card': original_id, 'amount': str(amount),
                                   'state': 'billed', 'transaction': trans.id})
        await db.commit()
        try:
            body = await current_bill(db, group, bid)
            sent = None
            while body:
                end = min(3800, len(body))
                if len(body) > end:
                    split = body.rfind('\n', 0, end)
                    if split > 0:
                        end = split
                chunk, body = body[:end], body[end:].lstrip('\n')
                if not body:
                    piece = await context.bot.send_message(chat_id=a_gid, text=chunk, reply_markup=bill_keyboard())
                else:
                    piece = await context.bot.send_message(chat_id=a_gid, text=chunk)
                if sent is None:
                    sent = piece
            if sent is not None and getattr(sent, 'message_id', None):
                await BillingService.bind_reply(db, trans, sent.message_id)
            if group.pin_enabled and sent is not None:
                try:
                    await context.bot.pin_chat_message(chat_id=a_gid, message_id=sent.message_id,
                                                       disable_notification=True)
                except Exception:
                    pass
        except Exception:
            logger.exception('Auto +amount bill notice failed')
    else:
        # Retry after earlier check-account notice failure: NEVER double-bill!
        try:
            amount = Decimal(str(card.get('billed_amount') or amount))
        except Exception:
            pass

    # Mark the receipt done only after the reconciliation notice is sent.
    notice = card.get('notice') or original_id
    amt_str = _fmt_plus_amount(amount)
    fallback = _card_ident_line(card.get("data") or {}) if not notice else None
    check_text = check_notice(amt_str, fallback)
    try:
        await context.bot.send_message(
            chat_id=a_gid,
            text=check_text,
            parse_mode=HTML,
            reply_to_message_id=notice, allow_sending_without_reply=True)
    except Exception:
        logger.warning('Check-account notice send failed; keeping receipt for idempotent retry')
        await _write(db, receipt, {'id': pair['id'], 'card': original_id, 'amount': str(amount),
                                   'state': 'notice_failed', 'transaction': existing_tx_id or (trans.id if trans else None)})
        await db.commit()
        await _say(messages.CHECK_FAILED)
        return

    # +amount records ledger and sends 查账通知 only; card stays online until manual 入金完成.
    await _write(db, receipt, {'id': pair['id'], 'card': original_id, 'amount': str(amount),
                               'state': 'done', 'transaction': existing_tx_id or (trans.id if trans else None)})
    await db.commit()
    await _refresh_day_lists(context.bot, db, bid, a_gid)
    await _say(messages.CHECK_SENT)
