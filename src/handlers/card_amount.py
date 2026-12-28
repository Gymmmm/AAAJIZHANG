"""Amount edit sessions and updates to saved card limits."""
import json
import time
from contextlib import asynccontextmanager
from sqlalchemy import select
from telegram import ForceReply
from telegram.error import TelegramError
from ..models import SystemConfig, get_db
from .card_archive import _archive_key, _load_archive
from .card_common import (
    CARD_PENDING_TTL,
    _active_pair,
    _callback_guard,
    _key,
    _read,
    _safe_answer_query,
    _write,
)
from .card_face import _card_keyboard, _set_markup_by_id
from .card_fields import _identity_id, _parse_amount
from .card_ux import HTML, h as _h


def _amt_edit_key(bid, gid, uid):
    return _key(bid, 'card_amt_edit', gid, uid)


async def _clear_amount_edits(db, bid, gid, original_id):
    prefix = _key(bid, 'card_amt_edit', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for row in rows:
        try:
            value = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(value, dict) and value.get('original') == original_id:
            row.value = json.dumps(None)
    await db.flush()


async def _update_archive_amount(db, bid, gid, data):
    try:
        items = await _load_archive(db, bid, gid)
        ident = _identity_id(data)
        changed = False
        for item in items:
            if ident and _identity_id(item) == ident:
                item['金额'] = data.get('金额', '')
                changed = True
        if changed:
            await _write(db, _archive_key(bid, gid), items[:200])
    except Exception:
        pass


async def _edit_notice_full(bot, chat_id, message_id, text, markup, media=None, parse_mode=None):
    """Edit caption/text and keyboard of a card notice, media or text."""
    extra = {'parse_mode': parse_mode} if parse_mode else {}
    if media:
        try:
            return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
                                                  caption=text, reply_markup=markup, **extra)
        except TelegramError as exc:
            if 'not modified' in str(exc).lower():
                return None
    try:
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                                           text=text, reply_markup=markup, **extra)
    except TelegramError:
        if not media:
            try:
                return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
                                                      caption=text, reply_markup=markup)
            except TelegramError:
                pass
    return None


async def _apply_amount_edit(db, context, msg, bid, gid, uid, edit_key, edit):
    """Apply a new amount to an existing unarranged card."""
    text = (getattr(msg, 'text', None) or getattr(msg, 'caption', None) or '')
    amount = _parse_amount(text)
    if not amount:
        return False
    card_key = _key(bid, 'card', gid, edit['original'])
    card = await _read(db, card_key)
    if not isinstance(card, dict) or card.get('arranged') or card.get('record_only') or card.get('cancelled'):
        await _write(db, edit_key, None)
        await db.commit()
        await msg.reply_text('<b>额度未修改</b>\n该卡片排卡中、已录入或不存在。', parse_mode=HTML)
        return True
    data = dict(card.get('data') or {})
    data['金额'] = amount
    card['data'] = data
    await _write(db, card_key, card)
    await _update_archive_amount(db, bid, gid, data)
    await _write(db, edit_key, None)
    await db.commit()
    await _set_markup_by_id(
        context.bot, gid, card['notice'],
        _card_keyboard(card['id'], edit['original'], arranged=False, data=data))
    await msg.reply_text(f'<b>已更新额度</b>\n{_h(amount)}', parse_mode=HTML)
    return True


async def edit_card_amount(update, context):
    """💰 额度 button: start editing the amount of an unarranged card."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        try:
            _, pair_id, original_id = query.data.split(':')
            original_id = int(original_id)
        except (ValueError, AttributeError):
            return await _safe_answer_query(query, '卡片无效', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, '排卡中，不能修改额度', show_alert=True)
        if card.get('record_only'):
            return await _safe_answer_query(query, '已录入，不能修改额度', show_alert=True)
        if card.get('voided'):
            return await _safe_answer_query(query, '该卡已作废', show_alert=True)
        if card.get('cancelled'):
            return await _safe_answer_query(query, '已取消排卡', show_alert=True)
        await _write(db, _amt_edit_key(bid, gid, uid), {
            'pair': pair_id, 'original': original_id, 'notice': card['notice'],
            'expires': time.time() + CARD_PENDING_TTL})
        await db.commit()
        current = (card.get('data') or {}).get('金额') or '—'
    try:
        await context.bot.send_message(
            chat_id=gid, text=f'<b>修改额度</b>\n\n请回复本条消息，发送新的额度（当前：{_h(current)}）。\n30 分钟内有效。', parse_mode=HTML,
            reply_to_message_id=card['notice'], allow_sending_without_reply=True,
            reply_markup=ForceReply(selective=True))
    except Exception:
        pass
    await _safe_answer_query(query)
