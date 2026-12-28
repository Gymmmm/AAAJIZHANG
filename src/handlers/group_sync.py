"""Explicit, opt-in cross-group message/reply linking. No message deletion or ledger writes."""
import asyncio
import html
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from sqlalchemy import select
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, TelegramError
from ..models import SystemConfig, get_db
from .operator import require_manager, is_operator, is_bot_admin
from .card_ux import (
    HTML,
    STATUS_ARRANGED,
    STATUS_DISPATCHED,
    STATUS_WITHDRAW_PENDING,
    STATUS_WITHDRAWN,
    STATUS_COMPLETED,
    STATUS_VOIDED,
    WITHDRAWN_REMARK,
    COMPLETED_REMARK,
    VOIDED_REMARK,
    EXPIRED_CUT_TOAST as _EXPIRED_CUT_TOAST,
    card_expired_button_label as _card_expired_button_label,
    ARRANGING_LABEL,
    PRIORITY_SUFFIX,
    ARRANGE_NOTICE_TEXT,
    STATE_CHANGED_TOAST,
    WITHDRAW_SENT_TEXT,
    WITHDRAW_SENT_HTML,
    WITHDRAW_NOTICE_HTML,
    h as _h,
    short_bank_name as _short_bank_name,
    card_ident_line as _card_ident_line,
    compact_amount as _compact_amount,
    is_withdrawn as _is_withdrawn_state,
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_received as _is_received,
    is_closed as _is_closed,
    card_status as _card_status,
    status_badge as _status_badge,
    status_title as _status_title,
    archive_status_dot as _archive_status_dot,
    card_status_button_label as _card_status_button_label,
    card_status_button_row as _card_status_button_row,
    card_status_toast as _card_status_toast,
    CARD_STATUS_TOASTS as _CARD_STATUS_TOASTS,
    CARD_STATUS_TOAST_FALLBACK as _CARD_STATUS_TOAST_FALLBACK,
    withdraw_notice_html as _withdraw_notice_html,
    withdraw_sent_html as _withdraw_sent_html,
    withdraw_done_html as _withdraw_done_html,
)

logger = logging.getLogger(__name__)

DUPLICATE_ACTIVE_TEXT = '该卡当前已在排卡中，请勿重复排卡'
IN_FLIGHT_TEXT = '正在处理中，请稍候'
_ARRANGING_INFLIGHT = set()   # (gid, original_id) of draft cards being confirmed
_REARRANGE_INFLIGHT = set()   # (gid, name|bank) of cards being re-arranged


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
WITHDRAW_REMIND_INTERVAL = 120  # 1st auto reminder at +2m (120s), 2nd at +5m total (+180s)
WITHDRAW_AUTO_REMIND_MAX = 2    # Stop auto reminders after 2; manual [🔔 再催一次] remains available
_REMINDER_TASKS = {}  # (bot_id, pause_ident) -> asyncio.Task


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


async def manage_sync(update, context):
    if not _group(update) or not await require_manager(update, context):
        return
    msg, gid, bid = update.effective_message, update.effective_chat.id, context.bot.id
    command = msg.text.strip()
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pair', gid)
        pair = await _read(db, key)
        if command == '绑定群组':
            if pair:
                return await msg.reply_text('本群已绑定，请先解除现有绑定。')
            code = secrets.token_hex(6).upper()
            await _write(db, _key(bid, 'invite', code), {'group': gid, 'expires': time.time() + PAIR_TTL})
            await db.commit()
            return await msg.reply_text(f'绑定码：{code}（10分钟有效）\n请让另一个群的管理员在该群发送「绑定群组 {code}」。')
        if command.startswith('绑定群组 '):
            code = command.split(maxsplit=1)[1].strip().upper()
            if len(code) != 12 or any(c not in '0123456789ABCDEF' for c in code):
                return await msg.reply_text('绑定码无效。')
            invkey = _key(bid, 'invite', code)
            invite = await _read(db, invkey)
            if not invite or invite['expires'] < time.time() or invite['group'] == gid:
                return await msg.reply_text('绑定码无效、过期或来自本群。')
            peer = invite['group']
            peerkey = _key(bid, 'pair', peer)
            if pair or await _read(db, peerkey):
                return await msg.reply_text('任一群已绑定其他群；本次未绑定。')
            try:
                member = await context.bot.get_chat_member(peer, bid)
                if member.status in ('left', 'kicked'):
                    return await msg.reply_text('机器人不在对方群内，无法绑定。')
            except TelegramError:
                return await msg.reply_text('无法核实对方群状态，未绑定。')
            ident = secrets.token_hex(12)
            await _write(db, key, {'id': ident, 'peer': peer, 'enabled': True})
            await _write(db, peerkey, {'id': ident, 'peer': gid, 'enabled': True})
            await _write(db, invkey, None)
            await db.commit()
            await msg.reply_text('✅ 群组已绑定，排卡功能已就绪。')
            try:
                await context.bot.send_message(peer, '✅ 群组绑定成功。')
            except TelegramError:
                pass
            return
        if command == '同步状态':
            if not pair:
                return await msg.reply_text('本群尚未绑定。')
            active = await _active_pair(db, bid, gid)
            return await msg.reply_text('本群状态：' + ('开启' if pair['enabled'] else '关闭') + '\n排卡通道：' + ('运行中' if active else '暂停'))
        if not pair:
            return await msg.reply_text('本群尚未绑定。')
        if command == '解绑同步':
            otherkey = _key(bid, 'pair', pair['peer'])
            other = await _read(db, otherkey)
            if other and other['id'] == pair['id'] and other['peer'] == gid:
                await _write(db, otherkey, None)
            await _write(db, key, None)
            await db.commit()
            return await msg.reply_text('✅ 已解除绑定，历史消息及账单保留。')
        pair['enabled'] = command == '开启同步'
        await _write(db, key, pair)
        await db.commit()
        await msg.reply_text('✅ 本群状态已' + ('开启' if pair['enabled'] else '关闭') + '，记账状态不变。')


# Legacy sync_message and sync_card_reply permanently retired for strict isolation.


WITHDRAW_SEND_FAILED_TEXT = '撤卡通知发送失败，已保留原状态，请稍后重试'
WITHDRAW_NUDGE_COOLDOWN = 60  # seconds between manual [🔔 再次提醒] nudges per card
WITHDRAW_FOLLOWED_TEXT = '<b>拉停跟进中</b>\n\n<blockquote>等待确认已拉停</blockquote>'
WITHDRAW_COMPLETE_BLOCKED_TOAST = '撤卡确认中，暂不可手动完结'


def _withdraw_stage_keyboard(ident, dispatched=False, followed_up=False):
    """Button on a pending withdrawal/pause notice.

    arranged:   [✅ 确认撤卡]                 (one step, yampause)
    dispatched: [🟡 确认跟进]                 (stage 1, yamfollow)
                [🔴 已拉停，确认撤卡]         (stage 2, yampause)
    """
    if dispatched and not followed_up:
        return InlineKeyboardMarkup([[InlineKeyboardButton('🟡 确认跟进', callback_data='yamfollow:' + ident)]])
    if dispatched:
        return InlineKeyboardMarkup([[InlineKeyboardButton('🔴 已拉停，确认撤卡', callback_data='yampause:' + ident)]])
    return InlineKeyboardMarkup([[InlineKeyboardButton('✅ 确认撤卡', callback_data='yampause:' + ident)]])


def _withdraw_a_receipt_keyboard(pair_id, original_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('🔔 再次提醒', callback_data=f'yamdayremind:{pair_id}:{original_id}')
    ]])


def _withdraw_retry_keyboard(pair_id, original_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('🔄 重试撤卡', callback_data=f'yamwdretry:{pair_id}:{original_id}'),
        InlineKeyboardButton('‹ 返回', callback_data=f'yamdaypanel:{pair_id}:{original_id}'),
    ]])


async def _set_card_pending_withdraw(db, bot, bid, gid, original_id, pending: bool):
    """Flag the card record and refresh only the bottom buttons of the A card and B copies."""
    key = _key(bid, 'card', gid, original_id)
    card = await _read(db, key)
    if not isinstance(card, dict):
        return
    data = dict(card.get('data') or {})
    if pending:
        data['pending_withdraw'] = True
        card['pending_withdraw'] = True
    else:
        data.pop('pending_withdraw', None)
        card.pop('pending_withdraw', None)
    card['data'] = data
    await _write(db, key, card)
    await db.commit()
    pair_id = card.get('id')
    b_gid = card.get('peer')
    w = _is_withdrawn_state(card)
    c = _is_completed(card)
    d = _is_dispatched(card)
    pw = bool(pending and not w and not c)
    if card.get('notice') and pair_id:
        await _set_markup_by_id(
            bot, gid, card['notice'],
            _card_keyboard(pair_id, original_id, arranged=bool(card.get('arranged')),
                           data=data, withdrawn=w, completed=c, dispatched=d,
                           expired=bool(card.get('expired_cut'))))
    if b_gid and pair_id:
        markup = _b_note_keyboard(pair_id, original_id, data, withdrawn=w, completed=c, dispatched=d,
                                  pending_withdraw=pw, expired=bool(card.get('expired_cut')))
        for mid in _b_note_ids(card):
            await _set_markup_by_id(bot, b_gid, mid, markup)


async def _edit_withdraw_notice(bot, chat_id, message_id, text, markup, query=None):
    """Edit a withdrawal notice in place (text + buttons). Never deletes it.

    The clicked notice is edited through the callback query when available; the
    buttons are then set explicitly so the notice always ends on the right state.
    """
    if not message_id:
        return
    try:
        if query is not None and hasattr(query, 'edit_message_text'):
            await query.edit_message_text(text, parse_mode=HTML, reply_markup=markup)
        else:
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                        parse_mode=HTML, reply_markup=markup)
    except TelegramError as exc:
        if 'not modified' not in str(exc).lower():
            logger.info('Withdraw notice text edit %s skipped (%s)', message_id, type(exc).__name__)
    await _set_markup_by_id(bot, chat_id, message_id, markup)


async def _send_pause(context, gid, original_id, expected_pair=None, source_notice=None):
    """Send only a stop notice, never copy the linked content."""
    bid = context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or (expected_pair is not None and expected_pair != pair['id']):
            return WITHDRAW_SEND_FAILED_TEXT, False
        mapped = await _read(db, _key(bid, 'msg', gid, original_id))
        if not mapped or mapped['id'] != pair['id'] or mapped['peer'] != pair['peer']:
            return WITHDRAW_SEND_FAILED_TEXT, False
        index = _key(bid, 'pause_source', pair['id'], gid, original_id)
        previous = await _read(db, index)
        if previous:
            old = await _read(db, _key(bid, 'pause', previous))
            if old:
                return ('已收到撤卡确认' if old['confirmed'] else '撤卡通知已发送，等待撤卡确认'), True
        card = await _read(db, _key(bid, 'card', gid, original_id))
        card_gid, card_oid = gid, original_id
        if not isinstance(card, dict):
            card = await _read(db, _key(bid, 'card', pair['peer'], mapped['message']))
            card_gid, card_oid = pair['peer'], mapped['message']
        dispatched = _is_dispatched(card) if isinstance(card, dict) else False
        summary = _card_summary_line(card) if isinstance(card, dict) else ''
        ident = secrets.token_hex(12)
        keyboard = _withdraw_stage_keyboard(ident, dispatched=dispatched)
        # Send first: on failure nothing is written, so the card keeps its original status.
        try:
            notice = await context.bot.send_message(
                chat_id=pair['peer'], text=_withdraw_notice_html(summary, dispatched=dispatched), parse_mode=HTML,
                reply_to_message_id=mapped['message'], allow_sending_without_reply=False,
                reply_markup=keyboard)
        except TelegramError:
            return WITHDRAW_SEND_FAILED_TEXT, False
        now = time.time()
        await _write(db, _key(bid, 'pause', ident), {
            'pair': pair['id'], 'pair_id': pair['id'], 'source': gid, 'original': original_id,
            'peer': pair['peer'], 'notice': notice.message_id, 'confirmed': False,
            'source_notice': source_notice,
            'b_chat_id': pair['peer'], 'b_msg_id': mapped['message'],
            'requested_at': now, 'last_reminded_at': now,
            'remind_count': 0, 'reminder_msg_ids': [],
            'dispatched': dispatched, 'card_summary': summary,
            'card_gid': card_gid, 'card_original': card_oid})
        await _write(db, index, ident)
        await db.commit()
        if isinstance(card, dict) and card.get('arranged'):
            try:
                await _set_card_pending_withdraw(db, context.bot, bid, card_gid, card_oid, True)
            except Exception as exc:
                logger.warning('Pending withdraw button refresh failed (%s): %s', type(exc).__name__, exc)
        _schedule_withdraw_reminder(context.bot, bid, ident)
        return '🛑 撤卡通知已发送，等待确认；原消息未删除', True


def _cancel_withdraw_reminder(bid, ident):
    """Cancel an active B-group withdrawal reminder task, if any."""
    task = _REMINDER_TASKS.pop((bid, ident), None)
    if task and not task.done():
        task.cancel()


def stop_withdraw_reminders():
    """Cancel all active withdrawal reminder tasks (used on shutdown/test teardown)."""
    for task in list(_REMINDER_TASKS.values()):
        if task and not task.done():
            task.cancel()
    _REMINDER_TASKS.clear()


def _card_summary_line(card) -> str:
    data = (card or {}).get('data') or {}
    name = str(data.get('姓名') or '').strip()
    bank = _card_bank(data)
    masked = _mask_card(data.get('卡号') or '')
    return ' · '.join(p for p in (name, bank, masked) if p)


def _withdraw_in_business_window(req) -> bool:
    """Return False once a withdrawal request falls outside the current 19:00 UTC+7 day window."""
    req_ts = float((req or {}).get('requested_at') or 0)
    if not req_ts:
        return True
    win_start, _ = _business_window()
    return req_ts >= win_start.timestamp()


def _withdraw_next_delay(auto_count: int):
    """Auto reminder schedule: #1 at +2m (1x interval), #2 at +5m total (+1.5x interval), then stop."""
    if auto_count >= WITHDRAW_AUTO_REMIND_MAX:
        return None
    if auto_count <= 0:
        return float(WITHDRAW_REMIND_INTERVAL)
    return float(WITHDRAW_REMIND_INTERVAL) * 1.5


async def _send_one_withdraw_reminder(bot, bid, ident) -> bool:
    """Send one capped auto reminder for an unconfirmed withdrawal (NEVER deleting earlier ones).

    Stops after 2 auto reminders (+2m and +5m), on followed_up, on confirmed, or past 19:00 cutoff.
    """
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pause', ident)
        req = await _read(db, key)
        if not isinstance(req, dict) or req.get('confirmed') or req.get('followed_up'):
            return False
        if not _withdraw_in_business_window(req):
            return False
        auto_done = int(req.get('auto_remind_count') if req.get('auto_remind_count') is not None
                        else (req.get('remind_count') or 0))
        if auto_done >= WITHDRAW_AUTO_REMIND_MAX:
            return False
        pair = await _active_pair(db, bid, req.get('peer'))
        if not pair or pair.get('id') != req.get('pair'):
            return False
        card = await _read(db, _key(bid, 'card', req.get('source'), req.get('original')))
        dispatched = bool(req.get('dispatched') or _is_dispatched(card))
        summary = req.get('card_summary') or _card_summary_line(card)
        count = int(req.get('remind_count') or 0) + 1
        auto_next = auto_done + 1
        keyboard = _withdraw_stage_keyboard(ident, dispatched=dispatched, followed_up=False)
        reply_to = req.get('b_msg_id') or req.get('notice')
        notice_text = _withdraw_notice_html(summary, dispatched=dispatched, followed_up=False)
        try:
            sent = await bot.send_message(
                chat_id=req['peer'],
                text=notice_text,
                parse_mode=HTML,
                reply_to_message_id=reply_to,
                allow_sending_without_reply=True,
                reply_markup=keyboard,
            )
        except TelegramError:
            return auto_done < WITHDRAW_AUTO_REMIND_MAX
        req['remind_count'] = count
        req['auto_remind_count'] = auto_next
        req['last_reminded_at'] = time.time()
        req['dispatched'] = dispatched
        if summary:
            req['card_summary'] = summary
        msg_ids = list(req.get('reminder_msg_ids') or [])
        if sent is not None and getattr(sent, 'message_id', None):
            msg_ids.append(sent.message_id)
        req['reminder_msg_ids'] = msg_ids[-200:]
        await _write(db, key, req)
        await db.commit()
        return auto_next < WITHDRAW_AUTO_REMIND_MAX


def _schedule_withdraw_reminder(bot, bid, ident, delay=None, *, auto_count=0):
    """Run capped 2-stage auto reminders (+2m and +5m total), then stop."""
    if auto_count >= WITHDRAW_AUTO_REMIND_MAX:
        return None
    task_key = (bid, ident)
    existing = _REMINDER_TASKS.get(task_key)
    if existing and not existing.done():
        return existing
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def _runner():
        stage = max(0, int(auto_count))
        wait = _withdraw_next_delay(stage) if delay is None else max(0.0, float(delay))
        try:
            while wait is not None:
                if wait > 0:
                    await asyncio.sleep(wait)
                keep = await _send_one_withdraw_reminder(bot, bid, ident)
                if not keep:
                    break
                stage += 1
                wait = _withdraw_next_delay(stage)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning('Withdraw reminder loop error (%s): %s', ident, type(exc).__name__)
        finally:
            if _REMINDER_TASKS.get(task_key) is asyncio.current_task():
                _REMINDER_TASKS.pop(task_key, None)

    task = loop.create_task(_runner())
    _REMINDER_TASKS[task_key] = task
    return task


async def recover_withdraw_reminders(bot) -> int:
    """Reload unconfirmed, non-followed-up pending withdrawals within today's 19:00 window."""
    bid = getattr(bot, 'id', None)
    if not bid:
        return 0
    prefix = _key(bid, 'pause') + ':'
    recovered = 0
    now = time.time()
    async with asynccontextmanager(get_db)() as db:
        rows = (await db.scalars(select(SystemConfig).where(
            SystemConfig.key.startswith(prefix, autoescape=True)))).all()
        for row in rows:
            try:
                req = json.loads(row.value) if row.value else None
            except ValueError:
                continue
            if not isinstance(req, dict) or req.get('confirmed') or req.get('followed_up'):
                continue
            if not _withdraw_in_business_window(req):
                continue
            auto_done = int(req.get('auto_remind_count') if req.get('auto_remind_count') is not None
                            else (req.get('remind_count') or 0))
            next_gap = _withdraw_next_delay(auto_done)
            if next_gap is None:
                continue
            pair = await _active_pair(db, bid, req.get('peer'))
            if not pair or pair.get('id') != req.get('pair'):
                continue
            ident = row.key.rsplit(':', 1)[1]
            last = req.get('last_reminded_at') or req.get('requested_at') or 0
            elapsed = max(0.0, now - float(last)) if last else next_gap
            delay = max(0.0, next_gap - elapsed)
            _schedule_withdraw_reminder(bot, bid, ident, delay=delay, auto_count=auto_done)
            recovered += 1
    logger.info('Recovered %d pending withdrawal reminder(s)', recovered)
    return recovered


async def _send_pause_request(context, gid, original_id, expected_pair=None, source_notice=None,
                              pending_correction=False, correction_uid=None, notify_a=True):
    """Send the withdrawal confirmation notice to the peer group (deduplicated).

    Returns (status_text, sent, state) where state is 'sent', 'pending', 'confirmed' or 'failed'.
    """
    bid = context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or (expected_pair is not None and expected_pair != pair['id']):
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        mapped = await _read(db, _key(bid, 'msg', gid, original_id))
        if not mapped or mapped['id'] != pair['id'] or mapped['peer'] != pair['peer']:
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        index = _key(bid, 'pause_source', pair['id'], gid, original_id)
        previous = await _read(db, index)
        if previous:
            old_key = _key(bid, 'pause', previous)
            old = await _read(db, old_key)
            if old:
                if old.get('confirmed'):
                    return '该卡已确认撤卡', True, 'confirmed'
                if pending_correction and not old.get('pending_correction'):
                    old['pending_correction'] = True
                    if correction_uid:
                        old['correction_uid'] = correction_uid
                    await _write(db, old_key, old)
                    await db.commit()
                _schedule_withdraw_reminder(context.bot, bid, previous)
                return '撤卡通知已发送，等待确认撤卡', True, 'pending'
        card = await _read(db, _key(bid, 'card', gid, original_id))
        dispatched = _is_dispatched(card)
        summary = _card_summary_line(card)
        notice_html = _withdraw_notice_html(summary, dispatched=dispatched)
        ident = secrets.token_hex(12)
        keyboard = _withdraw_stage_keyboard(ident, dispatched=dispatched)
        # Send the notice FIRST; only a delivered notice commits 🛑 撤卡待确认.
        try:
            notice = await context.bot.send_message(
                chat_id=pair['peer'], text=notice_html, parse_mode=HTML,
                reply_to_message_id=mapped['message'], allow_sending_without_reply=False,
                reply_markup=keyboard)
        except TelegramError as exc:
            logger.warning('Withdrawal notice send failed (%s); card keeps its original status',
                           type(exc).__name__)
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        if notice is None or not getattr(notice, 'message_id', None):
            return WITHDRAW_SEND_FAILED_TEXT, False, 'failed'
        reply_to = card.get('notice') if isinstance(card, dict) and card.get('notice') else original_id
        now = time.time()
        await _write(db, _key(bid, 'pause', ident), {
            'pair': pair['id'], 'pair_id': pair['id'],
            'source': gid, 'original': original_id,
            'peer': pair['peer'], 'notice': notice.message_id, 'confirmed': False,
            'source_notice': source_notice,
            'a_chat_id': gid, 'a_msg_id': reply_to,
            'b_chat_id': pair['peer'], 'b_msg_id': mapped['message'],
            'requested_at': now, 'last_reminded_at': now,
            'remind_count': 0, 'reminder_msg_ids': [],
            'dispatched': dispatched,
            'card_summary': summary,
            'card_gid': gid, 'card_original': original_id,
            'pending_correction': bool(pending_correction),
            'correction_uid': correction_uid,
        })
        await _write(db, index, ident)
        await db.commit()
        if isinstance(card, dict) and card.get('arranged'):
            try:
                await _set_card_pending_withdraw(db, context.bot, bid, gid, original_id, True)
            except Exception as exc:
                logger.warning('Pending withdraw button refresh failed (%s): %s', type(exc).__name__, exc)
        if notify_a:
            # Tell the requesting side under its master card (card body untouched).
            a_receipt_html = _withdraw_sent_html(dispatched=dispatched)
            a_receipt_kb = _withdraw_a_receipt_keyboard(pair['id'], original_id)
            a_notice = None
            try:
                a_notice = await context.bot.send_message(
                    chat_id=gid, text=a_receipt_html, parse_mode=HTML,
                    reply_to_message_id=reply_to, allow_sending_without_reply=True,
                    reply_markup=a_receipt_kb)
            except TelegramError:
                try:
                    fallback_html = _withdraw_sent_html(
                        dispatched=dispatched,
                        fallback_ident=_card_ident_line((card or {}).get('data') or {}),
                    )
                    a_notice = await context.bot.send_message(
                        chat_id=gid, text=fallback_html, parse_mode=HTML,
                        reply_markup=a_receipt_kb)
                except TelegramError:
                    a_notice = None
            if a_notice is not None and getattr(a_notice, 'message_id', None):
                req = await _read(db, _key(bid, 'pause', ident))
                if isinstance(req, dict):
                    req['a_notice'] = a_notice.message_id
                    await _write(db, _key(bid, 'pause', ident), req)
                    await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
        _schedule_withdraw_reminder(context.bot, bid, ident)
        return WITHDRAW_SENT_TEXT, True, 'sent'


async def request_pause(update, context):
    if not _group(update):
        return
    gid = update.effective_chat.id
    if _is_b_group(gid):
        return await update.effective_message.reply_text(A_GROUP_ONLY_TEXT)
    msg = update.effective_message
    original = msg.reply_to_message
    if not original:
        return await msg.reply_text('请回复已关联的消息发送「撤卡」。')
    status, sent = await _send_pause(context, gid, original.message_id)
    if not sent:
        markup = None
        async with asynccontextmanager(get_db)() as db:
            pair = await _active_pair(db, context.bot.id, gid)
            card = await _read(db, _key(context.bot.id, 'card', gid, original.message_id))
        if pair and isinstance(card, dict) and card.get('arranged'):
            markup = _withdraw_retry_keyboard(pair['id'], original.message_id)
        return await msg.reply_text(status, reply_markup=markup)
    await msg.reply_text(status)


