"""Saved identity selection, pagination and confirmation."""
import json
import time
from .card_archive import _load_archive
from .card_buttons import _saved_identity_keyboard
from .card_common import CARD_PENDING_TTL, _is_withdrawn
from .card_day import _business_window, _db_utc_epoch
from .card_fields import (
    _bank_from_branch,
    _digits,
    _identity_id,
    _lookup_id_photo,
    _name_bank_key,
)
from .card_state import is_completed as _is_completed
from .card_store import _key, _read, _write, config_row, config_rows


async def _arranged_today_keys(db, bid, gid) -> set:
    """Keys (姓名|银行, identity, #卡号) of cards still online in the current 19:00 business day."""
    start, end = _business_window()
    lo, hi = start.timestamp(), end.timestamp()
    confirmed = set()
    pauses = await config_rows(db, _key(bid, 'pause') + ':')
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
    rows = await config_rows(db, prefix)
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
            link = await config_row(db, _key(bid, 'msg', gid, original_id))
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
