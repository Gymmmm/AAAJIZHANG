"""Shared pair storage, permissions and Telegram callback helpers."""
import json
import logging
from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
from ..models import SystemConfig
from .card_state import STATUS_VOIDED, is_withdrawn as _is_withdrawn_state
from .card_ux import CARD_STATUS_TOASTS as _CARD_STATUS_TOASTS, HTML
from .operator import is_operator


# Preserve the logger used by existing alert filters and delivery monitoring.
logger = logging.getLogger('src.handlers.group_sync')
DUPLICATE_ACTIVE_TEXT = '该卡当前已在排卡中，请勿重复排卡'
IN_FLIGHT_TEXT = '正在处理中，请稍候'


async def _safe_answer_query(query, text=None, show_alert=False):
    """Answer a callback query safely, ignoring stale/expired query IDs."""
    if not query:
        return None
    try:
        if text is None:
            return await query.answer(show_alert=show_alert)
        return await query.answer(text, show_alert=show_alert)
    except BadRequest as exc:
        msg = str(exc).lower()
        if 'query is too old' in msg or 'query id is invalid' in msg or 'response timeout expired' in msg:
            logger.debug('Ignored stale callback query: %s', exc)
            return None
        raise
    except TelegramError as exc:
        msg = str(exc).lower()
        if 'query is too old' in msg or 'query id is invalid' in msg or 'response timeout expired' in msg:
            logger.debug('Ignored stale callback query: %s', exc)
            return None
        raise


PAIR_TTL = 600
CARD_PENDING_TTL = 1800  # 30 minutes; refreshed on every partial submission
CARD_PENDING_GRACE = 24 * 3600  # expired collections can still be continued within 24h


async def deprecated_callback_noop(update, context):
    """Friendly toast for legacy/retired inline buttons still sitting in chat history."""
    query = update.callback_query
    if query:
        await _safe_answer_query(query, '该按钮已失效，请重新打开菜单', show_alert=False)


def _key(bot, kind, *parts):
    return ':'.join(['group_sync', str(bot), kind, *map(str, parts)])


async def _read(db, key):
    row = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
    return json.loads(row.value) if row and row.value else None


async def _write(db, key, value):
    row = await db.scalar(select(SystemConfig).where(SystemConfig.key == key))
    if row is None:
        row = SystemConfig(key=key, value='', is_public=False)
        db.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    await db.flush()


def _group(update):
    return (update.effective_chat and update.effective_chat.type in ('group', 'supergroup')
            and update.effective_message and update.effective_user and not update.effective_user.is_bot)


async def _active_pair(db, bot, gid):
    pair = await _read(db, _key(bot, 'pair', gid))
    if not pair or not pair.get('enabled'):
        return None
    other = await _read(db, _key(bot, 'pair', pair['peer']))
    if not other or not other.get('enabled') or other['peer'] != gid or other['id'] != pair['id']:
        return None
    return pair


WITHDRAW_COMPLETE_BLOCKED_TOAST = '撤卡确认中，暂不可手动完结'
# ---------- Card archive (卡资料) and saved-identity quick select ----------

CARD_A_GROUP_ID = -4901575022  # A 群：发卡 / 排卡（表弟发财群）
CARD_B_GROUP_ID = -5126602361  # B 群：只接收备注，发「排卡」提示「仅限 A 群操作」
A_GROUP_ONLY_TEXT = '当前群不支持此操作'


def _is_b_group(gid) -> bool:
    """Card issuance is blocked in the B group. The A group (and other groups) may issue."""
    return gid == CARD_B_GROUP_ID


# ---------- 私信卡资料（仅限管理员，与 A 群共用同一份档案） ----------

ADMIN_ONLY_TEXT = '仅限管理员操作'
PRIVATE_ARRANGE_TEXT = '请在排卡群操作'


def _is_private(update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == 'private' and update.effective_user and not update.effective_user.is_bot)


async def _edit_query_text(query, text, markup):
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
    except TelegramError:
        pass


def _input_cancel_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton('❌ 取消', callback_data='yamcardinputcancel')]])


async def _callback_guard(update, context, db, issuance=True):
    """Common checks for card callbacks. Returns (gid, bid, uid) or None after answering."""
    query = update.callback_query
    if not _group(update):
        await _safe_answer_query(query, '仅限群内操作', show_alert=True)
        return None
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    if issuance and _is_b_group(gid):
        await _safe_answer_query(query, A_GROUP_ONLY_TEXT, show_alert=True)
        return None
    if not await is_operator(uid, gid, db):
        await _safe_answer_query(query, '仅限授权操作人', show_alert=True)
        return None
    return gid, bid, uid


def _cb_index(query):
    try:
        return int(query.data.split(':')[1])
    except (ValueError, IndexError, AttributeError):
        return None


def _is_withdrawn(card) -> bool:
    return _is_withdrawn_state(card)


async def card_voided_noop(update, context):
    query = update.callback_query
    if query:
        await _safe_answer_query(query, _CARD_STATUS_TOASTS[STATUS_VOIDED])