async def request_pause_button(update, context):
    """Stop button for an already linked message; no dispatch or ledger actions."""
    query = update.callback_query
    if not query:
        return
    if (not _group(update) or not query.message or not query.data
            or getattr(getattr(query.message, 'from_user', None), 'id', None) != context.bot.id):
        return await _safe_answer_query(query, '仅限本群成员操作', show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '关联无效', show_alert=True)
    gid = update.effective_chat.id
    try:
        member = await context.bot.get_chat_member(gid, update.effective_user.id)
    except TelegramError:
        return await _safe_answer_query(query, '无法核实成员身份', show_alert=True)
    if member.status not in ('member', 'administrator', 'creator') and not (
            member.status == 'restricted' and getattr(member, 'is_member', False)):
        return await _safe_answer_query(query, '仅限本群成员操作', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        card = await _read(db, _key(context.bot.id, 'card', gid, original_id))
    if (isinstance(card, dict) and card.get('arranged')
            and card.get('notice') == query.message.message_id):
        if card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'):
            return await _safe_answer_query(query, WITHDRAWN_REMARK, show_alert=True)
        await _set_query_markup(query, _withdraw_confirm_keyboard(pair_id, original_id))
        return await _safe_answer_query(query, '确认撤卡？')
    status, sent = await _send_pause(context, gid, original_id, expected_pair=pair_id,
                                     source_notice=query.message.message_id)
    await _safe_answer_query(query, status, show_alert=not sent)
    if sent:
        try:
            await _edit_query_card(query, status)
        except TelegramError:
            pass

async def _deliver_withdraw_feedback(bot, request, feedback, reply_to, *,
                                     fallback_text=None, parse_mode=HTML) -> bool:
    """Deliver the "🔴 已撤卡" receipt reliably.

    1) reply under the master card (allow_sending_without_reply=True);
    2) if that fails for ANY Telegram error (reply target deleted/invalid, etc.),
       send fallback_text (with card ident) without reply_to_message_id;
    3) if a new message is refused, fall back to editing the original receipt notice.
    """
    chat_id = request['source']
    plain_text = fallback_text or feedback
    extra = {'parse_mode': parse_mode} if parse_mode else {}
    if reply_to:
        try:
            await bot.send_message(
                chat_id=chat_id, text=feedback,
                reply_to_message_id=reply_to, allow_sending_without_reply=True, **extra)
            return True
        except TelegramError as exc:
            logger.warning('Withdraw receipt reply failed (%s: %s); retrying without reply',
                           type(exc).__name__, exc)
    try:
        await bot.send_message(chat_id=chat_id, text=plain_text, **extra)
        return True
    except TelegramError as exc:
        logger.warning('Withdraw receipt plain send failed (%s: %s)', type(exc).__name__, exc)
    a_notice = request.get('a_notice')
    if a_notice:
        try:
            await bot.edit_message_text(chat_id=chat_id, message_id=a_notice, text=plain_text, **extra)
            return True
        except TelegramError as exc:
            if 'not modified' in str(exc).lower():
                return True
            logger.warning('Withdraw receipt edit of notice %s failed (%s: %s)',
                           a_notice, type(exc).__name__, exc)
    return False


async def follow_pause(update, context):
    """[🟡 已跟进，请稍等] on a dispatched withdrawal notice: record progress, move the SAME
    notice to stage 2 [🔴 已拉住，确认撤卡], and tell the requesting side briefly."""
    query = update.callback_query
    if not query:
        return
    if not _group(update) or not query.message or not query.data:
        return await _safe_answer_query(query, '仅限对应群成员确认', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    ident = query.data.removeprefix('yamfollow:')
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pause', ident)
        request = await _read(db, key)
        pair = await _active_pair(db, bid, gid)
        valid_msgs = {request.get('notice')} | set(request.get('reminder_msg_ids') or []) if isinstance(request, dict) else set()
        if (not request or not pair or request['peer'] != gid
                or query.message.message_id not in valid_msgs
                or request['pair'] != pair['id'] or request['source'] != pair['peer']):
            return await _safe_answer_query(query, '撤卡通知已失效或不属于本群', show_alert=True)
        if request.get('confirmed'):
            _cancel_withdraw_reminder(bid, ident)
            await _set_query_markup(query, InlineKeyboardMarkup(
                [[InlineKeyboardButton(WITHDRAWN_REMARK, callback_data='yamcarddown')]]))
            return await _safe_answer_query(query, '已撤卡')
        try:
            member = await context.bot.get_chat_member(gid, uid)
        except TelegramError:
            return await _safe_answer_query(query, '无法核实成员身份，未记录', show_alert=True)
        if member.status not in ('member', 'administrator', 'creator') and not (
                member.status == 'restricted' and getattr(member, 'is_member', False)):
            return await _safe_answer_query(query, '仅限本群成员确认', show_alert=True)
        card = await _read(db, _key(bid, 'card', request['source'], request['original']))
        dispatched = bool(request.get('dispatched') or _is_dispatched(card))
        summary = request.get('card_summary') or _card_summary_line(card)
        already = bool(request.get('followed_up'))
        _cancel_withdraw_reminder(bid, ident)
        if not already:
            request['followed_up'] = True
            request['followed_up_at'] = time.time()
            request['followed_up_by'] = uid
            request['dispatched'] = dispatched
            await _write(db, key, request)
            await db.commit()
        stage2 = _withdraw_stage_keyboard(ident, dispatched=True, followed_up=True)
        stage2_text = _withdraw_notice_html(summary, dispatched=True, followed_up=True)
        targets = [request.get('notice')] + [m for m in (request.get('reminder_msg_ids') or [])
                                             if m != request.get('notice')]
        for mid in targets:
            clicked = query if mid == query.message.message_id else None
            await _edit_withdraw_notice(context.bot, gid, mid, stage2_text, stage2, query=clicked)
        await _safe_answer_query(query, '已确认跟进，拉停后请确认撤卡' if not already else '已确认跟进')
        if not already:
            src_card = card if isinstance(card, dict) else {}
            reply_to = src_card.get('notice') or request.get('a_msg_id') or request['original']
            a_follow_html = _withdraw_sent_html(dispatched=True, followed_up=True)
            a_follow_kb = _withdraw_a_receipt_keyboard(request['pair'], request['original'])
            edited_a = False
            if request.get('a_notice'):
                try:
                    await context.bot.edit_message_text(
                        chat_id=request['source'], message_id=request['a_notice'],
                        text=a_follow_html, parse_mode=HTML, reply_markup=a_follow_kb)
                    edited_a = True
                except TelegramError as exc:
                    if 'not modified' in str(exc).lower():
                        edited_a = True
            if not edited_a:
                try:
                    sent_a = await context.bot.send_message(
                        chat_id=request['source'], text=a_follow_html, parse_mode=HTML,
                        reply_to_message_id=reply_to, allow_sending_without_reply=True,
                        reply_markup=a_follow_kb)
                    if sent_a is not None and getattr(sent_a, 'message_id', None):
                        request['a_notice'] = sent_a.message_id
                        await _write(db, key, request)
                        await db.commit()
                except TelegramError:
                    try:
                        fallback_a = _withdraw_sent_html(
                            dispatched=True, followed_up=True,
                            fallback_ident=_card_ident_line(src_card.get('data') or {}),
                        )
                        await context.bot.send_message(
                            chat_id=request['source'], text=fallback_a, parse_mode=HTML,
                            reply_markup=a_follow_kb)
                    except TelegramError as exc:
                        logger.warning('Follow-up progress notice failed (%s)', type(exc).__name__)
        try:
            await _refresh_day_lists(context.bot, db, bid, request['source'])
        except Exception as exc:
            logger.warning('当日排卡 refresh after follow-up failed (%s): %s', type(exc).__name__, exc)


async def confirm_pause(update, context):
    """Report a human's explicit stop confirmation back to the requesting group."""
    query = update.callback_query
    if not query:
        return
    if not _group(update) or not query.message or not query.data:
        return await _safe_answer_query(query, '仅限对应群成员确认', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    ident = query.data.removeprefix('yampause:')
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pause', ident)
        request = await _read(db, key)
        pair = await _active_pair(db, bid, gid)
        valid_msgs = {request.get('notice')} | set(request.get('reminder_msg_ids') or []) if isinstance(request, dict) else set()
        if (not request or not pair or request['peer'] != gid
                or query.message.message_id not in valid_msgs
                or request['pair'] != pair['id'] or request['source'] != pair['peer']):
            return await _safe_answer_query(query, '撤卡通知已失效或不属于本群', show_alert=True)
        done_markup = InlineKeyboardMarkup([[InlineKeyboardButton(WITHDRAWN_REMARK, callback_data='yamcarddown')]])
        if request['confirmed']:
            _cancel_withdraw_reminder(bid, ident)
            await _set_query_markup(query, done_markup)
            return await _safe_answer_query(query, '已撤卡')
        try:
            member = await context.bot.get_chat_member(gid, uid)
        except TelegramError:
            return await _safe_answer_query(query, '无法核实成员身份，未确认', show_alert=True)
        if member.status not in ('member', 'administrator', 'creator') and not (
                member.status == 'restricted' and getattr(member, 'is_member', False)):
            return await _safe_answer_query(query, '仅限本群成员确认', show_alert=True)
        src_card = await _read(db, _key(bid, 'card', request['source'], request['original']))
        cdata = (src_card.get('data') or {}) if isinstance(src_card, dict) else {}
        feedback = _withdraw_done_html()
        fallback_feedback = _withdraw_done_html(fallback_ident=_card_ident_line(cdata))
        reply_to = (src_card.get('notice') if isinstance(src_card, dict) and src_card.get('notice')
                    else request['original'])
        if not await _deliver_withdraw_feedback(
            context.bot, request, feedback, reply_to,
            fallback_text=fallback_feedback, parse_mode=HTML,
        ):
            logger.error('Withdraw confirmation %s could not be delivered to A group %s', ident, request['source'])
            return await _safe_answer_query(query, '反馈未送达，请人工联系或重试', show_alert=True)
        _cancel_withdraw_reminder(bid, ident)
        now_ts = time.time()
        request['confirmed'] = True
        request['confirmed_by'] = uid
        request['confirmed_at'] = now_ts
        await _write(db, key, request)
        # Atomic save: persist withdrawal confirmation AND card withdrawn state in ONE commit.
        withdrawn_target = await _stage_card_withdrawn(db, bid, request, pair, now_ts)
        await db.commit()
        await _safe_answer_query(query, '已撤卡')
        # Both request and card state are committed atomically; now refresh UI copies safely.
        withdrawn_card = bool(withdrawn_target)
        if withdrawn_target:
            a_gid, b_gid, pair_id, orig_id, wcard = withdrawn_target
            try:
                await _refresh_all_card_buttons(context.bot, a_gid, b_gid, pair_id, orig_id, wcard)
            except Exception as exc:
                logger.warning('Withdraw card refresh failed (%s): %s', type(exc).__name__, exc)
        if not withdrawn_card and request.get('source_notice') and not isinstance(src_card, dict):
            try:
                await _edit_card_by_id(context.bot, request['source'], request['source_notice'], feedback)
            except Exception:
                pass
        # Clear the stale [🔔 再次提醒] button on the original requesting-side receipt if present.
        if request.get('a_notice'):
            await _set_markup_by_id(context.bot, request['source'], request['a_notice'], None)
        # Update ALL stored withdrawal notices in place to 🔴 已撤卡 (never deleted).
        done_text = _withdraw_done_html()
        for mid in valid_msgs:
            if mid:
                try:
                    clicked = query if mid == query.message.message_id else None
                    await _edit_withdraw_notice(context.bot, gid, mid, done_text, done_markup, query=clicked)
                except Exception as exc:
                    logger.warning('Withdraw reminder refresh %s failed (%s): %s',
                                   mid, type(exc).__name__, exc)
        try:
            await _refresh_day_lists(context.bot, db, bid, request['source'])
        except Exception as exc:
            logger.warning('当日排卡 refresh after withdraw failed (%s): %s', type(exc).__name__, exc)


# ---------- Card issuance: 发「排卡」开始收录 ----------

_FIELD_SEP = r'(?:\s*[:：]\s*|[^\S\n]+)'
_CARD_FIELDS = (
    ('姓名', r'(?:姓名|名字)' + _FIELD_SEP + r'(.+?)(?=\n|$)'),
    ('银行', r'(?<!开户)银行' + _FIELD_SEP + r'(.+?)(?=\n|$)'),
    ('卡号', r'(?:卡号|银行卡号)' + _FIELD_SEP + r'(.+?)(?=\n|$)'),
    ('开户行', r'开户行' + _FIELD_SEP + r'(.+?)(?=\n|$)'),
)


def _mask_card(num: str) -> str:
    digits = re.sub(r'\D', '', num or '')
    if len(digits) >= 4:
        return '****' + digits[-4:]
    return '****'


def _parse_card(text: str):
    text = text or ''
    if not re.search(r'(?:卡号|银行卡号)' + _FIELD_SEP + r'\S', text):
        return None
    data = {}
    for label, pat in _CARD_FIELDS:
        m = re.search(pat, text)
        data[label] = m.group(1).strip() if m else ''
    if not data.get('姓名') and not data.get('卡号'):
        return None
    return data


def _parse_card_fields(text: str) -> dict:
    """Parse whichever labelled card fields are present (incremental collection)."""
    data = {}
    for label, pat in _CARD_FIELDS:
        m = re.search(pat, text or '')
        if m and m.group(1).strip():
            data[label] = m.group(1).strip()
    return data


def _has_card_info(data: dict) -> bool:
    """Same criterion as _parse_card: a 卡号/银行卡号 value is required."""
    data = data or {}
    return bool(data.get('卡号')) and bool(data.get('姓名') or data.get('卡号'))


_AMOUNT_SUFFIX = r'(?:\s*(?:[万萬wWkK]\s*)?(?:元|块|圆)?\s*(?:以内|内|左右|上下)?)'
_AMOUNT_NUM = r'(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?'
_RANGE_SEP = r'\s*[-~～—–]\s*'
# single amount (10万内) or range (2-3万 / 2~3 / 2～3万)
_AMOUNT_VALUE = (r'[¥￥]?\s*' + _AMOUNT_NUM + r'(?:' + _RANGE_SEP + _AMOUNT_NUM + r')?' + _AMOUNT_SUFFIX)
# 「金额」/「额度」/「备注」 label, colon optional, spaces optional: 金额 10万内 / 额度：10万 / 金额10万
_LABELED_AMOUNT = re.compile(r'(?:金额|额度|备注)\s*[:：=]?\s*(' + _AMOUNT_VALUE + r')(?![\d.])')
_LINE_AMOUNT = re.compile(r'^\s*(' + _AMOUNT_VALUE + r')\s*[。.!！]?\s*$')
_CARD_LABEL = re.compile(r'(?:卡号|银行卡号|身份证号|身份证|证件号|手机号|手机|电话|联系方式)\s*[:：]?')
_RANGE_PARTS = re.compile(
    r'^(\d+(?:\.\d+)?)\s*([万萬wWkK])?\s*[-~～—–]\s*(\d+(?:\.\d+)?)\s*'
    r'([万萬wWkK])?\s*(元|块|圆)?\s*(以内|内|左右|上下)?$'
)
_SINGLE_PARTS = re.compile(r'^(\d+(?:\.\d+)?)\s*([万萬wWkK])?\s*(元|块|圆)?\s*(以内|内|左右|上下)?$')


def _digits(text) -> str:
    return re.sub(r'\D', '', str(text or ''))


def _looks_like_card_number(text) -> bool:
    """A bare 16–19 digit number is a bank card number, never an amount."""
    s = str(text or '').strip()
    return bool(re.fullmatch(r'[\d\s]+', s)) and 16 <= len(_digits(s)) <= 19


def _is_identifier_number(value: str) -> bool:
    """Bare long digit strings are card / ID / phone numbers, not amounts."""
    s = str(value or '').strip()
    if re.search(r'[万萬wWkK元块圆内左右上下.]', s) or ',' in s or '，' in s:
        return False
    digits = _digits(s)
    if len(digits) >= 16:  # bank card (16–19) or longer
        return True
    if re.fullmatch(r'\d{17}[\dXx]', s):
        return True  # ID card
    if len(digits) == 11 and digits.startswith('1'):
        return True  # mainland mobile phone
    return False


def _clean_amount(value: str) -> str:
    return re.sub(r'\s+', '', value.strip()).lstrip('¥￥')


def _normalize_amount(value: str) -> str:
    """Normalize a parsed amount for display.

    - range: 2-3 / 2~3万 / 2～3 -> 2-3万 (separator unified to '-')
    - bare number 1–999 without unit: 5 -> 5万内
    - everything else (10万内, 10万, 5w, 100000, 50,000 ...) unchanged
    """
    s = _clean_amount(value)
    m = _RANGE_PARTS.match(s)
    if m:
        low, u1, high, u2, yuan, tail = m.groups()
        unit = u1 or u2 or ''
        if unit == '萬':
            unit = '万'
        if not unit and not yuan:
            unit = '万'
        return f'{low}-{high}{unit}{yuan or ""}{tail or ""}'
    m = _SINGLE_PARTS.match(s)
    if m:
        num, unit, yuan, tail = m.groups()
        if not unit and not yuan and (not tail or tail in ('内', '以内')):
            try:
                v = float(num)
            except ValueError:
                return s
            if 1 <= v <= 999:
                return f'{num}万内'
    return s


def _parse_amount(text: str):
    """Amount from 「金额」/「额度」/「备注」 (colon and spaces optional) or a standalone amount line.

    Accepts suffixes such as 万, w/W, k/K, 元, 块, 内, 以内, 左右, and ranges such as
    2-3万 / 2~3. Works on multi-line messages that also contain card info. Never
    returns card, ID or phone numbers. Result is normalized (see _normalize_amount).
    """
    text = text or ''
    for m in _LABELED_AMOUNT.finditer(text):
        value = m.group(1)
        if re.search(r'\d', value) and not _is_identifier_number(value):
            return _normalize_amount(value)
    for line in text.splitlines():
        if _CARD_LABEL.search(line):
            continue
        m = _LINE_AMOUNT.match(line)
        if m and not _is_identifier_number(m.group(1)) and not _looks_like_card_number(line):
            return _normalize_amount(m.group(1))
    return None


def _media_of(msg):
    """Return {'file_id', 'type'} for an ID photo sent as photo or document."""
    if msg is None:
        return None
    photos = getattr(msg, 'photo', None)
    if photos:
        return {'file_id': getattr(photos[-1], 'file_id', None), 'type': 'photo'}
    doc = getattr(msg, 'document', None)
    if doc:
        return {'file_id': getattr(doc, 'file_id', None), 'type': 'document'}
    return None


def _norm_name(name) -> str:
    return re.sub(r'\s+', '', str(name or ''))


def _id_photo_keys(bid, data):
    keys = []
    name = _norm_name((data or {}).get('姓名'))
    card = _digits((data or {}).get('卡号'))
    for kind, ident in (('name', name), ('card', card)):
        if not ident:
            continue
        key = _key(bid, 'id_photo', kind, ident)
        if len(key) > 100:  # SystemConfig.key is String(100)
            import hashlib
            key = _key(bid, 'id_photo', kind, 'h' + hashlib.sha256(ident.encode()).hexdigest())
        keys.append(key)
    return keys


async def _lookup_id_photo(db, bid, data):
    """Previously saved ID photo for the same 姓名 or 卡号."""
    for key in _id_photo_keys(bid, data):
        saved = await _read(db, key)
        if isinstance(saved, dict) and saved.get('file_id'):
            return saved
    return None


async def _save_id_photo(db, bid, data, file_id, media_type):
    if not file_id:
        return
    for key in _id_photo_keys(bid, data):
        await _write(db, key, {'file_id': file_id, 'type': media_type or 'photo'})


_BANK_SUFFIXES = ('农村信用社', '信用社', '农商银行', '农商行', '储蓄银行', '银行')


def _bank_from_branch(branch) -> str:
    """湖北农村信用社九集支行 -> 湖北农村信用社; 中国工商银行襄阳檀溪支行 -> 中国工商银行."""
    branch = str(branch or '').strip()
    best = None
    for suffix in _BANK_SUFFIXES:
        i = branch.find(suffix)
        if i >= 0:
            end = i + len(suffix)
            if best is None or end > best:
                best = end
    return branch[:best].strip() if best else ''


def _card_bank(data: dict) -> str:
    data = data or {}
    return (data.get('银行') or '').strip() or _bank_from_branch(data.get('开户行'))


def _card_text(data: dict, arranged: bool = False, b_group: bool = False) -> str:
    """Card body: always only 姓名/银行/卡号/开户行 (A and B). Never edited after creation."""
    data = data or {}
    return '\n'.join([
        f"姓名：{data.get('姓名') or '—'}",
        f"银行：{_card_bank(data) or '—'}",
        f"卡号：{data.get('卡号') or '—'}",
        f"开户行：{data.get('开户行') or '—'}",
    ])


def _remark_label(data, withdrawn=False, completed=False, dispatched=False) -> str:
    return _card_status_button_label(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched)


def _status_remark_row(labels, left_callback, right_callback=None):
    """Build one row with the single merged card-face button (status · remark). Clicking only toasts."""
    buttons = [InlineKeyboardButton(labels[0], callback_data=left_callback)]
    if len(labels) > 1:
        buttons.append(InlineKeyboardButton(labels[1], callback_data=right_callback or left_callback))
    return [buttons]


def _b_note_keyboard(pair_id, original_id, data, withdrawn=False, completed=False, dispatched=False,
                     pending_withdraw=False, voided=False, expired=False):
    '''Shared B-group card buttons: one merged status · remark button. Identical to the A master card.'''
    data = data or {}
    if expired:
        return _expired_card_keyboard(pair_id, original_id, data)
    labels = _card_status_button_row(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched,
        pending_withdraw=pending_withdraw, voided=voided or bool(data.get('voided')),
    )
    cb = f'yamcardnote:{pair_id}:{original_id}'
    return InlineKeyboardMarkup(_status_remark_row(labels, cb))


def _expired_card_keyboard(pair_id, original_id, data):
    """Card-face button after the 19:00 day cut (A master card and B copies alike)."""
    label = _card_expired_button_label(data or {})
    return InlineKeyboardMarkup(_status_remark_row([label], f'yamcardnote:{pair_id}:{original_id}'))


def _b_remark(data: dict) -> str:
    amount = str(data.get('金额') or '').strip()
    extra = str(data.get('B备注') or '').strip()
    note = str(data.get('备注') or '').strip()
    parts = [p for p in (note, amount, extra) if p]
    return ' '.join(parts) if parts else '—'


def _is_media_message(message) -> bool:
    return bool(getattr(message, 'photo', None) or getattr(message, 'document', None))


async def _edit_query_card(query, text, reply_markup=None):
    """Edit a card notice whether it is a photo/document (caption) or a text message."""
    if _is_media_message(query.message):
        return await query.edit_message_caption(caption=text, reply_markup=reply_markup)
    return await query.edit_message_text(text, reply_markup=reply_markup)


async def _edit_card_by_id(bot, chat_id, message_id, text, media=None):
    if media:
        try:
            return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text)
        except TelegramError:
            pass
    try:
        return await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
    except TelegramError:
        if not media:
            try:
                return await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text)
            except TelegramError:
                pass
    return None


def _card_keyboard(pair_id: str, msg_id: int, arranged: bool = False, amount=None, data=None,
                   withdrawn: bool = False, completed: bool = False, dispatched: bool = False,
                   record_only: bool = False, expired: bool = False):
    """A-group master card buttons. Body is immutable; all state lives in reply_markup."""
    data = dict(data or {})
    if expired and arranged:
        return _expired_card_keyboard(pair_id, msg_id, data)
    if amount is not None and '金额' not in data:
        data['金额'] = amount
    if withdrawn or data.get('withdrawn'):
        labels = _card_status_button_row(data, withdrawn=True)
        return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcarddown'))
    if completed or data.get('completed'):
        labels = _card_status_button_row(data, completed=True)
        return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcarddone'))
    if data.get('voided'):
        labels = _card_status_button_row(data, voided=True)
        return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcardvoid'))
    if not arranged:
        if record_only:
            return InlineKeyboardMarkup([[
                InlineKeyboardButton('💳 立即排卡', callback_data=f'yamcardarrprompt:{pair_id}:{msg_id}'),
            ]])
        return InlineKeyboardMarkup([
            [InlineKeyboardButton('💳 立即排卡', callback_data=f'yamcardarrprompt:{pair_id}:{msg_id}')],
            [
                InlineKeyboardButton('📑 仅录入', callback_data=f'yamcardonly:{pair_id}:{msg_id}'),
                InlineKeyboardButton('🗑 作废重录', callback_data=f'yamcardvoidprompt:{pair_id}:{msg_id}'),
            ],
        ])
    # Arranged master card: one merged status · remark button, identical to the B copy.
    labels = _card_status_button_row(
        data, withdrawn=withdrawn, completed=completed, dispatched=dispatched,
        pending_withdraw=bool(data.get('pending_withdraw')),
    )
    return InlineKeyboardMarkup(_status_remark_row(labels, f'yamcardnote:{pair_id}:{msg_id}'))


def _arrange_confirm_keyboard(pair_id: str, msg_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardarr:{pair_id}:{msg_id}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardarrno:{pair_id}:{msg_id}'),
    ]])


def _arrange_retry_keyboard(pair_id: str, msg_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('⚠️ 排卡失败 · 重试', callback_data=f'yamcardarr:{pair_id}:{msg_id}'),
        InlineKeyboardButton('取消', callback_data=f'yamcardarrno:{pair_id}:{msg_id}'),
    ]])


def _void_confirm_keyboard(pair_id: str, msg_id: int):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认作废', callback_data=f'yamcardvoidok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardvoidno:{pair_id}:{msg_id}'),
    ]])


def _voided_card_keyboard(data=None):
    labels = _card_status_button_row(data or {}, voided=True)
    return InlineKeyboardMarkup(_status_remark_row(labels, 'yamcardvoid'))


def _withdraw_confirm_keyboard(pair_id, msg_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'yamcardwdok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardwdno:{pair_id}:{msg_id}'),
    ]])


async def _set_query_markup(query, markup):
    """Change only the buttons of a card message (caption/text untouched)."""
    if not hasattr(query, 'edit_message_reply_markup'):
        return None
    try:
        return await query.edit_message_reply_markup(reply_markup=markup)
    except TelegramError as exc:
        if 'not modified' in str(exc).lower():
            return None
        return None


async def _set_markup_by_id(bot, chat_id, message_id, markup):
    """Change only the buttons of a card message by id (caption/text untouched)."""
    if not hasattr(bot, 'edit_message_reply_markup'):
        return None
    try:
        return await bot.edit_message_reply_markup(
            chat_id=chat_id, message_id=message_id, reply_markup=markup)
    except TelegramError:
        return None


def _absorb(pending: dict, msg) -> bool:
    """Merge card fields, ID photo and amount found in msg into pending. Returns True if anything was taken."""
    text = (getattr(msg, 'text', None) or getattr(msg, 'caption', None) or '')
    took = False
    fields = _parse_card_fields(text)
    if not fields.get('卡号') and _looks_like_card_number(text):
        fields['卡号'] = _digits(text)
    if fields:
        data = dict(pending.get('data') or {})
        data.update(fields)
        pending['data'] = data
        took = True
    media = _media_of(msg)
    if media:
        pending['has_photo'] = True
        pending['photo_new'] = True
        pending['photo_file_id'] = media.get('file_id')
        pending['photo_type'] = media.get('type')
        took = True
    amount = _parse_amount(text)
    if amount:
        pending['amount'] = amount
        took = True
    extras = _extra_remark_lines(text)
    if extras and (fields or amount or media or any(
            re.match(r'^备注\s*[:：=]', ln.strip()) for ln in text.splitlines())):
        data = dict(pending.get('data') or {})
        old = [x for x in str(data.get('备注') or '').split(' ') if x]
        for line in extras:
            if line not in old:
                old.append(line)
        data['备注'] = ' '.join(old)
        pending['data'] = data
        took = True
    return took


def _extra_remark_lines(text) -> list:
    """Non-empty lines that are not card fields or an amount (e.g. 「🎀1」) become the card 备注."""
    out = []
    for line in (text or '').splitlines():
        s = line.strip()
        if not s:
            continue
        labeled = re.match(r'^备注\s*[:：=]\s*(.+)$', s)
        if labeled:
            value = labeled.group(1).strip()
            # 「备注：5万内」 is an amount (handled by _parse_amount); other values are the 备注.
            if value and not _parse_amount(s):
                out.append(value)
            continue
        if re.match(r'^(?:姓名|名字|开户行|卡号|银行卡号|银行|金额|额度|备注)(?:\s*[:：]|\s|$)', s):
            continue
        if _parse_amount(s):
            continue
        if s in ('排卡', '撤卡', '卡资料', '当日排卡'):
            continue
        out.append(s)
    return out


async def _resolve_photo(db, bid, pending) -> bool:
    """Photo is satisfied by a new upload, or by a stored file_id for the same 姓名/卡号."""
    if pending.get('has_photo') and pending.get('photo_new'):
        return True
    if pending.get('photo_from_archive') and pending.get('photo_file_id'):
        # Photo saved with this archived identity stays attached to it.
        pending['has_photo'] = True
        return True
    data = pending.get('data') or {}
    if _has_card_info(data) or data.get('姓名'):
        saved = await _lookup_id_photo(db, bid, data)
        if saved:
            pending['has_photo'] = True
            pending['photo_new'] = False
            pending['photo_file_id'] = saved.get('file_id')
            pending['photo_type'] = saved.get('type') or 'photo'
            return True
    if pending.get('has_photo') and not pending.get('photo_new'):
        # Previously reused, but identity changed and no stored photo matches now.
        pending['has_photo'] = False
        pending['photo_file_id'] = None
        pending['photo_type'] = None
    return bool(pending.get('has_photo'))


def _fill_bank(data: dict) -> dict:
    data = data if isinstance(data, dict) else {}
    if not (data.get('银行') or '').strip():
        bank = _bank_from_branch(data.get('开户行'))
        if bank:
            data['银行'] = bank
    return data


def _missing(pending: dict, photo_ok: bool):
    missing = []
    data = _fill_bank(pending.get('data') or {})
    pending['data'] = data
    for field in ('姓名', '银行', '卡号', '开户行'):
        if not (data.get(field) or '').strip():
            missing.append(field)
    if not photo_ok:
        missing.append('身份证照片')
    if not pending.get('amount'):
        missing.append('额度')
    return missing


def _missing_text(missing) -> str:
    missing = list(missing or [])
    if missing == ['额度']:
        # Preset buttons (3万内 / 5万内 / 10万内 / 其他 / 取消) sit under this one-line prompt.
        return '请选择额度（或直接发数字）：'
    return '<b>还缺少：' + '、'.join(missing) + '</b>\n请继续发送补齐后再生成卡片。'


async def _send_standalone_card(bot, gid, file_id, media_type, text, markup):
    """Send a generated card as an independent message (no reply quote to a temporary prompt)."""
    if file_id:
        try:
            if media_type == 'document':
                sent = await bot.send_document(chat_id=gid, document=file_id, caption=text, reply_markup=markup)
            else:
                sent = await bot.send_photo(chat_id=gid, photo=file_id, caption=text, reply_markup=markup)
            if sent is not None:
                return sent, ('document' if media_type == 'document' else 'photo')
        except Exception as exc:
            logger.warning('Standalone card photo send failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    try:
        return await bot.send_message(chat_id=gid, text=text, reply_markup=markup), None
    except TelegramError:
        return None, None


async def _delete_missing_prompts(bot, gid, pending, extra_ids=()):
    """Delete temporary 还缺少 / 请选择额度 prompts of this collection. Failures are ignored."""
    ids = []
    if isinstance(pending, dict):
        ids.extend(i for i in (pending.get('missing_prompt_ids') or []) if isinstance(i, int))
    for i in extra_ids or ():
        if isinstance(i, int) and i not in ids:
            ids.append(i)
    for mid in ids:
        try:
            await bot.delete_message(chat_id=gid, message_id=mid)
        except Exception:
            pass
    if isinstance(pending, dict):
        pending.pop('missing_prompt_ids', None)


async def _finish_card(db, msg, bid, gid, uid, pair, pending, source_id, context=None,
                       standalone=False, prompt_ids=()):
    data = dict(pending.get('data') or {})
    data['金额'] = pending.get('amount') or ''
    if pending.get('photo_new'):
        await _save_id_photo(db, bid, data, pending.get('photo_file_id'), pending.get('photo_type'))
    file_id = pending.get('photo_file_id')
    media_type = pending.get('photo_type') or 'photo'
    _fill_bank(data)
    keyboard = _card_keyboard(pair['id'], source_id, data=data)
    notice = None
    notice_media = None
    if standalone and context is not None:
        notice, notice_media = await _send_standalone_card(
            context.bot, gid, file_id, media_type, _card_text(data), keyboard)
        if notice is None:
            return False
        await _delete_missing_prompts(context.bot, gid, pending, prompt_ids)
    else:
        if file_id:
            try:
                if media_type == 'document' and hasattr(msg, 'reply_document'):
                    notice = await msg.reply_document(document=file_id, caption=_card_text(data), reply_markup=keyboard)
                    notice_media = 'document'
                elif hasattr(msg, 'reply_photo'):
                    notice = await msg.reply_photo(photo=file_id, caption=_card_text(data), reply_markup=keyboard)
                    notice_media = 'photo'
            except Exception as exc:
                notice = None
                logger.warning('Card photo send failed in A group (%s: %s); falling back to plain text',
                               type(exc).__name__, exc)
        if notice is None:
            try:
                notice = await msg.reply_text(
                    _card_text(data),
                    reply_markup=keyboard,
                )
            except TelegramError:
                return False
    await _write(db, _key(bid, 'card', gid, source_id), {
        'id': pair['id'], 'peer': pair['peer'], 'notice': notice.message_id,
        'data': data, 'arranged': False,
        'photo_file_id': pending.get('photo_file_id'),
        'photo_type': pending.get('photo_type'),
        'photo_reused': not pending.get('photo_new'),
        'notice_media': notice_media,
    })
    pending_key = pending.get('_key') or _key(bid, 'card_pending', gid, uid)
    await _write(db, pending_key, None)
    await db.commit()
    await _archive_card(db, bid, gid, data, pending)
    return True


async def _find_group_pending(db, bid, gid, exclude_key=None):
    """Most recent pending collection in this group started by any user."""
    prefix = _key(bid, 'card_pending', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    best = None
    for row in rows:
        if row.key == exclude_key:
            continue
        try:
            value = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(value, dict) or value.get('saved_amount_only'):
            continue
        stamp = row.updated_at.timestamp() if getattr(row, 'updated_at', None) else 0
        if best is None or stamp >= best[0]:
            best = (stamp, row.key, value)
    return (best[1], best[2]) if best else (None, None)


def _looks_like_amount_attempt(text: str) -> bool:
    return bool(re.search(r'(?:金额|额度|备注)', text or '')) or _parse_amount(text) is not None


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
_ARCHIVE_CMD_RE = re.compile(r'^(?:/卡资料(?:@\w+)?|卡资料|查看卡资料)$')


def _is_private(update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == 'private' and update.effective_user and not update.effective_user.is_bot)


async def _resolve_a_group_id(db, bid):
    """A group whose 卡资料 archive is shared with admin private chats."""
    prefix = _key(bid, 'pair') + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    members = {}
    for row in rows:
        try:
            gid = int(row.key[len(prefix):])
            pair = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(pair, dict) or not pair.get('enabled') or pair.get('peer') is None:
            continue
        other = await _read(db, _key(bid, 'pair', pair['peer']))
        if isinstance(other, dict) and other.get('enabled') and other.get('peer') == gid \
                and other.get('id') == pair.get('id'):
            members[gid] = pair
    if CARD_A_GROUP_ID in members:
        return CARD_A_GROUP_ID
    for gid, pair in members.items():
        if pair.get('peer') == CARD_B_GROUP_ID and gid != CARD_B_GROUP_ID:
            return gid
    candidates = sorted(g for g in members if g != CARD_B_GROUP_ID)
    if not candidates:
        return CARD_A_GROUP_ID
    with_data = []
    for gid in candidates:
        for kind in ('card', 'card_archive'):
            found = await db.scalar(select(SystemConfig.key).where(
                SystemConfig.key.startswith(_key(bid, kind, gid) + ':', autoescape=True)).limit(1))
            if found is None and kind == 'card_archive':
                found = await db.scalar(select(SystemConfig.key).where(
                    SystemConfig.key == _key(bid, kind, gid)).limit(1))
            if found is not None:
                with_data.append(gid)
                break
    if len(set(with_data)) == 1:
        return with_data[0]
    return max(candidates)


async def _archive_scope(update, context, db, callback=False):
    """Archive access scope: (chat_id, archive_gid, bid, uid, private) or None after refusing.

    chat_id keys per-chat sessions; archive_gid is the A group owning the shared archive.
    """
    query = update.callback_query if callback else None
    bid = context.bot.id
    uid = update.effective_user.id if update.effective_user else None
    if _is_private(update):
        chat_id = update.effective_chat.id
        if not is_bot_admin(uid):
            if callback:
                await _safe_answer_query(query, ADMIN_ONLY_TEXT, show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(ADMIN_ONLY_TEXT)
            return None
        return chat_id, await _resolve_a_group_id(db, bid), bid, uid, True
    if callback:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return None
        gid, bid, uid = ids
        return gid, gid, bid, uid, False
    if not _group(update):
        return None
    msg, gid = update.effective_message, update.effective_chat.id
    if _is_b_group(gid):
        await msg.reply_text(A_GROUP_ONLY_TEXT)
        return None
    if not await is_operator(uid, gid, db):
        await msg.reply_text('<b>无法查看卡资料</b>\n只有授权操作人可以查看卡资料。', parse_mode=HTML)
        return None
    return gid, gid, bid, uid, False


def _private_pending_key(bid, chat_id, uid):
    return _key(bid, 'card_pending', chat_id, uid)


def _missing_archive_entry(pending, photo_ok):
    missing = []
    data = _fill_bank(pending.get('data') or {})
    pending['data'] = data
    for field in ('姓名', '银行', '卡号', '开户行'):
        if not (data.get(field) or '').strip():
            missing.append(field)
    if not photo_ok:
        missing.append('身份证照片')
    return missing


def _archive_key(bid, gid):
    return _key(bid, 'card_archive', gid)


def _name_bank_key(data) -> str:
    """Normalized (姓名, 银行) deduplication key (auto-extracting 银行 from 开户行)."""
    data = data or {}
    name = re.sub(r'\s+', '', str(data.get('姓名') or ''))
    bank = re.sub(r'\s+', '', str(_card_bank(data) or ''))
    if name and bank:
        return f'{name}|{bank}'
    if name:
        return name
    if bank:
        return f'|{bank}'
    return ''


def _identity_id(data) -> str:
    return _name_bank_key(data) or _digits((data or {}).get('卡号'))


async def _load_archive(db, bid, gid):
    """Saved identities for this group, newest first. Includes cards generated before the archive existed."""
    items = await _read(db, _archive_key(bid, gid))
    items = [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    known = {_identity_id(x) for x in items}
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    legacy = []
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not isinstance(card.get('data'), dict):
            continue
        data = card['data']
        ident = _identity_id(data)
        if not ident or ident in known:
            continue
        known.add(ident)
        stamp = row.updated_at.timestamp() if getattr(row, 'updated_at', None) else 0
        legacy.append({
            '姓名': data.get('姓名', ''), '银行': data.get('银行', ''), '卡号': data.get('卡号', ''),
            '开户行': data.get('开户行', ''), '金额': data.get('金额', ''),
            '备注': data.get('备注', ''),
            'photo_file_id': card.get('photo_file_id'), 'photo_type': card.get('photo_type'),
            'ts': stamp,
        })
    legacy.sort(key=lambda x: x.get('ts') or 0, reverse=True)
    deleted = await _read(db, _archive_deleted_key(bid, gid))
    deleted = set(deleted) if isinstance(deleted, list) else set()
    return [x for x in items + legacy if _identity_id(x) not in deleted]


def _archive_deleted_key(bid, gid):
    return _key(bid, 'card_archive_del', gid)


def _archive_token(item) -> str:
    import hashlib
    return hashlib.sha256(_identity_id(item).encode()).hexdigest()[:10]


async def _archive_card(db, bid, gid, data, pending):
    try:
        items = await _load_archive(db, bid, gid)
        ident = _identity_id(data)
        old = next((x for x in items if _identity_id(x) == ident), None) if ident else None
        entry = {
            '姓名': data.get('姓名', ''), '银行': data.get('银行', ''), '卡号': data.get('卡号', ''),
            '开户行': data.get('开户行', ''), '金额': data.get('金额', ''),
            '备注': data.get('备注', '') or (old or {}).get('备注', ''),
            'photo_file_id': pending.get('photo_file_id') or (old or {}).get('photo_file_id'),
            'photo_type': pending.get('photo_type') or (old or {}).get('photo_type'),
            'ts': time.time(),
        }
        items = [x for x in items if not ident or _identity_id(x) != ident]
        items.insert(0, entry)
        if ident:
            deleted = await _read(db, _archive_deleted_key(bid, gid))
            if isinstance(deleted, list) and ident in deleted:
                await _write(db, _archive_deleted_key(bid, gid), [d for d in deleted if d != ident])
        await _write(db, _archive_key(bid, gid), items[:200])
        await db.commit()
    except Exception:
        pass


ARCHIVE_PAGE_SIZE = 8


def _identity_label(item, *, short_bank: bool = False) -> str:
    '''Button label: name plus bank; bank from 银行 or extracted from 开户行. Never card tail digits.'''
    item = item or {}
    name = (item.get('姓名') or '').strip()
    bank = _card_bank(item)
    if short_bank and bank:
        bank = _short_bank_name(bank)
    if name and bank:
        return f'{name}（{bank}）'
    return name or bank or '未命名'


def _archive_pages(items) -> int:
    return max(1, (len(items) + ARCHIVE_PAGE_SIZE - 1) // ARCHIVE_PAGE_SIZE)


def _archive_clamp_page(page, items) -> int:
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    return max(0, min(page, _archive_pages(items) - 1))


def _archive_list_keyboard(items, status_map=None, page=0):
    status_map = status_map or {}
    page = _archive_clamp_page(page, items)
    pages = _archive_pages(items)
    lo = page * ARCHIVE_PAGE_SIZE
    rows = []
    for i, x in enumerate(items[lo:lo + ARCHIVE_PAGE_SIZE], lo):
        dot = _archive_status_dot(status_map.get(i, ''))
        suffix = f' {dot}' if dot else ''
        label = f'{i + 1}. {_identity_label(x, short_bank=True)}{suffix}'
        rows.append([InlineKeyboardButton(label, callback_data=f'yamcardview:{i}')])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton('‹ 上页', callback_data=f'yamcardlist:{page - 1}'))
        nav.append(InlineKeyboardButton(f'{page + 1}/{pages}', callback_data='yamcardnoop'))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton('下页 ›', callback_data=f'yamcardlist:{page + 1}'))
        rows.append(nav)
    rows.append([
        InlineKeyboardButton('➕ 新增', callback_data='yamcardnew'),
        InlineKeyboardButton('收起', callback_data='yamcardarchiveclose'),
    ])
    return InlineKeyboardMarkup(rows)


def _archive_list_text(items) -> str:
    return f'<b>📚 卡资料</b>（共 {len(items)} 条）'


def _archive_detail_keyboard(index, item, private=False, online_status=None):
    if online_status:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton('‹ 返回列表', callback_data='yamcardlist'),
        ]])
    token = _archive_token(item)
    first = [InlineKeyboardButton('✏️ 修改', callback_data=f'yamcardmod:{index}:{token}')]
    if not private:
        first.insert(0, InlineKeyboardButton('💳 立即排卡', callback_data=f'yamcardarrnow:{index}:{token}'))
    return InlineKeyboardMarkup([
        first,
        [
            InlineKeyboardButton('🗑 删除', callback_data=f'yamcarddel:{index}:{token}'),
            InlineKeyboardButton('‹ 返回列表', callback_data='yamcardlist'),
        ],
    ])


