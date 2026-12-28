"""Scheduling, recovery and cancellation of pending withdrawal reminders."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from ..models import get_db
from .card_buttons import _withdraw_stage_keyboard
from .card_common import _active_pair, logger
from .card_day import _business_window
from .card_fields import _card_bank, _mask_card
from .card_state import is_dispatched as _is_dispatched
from .card_store import _key, _read, _write, config_rows
from .card_ux import HTML, withdraw_notice_html as _withdraw_notice_html


WITHDRAW_REMIND_INTERVAL = 120  # 1st auto reminder at +2m (120s), 2nd at +5m total (+180s)
WITHDRAW_AUTO_REMIND_MAX = 2    # Stop auto reminders after 2; manual [🔔 再催一次] remains available
_REMINDER_TASKS = {}  # (bot_id, pause_ident) -> asyncio.Task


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
        rows = await config_rows(db, prefix)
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
