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


async def _record_dispatch_message(db, b_chat_id, b_message_id, card_id):
    from sqlalchemy import text as _sql
    await db.execute(_sql(_DISPATCH_TABLE_SQL))
    await db.execute(_sql(
        'INSERT OR REPLACE INTO sync_dispatch_messages (b_chat_id, b_message_id, card_id) '
        'VALUES (:c, :m, :k)'), {'c': str(b_chat_id), 'm': int(b_message_id), 'k': int(card_id)})


async def _dispatch_message_card(db, b_chat_id, b_message_id):
    """card_id (A-group original card message id) for a recorded B-group dispatch message, else None."""
    from sqlalchemy import text as _sql
    await db.execute(_sql(_DISPATCH_TABLE_SQL))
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