def _identity_detail_text(item, *, online_status=None, private=False) -> str:
    lines = [
        '<b>📚 卡资料详情</b>',
        '',
        f"姓名：{_h(item.get('姓名') or '—')}",
        f"银行：{_h(_card_bank(item) or '—')}",
        f"卡号：{_h(item.get('卡号') or '—')}",
        f"开户行：{_h(item.get('开户行') or '—')}",
        f"额度：{_h(item.get('金额') or '—')}",
    ]
    if str(item.get('备注') or '').strip():
        lines.append(f"备注：{_h(item.get('备注').strip())}")
    lines.append('身份证：' + ('有' if item.get('photo_file_id') else '无'))
    if online_status:
        lines.append('')
        lines.append('⚠️ 在线中，请在排卡群处理' if private else '⚠️ 在线中，请先完结或撤卡')
    return '\n'.join(lines)


async def _archive_online_status_map(db, bid, gid, items) -> dict:
    """Map archive index -> active online status (⌛/🔵/🛑) for cards currently online in A group."""
    _, _, day_items = await _arranged_today(db, bid, gid)
    active = [x for x in day_items if not x.get('withdrawn') and not x.get('completed')]
    if not active:
        return {}
    by_ident = {}
    by_digits = {}
    for x in active:
        st = x.get('status') or STATUS_ARRANGED
        ident = _identity_id(x.get('data'))
        digs = _digits((x.get('data') or {}).get('卡号'))
        if ident:
            by_ident[ident] = st
        if digs:
            by_digits[digs] = st
    out = {}
    for i, item in enumerate(items):
        st = by_ident.get(_identity_id(item)) or by_digits.get(_digits(item.get('卡号')))
        if st:
            out[i] = st
    return out


async def show_card_archive(update, context):
    """卡资料 / /卡资料 / 查看卡资料: list cards recorded in this group."""
    msg = update.effective_message
    async with asynccontextmanager(get_db)() as db:
        scope = await _archive_scope(update, context, db)
        if not scope:
            return
        chat_id, gid, bid, uid, private = scope
        items = await _load_archive(db, bid, gid)
        status_map = await _archive_online_status_map(db, bid, gid, items)
    await msg.reply_text(
        _archive_list_text(items),
        reply_markup=_archive_list_keyboard(items, status_map=status_map, page=0),
        parse_mode=HTML,
    )


async def view_card_archive(update, context):
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        index = int(query.data.split(':')[1])
    except (ValueError, IndexError):
        return await _safe_answer_query(query, '卡资料无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        scope = await _archive_scope(update, context, db, callback=True)
        if not scope:
            return
        chat_id, gid, bid, uid, private = scope
        items = await _load_archive(db, bid, gid)
        if index < 0 or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新打开', show_alert=True)
        status_map = await _archive_online_status_map(db, bid, gid, items)
        online_status = status_map.get(index)
    try:
        await query.edit_message_text(
            _identity_detail_text(items[index], online_status=online_status, private=private),
            reply_markup=_archive_detail_keyboard(index, items[index], private, online_status=online_status),
            parse_mode=HTML,
        )
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _archive_callback_item(update, context, db):
    """Resolve a 卡资料 detail callback to (gid, bid, items, index). Answers and returns None on failure."""
    query = update.callback_query
    scope = await _archive_scope(update, context, db, callback=True)
    if not scope:
        return None
    chat_id, gid, bid, uid, private = scope
    parts = query.data.split(':')
    try:
        index = int(parts[1])
    except (ValueError, IndexError):
        await _safe_answer_query(query, '卡资料无效', show_alert=True)
        return None
    items = await _load_archive(db, bid, gid)
    token = parts[2] if len(parts) > 2 else None
    if token and not (0 <= index < len(items) and _archive_token(items[index]) == token):
        index = next((i for i, x in enumerate(items) if _archive_token(x) == token), -1)
    if index < 0 or index >= len(items):
        await _safe_answer_query(query, '卡资料已更新，请重新发送「卡资料」', show_alert=True)
        return None
    return gid, bid, items, index, chat_id, private


async def _edit_query_text(query, text, markup):
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
    except TelegramError:
        pass


async def show_archive_list(update, context):
    """‹ 返回列表 / pagination: show the 卡资料 list."""
    query = update.callback_query
    if not query:
        return
    page = 0
    if query.data and ':' in query.data:
        try:
            page = int(query.data.split(':')[1])
        except ValueError:
            page = 0
    async with asynccontextmanager(get_db)() as db:
        scope = await _archive_scope(update, context, db, callback=True)
        if not scope:
            return
        chat_id, gid, bid, uid, private = scope
        items = await _load_archive(db, bid, gid)
        status_map = await _archive_online_status_map(db, bid, gid, items)
    await _edit_query_text(
        query, _archive_list_text(items),
        _archive_list_keyboard(items, status_map=status_map, page=page),
    )
    await _safe_answer_query(query)


async def close_card_archive(update, context):
    """[收起] on 卡资料: delete the list/detail message."""
    query = update.callback_query
    if not query or not query.message:
        return
    try:
        await context.bot.delete_message(chat_id=query.message.chat_id, message_id=query.message.message_id)
    except TelegramError:
        await _set_query_markup(query, None)
    await _safe_answer_query(query)


async def delete_archive_prompt(update, context):
    """🗑 删除 on a 卡资料 detail page: ask for confirmation first."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
    item = items[index]
    token = _archive_token(item)
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'yamcarddelok:{index}:{token}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcarddelno:{index}:{token}'),
    ]])
    await _edit_query_text(query, f'<b>确认删除</b>\n\n确认删除「{_h(_identity_label(item))}」的卡资料？', markup)
    await _safe_answer_query(query, '确认删除？')


async def cancel_archive_delete(update, context):
    """❌ 取消: restore the 卡资料 detail page."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
    await _edit_query_text(query, _identity_detail_text(items[index]),
                           _archive_detail_keyboard(index, items[index], private))
    await _safe_answer_query(query, '已取消删除')


async def _forget_unused_photo(db, bid, removed, remaining):
    """Drop saved ID-photo index entries of a deleted profile unless another profile still uses them."""
    still_used = set()
    for other in remaining:
        still_used.update(_id_photo_keys(bid, other))
    for key in _id_photo_keys(bid, removed):
        if key not in still_used:
            await _write(db, key, None)


async def confirm_archive_delete(update, context):
    """✅ 确认: remove the profile from the saved 卡资料 (historical cards untouched)."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
        removed = items[index]
        ident = _identity_id(removed)
        stored = await _read(db, _archive_key(bid, gid))
        stored = [x for x in stored if isinstance(x, dict)] if isinstance(stored, list) else []
        stored = [x for x in stored if _identity_id(x) != ident]
        await _write(db, _archive_key(bid, gid), stored)
        deleted = await _read(db, _archive_deleted_key(bid, gid))
        deleted = list(deleted) if isinstance(deleted, list) else []
        if ident and ident not in deleted:
            deleted.append(ident)
        await _write(db, _archive_deleted_key(bid, gid), deleted[-500:])
        remaining = [x for i, x in enumerate(items) if i != index]
        await _forget_unused_photo(db, bid, removed, remaining)
        await db.commit()
    await _edit_query_text(
        query,
        f'<b>已删除「{_h(_identity_label(removed))}」的卡资料。</b>\n\n' + _archive_list_text(remaining),
        _archive_list_keyboard(remaining))
    await _safe_answer_query(query, '已删除')


def _archive_edit_key(bid, gid, uid):
    return _key(bid, 'archive_edit', gid, uid)


ARRANGED_EDIT_BLOCKED_TEXT = '该卡在线中，请先完结或撤卡后再修改'
ARRANGED_EDIT_BLOCKED_HTML = '<b>该卡在线中，请先完结或撤卡后再修改</b>'


async def _has_active_same_name_bank(db, bid, gid, item) -> bool:
    """True if an online card (排卡中 / 已派单 / 撤卡待确认) with the same 姓名 + 银行
    exists in the current 19:00 business-day window. Unlike _has_active_arranged_card,
    a shared 卡号 alone does not count: the duplicate guard is strictly 姓名 + 银行."""
    target = _name_bank_key(item or {})
    if not target or '|' not in target:
        return await _has_active_arranged_card(db, bid, gid, item)
    start, end = _business_window()
    lo, hi = start.timestamp(), end.timestamp()
    confirmed = set()
    pauses = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(_key(bid, 'pause') + ':', autoescape=True)))).all()
    for row in pauses:
        try:
            req = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(req, dict) and req.get('confirmed'):
            if req.get('source') == gid:
                confirmed.add(req.get('original'))
            elif req.get('peer') == gid:
                mapped = await _read(db, _key(bid, 'msg', req.get('source'), req.get('original')))
                if isinstance(mapped, dict):
                    confirmed.add(mapped.get('message'))
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not card.get('arranged'):
            continue
        try:
            original_id = int(row.key.rsplit(':', 1)[1])
        except ValueError:
            continue
        if _is_withdrawn(card) or _is_completed(card) or original_id in confirmed or card.get('voided'):
            continue
        ts = card.get('arranged_at')
        if not ts:
            link = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == _key(bid, 'msg', gid, original_id)))
            ts = _db_utc_epoch(link.created_at) if link is not None else None
        if not ts or not (lo <= ts < hi):
            continue
        if _name_bank_key(card.get('data') or {}) == target:
            return True
    return False


async def _has_active_arranged_card(db, bid, gid, item) -> bool:
    """True if this profile (by 姓名+银行 or 卡号) has an unclosed arranged card in the current 19:00 window."""
    start, end = _business_window()
    lo, hi = start.timestamp(), end.timestamp()
    target_ident = _identity_id(item)
    target_digits = _digits((item or {}).get('卡号'))
    if not target_ident and not target_digits:
        return False
    confirmed = set()
    pauses = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(_key(bid, 'pause') + ':', autoescape=True)))).all()
    for row in pauses:
        try:
            req = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(req, dict) and req.get('confirmed'):
            if req.get('source') == gid:
                confirmed.add(req.get('original'))
            elif req.get('peer') == gid:
                mapped = await _read(db, _key(bid, 'msg', req.get('source'), req.get('original')))
                if isinstance(mapped, dict):
                    confirmed.add(mapped.get('message'))
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not card.get('arranged'):
            continue
        try:
            original_id = int(row.key.rsplit(':', 1)[1])
        except ValueError:
            continue
        if _is_withdrawn(card) or _is_completed(card) or original_id in confirmed:
            continue
        if card.get('voided'):
            continue
        # 全部切: an unclosed card arranged before the latest 19:00 cutoff is no longer
        # online, so the profile can be re-arranged (会重排) in the new business day.
        ts = card.get('arranged_at')
        if not ts:
            link = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == _key(bid, 'msg', gid, original_id)))
            ts = _db_utc_epoch(link.created_at) if link is not None else None
        if not ts or not (lo <= ts < hi):
            continue
        cdata = card.get('data') or {}
        same_ident = bool(target_ident and _identity_id(cdata) == target_ident)
        same_num = bool(target_digits and _digits(cdata.get('卡号')) == target_digits)
        if same_ident or same_num:
            return True
    return False


def _input_cancel_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton('❌ 取消', callback_data='yamcardinputcancel')]])


def _paika_cancel_keyboard():
    """[取消] on 排卡 prompts: clears this user's card_pending (cancel_paika_entry)."""
    return InlineKeyboardMarkup([[InlineKeyboardButton('取消', callback_data='yamcardpickcancel')]])


PENDING_AMOUNT_PRESETS = ('3', '5', '10')
PENDING_AMOUNT_EXPIRED_TOAST = '收录已超时或已取消，请重新发送「排卡」'
_PENDING_AMOUNT_INFLIGHT = set()  # pending keys whose preset amount is being applied


def _missing_keyboard(missing):
    """Buttons under a 还缺少 prompt: amount presets only when 额度 is the sole missing item."""
    if list(missing or []) != ['额度']:
        return _paika_cancel_keyboard()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f'{code}万内', callback_data=f'yampendamt:{code}')
         for code in PENDING_AMOUNT_PRESETS],
        [InlineKeyboardButton('其他', callback_data='yampendamt:other'),
         InlineKeyboardButton('取消', callback_data='yamcardpickcancel')],
    ])


def _remember_missing_prompt(pending, sent):
    mid = getattr(sent, 'message_id', None)
    if not isinstance(pending, dict) or not isinstance(mid, int):
        return
    ids = [i for i in (pending.get('missing_prompt_ids') or []) if i != mid]
    ids.append(mid)
    pending['missing_prompt_ids'] = ids[-10:]


async def _clear_missing_prompts(bot, gid, pending, keep=None):
    """Remove buttons from earlier 还缺少 prompts of this collection (except `keep`)."""
    if not isinstance(pending, dict):
        return
    for mid in list(pending.get('missing_prompt_ids') or []):
        if keep is not None and mid == keep:
            continue
        await _set_markup_by_id(bot, gid, mid, None)


async def cancel_archive_input(update, context):
    """[❌ 取消] on 卡资料 新增 / 修改 prompt: clear pending input and delete prompt."""
    query = update.callback_query
    if not query or not query.message:
        return
    chat_id, bid, uid = query.message.chat_id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        await _write(db, _archive_edit_key(bid, chat_id, uid), None)
        await _write(db, _private_pending_key(bid, chat_id, uid), None)
        await _write(db, _key(bid, 'card_pending', chat_id, uid), None)
        await db.commit()
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=query.message.message_id)
    except TelegramError:
        await _set_query_markup(query, None)
    await _safe_answer_query(query, '已取消')


async def arrange_archive_now(update, context):
    """💳 立即排卡 on a 卡资料 detail page: show in-place [✅ 确认排卡][❌ 取消]."""
    query = update.callback_query
    if not query or not query.data:
        return
    if _is_private(update):
        if not is_bot_admin(update.effective_user.id):
            return await _safe_answer_query(query, ADMIN_ONLY_TEXT, show_alert=True)
        return await _safe_answer_query(query, PRIVATE_ARRANGE_TEXT, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
        if await _has_active_arranged_card(db, bid, gid, items[index]):
            return await _safe_answer_query(query, '该卡在线中，请先完结或撤卡', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardok:{index}'),
        InlineKeyboardButton('❌ 取消', callback_data=f'yamcardview:{index}'),
    ]])
    await _edit_query_text(query, _identity_summary_text(items[index]), markup)
    await _safe_answer_query(query)


async def edit_archive_prompt(update, context):
    """✏️ 修改 on a 卡资料 detail page: prompt with inline [❌ 取消] button."""
    query = update.callback_query
    if not query or not query.data:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _archive_callback_item(update, context, db)
        if not got:
            return
        gid, bid, items, index, chat_id, private = got
        uid = update.effective_user.id
        item = items[index]
        if await _has_active_arranged_card(db, bid, gid, item):
            return await _safe_answer_query(query, ARRANGED_EDIT_BLOCKED_TEXT, show_alert=True)
        await _write(db, _archive_edit_key(bid, chat_id, uid), {
            'archive_gid': gid,
            'ident': _identity_id(item),
            'token': _archive_token(item),
            'msg_id': query.message.message_id if query.message else None,
            'expires': time.time() + CARD_PENDING_TTL,
        })
        await db.commit()
    try:
        sent = await context.bot.send_message(
            chat_id=chat_id,
            text=(f'<b>✏️ 修改卡资料</b>\n{_h(_identity_label(item))}\n'
                  '请回复本条消息，输入要更新的资料、身份证照片或额度。'),
            reply_to_message_id=query.message.message_id if query.message else None,
            allow_sending_without_reply=True,
            reply_markup=_input_cancel_keyboard(),
            parse_mode=HTML,
        )
        if sent and getattr(sent, 'message_id', None):
            async with asynccontextmanager(get_db)() as db:
                ed = await _read(db, _archive_edit_key(bid, chat_id, uid))
                if isinstance(ed, dict):
                    ed['prompt_msg_id'] = sent.message_id
                    await _write(db, _archive_edit_key(bid, chat_id, uid), ed)
                    await db.commit()
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _apply_archive_edit(db, context, msg, bid, gid, uid, edit_key, edit) -> bool:
    """Apply updated fields, photo, or amount to a saved 卡资料 profile."""
    text = msg.text or msg.caption or ''
    fields = _parse_card_fields(text)
    media = _media_of(msg)
    amount = _parse_amount(text) or _parse_remark_amount(text)
    if not fields and not media and not amount:
        return False
    chat_id = gid
    gid = edit.get('archive_gid') or gid
    items = await _load_archive(db, bid, gid)
    target_ident = edit.get('ident')
    target_token = edit.get('token')
    old = next((x for x in items if _identity_id(x) == target_ident), None)
    if old is None and target_token:
        old = next((x for x in items if _archive_token(x) == target_token), None)
    if old is None:
        await _write(db, edit_key, None)
        await db.commit()
        await msg.reply_text('<b>该卡资料已不存在</b>\n请重新打开「卡资料」。', parse_mode=HTML)
        return True
    if await _has_active_arranged_card(db, bid, gid, old):
        await _write(db, edit_key, None)
        await db.commit()
        await msg.reply_text(ARRANGED_EDIT_BLOCKED_HTML, parse_mode=HTML)
        return True
    updated = dict(old)
    for k in ('姓名', '银行', '卡号', '开户行'):
        if fields.get(k):
            updated[k] = fields[k]
    if fields.get('开户行') and not fields.get('银行'):
        extracted = _bank_from_branch(updated.get('开户行'))
        if extracted:
            updated['银行'] = extracted
    elif not updated.get('银行'):
        updated['银行'] = _bank_from_branch(updated.get('开户行'))
    if amount:
        updated['金额'] = amount
    if media:
        updated['photo_file_id'] = media['file_id']
        updated['photo_type'] = media.get('type') or 'photo'
    updated['ts'] = time.time()
    old_ident = _identity_id(old)
    new_ident = _identity_id(updated)
    stored = await _read(db, _archive_key(bid, gid))
    stored = [x for x in stored if isinstance(x, dict)] if isinstance(stored, list) else []
    stored = [x for x in stored if _identity_id(x) not in (old_ident, new_ident)]
    stored.insert(0, updated)
    await _write(db, _archive_key(bid, gid), stored[:200])
    deleted = await _read(db, _archive_deleted_key(bid, gid))
    deleted = list(deleted) if isinstance(deleted, list) else []
    if old_ident and old_ident != new_ident and old_ident not in deleted:
        deleted.append(old_ident)
    if new_ident and new_ident in deleted:
        deleted = [d for d in deleted if d != new_ident]
    await _write(db, _archive_deleted_key(bid, gid), deleted[-500:])
    if updated.get('photo_file_id'):
        await _save_id_photo(db, bid, updated, updated['photo_file_id'], updated.get('photo_type'))
    await _write(db, edit_key, None)
    await db.commit()
    await msg.reply_text('<b>✅ 卡资料已更新</b>\n\n' + _identity_detail_text(updated),
                         reply_markup=_archive_detail_keyboard(0, updated, chat_id != gid),
                         parse_mode=HTML)
    return True


PAIKA_ENTRY_TEXT = (
    '<b>💳 排卡</b>\n\n'
    '请选择已保存卡，或点「录入新卡」\n'
    '也可直接发送：\n'
    '· 卡信息\n'
    '· 身份证照片\n'
    '· 额度\n\n'
    '30 分钟内有效'
)
PAIKA_PAGE_SIZE = 6  # 2 columns x 3 rows


def _paika_card_label(item) -> str:
    """排卡 entry button: 姓名 · 银行简称 (short bank name, never card digits)."""
    item = item or {}
    name = (item.get('姓名') or '').strip()
    bank = _short_bank_name(_card_bank(item))
    if name and bank:
        return f'{name} · {bank}'
    return name or bank or '未命名'


def _paika_pages(items) -> int:
    return max(1, (len(items) + PAIKA_PAGE_SIZE - 1) // PAIKA_PAGE_SIZE)


def _saved_identity_keyboard(items, page=0, arranged_keys=None):
    """排卡 entry: 2-column saved cards (6 per page), optional pager, [➕ 录入新卡] [取消]/[完成].

    Cards already arranged in the current 19:00 business day are prefixed with ✅.
    Once at least one card is arranged from this panel, [取消] becomes [完成].
    """
    items = list(items or [])
    arranged_keys = set(arranged_keys or ())
    pages = _paika_pages(items)
    page = min(max(int(page or 0), 0), pages - 1)
    lo = page * PAIKA_PAGE_SIZE
    buttons = []
    for i, x in enumerate(items[lo:lo + PAIKA_PAGE_SIZE], lo):
        label = _paika_card_label(x)
        if _picker_item_arranged(x, arranged_keys):
            label = '✅ ' + label
        buttons.append(InlineKeyboardButton(label, callback_data=f'yamcardsel:{i}'))
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if pages > 1:
        rows.append([
            InlineKeyboardButton('‹ 上一页', callback_data=f'yamcardpickpage:{max(0, page - 1)}'),
            InlineKeyboardButton(f'{page + 1}/{pages}', callback_data='yamcardpicknoop'),
            InlineKeyboardButton('下一页 ›', callback_data=f'yamcardpickpage:{min(pages - 1, page + 1)}'),
        ])
    rows.append([
        InlineKeyboardButton('➕ 录入新卡', callback_data='yamcardnew'),
        InlineKeyboardButton('完成' if arranged_keys else '取消', callback_data='yamcardpickcancel'),
    ])
    return InlineKeyboardMarkup(rows)


def _picker_item_arranged(item, arranged_keys) -> bool:
    if not arranged_keys:
        return False
    nb = _name_bank_key(item)
    ident = _identity_id(item)
    digits = _digits((item or {}).get('卡号'))
    return bool((nb and nb in arranged_keys) or (ident and ident in arranged_keys)
                or (digits and ('#' + digits) in arranged_keys))


async def _arranged_today_keys(db, bid, gid) -> set:
    """Keys (姓名|银行, identity, #卡号) of cards still online in the current 19:00 business day."""
    start, end = _business_window()
    lo, hi = start.timestamp(), end.timestamp()
    confirmed = set()
    pauses = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(_key(bid, 'pause') + ':', autoescape=True)))).all()
    for row in pauses:
        try:
            req = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(req, dict) and req.get('confirmed'):
            if req.get('source') == gid:
                confirmed.add(req.get('original'))
            elif req.get('peer') == gid:
                mapped = await _read(db, _key(bid, 'msg', req.get('source'), req.get('original')))
                if isinstance(mapped, dict):
                    confirmed.add(mapped.get('message'))
    keys = set()
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not card.get('arranged'):
            continue
        try:
            original_id = int(row.key.rsplit(':', 1)[1])
        except ValueError:
            continue
        if _is_withdrawn(card) or _is_completed(card) or original_id in confirmed or card.get('voided'):
            continue
        ts = card.get('arranged_at')
        if not ts:
            link = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == _key(bid, 'msg', gid, original_id)))
            ts = _db_utc_epoch(link.created_at) if link is not None else None
        if not ts or not (lo <= ts < hi):
            continue
        cdata = card.get('data') or {}
        nb = _name_bank_key(cdata)
        if nb:
            keys.add(nb)
        ident = _identity_id(cdata)
        if ident:
            keys.add(ident)
        digits = _digits(cdata.get('卡号'))
        if digits:
            keys.add('#' + digits)
    return keys


def _picker_panel_key(bid, gid, uid):
    return _key(bid, 'paika_panel', gid, uid)


async def _refresh_picker_panel(bot, db, bid, gid, uid, panel_id, page=0):
    """Re-render the 排卡 picker in place (✅ marks + 完成). Never raises."""
    if not panel_id:
        return
    items = await _load_archive(db, bid, gid)
    if not items:
        return
    keys = await _arranged_today_keys(db, bid, gid)
    try:
        await bot.edit_message_reply_markup(
            chat_id=gid, message_id=panel_id,
            reply_markup=_saved_identity_keyboard(items, page, keys))
    except Exception:
        pass


async def _remember_picker(db, bid, gid, uid, panel_id, page=0):
    if isinstance(panel_id, int):
        await _write(db, _picker_panel_key(bid, gid, uid), {'msg': panel_id, 'page': int(page or 0)})


def _identity_summary_text(item) -> str:
    card = _mask_card(item.get('卡号') or '')
    amount = str(item.get('金额') or '').strip() or '未填写'
    lines = [
        '<b>💳 确认排卡</b>',
        '',
        f"姓　名　{_h(item.get('姓名') or '—')}",
        f"银　行　{_h(_card_bank(item) or '—')}",
        f"卡　号　{_h(card or '—')}",
        f"开户行　{_h(item.get('开户行') or '—')}",
        '',
        f"额　度　{_h(amount)}",
    ]
    return '\n'.join(lines)

def _confirm_keyboard(index):
    """排卡 saved-card confirmation: [✅ 确认排卡] [✏️ 修改额度] / [‹ 返回] [取消]."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton('✅ 确认排卡', callback_data=f'yamcardok:{index}'),
            InlineKeyboardButton('✏️ 修改额度', callback_data=f'yamcardedit:{index}'),
        ],
        [
            InlineKeyboardButton('‹ 返回', callback_data=f'yamcardpickback:{index}'),
            InlineKeyboardButton('取消', callback_data='yamcardpickcancel'),
        ],
    ])


async def _identity_pending(db, bid, pair, item, uid_amount=None):
    data = {k: item.get(k, '') or '' for k in ('姓名', '银行', '卡号', '开户行', '备注')}
    if not data.get('银行'):
        data['银行'] = _bank_from_branch(data.get('开户行'))
    pending = {'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
               'data': data, 'has_photo': False, 'amount': uid_amount}
    if item.get('photo_file_id'):
        pending.update(has_photo=True, photo_new=False, photo_from_archive=True,
                       photo_file_id=item.get('photo_file_id'), photo_type=item.get('photo_type') or 'photo')
    else:
        saved = await _lookup_id_photo(db, bid, data)
        if saved:
            pending.update(has_photo=True, photo_new=False,
                           photo_file_id=saved.get('file_id'), photo_type=saved.get('type') or 'photo')
    return pending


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


async def paika_entry_page(update, context):
    """‹ 上一页 / 下一页 › on the 排卡 entry: re-render that page in place."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        try:
            page = int(query.data.split(':')[1])
        except (ValueError, IndexError, AttributeError):
            page = 0
        items = await _load_archive(db, bid, gid)
        keys = await _arranged_today_keys(db, bid, gid)
        if query.message:
            await _remember_picker(db, bid, gid, uid, query.message.message_id, page)
            await db.commit()
    if not items:
        return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
    try:
        await query.edit_message_reply_markup(reply_markup=_saved_identity_keyboard(items, page, keys))
    except TelegramError:
        pass  # same page / unchanged markup: answer quietly
    await _safe_answer_query(query)


async def paika_entry_noop(update, context):
    """[1/2] page indicator on the 排卡 entry: acknowledge only."""
    query = update.callback_query
    if query:
        await _safe_answer_query(query)


async def cancel_paika_entry(update, context):
    """[取消] on the 排卡 entry: clear this user's pending 排卡 session and mark 已取消."""
    query = update.callback_query
    if not query or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        await _write(db, _key(bid, 'card_pending', gid, uid), None)
        panel = await _read(db, _picker_panel_key(bid, gid, uid))
        await _write(db, _picker_panel_key(bid, gid, uid), None)
        keys = await _arranged_today_keys(db, bid, gid)
        await db.commit()
    on_panel = bool(isinstance(panel, dict) and panel.get('msg') == query.message.message_id)
    if on_panel and keys:
        # [完成] after arranging from the picker: remove the panel cleanly.
        try:
            await context.bot.delete_message(chat_id=gid, message_id=query.message.message_id)
        except Exception:
            try:
                await query.edit_message_text('已完成')
            except TelegramError:
                pass
        return await _safe_answer_query(query, '已完成')
    try:
        await query.edit_message_text('已取消')
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
    await _safe_answer_query(query, '已取消')


