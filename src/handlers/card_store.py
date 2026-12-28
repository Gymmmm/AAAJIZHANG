"""Card persistence. Callers own transaction boundaries and receipt ordering."""
import json
from sqlalchemy import select
from ..models import SystemConfig


def _key(bot, kind, *parts):
    return ':'.join(['group_sync', str(bot), kind, *map(str, parts)])


async def _read(db, key):
    row = await config_row(db, key)
    return json.loads(row.value) if row and row.value else None


async def _write(db, key, value):
    row = await config_row(db, key)
    if row is None:
        row = SystemConfig(key=key, value='', is_public=False)
        db.add(row)
    row.value = json.dumps(value, ensure_ascii=False)
    await db.flush()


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
    # Epoch seconds when an acknowledgement send was claimed (acked = 2, in flight).
    ('ack_claimed_at', 'REAL'),
)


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


async def config_row(db, key):
    return await db.scalar(select(SystemConfig).where(SystemConfig.key == key))


async def config_rows(db, prefix):
    query = select(SystemConfig).where(SystemConfig.key.startswith(prefix, autoescape=True))
    return (await db.scalars(query)).all()


async def config_keys(db, prefix):
    query = select(SystemConfig.key).where(SystemConfig.key.startswith(prefix, autoescape=True))
    return (await db.scalars(query)).all()


async def first_key(db, prefix):
    query = select(SystemConfig.key).where(SystemConfig.key.startswith(prefix, autoescape=True))
    return await db.scalar(query.limit(1))


async def exact_key(db, key):
    return await db.scalar(select(SystemConfig.key).where(SystemConfig.key == key).limit(1))


async def billing_group(db, gid):
    from ..models import Group
    return await db.scalar(select(Group).where(Group.group_id == gid))


async def _clear_amount_edits(db, bid, gid, original_id):
    prefix = _key(bid, 'card_amt_edit', gid) + ':'
    rows = await config_rows(db, prefix)
    for row in rows:
        try:
            value = json.loads(row.value) if row.value else None
        except ValueError:
            continue
        if isinstance(value, dict) and value.get('original') == original_id:
            row.value = json.dumps(None)
    await db.flush()


# acked: 0 = not acknowledged, 2 = acknowledgement send in flight, 1 = acknowledged (sent).
ACK_SENDING = 2
ACK_STALE_SECONDS = 60


async def reset_stale_dispatch_acks(db, stale_seconds=ACK_STALE_SECONDS, *, all_sending=False):
    """Release in-flight acknowledgement claims that were abandoned (crash mid-send).

    all_sending=True (startup) releases every acked = 2 row; otherwise only claims older
    than stale_seconds (or without a claim timestamp) are released back to acked = 0.
    """
    import time
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    if all_sending:
        res = await db.execute(_sql(
            'UPDATE sync_dispatch_messages SET acked = 0, ack_claimed_at = NULL WHERE acked = 2'))
    else:
        res = await db.execute(_sql(
            'UPDATE sync_dispatch_messages SET acked = 0, ack_claimed_at = NULL '
            'WHERE acked = 2 AND (ack_claimed_at IS NULL OR ack_claimed_at < :cut)'
        ), {'cut': time.time() - float(stale_seconds)})
    return res.rowcount


async def claim_dispatch(db, b_chat_id, b_message_id):
    """Atomically claim the dispatch for sending (acked 0 -> 2). False if already claimed/acked."""
    import time
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    await reset_stale_dispatch_acks(db)
    res = await db.execute(_sql(
        'UPDATE sync_dispatch_messages SET acked = 2, ack_claimed_at = :t '
        'WHERE b_chat_id = :c AND b_message_id = :m AND acked = 0'
    ), {'c': str(b_chat_id), 'm': int(b_message_id), 't': time.time()})
    return res.rowcount == 1


async def finish_dispatch_ack(db, b_chat_id, b_message_id):
    """Mark a claimed acknowledgement as sent (acked 2 -> 1)."""
    from sqlalchemy import text as _sql
    await db.execute(_sql(
        'UPDATE sync_dispatch_messages SET acked = 1, ack_claimed_at = NULL '
        'WHERE b_chat_id = :c AND b_message_id = :m AND acked = 2'
    ), {'c': str(b_chat_id), 'm': int(b_message_id)})


async def release_dispatch_ack(db, b_chat_id, b_message_id):
    """Roll a failed acknowledgement send back so it can be retried (acked 2 -> 0)."""
    from sqlalchemy import text as _sql
    await db.execute(_sql(
        'UPDATE sync_dispatch_messages SET acked = 0, ack_claimed_at = NULL '
        'WHERE b_chat_id = :c AND b_message_id = :m AND acked = 2'
    ), {'c': str(b_chat_id), 'm': int(b_message_id)})


async def dispatch_for_notice(db, a_chat_id, notice_message_id):
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    await reset_stale_dispatch_acks(db)
    return (await db.execute(_sql(
        'SELECT b_chat_id, b_message_id, card_id FROM sync_dispatch_messages '
        'WHERE a_chat_id = :a AND a_notice_message_id = :n AND acked = 0'
    ), {'a': str(a_chat_id), 'n': int(notice_message_id)})).first()


async def recent_dispatches(db, a_chat_id, floor_s):
    from sqlalchemy import text as _sql
    await _ensure_dispatch_table(db)
    await reset_stale_dispatch_acks(db)
    return (await db.execute(_sql(
        'SELECT b_chat_id, b_message_id, card_id FROM sync_dispatch_messages '
        'WHERE a_chat_id = :a AND acked = 0 AND created_at >= :f '
        'ORDER BY created_at DESC, b_message_id DESC'
    ), {'a': str(a_chat_id), 'f': floor_s})).all()
