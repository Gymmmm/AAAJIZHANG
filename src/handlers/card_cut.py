"""Expire card buttons at the business-day cutoff."""
import json
from contextlib import asynccontextmanager
from sqlalchemy import select
from ..models import SystemConfig, get_db
from .card_common import _key, _read, _write, logger
from .card_day import _business_window, _card_arranged_ts
from .card_face import _b_note_ids, _expired_card_keyboard, _set_markup_by_id
from .card_state import is_completed as _is_completed, is_withdrawn as _is_withdrawn_state
from .card_withdraw import _cancel_withdraw_reminder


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