async def back_to_paika_entry(update, context):
    """[‹ 返回] on the saved-card confirmation: restore the 排卡 entry list on that card's page."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        index = _cb_index(query) or 0
        items = await _load_archive(db, bid, gid)
        if not items:
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        # Keep an in-progress collection; otherwise make sure direct typing still works.
        pending_key = _key(bid, 'card_pending', gid, uid)
        pending = await _read(db, pending_key)
        if (not isinstance(pending, dict) or pending.get('pair') != pair['id']
                or pending.get('expires', 0) + CARD_PENDING_GRACE < time.time()):
            await _write(db, pending_key, {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
    page = max(0, index) // PAIKA_PAGE_SIZE
    async with asynccontextmanager(get_db)() as db:
        keys = await _arranged_today_keys(db, bid, gid)
    try:
        await query.edit_message_text(PAIKA_ENTRY_TEXT,
                                      reply_markup=_saved_identity_keyboard(items, page, keys),
                                      parse_mode=HTML)
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def select_saved_identity(update, context):
    """Saved-card button on the 排卡 picker: arrange it right away and keep the picker open.

    The picker is refreshed in place: cards arranged in the current business day get a ✅
    prefix and [取消] becomes [完成]. Clicking an already arranged card only shows a toast.
    """
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        item = items[index]
        panel_id = query.message.message_id if query.message else None
        page = max(0, index) // PAIKA_PAGE_SIZE
        await _remember_picker(db, bid, gid, uid, panel_id, page)
        await db.commit()
        if await _has_active_arranged_card(db, bid, gid, item) or await _has_active_same_name_bank(db, bid, gid, item):
            await _refresh_picker_panel(context.bot, db, bid, gid, uid, panel_id, page)
            return await _safe_answer_query(query, '该卡今日已在排卡中，无需重复排卡', show_alert=False)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        pending = await _identity_pending(db, bid, pair, item, item.get('金额') or None)
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            nb_key = (gid, _name_bank_key(item) or f'msg:{panel_id}')
            if nb_key in _REARRANGE_INFLIGHT:
                return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
            _REARRANGE_INFLIGHT.add(nb_key)
            try:
                if await _has_active_same_name_bank(db, bid, gid, item):
                    await _refresh_picker_panel(context.bot, db, bid, gid, uid, panel_id, page)
                    return await _safe_answer_query(query, '该卡今日已在排卡中，无需重复排卡')
                ok, toast = await _direct_arrange_card(
                    db, query.message, bid, gid, uid, pair, pending, panel_id or query.message.message_id,
                    context, standalone=True, key_by_notice=True)
            finally:
                _REARRANGE_INFLIGHT.discard(nb_key)
            # Keep the picker: restore an empty collection session and refresh ✅ marks.
            await _write(db, _key(bid, 'card_pending', gid, uid), {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
            await _refresh_picker_panel(context.bot, db, bid, gid, uid, panel_id, page)
            return await _safe_answer_query(query, toast if ok else toast, show_alert=not ok)
        # Incomplete saved card: ask for the missing parts in a separate prompt, keep the picker.
        pending['picker_msg_id'] = panel_id
        pending['picker_page'] = page
        pending['_key'] = _key(bid, 'card_pending', gid, uid)
        await _write(db, pending['_key'], pending)
        await db.commit()
        try:
            sent = await context.bot.send_message(
                chat_id=gid, text=_missing_text(missing), parse_mode=HTML,
                reply_markup=_missing_keyboard(missing))
        except TelegramError:
            sent = None
        _remember_missing_prompt(pending, sent)
        pending.pop('_key', None)
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        await _safe_answer_query(query)


async def new_card_entry(update, context):
    """录入新卡: start the original fresh collection flow."""
    query = update.callback_query
    if not query:
        return
    private = _is_private(update)
    async with asynccontextmanager(get_db)() as db:
        if private:
            scope = await _archive_scope(update, context, db, callback=True)
            if not scope:
                return
            chat_id, archive_gid, bid, uid, private = scope
            await _write(db, _private_pending_key(bid, chat_id, uid), {
                'archive_only': True, 'archive_gid': archive_gid,
                'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
        else:
            ids = await _callback_guard(update, context, db)
            if not ids:
                return
            gid, bid, uid = ids
            pair = await _active_pair(db, bid, gid)
            if not pair:
                return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
            await _write(db, _key(bid, 'card_pending', gid, uid), {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
            await db.commit()
    try:
        if private:
            await query.edit_message_text(
                '<b>✏️ 新增卡资料</b>\n请发送卡信息（姓名 / 银行 / 卡号 / 开户行）和身份证照片，额度可选。',
                reply_markup=_input_cancel_keyboard(),
                parse_mode=HTML,
            )
        else:
            await query.edit_message_text(
                '<b>✏️ 新增卡资料</b>\n请发送卡信息（姓名 / 银行 / 卡号 / 开户行）、身份证照片和额度。',
                reply_markup=_input_cancel_keyboard(),
                parse_mode=HTML,
            )
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _direct_arrange_card(db, msg, bid, gid, uid, pair, pending, source_id, context,
                               standalone=False, prompt_ids=(), key_by_notice=False):
    """One-step direct arrange for a confirmed saved card: issue immutable 4-line A card + B card."""
    data = dict(pending.get('data') or {})
    data['金额'] = pending.get('amount') or ''
    if pending.get('photo_new'):
        await _save_id_photo(db, bid, data, pending.get('photo_file_id'), pending.get('photo_type'))
    _fill_bank(data)
    pair_id = pair['id']
    file_id = pending.get('photo_file_id')
    media_type = pending.get('photo_type') or 'photo'
    # Picker clicks reuse the same panel message, so key the card by its own A message id.
    a_markup = None if key_by_notice else _card_keyboard(pair_id, source_id, arranged=True, data=data)
    notice = None
    notice_media = None
    if standalone and context is not None:
        notice, notice_media = await _send_standalone_card(
            context.bot, gid, file_id, media_type, _card_text(data), a_markup)
        if notice is None:
            return False, '排卡发送失败，请稍后重试'
        await _delete_missing_prompts(context.bot, gid, pending, prompt_ids)
    else:
        if file_id:
            try:
                if media_type == 'document' and hasattr(msg, 'reply_document'):
                    notice = await msg.reply_document(document=file_id, caption=_card_text(data), reply_markup=a_markup)
                    notice_media = 'document'
                elif hasattr(msg, 'reply_photo'):
                    notice = await msg.reply_photo(photo=file_id, caption=_card_text(data), reply_markup=a_markup)
                    notice_media = 'photo'
            except Exception as exc:
                notice = None
                logger.warning('Direct arrange photo send failed in A (%s: %s); falling back to plain text',
                               type(exc).__name__, exc)
        if notice is None:
            try:
                notice = await msg.reply_text(_card_text(data), reply_markup=a_markup)
            except TelegramError:
                return False, '排卡发送失败，请稍后重试'

    if key_by_notice:
        source_id = notice.message_id
        a_markup = _card_keyboard(pair_id, source_id, arranged=True, data=data)
        await _set_markup_by_id(context.bot, gid, notice.message_id, a_markup)

    # Send immutable 4-line synced card to peer group
    note_text = _card_text(data, arranged=True, b_group=True)
    note_markup = _b_note_keyboard(pair_id, source_id, data)
    note = None
    note_media = None
    if file_id:
        try:
            if media_type == 'document':
                note = await context.bot.send_document(
                    chat_id=pair['peer'], document=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'document'
            else:
                note = await context.bot.send_photo(
                    chat_id=pair['peer'], photo=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'photo'
        except Exception as exc:
            note = None
            logger.warning('Direct arrange photo send failed in peer (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if note is None:
        try:
            note = await context.bot.send_message(
                chat_id=pair['peer'], text=note_text, reply_markup=note_markup)
        except TelegramError:
            # Peer send failed: keep A card as draft with retry button so operator can retry cleanly.
            card_doc = {
                'id': pair_id, 'peer': pair['peer'], 'notice': notice.message_id,
                'data': data, 'arranged': False,
                'photo_file_id': file_id, 'photo_type': pending.get('photo_type'),
                'photo_reused': not pending.get('photo_new'), 'notice_media': notice_media,
            }
            await _write(db, _key(bid, 'card', gid, source_id), card_doc)
            pending_key = pending.get('_key') or _key(bid, 'card_pending', gid, uid)
            await _write(db, pending_key, None)
            await db.commit()
            await _set_markup_by_id(context.bot, gid, notice.message_id, _arrange_retry_keyboard(pair_id, source_id))
            await _archive_card(db, bid, gid, data, pending)
            return False, '排卡发送失败，请稍后重试'

    now_ts = time.time()
    card_doc = {
        'id': pair_id, 'peer': pair['peer'], 'notice': notice.message_id,
        'data': data, 'arranged': True, 'record_only': False,
        'note': note.message_id, 'notes': [note.message_id],
        'arranged_at': now_ts, 'note_media': note_media,
        'photo_file_id': file_id, 'photo_type': pending.get('photo_type'),
        'photo_reused': not pending.get('photo_new'), 'notice_media': notice_media,
    }
    await _write(db, _key(bid, 'msg', gid, source_id),
                 {'id': pair_id, 'peer': pair['peer'], 'message': note.message_id})
    await _write(db, _key(bid, 'msg', pair['peer'], note.message_id),
                 {'id': pair_id, 'peer': gid, 'message': source_id})
    await _write(db, _key(bid, 'card', gid, source_id), card_doc)
    pending_key = pending.get('_key') or _key(bid, 'card_pending', gid, uid)
    await _write(db, pending_key, None)
    await db.commit()
    await _archive_card(db, bid, gid, data, pending)
    await _refresh_day_lists(context.bot, db, bid, gid)
    return True, '已排卡，等待派单'


async def confirm_saved_identity(update, context):
    """确认排卡: one-step direct arrange from saved info, photo and amount (no extra draft)."""
    query = update.callback_query
    if not query or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        item = items[index]
        if await _has_active_arranged_card(db, bid, gid, item) or await _has_active_same_name_bank(db, bid, gid, item):
            return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
        pending = await _identity_pending(db, bid, pair, item, item.get('金额') or None)
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            nb_key = (gid, _name_bank_key(item) or f'msg:{query.message.message_id}')
            if nb_key in _REARRANGE_INFLIGHT:
                return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
            lock = _key(bid, 'card_confirm', gid, query.message.message_id)
            if await _read(db, lock):
                return await _safe_answer_query(query, '已发起排卡，请勿重复点击', show_alert=True)
            _REARRANGE_INFLIGHT.add(nb_key)
            try:
                if await _has_active_same_name_bank(db, bid, gid, item):
                    return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
                await _write(db, lock, {'ts': time.time(), 'by': uid})
                await db.commit()
                try:
                    await query.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                ok, toast = await _direct_arrange_card(
                    db, query.message, bid, gid, uid, pair, pending, query.message.message_id, context)
                await _safe_answer_query(query, toast, show_alert=not ok)
            finally:
                _REARRANGE_INFLIGHT.discard(nb_key)
            return
        _remember_missing_prompt(pending, query.message)
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        try:
            await query.edit_message_text(_missing_text(missing), parse_mode=HTML,
                                          reply_markup=_missing_keyboard(missing))
        except TelegramError:
            pass
        await _safe_answer_query(query)


async def edit_saved_amount(update, context):
    """修改额度: strictly bind saved card to (gid, uid, card_identity) and wait for new amount only."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        item = items[index]
        pending = await _identity_pending(db, bid, pair, item, None)
        pending['saved_amount_only'] = True
        pending['owner_uid'] = uid
        pending['card_identity'] = _identity_id(item)
        pending['prompt_msg_id'] = query.message.message_id if query.message else None
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        last = item.get('金额')
        hint = f'（上次额度：{last}）' if last else ''
    try:
        await query.edit_message_text(
            f'<b>修改额度</b>\n\n请发送新的额度{_h(hint)}，收到后直接排卡。\n30 分钟内有效。',
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton('‹ 返回', callback_data=f'yamcardamtback:{index}'),
                InlineKeyboardButton('取消', callback_data='yamcardpickcancel'),
            ]]))
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def back_from_saved_amount(update, context):
    """[‹ 返回] on the 修改额度 prompt: back to that card's 请确认排卡信息 and drop the amount-waiting state."""
    query = update.callback_query
    if not query:
        return
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await _safe_answer_query(query, '排卡功能未开启，无法排卡', show_alert=True)
        index = _cb_index(query)
        items = await _load_archive(db, bid, gid)
        if index is None or index >= len(items):
            return await _safe_answer_query(query, '卡资料已更新，请重新发送「排卡」', show_alert=True)
        # Replace the saved-card amount-edit pending with the plain 排卡 entry session,
        # so a number typed later cannot generate this saved card.
        await _write(db, _key(bid, 'card_pending', gid, uid), {
            'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
            'data': {}, 'has_photo': False, 'amount': None})
        await db.commit()
        text = _identity_summary_text(items[index])
    try:
        await query.edit_message_text(text, reply_markup=_confirm_keyboard(index), parse_mode=HTML)
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def start_collect_card(update, context):
    """Send 排卡 to start collecting. Reply to existing info, or send info next.

    A card is generated only when 卡信息 + 身份证照片 + 额度 are all present
    (a stored ID photo for the same 姓名/卡号 counts as the photo).
    """
    if not _group(update):
        return
    msg, gid, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if _is_b_group(gid):
            return await msg.reply_text(A_GROUP_ONLY_TEXT)
        if not await is_operator(uid, gid, db):
            return await msg.reply_text('<b>无法排卡</b>\n只有授权操作人可以排卡。', parse_mode=HTML)
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await msg.reply_text('<b>无法排卡</b>\n排卡功能未开启，无法排卡。', parse_mode=HTML)
        if not msg.reply_to_message:
            saved = await _load_archive(db, bid, gid)
            if saved:
                await _write(db, _key(bid, 'card_pending', gid, uid), {
                    'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                    'data': {}, 'has_photo': False, 'amount': None})
                await db.commit()
                sent = await msg.reply_text(
                    PAIKA_ENTRY_TEXT,
                    reply_markup=_saved_identity_keyboard(
                        saved, 0, await _arranged_today_keys(db, bid, gid)), parse_mode=HTML)
                await _remember_picker(db, bid, gid, uid, getattr(sent, 'message_id', None), 0)
                await db.commit()
                return
        pending = {'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                   'data': {}, 'has_photo': False, 'amount': None}
        source_id = msg.message_id
        if msg.reply_to_message:
            _absorb(pending, msg.reply_to_message)
            source_id = msg.reply_to_message.message_id
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            if await _finish_card(db, msg, bid, gid, uid, pair, pending, source_id, context):
                return
            return
        sent = None
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()
        if msg.reply_to_message:
            sent = await msg.reply_text(_missing_text(missing), parse_mode=HTML,
                                        reply_markup=_missing_keyboard(missing))
        else:
            await msg.reply_text(
                '<b>💳 排卡</b>\n\n'
                '请直接发送：\n'
                '· 卡信息\n'
                '· 身份证照片\n'
                '· 额度\n\n'
                '30 分钟内有效', parse_mode=HTML, reply_markup=_paika_cancel_keyboard())
        _remember_missing_prompt(pending, sent)
        await _write(db, _key(bid, 'card_pending', gid, uid), pending)
        await db.commit()


async def collect_card_info(update, context):
    """While collection is pending, gather card info, ID photo and amount from later messages.

    The pending collection belongs to the group: any member may continue one started by
    another operator. Each accepted partial submission refreshes the 30-minute TTL, and a
    collection that expired less than 24h ago is resumed instead of silently ignored.
    """
    if not _group(update):
        return
    msg, gid, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    text = msg.text or msg.caption or ''
    if text.strip() in ('排卡', '撤卡'):
        return
    if msg.reply_to_message:
        await relay_b_card_reply(update, context)
    if _is_b_group(gid):
        return
    async with asynccontextmanager(get_db)() as db:
        edit_key = _amt_edit_key(bid, gid, uid)
        edit = await _read(db, edit_key)
        if isinstance(edit, dict) and edit.get('expires', 0) >= time.time():
            if await _apply_amount_edit(db, context, msg, bid, gid, uid, edit_key, edit):
                return
        day_key = _day_note_key(bid, gid, uid)
        day_edit = await _read(db, day_key)
        if isinstance(day_edit, dict) and day_edit.get('expires', 0) >= time.time():
            if await _apply_day_remark(db, context, msg, bid, gid, uid, day_key, day_edit):
                return
        arch_edit_key = _archive_edit_key(bid, gid, uid)
        arch_edit = await _read(db, arch_edit_key)
        if isinstance(arch_edit, dict) and arch_edit.get('expires', 0) >= time.time():
            if await _apply_archive_edit(db, context, msg, bid, gid, uid, arch_edit_key, arch_edit):
                return
        own_key = _key(bid, 'card_pending', gid, uid)
        pending_key, pending = own_key, await _read(db, own_key)
        if not isinstance(pending, dict):
            pending_key, pending = await _find_group_pending(db, bid, gid, exclude_key=own_key)
        if not isinstance(pending, dict):
            if _looks_like_amount_attempt(text) and re.search(r'(?:金额|额度|备注)', text):
                await msg.reply_text('<b>当前没有进行中的排卡收录</b>\n请先发送「排卡」开始收录。', parse_mode=HTML)
            return
        now = time.time()
        expires = pending.get('expires', 0)
        if expires + CARD_PENDING_GRACE < now:
            if _looks_like_amount_attempt(text) and re.search(r'(?:金额|额度|备注)', text):
                await msg.reply_text('<b>排卡收录已超时</b>\n请重新发送「排卡」后再发送资料。', parse_mode=HTML)
            return
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pending.get('pair'):
            return
        pending.setdefault('data', {})
        if pending.get('saved_amount_only'):
            # Strict saved-card amount edit: bound to owner_uid & card_identity, ignore media/profiles/casual chat.
            if pending.get('owner_uid') not in (None, uid) or _is_media_message(msg):
                return
            if _has_card_info(_parse_card_fields(text)):
                return  # never overwrite saved card fields with another person's profile
            new_amt = _parse_amount(text)
            replied = getattr(msg, 'reply_to_message', None)
            replied_to_prompt = bool(replied and pending.get('prompt_msg_id')
                                     and replied.message_id == pending['prompt_msg_id'])
            if not new_amt:
                if replied_to_prompt:
                    await msg.reply_text('<b>⚠️ 额度格式不正确</b>\n请发送额度（如 5万内 或 8）。', parse_mode=HTML)
                return
            if await _has_active_same_name_bank(db, bid, gid, pending.get('data') or {}):
                await _write(db, pending_key, None)
                await db.commit()
                await msg.reply_text(DUPLICATE_ACTIVE_TEXT)
                return
            pending['amount'] = new_amt
            pending['_key'] = pending_key
            photo_ok = await _resolve_photo(db, bid, pending)
            missing = _missing(pending, photo_ok)
            if not missing:
                await _clear_missing_prompts(context.bot, gid, pending)
                prompts = list(pending.get('missing_prompt_ids') or [])
                if isinstance(pending.get('prompt_msg_id'), int):
                    prompts.append(pending['prompt_msg_id'])
                ok, err = await _direct_arrange_card(
                    db, msg, bid, gid, uid, pair, pending, msg.message_id, context)
                if ok and prompts:
                    await _delete_missing_prompts(context.bot, gid, {'missing_prompt_ids': prompts})
                if not ok:
                    await msg.reply_text(err)
                elif pending.get('picker_msg_id'):
                    await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                                pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                return
            pending.pop('_key', None)
            pending.pop('saved_amount_only', None)
            await _clear_missing_prompts(context.bot, gid, pending)
            sent = await msg.reply_text(_missing_text(missing), parse_mode=HTML,
                                        reply_markup=_missing_keyboard(missing))
            _remember_missing_prompt(pending, sent)
            await _write(db, pending_key, pending)
            await db.commit()
            return
        if not _absorb(pending, msg):
            return  # unrelated message: leave it to the normal handlers
        pending['expires'] = now + CARD_PENDING_TTL
        pending['_key'] = pending_key
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing(pending, photo_ok)
        if not missing:
            pending.pop('_key', None)
            pending['_key'] = pending_key
            await _clear_missing_prompts(context.bot, gid, pending)
            if pending.get('picker_msg_id'):
                # Completed a saved card picked from the 排卡 picker: arrange directly, keep picker.
                ok, err = await _direct_arrange_card(
                    db, msg, bid, gid, uid, pair, pending, msg.message_id, context,
                    standalone=True, key_by_notice=True)
                if not ok:
                    await msg.reply_text(err)
                await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                            pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                return
            had_prompt = bool(pending.get('missing_prompt_ids'))
            prompts = list(pending.get('missing_prompt_ids') or [])
            ok = await _finish_card(db, msg, bid, gid, uid, pair, pending, msg.message_id, context)
            if ok and had_prompt:
                await _delete_missing_prompts(context.bot, gid, {'missing_prompt_ids': prompts})
            return
        pending.pop('_key', None)
        await _clear_missing_prompts(context.bot, gid, pending)
        prefix = '已恢复之前超时的收录。\n\n' if expires < now else ''
        sent = await msg.reply_text(prefix + _missing_text(missing), parse_mode=HTML,
                                    reply_markup=_missing_keyboard(missing))
        _remember_missing_prompt(pending, sent)
        await _write(db, pending_key, pending)
        await db.commit()


async def pending_amount_preset(update, context):
    """[3万内]/[5万内]/[10万内]/[其他] on a 还缺少：额度 prompt of a pending 排卡 collection."""
    query = update.callback_query
    if not query or not query.message:
        return
    try:
        code = (query.data or '').split(':')[1]
    except IndexError:
        code = ''
    if code not in PENDING_AMOUNT_PRESETS and code != 'other':
        return await _safe_answer_query(query, '额度无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        ids = await _callback_guard(update, context, db)
        if not ids:
            return
        gid, bid, uid = ids
        own_key = _key(bid, 'card_pending', gid, uid)
        pending_key, pending = own_key, await _read(db, own_key)
        if not isinstance(pending, dict):
            pending_key, pending = await _find_group_pending(db, bid, gid, exclude_key=own_key)
        pair = await _active_pair(db, bid, gid)
        now = time.time()
        if (not isinstance(pending, dict) or pending.get('expires', 0) < now
                or not pair or pair['id'] != pending.get('pair')):
            await _set_query_markup(query, None)
            return await _safe_answer_query(query, PENDING_AMOUNT_EXPIRED_TOAST, show_alert=True)
        pending.setdefault('data', {})
        if code == 'other':
            pending['expires'] = now + CARD_PENDING_TTL
            _remember_missing_prompt(pending, query.message)
            await _write(db, pending_key, pending)
            await db.commit()
            text = '<b>请输入额度</b>（如 8万内、20万内 或直接发数字）\n30 分钟内有效。'
            try:
                await query.edit_message_text(text, parse_mode=HTML, reply_markup=_paika_cancel_keyboard())
            except TelegramError:
                pass
            return await _safe_answer_query(query)
        if pending_key in _PENDING_AMOUNT_INFLIGHT:
            return await _safe_answer_query(query, '正在生成卡片，请勿重复点击', show_alert=True)
        _PENDING_AMOUNT_INFLIGHT.add(pending_key)
        try:
            amount = f'{code}万内'
            saved_only = bool(pending.get('saved_amount_only'))
            if saved_only and pending.get('owner_uid') not in (None, uid):
                return await _safe_answer_query(query, '仅限发起修改额度的操作人', show_alert=True)
            if saved_only and await _has_active_same_name_bank(db, bid, gid, pending.get('data') or {}):
                await _write(db, pending_key, None)
                await db.commit()
                await _clear_missing_prompts(context.bot, gid, pending)
                await _set_query_markup(query, None)
                await query.message.reply_text(DUPLICATE_ACTIVE_TEXT)
                return await _safe_answer_query(query)
            pending['amount'] = amount
            pending['data']['金额'] = amount
            pending['_key'] = pending_key
            photo_ok = await _resolve_photo(db, bid, pending)
            missing = _missing(pending, photo_ok)
            if not missing:
                await _clear_missing_prompts(context.bot, gid, pending)
                await _set_query_markup(query, None)
                if saved_only:
                    ok, err = await _direct_arrange_card(
                        db, query.message, bid, gid, uid, pair, pending, query.message.message_id, context,
                        standalone=True, prompt_ids=(query.message.message_id,))
                    if not ok:
                        await query.message.reply_text(err)
                    elif pending.get('picker_msg_id'):
                        await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                                    pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                    return await _safe_answer_query(query, '已排卡，等待派单' if ok else None)
                ok = await _finish_card(
                    db, query.message, bid, gid, uid, pair, pending, query.message.message_id, context,
                    standalone=True, prompt_ids=(query.message.message_id,))
                if ok and pending.get('picker_msg_id'):
                    await _refresh_picker_panel(context.bot, db, bid, gid, uid,
                                                pending.get('picker_msg_id'), pending.get('picker_page') or 0)
                if not ok:
                    pending.pop('_key', None)
                    await _write(db, pending_key, pending)
                    await db.commit()
                    return await _safe_answer_query(query, '卡片发送失败，请稍后重试', show_alert=True)
                return await _safe_answer_query(query, f'已改为 {amount}')
            # Still missing something else (e.g. photo removed meanwhile): keep collecting.
            pending.pop('_key', None)
            if saved_only:
                pending.pop('saved_amount_only', None)
            await _clear_missing_prompts(context.bot, gid, pending)
            await _set_query_markup(query, None)
            sent = await query.message.reply_text(_missing_text(missing), parse_mode=HTML,
                                                  reply_markup=_missing_keyboard(missing))
            _remember_missing_prompt(pending, sent)
            await _write(db, pending_key, pending)
            await db.commit()
            return await _safe_answer_query(query, f'已改为 {amount}')
        finally:
            _PENDING_AMOUNT_INFLIGHT.discard(pending_key)


async def arrange_card_prompt(update, context):
    """[💳 立即排卡] on draft master card: show in-place [✅ 确认排卡][❌ 取消]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '仅限授权操作人', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not card or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
        if card.get('voided'):
            return await _safe_answer_query(query, '该卡已作废', show_alert=True)
    await _set_query_markup(query, _arrange_confirm_keyboard(pair_id, original_id))
    await _safe_answer_query(query)


async def arrange_card_cancel(update, context):
    """[❌ 取消] on draft master card arrange confirmation: restore draft buttons."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    gid, bid = update.effective_chat.id, context.bot.id
    async with asynccontextmanager(get_db)() as db:
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or card.get('arranged') or card.get('voided'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
        markup = _card_keyboard(
            pair_id, original_id, arranged=False, data=card.get('data'),
            record_only=bool(card.get('record_only')),
        )
    await _set_query_markup(query, markup)
    await _safe_answer_query(query, '已取消')


async def void_card_prompt(update, context):
    """[作废重录] on draft master card: show [✅ 确认作废][❌ 取消]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '仅限授权操作人', show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or card.get('arranged') or card.get('voided'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
    await _set_query_markup(query, _void_confirm_keyboard(pair_id, original_id))
    await _safe_answer_query(query)


async def confirm_void_card(update, context):
    """[✅ 确认作废] on draft master card: mark voided, set [🚫 已作废], reply prompt."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '仅限授权操作人', show_alert=True)
        key = _key(bid, 'card', gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict) or card.get('arranged'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST)
        card['voided'] = True
        await _write(db, key, card)
        await _clear_amount_edits(db, bid, gid, original_id)
        # Reopen collection so the next card info / photo / amount is picked up right away.
        pair = await _active_pair(db, bid, gid)
        if pair and pair['id'] == pair_id:
            await _write(db, _key(bid, 'card_pending', gid, uid), {
                'pair': pair['id'], 'expires': time.time() + CARD_PENDING_TTL,
                'data': {}, 'has_photo': False, 'amount': None})
        await db.commit()
    await _set_query_markup(query, _voided_card_keyboard(card.get('data') or {}))
    try:
        await context.bot.send_message(
            chat_id=gid, text='请重新发送图片和资料',
            reply_to_message_id=query.message.message_id, allow_sending_without_reply=True,
            reply_markup=_paika_cancel_keyboard(),
        )
    except TelegramError:
        pass
    await _safe_answer_query(query, '已作废')


async def cancel_void_card(update, context):
    """[❌ 取消] on draft master card void confirmation: restore draft buttons."""
    await arrange_card_cancel(update, context)


async def arrange_card(update, context):
    """Confirm arrange: briefly show [⌛ 排卡中], sync to B, update button & send plain receipt."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '仅限授权操作人', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not card or card['notice'] != query.message.message_id:
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, '排卡中')
        if card.get('voided'):
            return await _safe_answer_query(query, '该卡已作废', show_alert=True)
        if card.get('cancelled'):
            return await _safe_answer_query(query, '已取消排卡', show_alert=True)
        if await _has_active_same_name_bank(db, bid, gid, card.get('data') or {}):
            return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
        flight = (gid, original_id)
        if flight in _ARRANGING_INFLIGHT:
            return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
        _ARRANGING_INFLIGHT.add(flight)
        try:
            await _arrange_card_locked(query, context, db, gid, bid, pair, pair_id, original_id, card)
        finally:
            _ARRANGING_INFLIGHT.discard(flight)


async def _arrange_card_locked(query, context, db, gid, bid, pair, pair_id, original_id, card):
    draft_markup = _card_keyboard(
        pair_id, original_id, arranged=False, data=card.get('data'),
        record_only=bool(card.get('record_only')),
    )
    b_sent = False
    committed = False
    try:
        # Show transient ⌛ 排卡中 (never ⏳) while syncing to B
        await _set_query_markup(query, InlineKeyboardMarkup([[
            InlineKeyboardButton(ARRANGING_LABEL, callback_data=f'yamcardnote:{pair_id}:{original_id}')
        ]]))
        note_text = _card_text(card['data'], arranged=True, b_group=True)
        note_markup = _b_note_keyboard(pair_id, original_id, card['data'])
        file_id = card.get('photo_file_id')
        note = None
        note_media = None
        if file_id:
            try:
                if card.get('photo_type') == 'document':
                    note = await context.bot.send_document(
                        chat_id=pair['peer'], document=file_id, caption=note_text, reply_markup=note_markup)
                    note_media = 'document'
                else:
                    note = await context.bot.send_photo(
                        chat_id=pair['peer'], photo=file_id, caption=note_text, reply_markup=note_markup)
                    note_media = 'photo'
            except Exception as exc:
                note = None
                logger.warning('Card photo send to B group failed while arranging (%s: %s); falling back to plain text',
                               type(exc).__name__, exc)
        if note is None:
            try:
                note = await context.bot.send_message(
                    chat_id=pair['peer'], text=note_text, reply_markup=note_markup,
                )
            except TelegramError:
                await _set_query_markup(query, _arrange_retry_keyboard(pair_id, original_id))
                return await _safe_answer_query(query, '排卡发送失败，请稍后重试', show_alert=True)
        b_sent = True
        card['arranged'] = True
        card['record_only'] = False
        card['note'] = note.message_id
        notes = [n for n in (card.get('notes') or []) if n]
        if note.message_id not in notes:
            notes.append(note.message_id)
        card['notes'] = notes
        card['arranged_at'] = time.time()
        card['note_media'] = note_media
        try:
            await _write(db, _key(bid, 'msg', gid, original_id),
                         {'id': pair['id'], 'peer': pair['peer'], 'message': note.message_id})
            await _write(db, _key(bid, 'msg', pair['peer'], note.message_id),
                         {'id': pair['id'], 'peer': gid, 'message': original_id})
            await _clear_amount_edits(db, bid, gid, original_id)
            await _write(db, _key(bid, 'card', gid, original_id), card)
            await db.commit()
            committed = True
        except Exception:
            # B already has the card: never leave A stuck on ⌛ 排卡中, and never offer a
            # retry that would send B a duplicate. Show the arranged buttons instead.
            logger.exception('Arrange DB write failed after B-group send (gid=%s original=%s b_msg=%s)',
                             gid, original_id, note.message_id)
            try:
                await db.rollback()
            except Exception:
                pass
            try:
                await _set_query_markup(
                    query, _card_keyboard(pair_id, original_id, arranged=True, data=card['data']))
            except Exception:
                logger.exception('Arrange fallback markup failed (gid=%s original=%s)', gid, original_id)
            return await _safe_answer_query(query, '已排卡，等待派单')
        await _set_query_markup(
            query, _card_keyboard(pair_id, original_id, arranged=True, data=card['data']))
        await _refresh_day_lists(context.bot, db, bid, gid)
        await _safe_answer_query(query, '已排卡，等待派单')
    except Exception:
        logger.exception('Arrange failed unexpectedly (gid=%s original=%s b_sent=%s committed=%s)',
                         gid, original_id, b_sent, committed)
        try:
            if b_sent:
                # B already received the card: show arranged buttons, never the draft/retry buttons.
                await _set_query_markup(
                    query, _card_keyboard(pair_id, original_id, arranged=True, data=card['data']))
            else:
                await _set_query_markup(query, draft_markup)
        except Exception:
            pass
        try:
            await _safe_answer_query(query, '排卡中' if b_sent else '排卡发送失败，请稍后重试', show_alert=not b_sent)
        except Exception:
            pass


ARRANGE_NOTICE_HTML = ARRANGE_NOTICE_TEXT


async def _send_arrange_notice(bot, gid, notice_id):
    """Tier 5 plain-text A-group receipt under the master card right after B-group sync succeeds."""
    if not notice_id:
        return None
    try:
        return await bot.send_message(
            chat_id=gid, text=ARRANGE_NOTICE_TEXT,
            reply_to_message_id=notice_id, allow_sending_without_reply=True)
    except TelegramError:
        return None


async def _find_card_by_notice(db, bid, gid, notice_id):
    """Locate the card record whose notice message carries the clicked button."""
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(card, dict) and card.get('notice') == notice_id:
            return row.key, card
    return None, None


async def cancel_card(update, context):
    """取消排卡: drop an unarranged card's buttons; nothing is sent to the peer group."""
    query = update.callback_query
    if not query or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '仅限授权操作人', show_alert=True)
        key, card = await _find_card_by_notice(db, bid, gid, query.message.message_id)
        if not card:
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, '排卡中，不能取消排卡', show_alert=True)
        if not card.get('cancelled'):
            card['cancelled'] = True
            await _write(db, key, card)
            await db.commit()
        await _set_query_markup(query, None)
        await _safe_answer_query(query, '已取消排卡')


async def _card_arranged_ts(db, bid, gid, original_id, card):
    """arranged_at of a card, falling back to the link row timestamp (same as 当日排卡)."""
    ts = (card or {}).get('arranged_at')
    if ts:
        try:
            return float(ts)
        except (TypeError, ValueError):
            pass
    link = await db.scalar(select(SystemConfig).where(
        SystemConfig.key == _key(bid, 'msg', gid, original_id)))
    return _db_utc_epoch(link.created_at) if link is not None else None


async def _card_past_day_cut(db, bid, a_gid, original_id, card, now=None) -> bool:
    """True for an arranged card from before the current 19:00 business-day window."""
    if not isinstance(card, dict) or not card.get('arranged'):
        return False
    if card.get('expired_cut'):
        return True
    ts = await _card_arranged_ts(db, bid, a_gid, original_id, card)
    if not ts:
        return False
    start, _ = _business_window(now)
    return float(ts) < start.timestamp()


async def expire_previous_day_cards(bot, bid, a_gid, now=None) -> int:
    """19:00 day cut: switch unclosed previous-day card-face buttons to '🗓 已切日'.

    Only reply_markup is edited (A master card and every B copy); the 4-line card body
    and the saved 卡资料 amounts are never touched. Idempotent via card['expired_cut'].
    """
    start, _ = _business_window(now)
    lo = start.timestamp()
    expired = 0
    async with asynccontextmanager(get_db)() as db:
        prefix = _key(bid, 'card', a_gid) + ':'
        rows = (await db.scalars(select(SystemConfig).where(
            SystemConfig.key.startswith(prefix, autoescape=True)))).all()
        targets = []
        for row in rows:
            try:
                card = json.loads(row.value) if row.value else None
            except ValueError:
                continue
            if not isinstance(card, dict) or not card.get('arranged') or card.get('expired_cut'):
                continue
            if card.get('voided') or _is_withdrawn_state(card) or _is_completed(card):
                continue
            try:
                original_id = int(row.key.rsplit(':', 1)[1])
            except ValueError:
                continue
            ts = await _card_arranged_ts(db, bid, a_gid, original_id, card)
            if not ts or float(ts) >= lo:
                continue
            targets.append((row.key, original_id, card))
        for key, original_id, card in targets:
            pair_id = card.get('id')
            try:
                if pair_id:
                    ident = await _read(db, _key(bid, 'pause_source', pair_id, a_gid, original_id))
                    if ident:
                        _cancel_withdraw_reminder(bid, ident)
            except Exception as exc:
                logger.info('Day-cut reminder cancel skipped (%s)', type(exc).__name__)
            data = dict(card.get('data') or {})
            data.pop('pending_withdraw', None)
            card['data'] = data
            card.pop('pending_withdraw', None)
            card['expired_cut'] = True
            try:
                await _write(db, key, card)
                await db.commit()
            except Exception as exc:
                logger.warning('Day-cut card flag save failed (%s)', type(exc).__name__)
                try:
                    await db.rollback()
                except Exception:
                    pass
                continue
            if not pair_id:
                expired += 1
                continue
            markup = _expired_card_keyboard(pair_id, original_id, data)
            if card.get('notice'):
                try:
                    await _set_markup_by_id(bot, a_gid, card['notice'], markup)
                except Exception as exc:
                    logger.info('Day-cut A card refresh skipped (%s)', type(exc).__name__)
            b_gid = card.get('peer')
            if b_gid:
                for mid in _b_note_ids(card):
                    try:
                        await _set_markup_by_id(bot, b_gid, mid, markup)
                    except Exception as exc:
                        logger.info('Day-cut B card refresh skipped (%s)', type(exc).__name__)
            expired += 1
    if expired:
        logger.info('Day cut: %d previous-day card(s) marked 已切日 in chat %s', expired, a_gid)
    return expired


async def expire_all_previous_day_cards(bot, now=None) -> int:
    """Run expire_previous_day_cards for every A group that has card records."""
    bid = getattr(bot, 'id', None)
    if not bid:
        return 0
    prefix = f'group_sync:{bid}:card:'
    gids = set()
    async with asynccontextmanager(get_db)() as db:
        keys = (await db.scalars(select(SystemConfig.key).where(
            SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    for key in keys:
        parts = key.split(':')
        if len(parts) == 5:
            try:
                gids.add(int(parts[3]))
            except ValueError:
                continue
    total = 0
    for gid in sorted(gids):
        try:
            total += await expire_previous_day_cards(bot, bid, gid, now=now)
        except Exception:
            logger.exception('Day-cut card expiry failed for chat %s', gid)
    return total


async def _card_face_toast(db, bid, gid, pair, original_id) -> str:
    """Status toast for a clicked card-face button (A master card or any B copy)."""
    card = None
    a_gid = None
    if pair:
        for cand in (gid, pair.get('peer')):
            if cand is None:
                continue
            found = await _read(db, _key(bid, 'card', cand, original_id))
            if isinstance(found, dict):
                card, a_gid = found, cand
                break
    if not isinstance(card, dict):
        return _CARD_STATUS_TOAST_FALLBACK
    if card.get('arranged'):
        try:
            if await _card_past_day_cut(db, bid, a_gid, original_id, card):
                return _EXPIRED_CUT_TOAST
        except Exception as exc:
            logger.info('Day-cut toast check skipped (%s)', type(exc).__name__)
    pending = False
    followed_up = False
    if not card.get('voided') and not _is_withdrawn_state(card) and not _is_completed(card):
        data = card.get('data') or {}
        pending = bool(card.get('pending_withdraw') or data.get('pending_withdraw'))
        try:
            ident = await _read(db, _key(bid, 'pause_source', pair['id'], a_gid, original_id))
            if ident:
                req = await _read(db, _key(bid, 'pause', ident))
                if isinstance(req, dict) and not req.get('confirmed'):
                    pending = True
                    followed_up = bool(req.get('followed_up'))
        except Exception:
            pass
    return _card_status_toast(card, pending_withdraw=pending, followed_up=followed_up)


async def show_card_note(update, context):
    """Card-face button (merged status · remark, or legacy status/remark buttons): toast the status."""
    query = update.callback_query
    if not query or not query.data:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, _CARD_STATUS_TOAST_FALLBACK)
    gid, bid = update.effective_chat.id, context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, _CARD_STATUS_TOAST_FALLBACK)
        # Receiving side clicking an unreceived arranged card marks it as taken (one-way, silent).
        if await _chat_is_b_side(db, bid, gid, pair):
            if await _mark_card_received(context.bot, db, bid, pair['peer'], gid, pair['id'], original_id):
                return await _safe_answer_query(query, RECEIVED_TOAST, show_alert=False)
        toast = await _card_face_toast(db, bid, gid, pair, original_id)
    await _safe_answer_query(query, toast, show_alert=False)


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


async def record_card_only(update, context):
    """仅录入: archive the card without arranging or syncing to B group."""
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
        key = _key(bid, 'card', gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if card.get('arranged'):
            return await _safe_answer_query(query, '排卡中', show_alert=True)
        if card.get('voided'):
            return await _safe_answer_query(query, '该卡已作废', show_alert=True)
        data = dict(card.get('data') or {})
        if not data.get('银行'):
            data['银行'] = _bank_from_branch(data.get('开户行'))
            card['data'] = data
        if not card.get('record_only'):
            card['record_only'] = True
            await _write(db, key, card)
            if card.get('photo_file_id'):
                await _save_id_photo(db, bid, data, card.get('photo_file_id'), card.get('photo_type'))
            await _clear_amount_edits(db, bid, gid, original_id)
            await db.commit()
            await _archive_card(db, bid, gid, data, {
                'photo_file_id': card.get('photo_file_id'), 'photo_type': card.get('photo_type')})
        await _set_query_markup(
            query,
            _card_keyboard(pair_id, original_id, arranged=False, data=data, record_only=True),
        )
        await _safe_answer_query(query, '已录入')


# ---------- B-group reply relay back to the A-group card ----------

_RELAY_FIVE_DIGIT = re.compile(r'(?<!\d)[1-9]\d{4}(?!\d)')
_RELAY_WAN = re.compile(r'(?<![\d.])(\d+(?:\.\d+)?)\s*万(以内|内)?')

_PROVINCES = (
    '北京', '天津', '上海', '重庆', '河北', '山西', '辽宁', '吉林', '黑龙江', '江苏', '浙江', '安徽',
    '福建', '江西', '山东', '河南', '湖北', '湖南', '广东', '海南', '四川', '贵州', '云南', '陕西',
    '甘肃', '青海', '台湾', '内蒙古', '广西', '西藏', '宁夏', '新疆', '香港', '澳门',
)
_CITIES = (
    # 河北
    '石家庄', '唐山', '秦皇岛', '邯郸', '邢台', '保定', '张家口', '承德', '沧州', '廊坊', '衡水',
    # 山西
    '太原', '大同', '阳泉', '长治', '晋城', '朔州', '晋中', '运城', '忻州', '临汾', '吕梁',
    # 内蒙古
    '呼和浩特', '包头', '乌海', '赤峰', '通辽', '鄂尔多斯', '呼伦贝尔', '巴彦淖尔', '乌兰察布',
    # 辽宁
    '沈阳', '大连', '鞍山', '抚顺', '本溪', '丹东', '锦州', '营口', '阜新', '辽阳', '盘锦', '铁岭', '朝阳', '葫芦岛',
    # 吉林
    '长春', '四平', '辽源', '通化', '白山', '松原', '白城', '延边',
    # 黑龙江
    '哈尔滨', '齐齐哈尔', '鸡西', '鹤岗', '双鸭山', '大庆', '伊春', '佳木斯', '七台河', '牡丹江', '黑河', '绥化',
    # 江苏
    '南京', '无锡', '徐州', '常州', '苏州', '南通', '连云港', '淮安', '盐城', '扬州', '镇江', '泰州', '宿迁',
    # 浙江
    '杭州', '宁波', '温州', '嘉兴', '湖州', '绍兴', '金华', '衢州', '舟山', '台州', '丽水',
    # 安徽
    '合肥', '芜湖', '蚌埠', '淮南', '马鞍山', '淮北', '铜陵', '安庆', '黄山', '滁州', '阜阳', '宿州', '六安', '亳州', '池州', '宣城',
    # 福建
    '福州', '厦门', '莆田', '三明', '泉州', '漳州', '南平', '龙岩', '宁德',
    # 江西
    '南昌', '景德镇', '萍乡', '九江', '新余', '鹰潭', '赣州', '吉安', '宜春', '抚州', '上饶',
    # 山东
    '济南', '青岛', '淄博', '枣庄', '东营', '烟台', '潍坊', '济宁', '泰安', '威海', '日照', '临沂', '德州', '聊城', '滨州', '菏泽',
    # 河南
    '郑州', '开封', '洛阳', '平顶山', '安阳', '鹤壁', '新乡', '焦作', '濮阳', '许昌', '漯河', '三门峡', '南阳', '商丘', '信阳', '周口', '驻马店',
    # 湖北
    '武汉', '黄石', '十堰', '宜昌', '襄阳', '鄂州', '荆门', '孝感', '荆州', '黄冈', '咸宁', '随州', '恩施',
    # 湖南
    '长沙', '株洲', '湘潭', '衡阳', '邵阳', '岳阳', '常德', '张家界', '益阳', '郴州', '永州', '怀化', '娄底',
    # 广东
    '广州', '韶关', '深圳', '珠海', '汕头', '佛山', '江门', '湛江', '茂名', '肇庆', '惠州', '梅州', '汕尾', '河源', '阳江', '清远', '东莞', '中山', '潮州', '揭阳', '云浮',
    # 广西
    '南宁', '柳州', '桂林', '梧州', '北海', '防城港', '钦州', '贵港', '玉林', '百色', '贺州', '河池', '来宾', '崇左',
    # 海南
    '海口', '三亚',
    # 四川
    '成都', '自贡', '攀枝花', '泸州', '德阳', '绵阳', '广元', '遂宁', '内江', '乐山', '南充', '眉山', '宜宾', '广安', '达州', '雅安', '巴中', '资阳',
    # 贵州
    '贵阳', '六盘水', '遵义', '安顺', '毕节', '铜仁',
    # 云南
    '昆明', '曲靖', '玉溪', '保山', '昭通', '丽江', '普洱', '临沧',
    # 西藏
    '拉萨',
    # 陕西
    '西安', '铜川', '宝鸡', '咸阳', '渭南', '延安', '汉中', '榆林', '安康', '商洛',
    # 甘肃
    '兰州', '嘉峪关', '金昌', '白银', '天水', '武威', '张掖', '平凉', '酒泉', '庆阳', '定西', '陇南',
    # 青海
    '西宁',
    # 宁夏
    '银川', '石嘴山', '吴忠', '固原', '中卫',
    # 新疆
    '乌鲁木齐', '克拉玛依',
    # 常见县级市
    '义乌', '昆山', '江阴', '张家港', '常熟', '慈溪', '余姚', '晋江', '石狮', '宜兴', '丹阳', '诸暨',
)
# Names that are also ordinary words; only accept them with an explicit 省/市 suffix.
_AMBIGUOUS_REGIONS = {'朝阳', '黄山', '中山', '白银', '白山', '大同', '合作'}
_REGION_SUFFIX = r'(?:省|市|壮族自治区|回族自治区|维吾尔自治区|自治区|特别行政区)?'
_REGION_RE = re.compile(
    '(' + '|'.join(sorted(set(_PROVINCES + _CITIES), key=len, reverse=True)) + ')('
    + _REGION_SUFFIX + ')'
)
_REGION_BANK_AFTER = re.compile(r'^\s*(?:银行|信用社|农商|农信|商行|村镇)')


_DISPATCH_BLOCK_RE = re.compile(
    r'(?:先别|别派|不要|不派|没派|未派|暂不|停止|暂停|取消|撤卡|尾号|卡号|查询|问一下|能派|可以派|吗|\?|？)'
)
_DISPATCH_EXPLICIT_RE = re.compile(
    r'(?:已派单|派单|已派|派了|派款|出单|放单|打款|转出|存|派)'
)


def _extract_relay_amount(text: str):
    """Extract (amount_str, match_span) from text, or (None, None)."""
    text = text or ''
    m = _RELAY_FIVE_DIGIT.search(text)
    if m:
        return m.group(0), m.span()
    m = _RELAY_WAN.search(text)
    if m:
        num = m.group(1)
        if '.' in num:
            num = num.rstrip('0').rstrip('.')
        return num + '万' + (m.group(2) or ''), m.span()
    return None, None


# Fixed-format B dispatch slip, e.g. `陈新文 20000 现金 吉林 工商 现金 1969`:
# 姓名 + 金额 + 现金/转账 + 地区 + 银行简称 + (现金) + 尾号. Only these field kinds are allowed;
# the relay to A still contains ONLY 地区 + 金额 (never the original text).
_SLIP_METHOD_WORDS = ('现金', '转账', '现存', '汇款')
_SLIP_BANK_WORDS = (
    '工商银行', '农业银行', '建设银行', '中国银行', '交通银行', '邮政储蓄', '邮储银行', '招商银行',
    '民生银行', '兴业银行', '浦发银行', '光大银行', '华夏银行', '平安银行', '中信银行', '广发银行',
    '农村信用社', '信用社', '农商银行', '农商行', '农信社',
    '工商', '工行', '农业', '农行', '建设', '建行', '中行', '交行', '邮储', '邮政', '招商', '招行',
    '民生', '兴业', '浦发', '光大', '华夏', '平安', '中信', '广发', '农信', '农商', '农合',
)
_SLIP_TAIL_RE = re.compile(r'(?<!\d)\d{3,4}(?!\d)')
_SLIP_NAME_RE = re.compile(r'^[\u4e00-\u9fff]{2,4}$')
# Ordinary chat words that must never be mistaken for the 姓名 field.
_SLIP_NOT_NAMES = {
    '收到', '已收', '谢谢', '好的', '收到了', '知道', '知道了', '稍等', '等下', '等等', '可以', '不行',
    '没有', '已经', '明天', '今天', '昨天', '下午', '上午', '晚上', '马上', '稍后', '麻烦', '帮忙',
    '这个', '那个', '客户', '老板', '兄弟', '大哥', '你好', '您好', '请问', '不是', '是的', '对的',
    '先不', '暂时', '稍后派', '晚点', '一会儿', '等会', '等等派',
}
_SLIP_SPLIT_RE = re.compile(r'[\s,，。.:：;；、/\\|+~（）()【】\[\]\-]+')


def _structured_dispatch_slip(raw: str, span) -> bool:
    """True if text is a fixed-format dispatch slip (name/amount/method/region/bank/tail only).

    Requires a slip marker (现金/转账 or a 3-4 digit 尾号) so ordinary chat that merely
    mentions an amount is not treated as a dispatch. Every remaining token must be a known
    slip field; at most one 2-4 char 姓名 token is allowed.
    """
    raw = raw or ''
    rest = raw[:span[0]] + ' ' + raw[span[1]:]
    marker = False
    tokens_out = []
    banks = sorted(_SLIP_BANK_WORDS, key=len, reverse=True)
    for tok in _SLIP_SPLIT_RE.split(rest):
        if not tok:
            continue
        if tok in _SLIP_METHOD_WORDS:
            marker = True
            continue
        if _SLIP_TAIL_RE.fullmatch(tok):
            marker = True
            continue
        # region (吉林 / 吉林省 / 襄阳市)
        m = _REGION_RE.fullmatch(tok)
        if m and not (m.group(1) in _AMBIGUOUS_REGIONS and not m.group(2)):
            continue
        # bank: exact short/long bank word, optionally with 银行 suffix already in list
        if tok in _SLIP_BANK_WORDS or any(tok == b for b in banks):
            continue
        if tok.endswith(_BANK_SUFFIXES) and len(tok) <= 12:
            continue
        if tok in ('元', '块'):
            continue
        tokens_out.append(tok)
    if not marker:
        return False
    if not tokens_out:
        return True
    if len(tokens_out) == 1:
        name = tokens_out[0]
        return bool(_SLIP_NAME_RE.match(name)) and name not in _SLIP_NOT_NAMES
    return False


def _relay_amount(text: str):
    """Strict dispatch amount: reject negation/question/inquiry phrasing; require explicit dispatch
    keyword OR clean standalone amount / region+amount format."""
    raw = (text or '').strip()
    if not raw or _DISPATCH_BLOCK_RE.search(raw):
        return None
    amount, span = _extract_relay_amount(raw)
    if not amount:
        return None
    if _DISPATCH_EXPLICIT_RE.search(raw):
        return amount
    # Otherwise allow ONLY clean standalone amount or region + amount (no unrelated chat words).
    rem = (raw[:span[0]] + ' ' + raw[span[1]:]).strip()
    def _strip_region(m):
        name, suffix = m.group(1), m.group(2)
        if name in _AMBIGUOUS_REGIONS and not suffix:
            return m.group(0)
        return ' '
    rem = _REGION_RE.sub(_strip_region, rem)
    rem = re.sub(r'[\s,，。.:：;；、/\-+~（）()【】\[\]元块]+', '', rem)
    if rem and not _structured_dispatch_slip(raw, span):
        return None
    return amount


def _relay_region(text: str):
    """First province/city name in text, normalized without trailing 省/市. None if absent."""
    text = text or ''
    for m in _REGION_RE.finditer(text):
        name, suffix = m.group(1), m.group(2)
        if name in _AMBIGUOUS_REGIONS and not suffix:
            continue
        if _REGION_BANK_AFTER.match(text[m.end():]):
            continue  # e.g. 吉林银行, 北京银行
        return name
    return None


def _relay_text(text: str):
    amount = _relay_amount(text)
    if not amount:
        return None
    region = _relay_region(text)
    if region:
        detail = f'地区：{_h(region)}\n金额：<b>{_h(amount)}</b>'
    else:
        detail = f'内容：<b>{_h(amount)}</b>'
    return f'<b>派单通知</b>\n\n{detail}'


# B-group reply `+<amount>` / `＋ <amount>` to a synced card: auto-ledger in A + auto-complete.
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


async def _card_withdraw_pending(db, bid, a_gid, pair_id, original_id) -> bool:
    ident = await _read(db, _key(bid, 'pause_source', pair_id, a_gid, original_id))
    if not ident:
        return False
    req = await _read(db, _key(bid, 'pause', ident))
    return isinstance(req, dict) and not req.get('confirmed')


async def _b_plus_ledger(db, context, msg, bid, gid, pair, a_gid, original_id, card, card_key, amount):
    """Record the deposit in A, complete the card, refresh buttons, send bill + 查账通知."""
    from decimal import Decimal
    from ..models import Group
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
            await _say('该卡已作废')
        return
    if _is_completed(card):
        await _say('该卡已完结')
        return
    if _is_withdrawn_state(card):
        await _say('该卡已撤卡')
        return
    if (card.get('data') or {}).get('pending_withdraw') or card.get('pending_withdraw') \
            or await _card_withdraw_pending(db, bid, a_gid, pair['id'], original_id):
        await _say('撤卡待确认，本笔未入账，请人工核对。')
        return
    receipt = _key(bid, 'bautobill', gid, msg.message_id)
    prev_receipt = await _read(db, receipt)
    if (isinstance(prev_receipt, dict) and prev_receipt.get('state') != 'notice_failed') \
            or await _read(db, _key(bid, 'brelay', gid, msg.message_id)):
        return
    group = await db.scalar(select(Group).where(Group.group_id == a_gid))
    if not group or not group.is_active:
        await _say('记账未开启，暂未入账')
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
                await _say('实时汇率暂不可用，本次未入账')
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
            await _say('入账失败，请人工核对处理')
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

    # Send check-account notice BEFORE marking card completed!
    notice = card.get('notice') or original_id
    amt_str = _fmt_plus_amount(amount)
    check_text = (f'<b>查账通知</b>\n\n入账金额：<b>{_h(amt_str)}</b>\n'
                  '<blockquote>请核实到账</blockquote>')
    if not notice:
        check_text += f'\n{_h(_card_ident_line(card.get("data") or {}))}'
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
        await _say('查账通知发送失败，请重试')
        return

    # +amount records ledger and sends 查账通知 only; card stays online until manual 入金完成.
    await _write(db, receipt, {'id': pair['id'], 'card': original_id, 'amount': str(amount),
                               'state': 'done', 'transaction': existing_tx_id or (trans.id if trans else None)})
    await db.commit()
    await _refresh_day_lists(context.bot, db, bid, a_gid)
    await _say('✅ 已通知查账')


# B-group dispatch message -> card mapping. Telegram never nests reply_to_message, so a
# `+金额` reply to the dispatch message itself is resolved through this table.
_DISPATCH_TABLE_SQL = (
    'CREATE TABLE IF NOT EXISTS sync_dispatch_messages ('
    'b_chat_id TEXT NOT NULL, b_message_id INTEGER NOT NULL, card_id INTEGER NOT NULL, '
    'created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (b_chat_id, b_message_id))'
)
# Columns added for the A-side dispatch acknowledgement (reply 1 to the B dispatch message).
_DISPATCH_TABLE_NEW_COLUMNS = (
    ('a_chat_id', 'TEXT'),
    ('a_notice_message_id', 'INTEGER'),
    ('acked', 'INTEGER NOT NULL DEFAULT 0'),
)
DISPATCH_NOTIFIED_TEXT = '✅ 已通知派单'


async def _ensure_dispatch_table(db):
    """Create sync_dispatch_messages and add the acknowledgement columns to an existing table."""
    from sqlalchemy import text as _sql
    await db.execute(_sql(_DISPATCH_TABLE_SQL))
    cols = {row[1] for row in (await db.execute(_sql('PRAGMA table_info(sync_dispatch_messages)'))).all()}
    for name, decl in _DISPATCH_TABLE_NEW_COLUMNS:
        if name not in cols:
            try:
                await db.execute(_sql(f'ALTER TABLE sync_dispatch_messages ADD COLUMN {name} {decl}'))
            except Exception as exc:  # concurrent migration already added it
                if 'duplicate column' not in str(exc).lower():
                    raise


async def _record_dispatch_message(db, b_chat_id, b_message_id, card_id,
                                   a_chat_id=None, a_notice_message_id=None):
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    await db.execute(_sql(
        'INSERT OR REPLACE INTO sync_dispatch_messages '
        '(b_chat_id, b_message_id, card_id, a_chat_id, a_notice_message_id, acked) '
        'VALUES (:c, :m, :k, :a, :n, 0)'), {
            'c': str(b_chat_id), 'm': int(b_message_id), 'k': int(card_id),
            'a': None if a_chat_id is None else str(a_chat_id),
            'n': None if a_notice_message_id is None else int(a_notice_message_id),
        })


async def _dispatch_message_card(db, b_chat_id, b_message_id):
    """card_id (A-group original card message id) for a recorded B-group dispatch message, else None."""
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    row = (await db.execute(_sql(
        'SELECT card_id FROM sync_dispatch_messages WHERE b_chat_id = :c AND b_message_id = :m'
    ), {'c': str(b_chat_id), 'm': int(b_message_id)})).first()
    return int(row[0]) if row else None


async def relay_b_card_reply(update, context):
    """B group replies to a synced card -> relay amount (and region) under the A-group card."""
    if not _group(update):
        return
    msg, gid, bid = update.effective_message, update.effective_chat.id, context.bot.id
    replied = getattr(msg, 'reply_to_message', None)
    if not replied:
        return
    text = msg.text or msg.caption or ''
    if not text.strip():
        return
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return
        mapped = await _read(db, _key(bid, 'msg', gid, replied.message_id))
        if not mapped or mapped.get('id') != pair['id'] or mapped.get('peer') != pair['peer']:
            # Not a direct card reply: a `+金额` reply to an earlier dispatch message still counts.
            if mapped or not _B_PLUS_PREFIX_RE.match(text):
                return
            dispatch_card_id = await _dispatch_message_card(db, gid, replied.message_id)
            if not dispatch_card_id:
                return
            a_gid, original_id = pair['peer'], dispatch_card_id
            card_key = _key(bid, 'card', a_gid, original_id)
            card = await _read(db, card_key)
            if not isinstance(card, dict) or card.get('id') != pair['id']:
                return  # dispatch message does not belong to this pair's card
            plus_amount = _b_plus_amount(text)
            if plus_amount is None:
                try:
                    await msg.reply_text('格式有误，请回复 +金额，例如 +50000')
                except TelegramError:
                    pass
                return
            await _b_plus_ledger(db, context, msg, bid, gid, pair, a_gid, original_id, card, card_key, plus_amount)
            return
        a_gid, original_id = pair['peer'], mapped.get('message')
        card_key = _key(bid, 'card', a_gid, original_id)
        card = await _read(db, card_key)
        if not isinstance(card, dict) or not card.get('arranged'):
            if isinstance(card, dict) and card.get('voided'):
                try:
                    await msg.reply_text('该卡已作废')
                except TelegramError:
                    pass
            return  # replied message is not a synced card in B
        # Any B copy counts: the current binding, an earlier resend, or a reverse mapping kept from before.
        if replied.message_id not in _b_note_ids(card) and mapped.get('message') != original_id:
            return
        if _B_PLUS_PREFIX_RE.match(text):
            # Leading +/＋ always means ledger, never dispatch.
            plus_amount = _b_plus_amount(text)
            if plus_amount is None:
                try:
                    await msg.reply_text('格式有误，请回复 +金额，例如 +50000')
                except TelegramError:
                    pass
                return
            await _b_plus_ledger(db, context, msg, bid, gid, pair, a_gid, original_id, card, card_key, plus_amount)
            return
        if card.get('voided'):
            try:
                await msg.reply_text('该卡已作废')
            except TelegramError:
                pass
            return
        if _is_completed(card):
            try:
                await msg.reply_text('该卡已完结')
            except TelegramError:
                pass
            return
        if _is_withdrawn_state(card):
            try:
                await msg.reply_text('该卡已撤卡')
            except TelegramError:
                pass
            return
        # Strict fixed-format dispatch only: NEVER forward arbitrary plain text / casual chat.
        relay = _relay_text(text)
        if not relay:
            return
        if ((card.get('data') or {}).get('pending_withdraw') or card.get('pending_withdraw')
                or await _card_withdraw_pending(db, bid, a_gid, pair['id'], original_id)):
            try:
                await msg.reply_text('该卡撤卡确认中，暂不可派单')
            except TelegramError:
                pass
            return
        receipt = _key(bid, 'brelay', gid, msg.message_id)
        if await _read(db, receipt):
            return
        notice = card.get('notice') or original_id
        try:
            a_notice_msg = await context.bot.send_message(
                chat_id=a_gid, text=relay, reply_to_message_id=notice,
                allow_sending_without_reply=True, parse_mode=HTML)
        except TelegramError:
            return
        await _write(db, receipt, {'id': pair['id']})
        await _record_dispatch_message(
            db, gid, msg.message_id, original_id, a_chat_id=a_gid,
            a_notice_message_id=getattr(a_notice_msg, 'message_id', None))
        changed_card = False
        if not _is_dispatched(card) or (card.get('data') or {}).get('优先'):
            data = dict(card.get('data') or {})
            data['dispatched'] = True
            data.pop('优先', None)  # Auto-clear priority flag once dispatched
            card['data'] = data
            card['dispatched'] = True
            card['dispatched_at'] = card.get('dispatched_at') or time.time()
            await _write(db, card_key, card)
            changed_card = True
        await db.commit()
        if changed_card:
            await _refresh_all_card_buttons(
                context.bot, a_gid, gid, card.get('id') or pair['id'], original_id, card)
            await _refresh_day_lists(context.bot, db, bid, a_gid)
        # Relay to the peer succeeded: confirm back to the dispatch sender.
        try:
            await msg.reply_text(DISPATCH_NOTIFIED_TEXT)
        except TelegramError:
            pass



def _b_note_ids(card) -> list:
    """All B-group copies of a card, oldest first, including the current main binding."""
    ids = []
    for mid in list((card or {}).get('notes') or []) + [(card or {}).get('note')]:
        if mid and mid not in ids:
            ids.append(mid)
    return ids


async def _refresh_b_note_markups(bot, b_gid, pair_id, original_id, card,
                                   withdrawn=False, completed=False, dispatched=None):
    """Refresh reply_markup on every B-group copy; one failure does not stop the rest."""
    if not b_gid:
        return
    data = (card or {}).get('data') or {}
    w = bool(withdrawn or _is_withdrawn_state(card))
    c = bool(completed or _is_completed(card))
    d = _is_dispatched(card) if dispatched is None else bool(dispatched)
    markup = _b_note_keyboard(pair_id, original_id, data, withdrawn=w, completed=c, dispatched=d,
                              expired=bool((card or {}).get('expired_cut')))
    for mid in _b_note_ids(card):
        await _set_markup_by_id(bot, b_gid, mid, markup)


async def _refresh_all_card_buttons(bot, a_gid, b_gid, pair_id, original_id, card):
    """Refresh A master card and ALL B copies using the shared button renderer."""
    if not isinstance(card, dict):
        return
    data = card.get('data') or {}
    w = _is_withdrawn_state(card)
    c = _is_completed(card)
    d = _is_dispatched(card)
    if card.get('notice'):
        await _set_markup_by_id(
            bot, a_gid, card['notice'],
            _card_keyboard(pair_id, original_id, arranged=bool(card.get('arranged')),
                           data=data, withdrawn=w, completed=c, dispatched=d,
                           expired=bool(card.get('expired_cut'))),
        )
    if b_gid:
        await _refresh_b_note_markups(
            bot, b_gid, pair_id, original_id, card, withdrawn=w, completed=c, dispatched=d)


async def card_completed_noop(update, context):
    query = update.callback_query
    if query:
        await _safe_answer_query(query, _CARD_STATUS_TOASTS[STATUS_COMPLETED])


def _resend_confirm_keyboard(pair_id, msg_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认重发', callback_data=f'yamcardresendok:{pair_id}:{msg_id}'),
        InlineKeyboardButton('取消', callback_data=f'yamcardresendno:{pair_id}:{msg_id}'),
    ]])


async def _send_b_card_copy(bot, pair, card, pair_id, original_id):
    """Send the immutable 4-line card (with its ID photo) to B, using the latest remark buttons."""
    note_text = _card_text(card.get('data') or {}, arranged=True, b_group=True)
    note_markup = _b_note_keyboard(
        pair_id, original_id, card.get('data') or {},
        withdrawn=_is_withdrawn_state(card),
        completed=_is_completed(card),
        dispatched=_is_dispatched(card),
    )
    file_id = card.get('photo_file_id')
    note = None
    note_media = None
    if file_id:
        try:
            if card.get('photo_type') == 'document':
                note = await bot.send_document(
                    chat_id=pair['peer'], document=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'document'
            else:
                note = await bot.send_photo(
                    chat_id=pair['peer'], photo=file_id, caption=note_text, reply_markup=note_markup)
                note_media = 'photo'
        except Exception as exc:
            note = None
            logger.warning('Card photo resend to B group failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if note is None:
        try:
            note = await bot.send_message(
                chat_id=pair['peer'], text=note_text, reply_markup=note_markup)
            note_media = None
        except TelegramError:
            return None, None
    return note, note_media


async def _resend_card_context(update, context, db):
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        await _safe_answer_query(query, '卡片无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
        await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        return None
    if _is_withdrawn(card):
        await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        return None
    if not card.get('arranged'):
        await _safe_answer_query(query, '该卡片未排', show_alert=True)
        return None
    return gid, bid, uid, pair, original_id, card


async def resend_card_prompt(update, context):
    """🔁重发 on an arranged A-group master card: switch buttons to a light confirmation."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _resend_card_context(update, context, db)
        if not got:
            return
        _, _, _, pair, original_id, _ = got
        await _set_query_markup(query, _resend_confirm_keyboard(pair['id'], original_id))
    await _safe_answer_query(query, '确认重发卡片？')


async def cancel_resend_card(update, context):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _resend_card_context(update, context, db)
        if not got:
            return
        _, _, _, pair, original_id, card = got
        await _set_query_markup(query, _card_keyboard(
            pair['id'], original_id, arranged=True, data=card.get('data') or {}))
    await _safe_answer_query(query, '已取消')


async def confirm_resend_card(update, context):
    """Resend the arranged card to B, keeping every earlier B copy and its reverse mapping."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _resend_card_context(update, context, db)
        if not got:
            return
        gid, bid, _, pair, original_id, card = got
        note, note_media = await _send_b_card_copy(context.bot, pair, card, pair['id'], original_id)
        restore = _card_keyboard(pair['id'], original_id, arranged=True, data=card.get('data') or {})
        if note is None or getattr(note, 'message_id', None) is None:
            await _set_query_markup(query, restore)
            return await _safe_answer_query(query, '重发失败', show_alert=True)
        await _record_b_resend(db, bid, gid, pair, original_id, card, note, note_media)
        await _set_query_markup(query, restore)
    await _safe_answer_query(query, '已重发卡片')

async def _stage_card_withdrawn(db, bid, request, pair, closed_at=None):
    """Stage card withdrawn=True & pending_withdraw=False in the caller's DB transaction (no commit)."""
    source, original, peer = request['source'], request['original'], request['peer']
    a_gid, original_id = source, original
    key = _key(bid, 'card', source, original)
    card = await _read(db, key)
    if not isinstance(card, dict):
        mapped = await _read(db, _key(bid, 'msg', source, original))
        if not mapped or mapped.get('peer') != peer:
            return None
        a_gid, original_id = peer, mapped.get('message')
        key = _key(bid, 'card', a_gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict):
            return None
    if not card.get('arranged'):
        return None
    b_gid = card.get('peer') or (peer if a_gid == source else source)
    data = dict(card.get('data') or {})
    data['withdrawn'] = True
    data['pending_withdraw'] = False
    card['data'] = data
    card['withdrawn'] = True
    card['pending_withdraw'] = False
    card['closed_at'] = closed_at if closed_at is not None else time.time()
    await _write(db, key, card)
    pair_id = card.get('id') or pair['id']
    return (a_gid, b_gid, pair_id, original_id, card)


async def _mark_card_withdrawn(db, bot, bid, request, pair):
    """After withdrawal confirmation, mark card withdrawn and refresh both card buttons."""
    source, original, peer = request['source'], request['original'], request['peer']
    a_gid, original_id = source, original
    key = _key(bid, 'card', source, original)
    card = await _read(db, key)
    if not isinstance(card, dict):
        mapped = await _read(db, _key(bid, 'msg', source, original))
        if not mapped or mapped.get('peer') != peer:
            return False
        a_gid, original_id = peer, mapped.get('message')
        key = _key(bid, 'card', a_gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict):
            return False
    if not card.get('arranged'):
        return False
    b_gid = card.get('peer') or (peer if a_gid == source else source)
    data = dict(card.get('data') or {})
    data['withdrawn'] = True
    card['data'] = data
    card['withdrawn'] = True
    card['closed_at'] = time.time()
    await _write(db, key, card)
    await db.commit()
    pair_id = card.get('id') or pair['id']
    await _refresh_all_card_buttons(bot, a_gid, b_gid, pair_id, original_id, card)
    await _refresh_day_lists(bot, db, bid, a_gid)
    return True


# ---------- 当日排卡 (business day cut at 19:00 in the bot timezone) ----------

from ..utils.day_cut import DEFAULT_DAY_CUT_HOUR

CARD_DAY_CUT_HOUR = DEFAULT_DAY_CUT_HOUR


def _card_tz():
    from zoneinfo import ZoneInfo
    from config import config
    try:
        return ZoneInfo(config.TIMEZONE)
    except Exception:
        return ZoneInfo('Asia/Shanghai')


def _business_window(now=None):
    """Current 19:00 business-day window [start, end) as aware datetimes in the bot timezone."""
    from datetime import datetime, timedelta, timezone
    tz = _card_tz()
    if now is None:
        local = datetime.now(timezone.utc).astimezone(tz)
    elif now.tzinfo is None:
        local = now.replace(tzinfo=timezone.utc).astimezone(tz)
    else:
        local = now.astimezone(tz)
    cut = local.replace(hour=CARD_DAY_CUT_HOUR, minute=0, second=0, microsecond=0)
    start = cut if local >= cut else cut - timedelta(days=1)
    return start, start + timedelta(days=1)


async def _card_owner_gid(db, bid, gid):
    """A group that owns the card records of this chat (the chat itself, or its paired source group)."""
    own = (await db.scalars(select(SystemConfig.key).where(
        SystemConfig.key.startswith(_key(bid, 'card', gid) + ':', autoescape=True)).limit(1))).first()
    if own:
        return gid
    pair = await _read(db, _key(bid, 'pair', gid))
    peer = pair.get('peer') if isinstance(pair, dict) else None
    if peer is not None:
        other = (await db.scalars(select(SystemConfig.key).where(
            SystemConfig.key.startswith(_key(bid, 'card', peer) + ':', autoescape=True)).limit(1))).first()
        if other:
            return peer
    return gid


async def ended_business_day_card_counts(db, bid, gid, boundary=None):
    """(total, completed) of 当日排卡 for the business day that ended at the latest 19:00 boundary.

    At 19:00:00 the current window is already the new business day, so the probe time is
    one microsecond before the latest boundary: that is the business day that just ended.
    Same scope as 当日排卡 (arranged, not voided, latest round per 姓名+银行). The 🗓 已切日
    flag set by execute_card_day_cut does not change these counts.
    """
    from datetime import timedelta
    start, _ = _business_window(boundary)
    probe = start - timedelta(microseconds=1)
    owner = await _card_owner_gid(db, bid, gid)
    _, _, items = await _arranged_today(db, bid, owner, now=probe)
    completed = sum(1 for x in items if x.get('completed'))
    return len(items), completed


def _db_utc_epoch(stamp):
    """system_configs timestamps are stored as naive UTC."""
    from datetime import timezone
    if stamp is None:
        return None
    if isinstance(stamp, str):
        from datetime import datetime
        try:
            stamp = datetime.fromisoformat(stamp)
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


async def _arranged_today(db, bid, gid, now=None):
    """Arranged cards of this A group in the current 19:00 business-day window.

    全部切: at 19:00 every card arranged before the cutoff (online or finished) leaves
    当日排卡. Records stay in SQLite; only cards arranged inside [latest 19:00, next 19:00)
    are listed, so yesterday's unclosed card no longer marks a 卡资料 profile as online."""
    start, end = _business_window(now)
    lo, hi = start.timestamp(), end.timestamp()
    prefix = _key(bid, 'card', gid) + ':'
    rows = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(prefix, autoescape=True)))).all()
    confirmed = set()
    pending_wd = set()
    followed_wd = set()
    pauses = (await db.scalars(select(SystemConfig).where(
        SystemConfig.key.startswith(_key(bid, 'pause') + ':', autoescape=True)))).all()
    for row in pauses:
        try:
            req = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(req, dict):
            continue
        target_set = confirmed if req.get('confirmed') else pending_wd
        if req.get('source') == gid:
            target_set.add(req.get('original'))
            if req.get('followed_up'):
                followed_wd.add(req.get('original'))
        elif req.get('peer') == gid:
            mapped = await _read(db, _key(bid, 'msg', req.get('source'), req.get('original')))
            if isinstance(mapped, dict):
                target_set.add(mapped.get('message'))
                if req.get('followed_up'):
                    followed_wd.add(mapped.get('message'))
    active = []
    finished = []
    finished_all = []  # every closed record, regardless of business-day window
    for row in rows:
        try:
            card = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if not isinstance(card, dict) or not card.get('arranged') or card.get('voided'):
            continue
        try:
            original_id = int(row.key.rsplit(':', 1)[1])
        except ValueError:
            continue
        ts = card.get('arranged_at')
        if not ts:
            link = await db.scalar(select(SystemConfig).where(
                SystemConfig.key == _key(bid, 'msg', gid, original_id)))
            ts = _db_utc_epoch(link.created_at) if link is not None else None
        if not ts:
            continue
        withdrawn = bool(_is_withdrawn_state(card) or original_id in confirmed)
        completed = bool((not withdrawn) and _is_completed(card))
        pending_w = bool((not withdrawn) and (not completed) and (original_id in pending_wd))
        dispatched = bool(_is_dispatched(card))
        status = (
            STATUS_WITHDRAWN if withdrawn
            else STATUS_COMPLETED if completed
            else STATUS_WITHDRAW_PENDING if pending_w
            else STATUS_DISPATCHED if dispatched
            else STATUS_ARRANGED
        )
        closed_at = card.get('closed_at') or ts
        item = {
            'original': original_id,
            'ts': ts,
            'closed_at': closed_at,
            'data': card.get('data') or {},
            'withdrawn': withdrawn,
            'completed': completed,
            'dispatched': dispatched,
            'received': bool(_is_received(card)),
            'pending_withdraw': pending_w,
            'withdraw_followed_up': bool(pending_w and original_id in followed_wd),
            'status': status,
        }
        in_window = lo <= ts < hi
        if withdrawn or completed:
            finished_all.append(item)
            if in_window:
                finished.append(item)
        elif in_window:
            active.append(item)
    # A newer record of the same card (姓名+银行) supersedes older ones. Once the latest
    # record is 🟣 已完结 / 🔴 已撤卡, older records that were never closed must NOT
    # resurface as ⌛ 排卡中 in the online list.
    latest_original = {}
    for item in sorted(active + finished_all, key=lambda x: (x.get('ts') or 0, x['original'])):
        key = _name_bank_key(item.get('data')) or f"#{item['original']}"
        latest_original[key] = item['original']
    active = [x for x in active
              if latest_original.get(_name_bank_key(x.get('data')) or f"#{x['original']}") == x['original']]
    # 📁 已结束 likewise keeps only the latest record of each card (姓名+银行).
    # Earlier rounds that were later re-arranged are history of the same card, not extra cards.
    # If that latest record is still online, its older 🟣/🔴 rounds stay out of 已结束.
    finished = [x for x in finished
                if latest_original.get(_name_bank_key(x.get('data')) or f"#{x['original']}") == x['original']]
    active = _sort_active_items(_dedupe_by_name(active))
    finished.sort(key=lambda x: x.get('closed_at') or x['ts'], reverse=True)
    return start, end, active + finished


def _split_day_items(items):
    active = [x for x in items if not x.get('withdrawn') and not x.get('completed')]
    finished = [x for x in items if x.get('withdrawn') or x.get('completed')]
    return active, finished


def _sort_active_items(items):
    """Sort active cards: 🛑 撤卡待确认 -> ⌛ 排卡中 -> 🔵 已派单; prioritized first, then arrange time."""
    rank = {
        STATUS_WITHDRAW_PENDING: 0,
        STATUS_ARRANGED: 1,
        STATUS_DISPATCHED: 2,
    }
    return sorted(
        items,
        key=lambda x: (
            rank.get(x.get('status') or STATUS_ARRANGED, 1),
            0 if (x.get('data') or {}).get('优先') else 1,
            x.get('ts') or 0,
        ),
    )


def _day_flat_items(items):
    """All latest-round cards in one list: 🛑 -> ⌛ -> 🔵 -> 🟣 -> 🔴."""
    rank = {
        STATUS_WITHDRAW_PENDING: 0,
        STATUS_ARRANGED: 1,
        STATUS_DISPATCHED: 2,
        STATUS_COMPLETED: 3,
        STATUS_WITHDRAWN: 4,
    }
    active_statuses = (STATUS_WITHDRAW_PENDING, STATUS_ARRANGED, STATUS_DISPATCHED)

    def key(x):
        status = x.get('status') or STATUS_ARRANGED
        prio = 0 if (status in active_statuses and (x.get('data') or {}).get('优先')) else 1
        when = x.get('ts') or 0
        if status in (STATUS_COMPLETED, STATUS_WITHDRAWN):
            when = -(x.get('closed_at') or when)
        return (rank.get(status, 1), prio, when, x.get('original') or 0)

    return sorted(items, key=key)


def _dedupe_by_name(items):
    """Keep only the latest arranged record per normalized (姓名, 银行) (items sorted oldest first)."""
    items_sorted = sorted(items, key=lambda x: x.get('ts') or 0)
    latest = {}
    for item in items_sorted:
        key = _name_bank_key(item.get('data'))
        latest[key or f"#{item['original']}"] = item
    kept = list(latest.values())
    kept.sort(key=lambda x: x.get('ts') or 0)
    return kept


DAY_PAGE_SIZE = 5


def _day_pages(items) -> int:
    return max(1, (len(items) + DAY_PAGE_SIZE - 1) // DAY_PAGE_SIZE)


def _clamp_page(page, items) -> int:
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    return max(0, min(page, _day_pages(items) - 1))


def _day_window_label(start, end) -> str:
    if start is None or end is None:
        start, end = _business_window()
    return f'{start:%m-%d} {start:%H:%M} 至 {end:%m-%d} {end:%H:%M}'


def _day_card_line(item) -> str:
    """Format one card row in the V4 当日排卡 body."""
    data = item.get('data') or {}
    name = _h(str(data.get('姓名') or '未命名').strip() or '未命名')
    short_bank = _h(_short_bank_name(_card_bank(data)))
    amt = _h(str(data.get('金额') or '').strip())
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    finished = status in (STATUS_WITHDRAWN, STATUS_COMPLETED) or item.get('withdrawn') or item.get('completed')
    if finished:
        icon = '🔴' if (status == STATUS_WITHDRAWN or item.get('withdrawn')) else '🟣'
        parts = [name]
        if short_bank:
            parts.append(short_bank)
        if amt:
            parts.append(amt)
        return f'{icon} ' + ' · '.join(parts)
    if status == STATUS_DISPATCHED or item.get('dispatched'):
        icon = '🔵'
    else:
        icon = '🟢' if item.get('received') else '⚪'
    parts = [name]
    if short_bank:
        parts.append(short_bank)
    if data.get('优先'):
        parts.append(f'🌟 {amt}' if amt else '🌟 优先')
    elif amt:
        parts.append(amt)
    line = f'{icon} ' + ' · '.join(parts)
    if status == STATUS_WITHDRAW_PENDING or item.get('pending_withdraw'):
        line += '（拉停跟进中）' if item.get('withdraw_followed_up') else '（撤卡待确认）'
    return line


def _arranged_today_text(start, end, items, page=0) -> str:
    """V4 当日排卡 body (HTML): period + counts + per-card lines + optional 已结束 section."""
    if not items:
        return '<b>📋 当日排卡</b>\n本账期暂无排卡记录。'
    active, finished = _split_day_items(items)
    n_dispatched = sum(1 for x in active if x.get('dispatched') or x.get('status') == STATUS_DISPATCHED)
    n_arranging = len(active) - n_dispatched
    lines = [
        '<b>📋 当日排卡</b>',
        _day_window_label(start, end),
        f'⏳ 排卡中 {n_arranging}　🔵 已派单 {n_dispatched}',
    ]
    flat = _day_flat_items(items)
    page = _clamp_page(page, flat)
    offset = page * DAY_PAGE_SIZE
    page_items = flat[offset:offset + DAY_PAGE_SIZE]
    page_active = [x for x in page_items if not x.get('withdrawn') and not x.get('completed')]
    page_finished = [x for x in page_items if x.get('withdrawn') or x.get('completed')]
    if page_active:
        lines.append('')
        lines.extend(_day_card_line(x) for x in page_active)
    if page_finished:
        lines.append('')
        lines.append(f'已结束　{len(finished)}')
        lines.extend(_day_card_line(x) for x in page_finished)
    return '\n'.join(lines)


def _day_finished_text(start, end, finished, page=0) -> str:
    head = '<b>📁 已结束</b>\n' + _day_window_label(start, end)
    if not finished:
        return head + '\n暂无已结束卡片'
    return head + f'\n共 {len(finished)} 张'


def _day_row_label(index, item) -> str:
    data = item.get('data') or {}
    name = str(data.get('姓名') or '未命名').strip()
    amt = _compact_amount(data.get('金额') or '')
    short_bank = _short_bank_name(_card_bank(data))
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    badge = _status_badge(status)
    star = '🌟' if (data.get('优先') and status in (STATUS_ARRANGED, STATUS_DISPATCHED)) else ''
    left = f'{index}｜{badge} {star}{name} {amt}'.strip()
    return f'{left}｜{short_bank}' if short_bank else left


def _day_status_button_label(item) -> str:
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    return _status_title(status)


def _day_name_button_label(item) -> str:
    data = item.get('data') or {}
    name = str(data.get('姓名') or '未命名').strip()
    short_bank = _short_bank_name(_card_bank(data))
    star = '🌟 ' if data.get('优先') else ''
    if short_bank:
        return f'{star}{name}｜{short_bank}'
    return f'{star}{name}'


def _day_action_candidates(items, action):
    """Return candidate items eligible for a V4 当日排卡 bottom function button."""
    flat = _day_flat_items(items)
    def st(x):
        return x.get('status') or _card_status(x, pending_withdraw=bool(x.get('pending_withdraw')))
    if action == 'prio':
        return [x for x in flat if st(x) == STATUS_ARRANGED]
    if action in ('amt', 'resend', 'done', 'wd'):
        return [x for x in flat if st(x) in (STATUS_ARRANGED, STATUS_DISPATCHED)]
    if action == 'remind':
        return [x for x in flat if st(x) == STATUS_WITHDRAW_PENDING]
    if action == 'rearr':
        return [x for x in flat if st(x) in (STATUS_WITHDRAWN, STATUS_COMPLETED)]
    return []


def _day_list_keyboard(pair_id, items, page=0):
    """V4 当日排卡 keyboard: optional pagination + fixed action buttons (hidden when no eligible cards)."""
    rows = []
    flat = _day_flat_items(items)
    page = _clamp_page(page, flat)
    pages = _day_pages(flat)
    if pages > 1:
        rows.append([
            InlineKeyboardButton('‹ 上页', callback_data=f'yamdaypage:{pair_id}:{max(0, page - 1)}'),
            InlineKeyboardButton(f'{page + 1}/{pages}', callback_data=f'yamdaypage:{pair_id}:{page}'),
            InlineKeyboardButton('下页 ›', callback_data=f'yamdaypage:{pair_id}:{min(pages - 1, page + 1)}'),
        ])
    has_prio = bool(_day_action_candidates(items, 'prio'))
    has_online = bool(_day_action_candidates(items, 'amt'))
    has_pending_wd = bool(_day_action_candidates(items, 'remind'))
    has_finished = bool(_day_action_candidates(items, 'rearr'))

    row1 = []
    if has_prio:
        row1.append(InlineKeyboardButton('🌟 优先派单', callback_data=f'yamdayact:{pair_id}:prio'))
    if has_online:
        row1.append(InlineKeyboardButton('✏️ 修改额度', callback_data=f'yamdayact:{pair_id}:amt'))
    if row1:
        rows.append(row1)

    if has_online:
        rows.append([
            InlineKeyboardButton('📩 重新发送', callback_data=f'yamdayact:{pair_id}:resend'),
            InlineKeyboardButton('📄 入金完成', callback_data=f'yamdayact:{pair_id}:done'),
        ])

    row3 = []
    if has_online:
        row3.append(InlineKeyboardButton('📌 撤卡请求', callback_data=f'yamdayact:{pair_id}:wd'))
    if has_pending_wd:
        row3.append(InlineKeyboardButton('🔔 撤卡进度', callback_data=f'yamdayact:{pair_id}:remind'))
    if row3:
        rows.append(row3)

    row4 = []
    if has_finished:
        row4.append(InlineKeyboardButton('🔄 重新排卡', callback_data=f'yamdayact:{pair_id}:rearr'))
    row4.append(InlineKeyboardButton('收起', callback_data=f'yamdayclose:{pair_id}'))
    rows.append(row4)
    return InlineKeyboardMarkup(rows)


_DAY_ACTION_META = {
    'prio': ('🌟 优先派单', '请选择要切换优先派单的卡片：'),
    'amt': ('✏️ 修改额度', '请选择要修改额度的卡片：'),
    'resend': ('📩 重新发送', '请选择要重新发送的卡片：'),
    'done': ('📄 入金完成', '请选择要标记入金完成的卡片：'),
    'wd': ('📌 撤卡请求', '请选择要撤卡或拉停的卡片：'),
    'remind': ('🔔 撤卡进度', '点击下方卡片可再次提醒确认：'),
    'rearr': ('🔄 重新排卡', '请选择要重新排卡的已结束卡片：'),
}


def _day_picker_view(pair_id, items, action):
    """Card-selection screen after tapping a V4 bottom function button."""
    title, subtitle = _DAY_ACTION_META.get(action, ('📋 选择卡片', '请选择要操作的卡片：'))
    cands = _day_action_candidates(items, action)
    if not cands:
        text = f'<b>{title}</b>\n当前没有可操作的卡片。'
        return text, InlineKeyboardMarkup([_day_back_row(pair_id)])
    lines = [f'<b>{title}</b>', subtitle]
    if action == 'remind':
        lines.append('')
        for item in cands:
            ident = _h(_card_ident_line(item.get('data') or {}))
            stage = '🟡 拉停跟进中' if item.get('withdraw_followed_up') else '🛑 撤卡待确认'
            lines.append(f'{stage} · {ident}')
    rows = []
    for item in cands:
        oid = item['original']
        ident = _card_ident_line(item.get('data') or {})
        if action == 'prio':
            label = f'🌟 {ident}（取消优先）' if (item.get('data') or {}).get('优先') else ident
            cb = f'yamdaypick:{pair_id}:prio:{oid}'
        elif action == 'amt':
            label, cb = ident, f'yamdayamt:{pair_id}:{oid}'
        elif action == 'resend':
            label, cb = ident, f'yamdayresend:{pair_id}:{oid}'
        elif action == 'done':
            label, cb = ident, f'yamdaydone:{pair_id}:{oid}'
        elif action == 'wd':
            label, cb = ident, f'yamdaywd:{pair_id}:{oid}'
        elif action == 'remind':
            label, cb = f'🔔 再次提醒 · {ident}', f'yamdayremind:{pair_id}:{oid}'
        else:
            label, cb = ident, f'yamdayrearr:{pair_id}:{oid}'
        rows.append([InlineKeyboardButton(label, callback_data=cb)])
    rows.append(_day_back_row(pair_id))
    return '\n'.join(lines), InlineKeyboardMarkup(rows)


def _day_finished_keyboard(pair_id, finished, page=0):
    rows = []
    page = _clamp_page(page, finished)
    offset = page * DAY_PAGE_SIZE
    for i, item in enumerate(finished[offset:offset + DAY_PAGE_SIZE], offset + 1):
        rows.append([InlineKeyboardButton(_day_row_label(i, item),
                                          callback_data=f'yamdayfincard:{pair_id}:{item["original"]}')])
    pages = _day_pages(finished)
    if pages > 1:
        rows.append([
            InlineKeyboardButton('‹ 上页', callback_data=f'yamdayfin:{pair_id}:{max(0, page - 1)}'),
            InlineKeyboardButton(f'{page + 1}/{pages}', callback_data=f'yamdayfin:{pair_id}:{page}'),
            InlineKeyboardButton('下页 ›', callback_data=f'yamdayfin:{pair_id}:{min(pages - 1, page + 1)}'),
        ])
    rows.append(_day_back_row(pair_id))
    return InlineKeyboardMarkup(rows)


DAY_AMOUNT_PRESETS = ('1万内', '3万内', '5万内', '10万内', '20万内')


def _day_find(items, original_id):
    for index, item in enumerate(items, 1):
        if item['original'] == original_id:
            return index, item
    return None, None


def _day_item_from_card(card, original_id, items):
    """Item for a card: from today's list when present, otherwise from the card record."""
    _, item = _day_find(items, original_id)
    if item is not None:
        return item
    w = _is_withdrawn_state(card)
    c = (not w) and _is_completed(card)
    d = _is_dispatched(card)
    st = _card_status(card)
    return {
        'original': original_id,
        'data': (card or {}).get('data') or {},
        'withdrawn': w,
        'completed': c,
        'dispatched': d,
        'pending_withdraw': False,
        'status': st,
    }


def _day_panel_status(item) -> str:
    data = item.get('data') or {}
    shown = ' '.join(p for p in (str(data.get('备注') or '').strip(), str(data.get('金额') or '').strip()) if p) or '—'
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    title = _status_title(status)
    if status == STATUS_WITHDRAW_PENDING and item.get('withdraw_followed_up'):
        title = f'{title}（已跟进处理中）'
    parts = [title, _h(shown)]
    if data.get('优先') and status in (STATUS_ARRANGED, STATUS_DISPATCHED, STATUS_WITHDRAW_PENDING):
        parts.append('🌟优先')
    return ' · '.join(parts)


def _day_panel_text(item) -> str:
    data = item.get('data') or {}
    name = _h(str(data.get('姓名') or '未命名').strip())
    bank = _h(_card_bank(data) or '—')
    return f'<b>{name} · {bank}</b>\n{_day_panel_status(item)}'


def _day_back_row(pair_id, *, to_finished=False, page=0):
    cb = f'yamdayfin:{pair_id}:{page}' if to_finished else f'yamdayback:{pair_id}'
    return [InlineKeyboardButton('‹ 返回', callback_data=cb),
            InlineKeyboardButton('收起', callback_data=f'yamdayclose:{pair_id}')]


def _day_panel_keyboard(pair_id, original_id, item, *, from_finished=False, fin_page=0):
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    rows = []
    if status == STATUS_ARRANGED:
        if (item.get('data') or {}).get('优先'):
            first = InlineKeyboardButton('取消优先', callback_data=f'yamdayunprio:{pair_id}:{original_id}')
        else:
            first = InlineKeyboardButton('🌟 优先', callback_data=f'yamdayprio:{pair_id}:{original_id}')
        rows.append([first, InlineKeyboardButton('✏️ 改额', callback_data=f'yamdayamt:{pair_id}:{original_id}')])
        rows.append([
            InlineKeyboardButton('🔁 重发', callback_data=f'yamdayresend:{pair_id}:{original_id}'),
            InlineKeyboardButton('🟣 完结', callback_data=f'yamdaydone:{pair_id}:{original_id}'),
        ])
        rows.append([InlineKeyboardButton('📌 撤卡', callback_data=f'yamdaywd:{pair_id}:{original_id}')])
        rows.append(_day_back_row(pair_id))
    elif status == STATUS_DISPATCHED:
        rows.append([
            InlineKeyboardButton('✏️ 改额', callback_data=f'yamdayamt:{pair_id}:{original_id}'),
            InlineKeyboardButton('🔁 重发', callback_data=f'yamdayresend:{pair_id}:{original_id}'),
        ])
        rows.append([
            InlineKeyboardButton('🟣 完结', callback_data=f'yamdaydone:{pair_id}:{original_id}'),
            InlineKeyboardButton('🚨 紧急撤卡', callback_data=f'yamdaywd:{pair_id}:{original_id}'),
        ])
        rows.append(_day_back_row(pair_id))
    elif status == STATUS_WITHDRAW_PENDING:
        rows.append([InlineKeyboardButton('🔔 再催一次', callback_data=f'yamdayremind:{pair_id}:{original_id}')])
        rows.append(_day_back_row(pair_id))
    else:
        # Closed card (🟣 已完结 or 🔴 已撤卡)
        rows.append([InlineKeyboardButton('📤 重新排卡', callback_data=f'yamdayrearr:{pair_id}:{original_id}')])
        rows.append(_day_back_row(pair_id))
    return InlineKeyboardMarkup(rows)


def _day_amount_text(item) -> str:
    data = item.get('data') or {}
    ident = _h(_card_ident_line(data))
    current = _h(str(data.get('金额') or '未设置').strip() or '未设置')
    return f'<b>✏️ 修改额度</b>\n\n{ident}\n当前额度：{current}'


def _day_amount_keyboard(pair_id, original_id):
    def btn(label, code):
        return InlineKeyboardButton(label, callback_data=f'yamdayset:{pair_id}:{original_id}:{code}')
    return InlineKeyboardMarkup([
        [btn('1万内', '1'), btn('3万内', '3')],
        [btn('5万内', '5'), btn('10万内', '10')],
        [btn('✏️ 自定义', 'other'), InlineKeyboardButton('‹ 返回', callback_data=f'yamdaypanel:{pair_id}:{original_id}')],
    ])


def _day_confirm_view(pair_id, original_id, item, kind):
    ident = _h(_card_ident_line(item.get('data') or {}))
    status = item.get('status') or _card_status(item, pending_withdraw=bool(item.get('pending_withdraw')))
    if kind == 'prio':
        text = f'<b>🌟 优先派单</b>\n\n{ident}\n确认设为优先派单？'
        ok_label, no_label, ok, no = '确认优先', '‹ 返回', 'yamdaypriook', 'yamdaypriono'
    elif kind == 'unprio':
        text = f'<b>🌟 取消优先</b>\n\n{ident}\n确认取消优先派单？'
        ok_label, no_label, ok, no = '确认取消', '‹ 返回', 'yamdayunpriook', 'yamdayunpriono'
    elif kind == 'resend':
        text = f'<b>📩 重新发送</b>\n\n{ident}\n确认重新发送这张卡？'
        ok_label, no_label, ok, no = '确认发送', '‹ 返回', 'yamdayresendok', 'yamdayresendno'
    elif kind == 'done':
        text = f'<b>📄 入金完成</b>\n\n{ident}\n确认入金完成？本次操作仅完结卡片。'
        ok_label, no_label, ok, no = '确认完结', '‹ 返回', 'yamdaydoneok', 'yamdaydoneno'
    elif kind == 'rearr':
        text = f'<b>🔄 重新排卡</b>\n\n{ident}\n确认重新排一轮？旧卡与历史账单不变。'
        ok_label, no_label, ok, no = '确认重排', '‹ 返回', 'yamdayrearrok', 'yamdayrearrno'
    else:
        if status == STATUS_DISPATCHED or item.get('dispatched'):
            text = f'<b>🚨 拉停确认</b>\n\n{ident}\n该卡已派单，确认通知拉停？'
            ok_label, no_label = '确认拉停', '取消'
        else:
            text = f'<b>🛑 撤卡确认</b>\n\n{ident}\n确认撤回这张卡？'
            ok_label, no_label = '确认撤卡', '取消'
        ok, no = 'yamdaywdok', 'yamdaywdno'
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(ok_label, callback_data=f'{ok}:{pair_id}:{original_id}'),
        InlineKeyboardButton(no_label, callback_data=f'{no}:{pair_id}:{original_id}'),
    ]])
    return text, markup


def _day_entry_of(entries, mid):
    for entry in entries:
        if entry['id'] == mid:
            return entry
    return None


async def _day_set_view(db, bid, gid, mid, view, original=None, origin=None, kind=None, page=None):
    """Remember what a tracked 当日排卡 message currently shows."""
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    entry = _day_entry_of(entries, mid)
    if entry is None:
        entry = {'id': mid, 'page': 0}
        entries.append(entry)
    entry['view'] = view
    if page is not None:
        entry['page'] = page
    if original is not None:
        entry['original'] = original
    if origin is not None:
        entry['origin'] = origin
    if kind is not None:
        entry['kind'] = kind
    elif view not in ('confirm', 'pick'):
        entry.pop('kind', None)
    await _write(db, _day_lists_key(bid, gid), entries[-10:])


async def _day_view_of(db, bid, gid, mid):
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    return _day_entry_of(entries, mid) or {'id': mid, 'page': 0}


def _day_from_panel(entry) -> bool:
    """True when this message is (or was, before a confirm/amount screen) a card operation panel."""
    view = entry.get('view') or 'list'
    if view in ('panel', 'finpanel', 'amount'):
        return True
    return view == 'confirm' and entry.get('origin') in ('panel', 'finpanel')


async def _day_drop_entry(db, bid, gid, mid):
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    kept = [e for e in entries if e['id'] != mid]
    if len(kept) != len(entries):
        await _write(db, _day_lists_key(bid, gid), kept)


def _day_render_entry(pair_id, entry, items, start=None, end=None):
    """Text + keyboard for a tracked 当日排卡 message according to its stored view."""
    view = entry.get('view') or 'list'
    oid = entry.get('original')
    _, item = _day_find(items, oid) if oid is not None else (None, None)
    if view == 'pick' and entry.get('kind'):
        cands = _day_action_candidates(items, entry['kind'])
        if cands:
            return _day_picker_view(pair_id, items, entry['kind'])
    if view == 'finished':
        page = _clamp_page(entry.get('page') or 0, items)
        return _arranged_today_text(start, end, items, page), _day_list_keyboard(pair_id, items, page)
    if view == 'finpanel' and item is not None:
        return _day_panel_text(item), _day_panel_keyboard(pair_id, oid, item)
    if view != 'list' and item is not None:
        if view == 'amount' and item.get('status') in (STATUS_ARRANGED, STATUS_DISPATCHED):
            return _day_amount_text(item), _day_amount_keyboard(pair_id, oid)
        if view == 'confirm':
            return _day_confirm_view(pair_id, oid, item, entry.get('kind') or 'prio')
        if view == 'panel':
            return _day_panel_text(item), _day_panel_keyboard(pair_id, oid, item)
    page = _clamp_page(entry.get('page') or 0, items)
    return _arranged_today_text(start, end, items, page), _day_list_keyboard(pair_id, items, page)


def _day_entries(ids):
    """Stored 当日排卡 list messages as [{'id', 'page'}] (legacy entries were plain ids)."""
    out = []
    for x in ids if isinstance(ids, list) else []:
        if isinstance(x, dict) and x.get('id'):
            entry = dict(x)
            entry['page'] = x.get('page') or 0
            out.append(entry)
        elif isinstance(x, int):
            out.append({'id': x, 'page': 0})
    return out


def _day_lists_key(bid, gid):
    return _key(bid, 'day_lists', gid)


async def _refresh_day_lists(bot, db, bid, gid):
    """Re-render stored 当日排卡 list messages for the current business day."""
    entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
    if not entries:
        return
    pair = await _active_pair(db, bid, gid)
    if not pair:
        return
    start, end, items = await _arranged_today(db, bid, gid)
    for entry in entries[-10:]:
        text, markup = _day_render_entry(pair['id'], entry, items, start=start, end=end)
        await _edit_notice_full(bot, gid, entry['id'], text, markup, media=None, parse_mode=HTML)


async def show_arranged_today(update, context):
    """当日排卡: one concise list of cards arranged in the current 19:00 business-day window."""
    if not _group(update):
        return
    msg, gid, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        if _is_b_group(gid):
            return await msg.reply_text(A_GROUP_ONLY_TEXT)
        if not await is_operator(uid, gid, db):
            return await msg.reply_text('<b>无法查看当日排卡</b>\n只有授权操作人可以查看当日排卡。', parse_mode=HTML)
        start, end, items = await _arranged_today(db, bid, gid)
        pair = await _active_pair(db, bid, gid)
        markup = _day_list_keyboard(pair['id'], items, 0) if pair else None
        sent = await msg.reply_text(_arranged_today_text(start, end, items, 0), reply_markup=markup, parse_mode=HTML)
        if sent is not None and getattr(sent, 'message_id', None):
            ids = _day_entries(await _read(db, _day_lists_key(bid, gid)))
            ids.append({'id': sent.message_id, 'page': 0, 'view': 'list'})
            await _write(db, _day_lists_key(bid, gid), ids[-10:])
            await db.commit()


async def _withdraw_card_callback(update, context, confirm: bool):
    """A-group 确认撤卡 / 取消 on the anti-misclick prompt."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update) or getattr(getattr(query.message, 'from_user', None), 'id', None) != context.bot.id:
        return await _safe_answer_query(query, '仅限本群成员操作', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    if _is_b_group(gid):
        return await _safe_answer_query(query, A_GROUP_ONLY_TEXT, show_alert=True)
    try:
        member = await context.bot.get_chat_member(gid, uid)
    except TelegramError:
        return await _safe_answer_query(query, '无法核实成员身份', show_alert=True)
    if member.status not in ('member', 'administrator', 'creator') and not (
            member.status == 'restricted' and getattr(member, 'is_member', False)):
        return await _safe_answer_query(query, '仅限本群成员操作', show_alert=True)
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        key = _key(bid, 'card', gid, original_id)
        card = await _read(db, key)
        if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if not card.get('arranged'):
            return await _safe_answer_query(query, '该卡片未排', show_alert=True)
        if card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'):
            return await _safe_answer_query(query, WITHDRAWN_REMARK)
        if not confirm:
            await _set_query_markup(
                query, _card_keyboard(pair_id, original_id, arranged=True, data=card.get('data') or {}))
            return await _safe_answer_query(query, '已取消撤卡')
        arranged_markup = _card_keyboard(pair_id, original_id, arranged=True, data=card.get('data') or {})
    # Restore the master card buttons; the card stays active until withdrawal is confirmed.
    await _set_query_markup(query, arranged_markup)
    status, sent, state = await _send_pause_request(context, gid, original_id, expected_pair=pair_id,
                                                    source_notice=query.message.message_id)
    if not sent:
        try:
            await context.bot.send_message(
                chat_id=gid, text=WITHDRAW_SEND_FAILED_TEXT,
                reply_to_message_id=query.message.message_id, allow_sending_without_reply=True,
                reply_markup=_withdraw_retry_keyboard(pair_id, original_id))
        except TelegramError:
            pass
    await _safe_answer_query(query, status, show_alert=True)


async def confirm_withdraw_card(update, context):
    await _withdraw_card_callback(update, context, True)


async def cancel_withdraw_card(update, context):
    await _withdraw_card_callback(update, context, False)


async def _day_item_for(db, bid, gid, original_id):
    """Build the 当日排卡 item for one card (index unknown -> 0)."""
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict):
        return None, None
    withdrawn = bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))
    if not withdrawn:
        _, _, items = await _arranged_today(db, bid, gid)
        withdrawn = any(i['original'] == original_id and i['withdrawn'] for i in items)
    ts = card.get('arranged_at')
    if not ts:
        link = await db.scalar(select(SystemConfig).where(
            SystemConfig.key == _key(bid, 'msg', gid, original_id)))
        ts = _db_utc_epoch(link.created_at) if link is not None else time.time()
    return card, {'original': original_id, 'ts': ts, 'data': card.get('data') or {}, 'withdrawn': withdrawn}


def _day_note_key(bid, gid, uid):
    return _key(bid, 'day_note_edit', gid, uid)


async def _day_callback_card(update, context, db):
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        parts = query.data.split(':')
        pair_id, original_id = parts[1], parts[2]
        original_id = int(original_id)
        original_id = int(original_id)
    except (ValueError, AttributeError, IndexError):
        await _safe_answer_query(query, '卡片无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict) or not card.get('arranged'):
        await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        return None
    return gid, bid, uid, pair, original_id, card


async def edit_day_remark(update, context):
    """✏️修改备注 on a 当日排卡 card message."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        await _write(db, _day_note_key(bid, gid, uid), {
            'original': original_id, 'day_msg': query.message.message_id,
            'expires': time.time() + CARD_PENDING_TTL})
        await db.commit()
        current = (card.get('data') or {}).get('金额') or '—'
    try:
        sent = await context.bot.send_message(
            chat_id=gid, reply_to_message_id=query.message.message_id, allow_sending_without_reply=True,
            text=f'<b>修改额度</b>\n\n请回复本条消息，发送新的额度，格式为「X万内」（如 5万内、10万内）。\n当前：{_h(current)}\n30 分钟内有效。', parse_mode=HTML,
            reply_markup=ForceReply(selective=True))
        if sent is not None and getattr(sent, 'message_id', None):
            async with asynccontextmanager(get_db)() as db:
                ed = await _read(db, _day_note_key(bid, gid, uid))
                if isinstance(ed, dict):
                    ed['prompt_msg_id'] = sent.message_id
                    ed.setdefault('chat_id', gid)
                    ed.setdefault('user_id', uid)
                    await _write(db, _day_note_key(bid, gid, uid), ed)
                    await db.commit()
    except TelegramError:
        pass
    await _safe_answer_query(query)


