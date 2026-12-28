"""Business window, joined card state and daily list ordering."""
import json
from sqlalchemy import select
from ..models import SystemConfig
from ..utils.day_cut import DEFAULT_DAY_CUT_HOUR
from .card_common import _key, _read
from .card_fields import _name_bank_key
from .card_state import (
    STATUS_ARRANGED,
    STATUS_DISPATCHED,
    STATUS_WITHDRAW_PENDING,
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
    resolve_status,
)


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


async def _card_withdraw_pending(db, bid, a_gid, pair_id, original_id) -> bool:
    ident = await _read(db, _key(bid, 'pause_source', pair_id, a_gid, original_id))
    if not ident:
        return False
    req = await _read(db, _key(bid, 'pause', ident))
    return isinstance(req, dict) and not req.get('confirmed')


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
        status = resolve_status(
            withdrawn=withdrawn, completed=completed, pending=pending_w, dispatched=dispatched,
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
