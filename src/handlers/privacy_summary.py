"""Opt-in, same-chat privacy summaries. Never extracts or relays sensitive values."""
import os
import re
from contextlib import asynccontextmanager

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from .group_sync import _key, _read, _write, _group
from ..models import get_db
from .operator import is_operator


_LABELS = (
    ('姓名', r'(?:姓名|名字)\s*[:： ]'),
    ('银行资料', r'(?:银行卡号|卡号|开户行|银行)\s*[:： ]?'),
    ('身份资料', r'(?:身份证号|身份证|证件号)\s*[:： ]?'),
)


def enabled(chat_id):
    """Explicit server configuration; disabled when no group IDs are configured."""
    return str(chat_id) in {
        x.strip() for x in os.getenv('YAM_PRIVACY_SUMMARY_CHAT_IDS', '').split(',')
        if x.strip()
    }


def hidden_summary(text):
    """Display only field-presence markers. Never echo values, notes or media."""
    text = text or ''
    # Require a recognizable sensitive label, not a name or ordinary bank discussion.
    if not re.search(r'(?:银行卡号|卡号|身份证号|证件号)\s*[:： ]?\s*[^\s]', text):
        return None
    present = [label for label, pattern in _LABELS if re.search(pattern, text)]
    return '\n'.join(['🔒 敏感资料摘要', *[f'{label}：已隐藏' for label in present],
                      '仅供原群授权人员人工核阅。'])


def _keyboard(message_id, reviewed=False):
    return InlineKeyboardMarkup([[InlineKeyboardButton(
        '✅ 已核阅' if reviewed else '待核阅', callback_data=f'yamprivacy:{message_id}')]])


async def summarize(update, context):
    if not _group(update):
        return
    msg, gid, bid = update.effective_message, update.effective_chat.id, context.bot.id
    if not enabled(gid):
        return
    edited = update.edited_message is not None
    summary = hidden_summary(msg.text or msg.caption)
    if not summary and not edited:
        return
    key = _key(bid, 'privacy_summary', gid, msg.message_id)
    async with asynccontextmanager(get_db)() as db:
        old = await _read(db, key)
        if old:
            if not edited or update.update_id <= old.get('update_id', -1):
                return
            try:
                await context.bot.edit_message_text(
                    chat_id=gid, message_id=old['notice'],
                    text=summary or '🔒 原消息已编辑，请人工核阅。',
                    reply_markup=_keyboard(msg.message_id))
            except TelegramError:
                return
            old.update(update_id=update.update_id, reviewed=False)
            await _write(db, key, old)
            await db.commit()
        elif summary:
            try:
                notice = await msg.reply_text(summary, reply_markup=_keyboard(msg.message_id))
            except TelegramError:
                return
            await _write(db, key, {'notice': notice.message_id,
                                   'update_id': update.update_id, 'reviewed': False})
            await db.commit()


async def mark_reviewed(update, context):
    query = update.callback_query
    if not query:
        return
    if not _group(update) or not enabled(update.effective_chat.id) or not query.message:
        return await query.answer('本群未启用或无法核实来源。', show_alert=True)
    gid, bid = update.effective_chat.id, context.bot.id
    if getattr(getattr(query.message, 'from_user', None), 'id', None) != bid:
        return await query.answer('无效的摘要消息。', show_alert=True)
    try:
        original = int(query.data.split(':', 1)[1])
    except (ValueError, IndexError, AttributeError):
        return await query.answer('无效的摘要消息。', show_alert=True)
    key = _key(bid, 'privacy_summary', gid, original)
    async with asynccontextmanager(get_db)() as db:
        row = await _read(db, key)
        if not row or row['notice'] != query.message.message_id:
            return await query.answer('摘要关联失效。', show_alert=True)
        if not await is_operator(update.effective_user.id, gid, db):
            return await query.answer('仅限授权人员核阅。', show_alert=True)
        if row['reviewed']:
            return await query.answer('已核阅。')
        try:
            await query.edit_message_reply_markup(reply_markup=_keyboard(original, True))
        except TelegramError:
            return await query.answer('状态未更新，请重试。', show_alert=True)
        row['reviewed'] = True
        await _write(db, key, row)
        await db.commit()
        await query.answer('已记录核阅，不代表业务批准。')