def _parse_remark_amount(text):
    """改备注额度: only 「X万内」 amounts. 5 / 5万 / 5万内 / 2.5万内 -> 5万内 / 2.5万内.

    Pure numbers >= 1000 (e.g. 20000), ranges and arbitrary text are rejected.
    Returns (value or None, priority_suffix_typed).
    """
    s = (text or '').strip()
    priority = False
    for suffix in ('麻烦优先排单🔅', '麻烦优先排单', '麻烦优先派单🔅', '麻烦优先派单', '优先'):
        if s.endswith(suffix):
            priority = True
            s = s[:-len(suffix)].strip()
            break
    s = re.sub(r'^[📝🌟]\s*', '', s).strip()
    s = re.sub(r'^(?:备注|金额|额度)\s*[:：]?\s*', '', s).strip()
    m = re.fullmatch(r'(\d+(?:\.\d+)?)\s*(万|萬|w|W)?\s*(内|以内)?', s)
    if not m:
        return None, priority
    num, unit, inner = m.groups()
    try:
        v = float(num)
    except ValueError:
        return None, priority
    if v <= 0:
        return None, priority
    if not unit and not inner and v >= 1000:
        return None, priority  # e.g. 20000 is not a remark amount
    if '.' in num:
        num = num.rstrip('0').rstrip('.')
    return f'{num}万内', priority


def _priority_only(text):
    """True when the edit text is only a priority marker (optionally with emoji / 备注 label)."""
    s = (text or '').strip()
    s = re.sub(r'^[📝🌟]\s*', '', s).strip()
    s = re.sub(r'^(?:备注|金额|额度)\s*[:：]?\s*', '', s).strip()
    return s in ('优先', '麻烦优先排单', '麻烦优先排单🔅', '麻烦优先派单', '麻烦优先派单🔅')


async def day_withdrawn_noop(update, context):
    """Withdrawn row button on the 当日排卡 list: just tell the user the card is withdrawn."""
    query = update.callback_query
    if query:
        await _safe_answer_query(query, '该卡已撤卡')


async def _apply_day_remark(db, context, msg, bid, gid, uid, key, edit):
    # Prevent photo/profile mismatch: ignore media messages during amount edit.
    if _is_media_message(msg):
        return False
    if edit.get('chat_id') not in (None, gid) or edit.get('user_id') not in (None, uid):
        return False
    text = (getattr(msg, 'text', None) or '').strip()
    if not text or text in ('排卡', '撤卡', '当日排卡', '卡资料'):
        return False
    replied = getattr(msg, 'reply_to_message', None)
    replied_to_prompt = bool(replied and edit.get('prompt_msg_id')
                             and replied.message_id == edit['prompt_msg_id'])
    card_key = _key(bid, 'card', gid, edit['original'])
    card = await _read(db, card_key)
    if not isinstance(card, dict):
        await _write(db, key, None)
        await db.commit()
        return False
    if edit.get('card_identity') and _identity_id(card.get('data') or {}) != edit['card_identity']:
        await _write(db, key, None)
        await db.commit()
        return False
    value, typed_priority = _parse_remark_amount(text)
    if not value and re.fullmatch(r'\d+(?:\.\d+)?', text):
        num = float(text)
        if 0 < num <= 1000:
            clean_num = text.rstrip('0').rstrip('.') if '.' in text else text
            value = f'{clean_num}万内'
    if not value and typed_priority and _priority_only(text):
        value = str((card.get('data') or {}).get('金额') or '').strip() or '—'
    # Do NOT hijack unrelated ordinary chat (e.g. "今晚见") unless user replied to the prompt!
    if not value:
        if not replied_to_prompt:
            return False
        await msg.reply_text('<b>⚠️ 额度格式不正确</b>\n请直接输入数字（如 8）或「X万内」（如 5万内）。', parse_mode=HTML)
        return True
    # Reject editing if card has become completed / withdrawn / voided / pending_withdraw!
    pair_id = edit.get('pair_id') or card.get('id')
    is_pending_wd = bool(
        (card.get('data') or {}).get('pending_withdraw')
        or card.get('pending_withdraw')
        or (pair_id and await _card_withdraw_pending(db, bid, gid, pair_id, edit['original']))
    )
    if _is_closed(card) or is_pending_wd:
        await _write(db, key, None)
        await db.commit()
        await msg.reply_text('该卡已结束或撤卡确认中，无法修改额度')
        return True
    if typed_priority:
        card['data'] = dict(card.get('data') or {}, 优先=True)
    data = dict(card.get('data') or {})
    data['金额'] = value
    card['data'] = data
    await _write(db, card_key, card)
    await _update_archive_amount(db, bid, gid, data)
    await _write(db, key, None)
    if edit.get('day_msg'):
        entry = await _day_view_of(db, bid, gid, edit['day_msg'])
        if entry.get('view') == 'amount' and entry.get('original') == edit['original']:
            await _day_set_view(db, bid, gid, edit['day_msg'], 'panel', original=edit['original'], origin='panel')
    await db.commit()
    if edit.get('prompt_msg_id'):
        try:
            await context.bot.delete_message(chat_id=gid, message_id=edit['prompt_msg_id'])
        except Exception:
            pass
    await _set_card_remark(db, context, bid, gid, edit['original'], card, value)
    await msg.reply_text(f'已改为 {value}')
    return True



async def _record_b_resend(db, bid, gid, pair, original_id, card, note, note_media):
    """Point the card at the new B copy while keeping every earlier B id and reverse mapping."""
    notes = _b_note_ids(card)
    if note.message_id not in notes:
        notes.append(note.message_id)
    card['notes'] = notes
    card['note'] = note.message_id
    card['note_media'] = note_media
    await _write(db, _key(bid, 'msg', gid, original_id),
                 {'id': pair['id'], 'peer': pair['peer'], 'message': note.message_id})
    await _write(db, _key(bid, 'msg', pair['peer'], note.message_id),
                 {'id': pair['id'], 'peer': gid, 'message': original_id})
    await _write(db, _key(bid, 'card', gid, original_id), card)
    await db.commit()


async def day_resend_prompt(update, context):
    """🔁重发 on 当日排卡: ask for confirmation on the list message itself."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        if any(i['original'] == original_id and i.get('pending_withdraw') for i in items):
            return await _safe_answer_query(query, '该卡撤卡待确认，暂不能重发', show_alert=True)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'resend')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认重发卡片？')


async def _day_resend_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        failed = False
        blocked = None
        if confirm:
            _, _, cur_items = await _arranged_today(db, bid, gid)
            cur_item = _day_item_from_card(card, original_id, cur_items)
            if cur_item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
                blocked = STATE_CHANGED_TOAST
            else:
                note, note_media = await _send_b_card_copy(context.bot, pair, card, pair['id'], original_id)
                if note is None or getattr(note, 'message_id', None) is None:
                    failed = True
                else:
                    await _record_b_resend(db, bid, gid, pair, original_id, card, note, note_media)
        panel = await _day_origin_panel(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                        'panel' if panel else 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    if blocked:
        return await _safe_answer_query(query, blocked, show_alert=True)
    if not confirm:
        return await _safe_answer_query(query, '已取消')
    if failed:
        return await _safe_answer_query(query, '重发失败', show_alert=True)
    await _safe_answer_query(query, '已重新发送')


async def confirm_day_resend(update, context):
    await _day_resend_decide(update, context, True)


async def cancel_day_resend(update, context):
    await _day_resend_decide(update, context, False)


async def day_withdraw_prompt(update, context):
    """⛔️撤卡 on a 当日排卡 message: show 确认撤卡？ / [确认撤卡] [取消]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_closed(card):
            _, _, items = await _arranged_today(db, bid, gid)
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        if any(i['original'] == original_id and i.get('pending_withdraw') for i in items) \
                and await _day_origin_panel(db, bid, gid, query.message.message_id):
            return await _safe_answer_query(query, '该卡撤卡待确认', show_alert=True)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'wd')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认撤卡？')


async def _day_withdraw_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        panel = (not confirm) and await _day_origin_panel(db, bid, gid, query.message.message_id)
        withdrawn = bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))
        if not confirm or withdrawn:
            _, _, items = await _arranged_today(db, bid, gid)
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                            'panel' if panel else 'list', original_id, card)
            await db.commit()
            await _refresh_day_lists(context.bot, db, bid, gid)
    if not confirm:
        return await _safe_answer_query(query, '已取消')
    if withdrawn or _is_completed(card):
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    # Ask the other side to confirm; withdrawal only completes after that confirmation.
    status, sent, state = await _send_pause_request(context, gid, original_id, expected_pair=pair['id'])
    if not sent:
        # Keep the card in its original status and offer a one-tap retry.
        async with asynccontextmanager(get_db)() as db:
            await _day_set_view(db, bid, gid, query.message.message_id, 'panel',
                                original=original_id, origin='panel')
            await db.commit()
        try:
            await query.edit_message_text(
                f'<b>{WITHDRAW_SEND_FAILED_TEXT}</b>', parse_mode=HTML,
                reply_markup=_withdraw_retry_keyboard(pair['id'], original_id))
        except TelegramError:
            pass
        return await _safe_answer_query(query, WITHDRAW_SEND_FAILED_TEXT, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, WITHDRAW_SENT_TEXT if sent else status, show_alert=not sent)


async def retry_withdraw(update, context):
    pass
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
            return await _safe_answer_query(query, WITHDRAW_SEND_FAILED_TEXT, show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or not card.get('arranged'):
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        if _is_closed(card):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    status, sent, state = await _send_pause_request(context, gid, original_id, expected_pair=pair_id)
    if not sent:
        try:
            await query.edit_message_text(
                f'<b>{WITHDRAW_SEND_FAILED_TEXT}</b>', parse_mode=HTML,
                reply_markup=_withdraw_retry_keyboard(pair_id, original_id))
        except TelegramError:
            pass
        return await _safe_answer_query(query, WITHDRAW_SEND_FAILED_TEXT, show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
        if _day_entry_of(entries, query.message.message_id) is not None:
            _, _, items = await _arranged_today(db, bid, gid)
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
        else:
            try:
                await query.edit_message_text(WITHDRAW_SENT_HTML, parse_mode=HTML)
            except TelegramError:
                pass
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, WITHDRAW_SENT_TEXT)


async def confirm_day_withdraw(update, context):
    await _day_withdraw_decide(update, context, True)


async def cancel_day_withdraw(update, context):
    await _day_withdraw_decide(update, context, False)


async def _set_card_remark(db, context, bid, gid, original_id, card, value):
    """Set a card's remark/amount and propagate to A master card, B button and 当日排卡 lists."""
    data = dict(card.get('data') or {})
    data['金额'] = value
    card['data'] = data
    await _write(db, _key(bid, 'card', gid, original_id), card)
    await _update_archive_amount(db, bid, gid, data)
    await db.commit()
    pair_id = card.get('id')
    await _refresh_all_card_buttons(context.bot, gid, card.get('peer'), pair_id, original_id, card)
    await _refresh_day_lists(context.bot, db, bid, gid)


def _priority_confirm_keyboard(pair_id, original_id, day=False):
    ok = 'yamdaypriook' if day else 'yamcardpriook'
    no = 'yamdaypriono' if day else 'yamcardpriono'
    return InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ 确认', callback_data=f'{ok}:{pair_id}:{original_id}'),
        InlineKeyboardButton('取消', callback_data=f'{no}:{pair_id}:{original_id}'),
    ]])


async def _master_card_for_query(update, context, db, *, arranged=True):
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        _, pair_id, original_id = query.data.split(':')
        original_id = int(original_id)
    except (ValueError, AttributeError):
        await _safe_answer_query(query, '卡片无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    card = await _read(db, _key(bid, 'card', gid, original_id))
    if not isinstance(card, dict) or card.get('notice') != query.message.message_id:
        await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        return None
    if arranged and not card.get('arranged'):
        await _safe_answer_query(query, '该卡片未排', show_alert=True)
        return None
    return gid, bid, uid, pair, original_id, card


def _is_withdrawn(card) -> bool:
    return bool(card.get('withdrawn') or (card.get('data') or {}).get('withdrawn'))


async def card_withdrawn_noop(update, context):
    query = update.callback_query
    if query:
        await _safe_answer_query(query, _CARD_STATUS_TOASTS[STATUS_WITHDRAWN])


async def master_priority_prompt(update, context):
    """🌟优先 on the arranged A-group master card: ask 确认优先派单？ via buttons only."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _master_card_for_query(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡')
        await _set_query_markup(query, _priority_confirm_keyboard(pair['id'], original_id))
    await _safe_answer_query(query, '确认优先派单？')


async def _master_priority_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _master_card_for_query(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            await _set_query_markup(query, _card_keyboard(pair['id'], original_id, arranged=True,
                                                          data=card.get('data') or {}, withdrawn=True))
            return await _safe_answer_query(query, '该卡已撤卡')
        if confirm:
            data = dict(card.get('data') or {})
            data['优先'] = True
            card['data'] = data
            await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
            return await _safe_answer_query(query, '已设为优先派单')
        await _set_query_markup(query, _card_keyboard(pair['id'], original_id, arranged=True,
                                                      data=card.get('data') or {}))
    await _safe_answer_query(query, '已取消')


async def master_priority_confirm(update, context):
    await _master_priority_decide(update, context, True)


async def master_priority_cancel(update, context):
    await _master_priority_decide(update, context, False)


async def master_remark_edit(update, context):
    """✏️改额 on the arranged A-group master card: ForceReply prompt, X万内 only."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _master_card_for_query(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡')
        await _write(db, _day_note_key(bid, gid, uid), {
            'original': original_id, 'expires': time.time() + CARD_PENDING_TTL})
        await db.commit()
        current = (card.get('data') or {}).get('金额') or '—'
    try:
        sent = await context.bot.send_message(
            chat_id=gid, reply_to_message_id=card['notice'], allow_sending_without_reply=True,
            text=f'<b>修改额度</b>\n\n请回复本条消息，发送新的额度，格式为「X万内」（如 5万内、10万内）。\n当前：{_h(current)}\n30 分钟内有效。', parse_mode=HTML,
            reply_markup=ForceReply(selective=True))
        if sent is not None and getattr(sent, 'message_id', None):
            async with asynccontextmanager(get_db)() as db:
                ed = await _read(db, _day_note_key(bid, gid, uid))
                if isinstance(ed, dict):
                    ed['prompt_msg_id'] = sent.message_id
                    ed.setdefault('chat_id', gid)
                    ed.setdefault('user_id', uid)
                    await _write(db, _day_note_key(bid, gid, uid), ed)
                    await db.commit()
    except TelegramError:
        pass
    await _safe_answer_query(query)


async def _day_prompt(db, bid, gid, pair, original_id, card, items, page, mid, kind):
    """Unified confirmation screen preserving origin ('panel' vs 'list') and page."""
    entry = await _day_view_of(db, bid, gid, mid)
    item = _day_item_from_card(card, original_id, items)
    origin = 'panel' if _day_from_panel(entry) else 'list'
    text, markup = _day_confirm_view(pair['id'], original_id, item, kind)
    await _day_set_view(db, bid, gid, mid, 'confirm', original=original_id, origin=origin, kind=kind, page=page)
    return text, markup

async def _day_show(query, db, bid, gid, pair, items, mid, target, original_id=None, card=None):
    """Edit the 当日排卡 message to the list or to one card's operation panel, and remember it."""
    entry = await _day_view_of(db, bid, gid, mid)
    page = _clamp_page(entry.get('page') or 0, items)
    if target == 'panel' and original_id is not None:
        item = _day_item_from_card(card or {}, original_id, items)
        await _day_set_view(db, bid, gid, mid, 'panel', original=original_id, origin='panel', page=page)
        text, markup = _day_panel_text(item), _day_panel_keyboard(pair['id'], original_id, item)
    else:
        await _day_set_view(db, bid, gid, mid, 'list', page=page)
        text, markup = _arranged_today_text(None, None, items, page), _day_list_keyboard(pair['id'], items, page)
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
    except TelegramError:
        pass


async def _day_origin_panel(db, bid, gid, mid) -> bool:
    return _day_from_panel(await _day_view_of(db, bid, gid, mid))


async def day_priority(update, context):
    """[N.🌟优先] on the 当日排卡 list: ask 确认优先派单？ first."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'prio')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认优先派单？')


async def _day_page_of(db, bid, gid, message_id, items):
    for entry in _day_entries(await _read(db, _day_lists_key(bid, gid))):
        if entry['id'] == message_id:
            return _clamp_page(entry['page'], items)
    return 0


async def _day_priority_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        state_changed = False
        if confirm:
            _, _, cur_items = await _arranged_today(db, bid, gid)
            cur_item = _day_item_from_card(card, original_id, cur_items)
            if cur_item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
                state_changed = True
            else:
                data = dict(card.get('data') or {})
                data['优先'] = True
                card['data'] = data
                await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
        panel = await _day_origin_panel(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                        'panel' if panel else 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    if state_changed:
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    await _safe_answer_query(query, '已设优先' if confirm else '已取消')


async def day_priority_confirm(update, context):
    await _day_priority_decide(update, context, True)


async def day_priority_cancel(update, context):
    await _day_priority_decide(update, context, False)


async def day_unpriority_prompt(update, context):
    """[N. 取消优先] on the 当日排卡 list: ask 确认取消 <姓名> 优先？ first."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        if _is_withdrawn(card):
            return await _safe_answer_query(query, '该卡已撤卡', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        text, markup = await _day_prompt(db, bid, gid, pair, original_id, card, items, page,
                                         query.message.message_id, 'unprio')
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query, '确认取消优先？')


async def _day_unpriority_decide(update, context, confirm):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        changed = False
        state_changed = False
        if confirm:
            _, _, cur_items = await _arranged_today(db, bid, gid)
            cur_item = _day_item_from_card(card, original_id, cur_items)
            if cur_item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
                state_changed = True
            else:
                data = dict(card.get('data') or {})
                if data.get('优先'):
                    data['优先'] = False
                    card['data'] = data
                    changed = True
                await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
        panel = await _day_origin_panel(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id,
                        'panel' if panel else 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    if not confirm:
        return await _safe_answer_query(query, '已取消')
    if state_changed:
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    await _safe_answer_query(query, '已取消优先' if changed else '该卡未设优先')


async def confirm_day_unpriority(update, context):
    await _day_unpriority_decide(update, context, True)


async def cancel_day_unpriority(update, context):
    await _day_unpriority_decide(update, context, False)


async def day_action_pick(update, context):
    """V4 当日排卡 bottom function button: show eligible cards to pick from."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        _, pair_id, action = query.data.split(':')
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '操作无效', show_alert=True)
    if action not in _DAY_ACTION_META:
        return await _safe_answer_query(query, '操作无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        _, _, items = await _arranged_today(db, bid, gid)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        cands = _day_action_candidates(items, action)
        if not cands:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
            await db.commit()
            return await _safe_answer_query(query, '当前没有可操作的卡片', show_alert=True)
        text, markup = _day_picker_view(pair['id'], items, action)
        await _day_set_view(db, bid, gid, query.message.message_id, 'pick', kind=action, origin='list', page=page)
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def day_priority_toggle(update, context):
    """V4 🌟 优先派单 card pick: directly toggle priority and return to 当日排卡."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        parts = query.data.split(':')
        pair_id, original_id = parts[1], int(parts[3])
    except (ValueError, IndexError, AttributeError):
        return await _safe_answer_query(query, '卡片无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        if pair['id'] != pair_id:
            return await _safe_answer_query(query, '关联已变更', show_alert=True)
        card = await _read(db, _key(bid, 'card', gid, original_id))
        if not isinstance(card, dict) or not card.get('arranged'):
            return await _safe_answer_query(query, '卡片关联失效', show_alert=True)
        _, _, cur_items = await _arranged_today(db, bid, gid)
        cur_item = _day_item_from_card(card, original_id, cur_items)
        if cur_item.get('status') != STATUS_ARRANGED:
            await _day_show(query, db, bid, gid, pair, cur_items, query.message.message_id, 'list')
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        data = dict(card.get('data') or {})
        new_prio = not bool(data.get('优先'))
        data['优先'] = new_prio
        card['data'] = data
        await _set_card_remark(db, context, bid, gid, original_id, card, data.get('金额') or '')
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, '已设为优先派单' if new_prio else '已取消优先')


async def day_page(update, context):
    """上一页 / 下一页 on the 当日排卡 list: edit the list message in place."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    if not _group(update):
        return await _safe_answer_query(query, '仅限群内操作', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    try:
        _, pair_id, page = query.data.split(':')
        page = int(page)
    except (ValueError, AttributeError):
        return await _safe_answer_query(query, '页面无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        if _is_b_group(gid):
            return await _safe_answer_query(query, A_GROUP_ONLY_TEXT, show_alert=True)
        if not await is_operator(uid, gid, db):
            return await _safe_answer_query(query, '只有授权操作人可以查看当日排卡', show_alert=True)
        pair = await _active_pair(db, bid, gid)
        if not pair or pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        _, _, items = await _arranged_today(db, bid, gid)
        page = _clamp_page(page, items)
        entries = _day_entries(await _read(db, _day_lists_key(bid, gid)))
        mid = query.message.message_id
        found = False
        for entry in entries:
            if entry['id'] == mid:
                entry['page'] = page
                entry['view'] = 'list'
                found = True
        if not found:
            entries.append({'id': mid, 'page': page, 'view': 'list'})
        await _write(db, _day_lists_key(bid, gid), entries[-10:])
        await db.commit()
        try:
            await query.edit_message_text(_arranged_today_text(None, None, items, page),
                                          reply_markup=_day_list_keyboard(pair['id'], items, page),
                                          parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)



async def _day_pair_guard(update, context, db):
    """Guard for 当日排卡 navigation callbacks: A group + operator + active pair. Returns (gid, bid, pair) or None."""
    query = update.callback_query
    ids = await _callback_guard(update, context, db)
    if not ids:
        return None
    gid, bid, uid = ids
    try:
        pair_id = query.data.split(':')[1]
    except (IndexError, AttributeError):
        await _safe_answer_query(query, '页面无效', show_alert=True)
        return None
    pair = await _active_pair(db, bid, gid)
    if not pair or pair['id'] != pair_id:
        await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        return None
    return gid, bid, pair


async def open_day_card(update, context):
    """Full-width card row on 当日排卡: switch the same message to the card's operation panel."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
        await db.commit()
    await _safe_answer_query(query)


async def back_day_list(update, context):
    """‹ 返回 on a card panel: back to the 当日排卡 list on the same page."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
        await db.commit()
    await _safe_answer_query(query)


async def close_day_list(update, context):
    """收起: delete the temporary 当日排卡 message (best effort)."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        await _day_drop_entry(db, bid, gid, query.message.message_id)
        await db.commit()
    try:
        await context.bot.delete_message(chat_id=gid, message_id=query.message.message_id)
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
    await _safe_answer_query(query, '已收起')


async def _day_clear_amount_edit(db, bid, gid, uid, original_id=None):
    key = _day_note_key(bid, gid, uid)
    edit = await _read(db, key)
    if isinstance(edit, dict) and (original_id is None or edit.get('original') == original_id):
        await _write(db, key, None)


async def day_amount_menu(update, context):
    """改额 on the card panel: show quick amount presets on the same message."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            return await _safe_answer_query(query, '该卡已结束或撤卡确认中，无法修改额度', show_alert=True)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        origin = 'panel' if _day_from_panel(entry) else 'list'
        await _day_set_view(db, bid, gid, query.message.message_id, 'amount', original=original_id, origin=origin)
        await db.commit()
        try:
            await query.edit_message_text(_day_amount_text(item),
                                          reply_markup=_day_amount_keyboard(pair['id'], original_id),
                                          parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def day_amount_back(update, context):
    """‹ 返回 on the 改额 presets: back to the card panel (or the list for an old list message)."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        await _day_clear_amount_edit(db, bid, gid, uid, original_id)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        _, _, items = await _arranged_today(db, bid, gid)
        view = entry.get('view') or 'list'
        if view in ('list', 'finished'):
            target = 'panel'
        else:
            target = 'list' if entry.get('origin') == 'list' else 'panel'
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, target, original_id, card)
        await db.commit()
    await _safe_answer_query(query)


async def day_amount_preset(update, context):
    """Preset amount (or 其他) on the 改额 screen."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        code = query.data.split(':')[3]
    except (IndexError, AttributeError):
        return await _safe_answer_query(query, '额度无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        if code == 'other':
            ident = _h(_card_ident_line(card.get('data') or {}))
            prompt_id = None
            try:
                sent = await context.bot.send_message(
                    chat_id=gid,
                    reply_to_message_id=query.message.message_id,
                    allow_sending_without_reply=True,
                    text=f'<b>✏️ 自定义额度</b>\n\n{ident}\n请回复本条输入新额度（如 8 或 8万内）',
                    parse_mode=HTML,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton('‹ 返回', callback_data=f'yamdayamt:{pair["id"]}:{original_id}'),
                        InlineKeyboardButton('取消', callback_data=f'yamdayamtcancel:{pair["id"]}:{original_id}'),
                    ]]),
                )
                prompt_id = getattr(sent, 'message_id', None)
            except TelegramError:
                pass
            await _write(db, _day_note_key(bid, gid, uid), {
                'chat_id': gid,
                'user_id': uid,
                'pair_id': pair['id'],
                'original': original_id,
                'card_identity': _identity_id(card.get('data') or {}),
                'day_msg': query.message.message_id,
                'prompt_msg_id': prompt_id,
                'expires': time.time() + CARD_PENDING_TTL,
            })
            await db.commit()
            return await _safe_answer_query(query)
        amount = f'{code}万内'
        if amount not in DAY_AMOUNT_PRESETS:
            return await _safe_answer_query(query, '额度无效', show_alert=True)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        back_target = 'list' if entry.get('origin') == 'list' else 'panel'
        await _day_clear_amount_edit(db, bid, gid, uid, original_id)
        data = dict(card.get('data') or {})
        data['金额'] = amount
        card['data'] = data
        await _write(db, _key(bid, 'card', gid, original_id), card)
        await db.commit()
        await _set_card_remark(db, context, bid, gid, original_id, card, amount)
        _, _, items = await _arranged_today(db, bid, gid)
        card = await _read(db, _key(bid, 'card', gid, original_id)) or card
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, back_target, original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, f'已改为 {amount}')




async def day_complete_prompt(update, context):
    """[🟣 完结] on an online card panel: show confirmation. Strictly blocked when 🛑 撤卡待确认."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        is_pw = (item.get('status') == STATUS_WITHDRAW_PENDING or item.get('pending_withdraw')
                 or await _card_withdraw_pending(db, bid, gid, pair['id'], original_id))
        if is_pw:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, WITHDRAW_COMPLETE_BLOCKED_TOAST, show_alert=True)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        page = await _day_page_of(db, bid, gid, query.message.message_id, items)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        origin = 'panel' if _day_from_panel(entry) else 'list'
        text, markup = _day_confirm_view(pair['id'], original_id, item, 'done')
        await _day_set_view(db, bid, gid, query.message.message_id, 'confirm',
                            original=original_id, origin=origin, kind='done', page=page)
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def _day_complete_decide(update, context, confirm: bool):
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        cancel_target = 'panel' if entry.get('origin') == 'panel' else 'list'
        if not confirm:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, cancel_target, original_id, card)
            await db.commit()
            return await _safe_answer_query(query, '已取消')
        # Strict backend iron rule: NEVER allow 完结 while 撤卡待确认 (including cross-day stale buttons)!
        is_pw = (item.get('status') == STATUS_WITHDRAW_PENDING or item.get('pending_withdraw')
                 or await _card_withdraw_pending(db, bid, gid, pair['id'], original_id))
        if is_pw:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, cancel_target, original_id, card)
            await db.commit()
            return await _safe_answer_query(query, WITHDRAW_COMPLETE_BLOCKED_TOAST, show_alert=True)
        if item.get('status') not in (STATUS_ARRANGED, STATUS_DISPATCHED):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        data = dict(card.get('data') or {})
        data['completed'] = True
        card['data'] = data
        card['completed'] = True
        card['closed_at'] = time.time()
        await _write(db, _key(bid, 'card', gid, original_id), card)
        await db.commit()
        b_gid = card.get('peer') or pair['peer']
        await _refresh_all_card_buttons(context.bot, gid, b_gid, card.get('id') or pair['id'], original_id, card)
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list', original_id, card)
        await db.commit()
        await _refresh_day_lists(context.bot, db, bid, gid)
    # No extra receipt message in A group (per spec).
    await _safe_answer_query(query, '已完结')


async def confirm_day_complete(update, context):
    await _day_complete_decide(update, context, True)


async def cancel_day_complete(update, context):
    await _day_complete_decide(update, context, False)


def _withdraw_nudge_text(card, dispatched: bool, *, fallback_ident: str = '') -> str:
    if dispatched:
        title, body = '拉停提醒', '该卡已派单，请尽快核实能否拉停'
    else:
        title, body = '撤卡提醒', '请尽快确认撤卡'
    ident = str(fallback_ident or '').strip()
    text = f'<b>{title}</b>\n\n<blockquote>{body}</blockquote>'
    if ident:
        text += f'\n{_h(ident)}'
    return text


async def day_remind_withdraw(update, context):
    """[🔔 再催一次] in 🛑 撤卡待确认 panel: send a new reminder replying to the original
    withdrawal notice (never deleting it), with a 60s per-card cooldown."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        if item.get('status') != STATUS_WITHDRAW_PENDING:
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        ident = await _read(db, _key(bid, 'pause_source', pair['id'], gid, original_id))
        if not ident:
            return await _safe_answer_query(query, '未找到待确认撤卡记录', show_alert=True)
        key = _key(bid, 'pause', ident)
        req = await _read(db, key)
        if not isinstance(req, dict) or req.get('confirmed'):
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        now = time.time()
        last = float(req.get('last_nudged_at') or 0)
        if last and now - last < WITHDRAW_NUDGE_COOLDOWN:
            return await _safe_answer_query(query, '刚刚已提醒过，请稍后再试')
        dispatched = bool(req.get('dispatched') or _is_dispatched(card))
        followed = bool(req.get('followed_up'))
        text = _withdraw_nudge_text(card, dispatched)
        markup = _withdraw_stage_keyboard(ident, dispatched=dispatched, followed_up=followed)
        peer = req.get('peer')
        sent = None
        notice_id = req.get('notice')
        if notice_id:
            try:
                sent = await context.bot.send_message(
                    chat_id=peer, text=text, parse_mode=HTML, reply_to_message_id=notice_id,
                    allow_sending_without_reply=False, reply_markup=markup)
            except TelegramError:
                sent = None
        if sent is None:
            fallback_text = _withdraw_nudge_text(
                card, dispatched, fallback_ident=_card_ident_line((card or {}).get('data') or {}))
            try:
                sent = await context.bot.send_message(
                    chat_id=peer, text=fallback_text, parse_mode=HTML, reply_markup=markup)
            except TelegramError:
                return await _safe_answer_query(query, '提醒发送失败，请稍后重试', show_alert=True)
        req['last_nudged_at'] = now
        req['remind_count'] = int(req.get('remind_count') or 0) + 1
        ids_ = list(req.get('reminder_msg_ids') or [])
        if getattr(sent, 'message_id', None):
            ids_.append(sent.message_id)
        req['reminder_msg_ids'] = ids_[-200:]
        await _write(db, key, req)
        await db.commit()
    _schedule_withdraw_reminder(context.bot, bid, ident)
    await _safe_answer_query(query, '已再次提醒跟进')


async def day_finished_list(update, context):
    """[📁 已结束] button / pagination: show today's finished (🟣 已完结 / 🔴 已撤卡) list in-place."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    try:
        parts = query.data.split(':')
        pair_id, page = parts[1], int(parts[2])
    except (ValueError, IndexError, AttributeError):
        return await _safe_answer_query(query, '列表无效', show_alert=True)
    async with asynccontextmanager(get_db)() as db:
        got = await _day_pair_guard(update, context, db)
        if not got:
            return
        gid, bid, pair = got
        if pair['id'] != pair_id:
            return await _safe_answer_query(query, '排卡功能未开启', show_alert=True)
        start, end, items = await _arranged_today(db, bid, gid)
        page = _clamp_page(page, items)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
        await db.commit()
    await _safe_answer_query(query)


async def open_day_finished_card(update, context):
    """Tap a card row inside 📁 已结束: show closed card panel with [📤 重新排卡]."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
        await db.commit()
    await _safe_answer_query(query)


async def day_rearrange_prompt(update, context):
    """[📤 重新排卡] on a closed card panel: show in-place confirmation."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        item = _day_item_from_card(card, original_id, items)
        if item.get('status') not in (STATUS_COMPLETED, STATUS_WITHDRAWN):
            await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'panel', original_id, card)
            await db.commit()
            return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        text, markup = _day_confirm_view(pair['id'], original_id, item, 'rearr')
        await _day_set_view(db, bid, gid, query.message.message_id, 'confirm',
                            original=original_id, origin='finpanel', kind='rearr', page=entry.get('page') or 0)
        await db.commit()
        try:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
        except TelegramError:
            pass
    await _safe_answer_query(query)


async def _day_rearrange_decide(update, context, confirm: bool):
    """Confirm or cancel [📤 重新排卡]: creates a brand-new A master card + B copy; old card stays closed."""
    query = update.callback_query
    if not query or not query.data or not query.message:
        return
    async with asynccontextmanager(get_db)() as db:
        got = await _day_callback_card(update, context, db)
        if not got:
            return
        gid, bid, uid, pair, original_id, card = got
        _, _, items = await _arranged_today(db, bid, gid)
        _, finished = _split_day_items(items)
        entry = await _day_view_of(db, bid, gid, query.message.message_id)
        fpage = _clamp_page(entry.get('page') or 0, finished)
        item = _day_item_from_card(card, original_id, items)
        if not confirm:
            await _day_set_view(db, bid, gid, query.message.message_id, 'finpanel',
                                original=original_id, origin='finpanel', page=fpage)
            await db.commit()
            try:
                await query.edit_message_text(
                    _day_panel_text(item),
                    reply_markup=_day_panel_keyboard(pair['id'], original_id, item, from_finished=True, fin_page=fpage),
                    parse_mode=HTML,
                )
            except TelegramError:
                pass
            return await _safe_answer_query(query, '已取消')
        old_data = card.get('data') or {}
        if await _has_active_same_name_bank(db, bid, gid, old_data):
            return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
        flight = (gid, _name_bank_key(old_data) or f'#{original_id}')
        if flight in _REARRANGE_INFLIGHT:
            return await _safe_answer_query(query, IN_FLIGHT_TEXT, show_alert=True)
        _REARRANGE_INFLIGHT.add(flight)
        try:
            return await _day_rearrange_locked(
                query, context, db, gid, bid, pair, original_id, card, old_data)
        finally:
            _REARRANGE_INFLIGHT.discard(flight)


async def _day_rearrange_locked(query, context, db, gid, bid, pair, original_id, card, old_data):
    # Re-check inside the lock: a previous tap may have just created the new online card.
    if await _has_active_same_name_bank(db, bid, gid, old_data):
        return await _safe_answer_query(query, DUPLICATE_ACTIVE_TEXT, show_alert=True)
    # The old card must still be closed.
    if not (_is_completed(card) or _is_withdrawn_state(card)):
        return await _safe_answer_query(query, STATE_CHANGED_TOAST, show_alert=True)
    try:
        return await _day_rearrange_send(query, context, db, gid, bid, pair, original_id, card, old_data)
    except Exception:
        logger.exception('Re-arrange failed unexpectedly (gid=%s original=%s)', gid, original_id)
        try:
            await _safe_answer_query(query, '重新排卡失败', show_alert=True)
        except Exception:
            pass


async def _day_rearrange_send(query, context, db, gid, bid, pair, original_id, card, old_data):
    # Prepare fresh data (clear closed/dispatched/priority flags on the new card)
    new_data = {k: old_data[k] for k in ('姓名', '银行', '卡号', '开户行', '金额', '备注') if k in old_data}
    card_text = _card_text(new_data, arranged=True)
    file_id = card.get('photo_file_id')
    photo_type = card.get('photo_type') or 'photo'
    # Send new A master card first
    a_msg = None
    a_media = None
    if file_id:
        try:
            if photo_type == 'document':
                a_msg = await context.bot.send_document(chat_id=gid, document=file_id, caption=card_text)
                a_media = 'document'
            else:
                a_msg = await context.bot.send_photo(chat_id=gid, photo=file_id, caption=card_text)
                a_media = 'photo'
        except Exception as exc:
            a_msg = None
            logger.warning('Re-arrange photo send to A group failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if a_msg is None:
        try:
            a_msg = await context.bot.send_message(chat_id=gid, text=card_text)
        except TelegramError:
            return await _safe_answer_query(query, '重新排卡失败', show_alert=True)
    new_oid = a_msg.message_id
    b_markup = _b_note_keyboard(pair['id'], new_oid, new_data)
    b_msg = None
    b_media = None
    if file_id:
        try:
            if photo_type == 'document':
                b_msg = await context.bot.send_document(
                    chat_id=pair['peer'], document=file_id, caption=card_text, reply_markup=b_markup)
                b_media = 'document'
            else:
                b_msg = await context.bot.send_photo(
                    chat_id=pair['peer'], photo=file_id, caption=card_text, reply_markup=b_markup)
                b_media = 'photo'
        except Exception as exc:
            b_msg = None
            logger.warning('Re-arrange photo send to B group failed (%s: %s); falling back to plain text',
                           type(exc).__name__, exc)
    if b_msg is None:
        try:
            b_msg = await context.bot.send_message(chat_id=pair['peer'], text=card_text, reply_markup=b_markup)
        except TelegramError:
            # Remove the just-sent A master card so no orphan card without a B copy remains.
            try:
                await context.bot.delete_message(chat_id=gid, message_id=new_oid)
            except TelegramError:
                try:
                    await _set_markup_by_id(context.bot, gid, new_oid, None)
                except Exception:
                    pass
            return await _safe_answer_query(query, '排卡发送失败，请稍后重试', show_alert=True)
    a_markup = _card_keyboard(pair['id'], new_oid, arranged=True, data=new_data)
    await _set_markup_by_id(context.bot, gid, new_oid, a_markup)
    await _write(db, _key(bid, 'msg', gid, new_oid),
                 {'id': pair['id'], 'peer': pair['peer'], 'message': b_msg.message_id})
    await _write(db, _key(bid, 'msg', pair['peer'], b_msg.message_id),
                 {'id': pair['id'], 'peer': gid, 'message': new_oid})
    new_card = {
        'id': pair['id'],
        'peer': pair['peer'],
        'notice': new_oid,
        'notice_media': a_media,
        'data': new_data,
        'arranged': True,
        'arranged_at': time.time(),
        'note': b_msg.message_id,
        'notes': [b_msg.message_id],
        'note_media': b_media,
        'photo_file_id': file_id,
        'photo_type': photo_type,
    }
    try:
        await _write(db, _key(bid, 'card', gid, new_oid), new_card)
        await db.commit()
    except Exception:
        logger.exception('Re-arrange DB write failed after A/B send (gid=%s new=%s)', gid, new_oid)
        try:
            await db.rollback()
        except Exception:
            pass
    _, _, items = await _arranged_today(db, bid, gid)
    await _day_show(query, db, bid, gid, pair, items, query.message.message_id, 'list')
    await db.commit()
    await _refresh_day_lists(context.bot, db, bid, gid)
    await _safe_answer_query(query, '已排卡，等待派单')


async def confirm_day_rearrange(update, context):
    await _day_rearrange_decide(update, context, True)


async def cancel_day_rearrange(update, context):
    await _day_rearrange_decide(update, context, False)


async def day_amount_cancel(update, context):
    """[❌ 取消] on ✏️ 改额 其他 prompt: clear pending edit and delete prompt."""
    query = update.callback_query
    if not query or not query.message:
        return
    gid, bid, uid = query.message.chat_id, context.bot.id, update.effective_user.id
    async with asynccontextmanager(get_db)() as db:
        await _write(db, _day_note_key(bid, gid, uid), None)
        await db.commit()
    try:
        await context.bot.delete_message(chat_id=gid, message_id=query.message.message_id)
    except TelegramError:
        await _set_query_markup(query, None)
    await _safe_answer_query(query, '已取消')

async def card_voided_noop(update, context):
    query = update.callback_query
    if query:
        await _safe_answer_query(query, _CARD_STATUS_TOASTS[STATUS_VOIDED])


async def collect_private_archive(update, context) -> bool:
    """Admin private chat: continue a 卡资料 新增 / 修改 session. Returns True if handled."""
    if not _is_private(update) or not update.effective_message:
        return False
    msg, chat_id, bid, uid = update.effective_message, update.effective_chat.id, context.bot.id, update.effective_user.id
    if not is_bot_admin(uid):
        return False
    async with asynccontextmanager(get_db)() as db:
        edit_key = _archive_edit_key(bid, chat_id, uid)
        edit = await _read(db, edit_key)
        if isinstance(edit, dict) and edit.get('expires', 0) >= time.time():
            if await _apply_archive_edit(db, context, msg, bid, chat_id, uid, edit_key, edit):
                return True
        pending_key = _private_pending_key(bid, chat_id, uid)
        pending = await _read(db, pending_key)
        if not isinstance(pending, dict) or not pending.get('archive_only'):
            return False
        now = time.time()
        if pending.get('expires', 0) + CARD_PENDING_GRACE < now:
            return False
        archive_gid = pending.get('archive_gid') or await _resolve_a_group_id(db, bid)
        pending.setdefault('data', {})
        if not _absorb(pending, msg):
            return False
        pending['expires'] = now + CARD_PENDING_TTL
        photo_ok = await _resolve_photo(db, bid, pending)
        missing = _missing_archive_entry(pending, photo_ok)
        if missing:
            await _write(db, pending_key, pending)
            await db.commit()
            await msg.reply_text(
                '<b>还缺少：' + '、'.join(missing) + '</b>\n请继续发送补齐后保存到卡资料。\n30 分钟内有效。',
                parse_mode=HTML, reply_markup=_input_cancel_keyboard())
            return True
        data = dict(pending.get('data') or {})
        if pending.get('amount'):
            data['金额'] = pending['amount']
        _fill_bank(data)
        if pending.get('photo_new') and pending.get('photo_file_id'):
            await _save_id_photo(db, bid, data, pending['photo_file_id'], pending.get('photo_type'))
        await _write(db, pending_key, None)
        await db.commit()
        await _archive_card(db, bid, archive_gid, data, pending)
        items = await _load_archive(db, bid, archive_gid)
    await msg.reply_text('<b>✅ 已保存到卡资料</b>\n\n' + _archive_list_text(items),
                         reply_markup=_archive_list_keyboard(items), parse_mode=HTML)
    return True


async def handle_private_card_archive(update, context) -> bool:
    """Private chat entry: 卡资料 command (admin only) or an active admin archive session."""
    if not _is_private(update) or not update.effective_message:
        return False
    msg = update.effective_message
    text = (msg.text or '').strip()
    if text and _ARCHIVE_CMD_RE.match(text):
        if not is_bot_admin(update.effective_user.id):
            await msg.reply_text(ADMIN_ONLY_TEXT)
            return True
        await show_card_archive(update, context)
        return True
    if msg.text and not msg.photo and not msg.document:
        from . import query as _query
        if _query.Z_AMOUNT_RE.match(msg.text) or text.lower().lstrip('/') == 'h0':
            return False
    return await collect_private_archive(update, context)


# ---------- B-side card reception (⚪ 已排卡 -> 🟢 排卡中) and A-side dispatch acknowledgement ----------

RECEPTION_EMOJIS = frozenset({'❤', '👍', '👌'})
RECEIVED_TOAST = '已标记接卡'
ACK_REPLY_TEXT = '1'
ACK_BARE_MAX_AGE = 12 * 3600


def _norm_emoji(value) -> str:
    return str(value or '').replace('\ufe0f', '')


def _added_ack_reaction(reaction_update) -> bool:
    """True if a ❤ / 👍 / 👌 emoji was newly added (removals and other emoji ignored)."""
    def emojis(items):
        return {_norm_emoji(getattr(r, 'emoji', None)) for r in (items or []) if getattr(r, 'emoji', None)}
    added = emojis(getattr(reaction_update, 'new_reaction', None)) - emojis(getattr(reaction_update, 'old_reaction', None))
    return bool(added & RECEPTION_EMOJIS)


async def _reception_blocked(db, bid, a_gid, pair_id, card) -> bool:
    """Card cannot be marked received: not arranged, already dispatched/received, closed, pending 撤卡, cut."""
    if not isinstance(card, dict) or not card.get('arranged'):
        return True
    if card.get('voided') or _is_withdrawn_state(card) or _is_completed(card):
        return True
    if _is_dispatched(card) or _is_received(card):
        return True
    if card.get('expired_cut'):
        return True
    data = card.get('data') or {}
    if data.get('pending_withdraw') or card.get('pending_withdraw'):
        return True
    try:
        if await _card_withdraw_pending(db, bid, a_gid, pair_id, card.get('_original')):
            return True
    except Exception:
        pass
    return False


async def _mark_card_received(bot, db, bid, a_gid, b_gid, pair_id, original_id) -> bool:
    """One-way, idempotent: mark the arranged card received and refresh A + B buttons only."""
    card_key = _key(bid, 'card', a_gid, original_id)
    card = await _read(db, card_key)
    if not isinstance(card, dict) or card.get('id') != pair_id:
        return False
    probe = dict(card)
    probe['_original'] = original_id
    if await _reception_blocked(db, bid, a_gid, pair_id, probe):
        return False
    data = dict(card.get('data') or {})
    data['received'] = True
    card['data'] = data
    card['received'] = True
    card['received_at'] = card.get('received_at') or time.time()
    await _write(db, card_key, card)
    await db.commit()
    await _refresh_all_card_buttons(bot, a_gid, b_gid, card.get('id') or pair_id, original_id, card)
    try:
        await _refresh_day_lists(bot, db, bid, a_gid)
    except Exception as exc:
        logger.info('Day list refresh after reception skipped (%s)', type(exc).__name__)
    return True


async def _b_card_for_message(db, bid, b_gid, pair, message_id):
    """(a_gid, original_id, card) if message_id is a synced card copy in the B group, else None."""
    mapped = await _read(db, _key(bid, 'msg', b_gid, message_id))
    if not isinstance(mapped, dict) or mapped.get('id') != pair['id'] or mapped.get('peer') != pair['peer']:
        return None
    a_gid, original_id = pair['peer'], mapped.get('message')
    if original_id is None:
        return None
    card = await _read(db, _key(bid, 'card', a_gid, original_id))
    if not isinstance(card, dict) or card.get('id') != pair['id']:
        return None
    if message_id not in _b_note_ids(card):
        return None
    return a_gid, int(original_id), card


async def _chat_is_b_side(db, bid, gid, pair) -> bool:
    """B side = the peer of the group that owns the card records."""
    if gid == CARD_B_GROUP_ID:
        return True
    if gid == CARD_A_GROUP_ID:
        return False
    owner = await _card_owner_gid(db, bid, gid)
    return owner != gid and owner == pair.get('peer')


async def _dispatch_card_active(db, bid, a_gid, card_id) -> bool:
    card = await _read(db, _key(bid, 'card', a_gid, card_id))
    if not isinstance(card, dict):
        return False
    if card.get('voided') or _is_withdrawn_state(card) or _is_completed(card) or card.get('expired_cut'):
        return False
    return True


async def _ack_dispatch(db, context, b_chat_id, b_message_id) -> bool:
    """Atomically claim the dispatch and reply literal '1' to the B dispatch message."""
    from sqlalchemy import text as _sql
    res = await db.execute(_sql(
        'UPDATE sync_dispatch_messages SET acked = 1 '
        'WHERE b_chat_id = :c AND b_message_id = :m AND acked = 0'
    ), {'c': str(b_chat_id), 'm': int(b_message_id)})
    if res.rowcount != 1:
        await db.rollback()
        return False
    await db.commit()
    try:
        await context.bot.send_message(
            chat_id=int(b_chat_id), text=ACK_REPLY_TEXT,
            reply_to_message_id=int(b_message_id), allow_sending_without_reply=True)
    except TelegramError as exc:
        logger.warning('Dispatch acknowledgement reply failed (%s)', type(exc).__name__)
    return True


async def _ack_by_notice(db, context, a_chat_id, notice_message_id) -> bool:
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    row = (await db.execute(_sql(
        'SELECT b_chat_id, b_message_id, card_id FROM sync_dispatch_messages '
        'WHERE a_chat_id = :a AND a_notice_message_id = :n AND acked = 0'
    ), {'a': str(a_chat_id), 'n': int(notice_message_id)})).first()
    if not row:
        return False
    return await _ack_dispatch(db, context, row[0], row[1])


async def _ack_latest(db, context, a_chat_id) -> bool:
    """Bare '1': most recent un-acked dispatch in this chat, current business day and last 12h, card active."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    now = datetime.now(timezone.utc)
    start, _ = _business_window(now)
    floor = max(start.astimezone(timezone.utc), now - timedelta(seconds=ACK_BARE_MAX_AGE))
    floor_s = floor.strftime('%Y-%m-%d %H:%M:%S')
    rows = (await db.execute(_sql(
        'SELECT b_chat_id, b_message_id, card_id FROM sync_dispatch_messages '
        'WHERE a_chat_id = :a AND acked = 0 AND created_at >= :f '
        'ORDER BY created_at DESC, b_message_id DESC'
    ), {'a': str(a_chat_id), 'f': floor_s})).all()
    pair = await _active_pair(db, context.bot.id, a_chat_id)
    if not pair:
        return False
    for b_chat_id, b_message_id, card_id in rows:
        if str(b_chat_id) != str(pair['peer']):
            continue
        if not await _dispatch_card_active(db, context.bot.id, a_chat_id, card_id):
            continue
        return await _ack_dispatch(db, context, b_chat_id, b_message_id)
    return False


async def handle_dispatch_ack_text(update, context):
    """A-side '1' (bare, or replying to a 派单通知) -> reply '1' under the B dispatch message. Never relays text."""
    from telegram.ext import ApplicationHandlerStop
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or chat.type not in ('group', 'supergroup'):
        return
    if (msg.text or '').strip() != '1':
        return
    user = update.effective_user
    if user is not None and user.is_bot:
        return
    gid, bid = chat.id, context.bot.id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair or await _chat_is_b_side(db, bid, gid, pair):
            return
        replied = getattr(msg, 'reply_to_message', None)
        if replied is not None:
            matched = await _ack_by_notice(db, context, gid, replied.message_id)
        else:
            matched = await _ack_latest(db, context, gid)
    if matched:
        raise ApplicationHandlerStop


async def handle_message_reaction(update, context):
    """Reactions: B-side ❤/👍/👌 on a synced card marks it received; A-side reaction on 派单通知 acks it."""
    mr = getattr(update, 'message_reaction', None)
    if mr is None or not mr.chat or mr.chat.type not in ('group', 'supergroup'):
        return
    user = getattr(mr, 'user', None)
    if user is not None and getattr(user, 'is_bot', False):
        return
    if not _added_ack_reaction(mr):
        return
    gid, bid, mid = mr.chat.id, context.bot.id, mr.message_id
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return
        if await _chat_is_b_side(db, bid, gid, pair):
            found = await _b_card_for_message(db, bid, gid, pair, mid)
            if not found:
                return
            a_gid, original_id, _card = found
            await _mark_card_received(context.bot, db, bid, a_gid, gid, pair['id'], original_id)
            return
        await _ack_by_notice(db, context, gid, mid)
