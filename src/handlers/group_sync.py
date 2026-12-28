"""Group binding and stable entry points for bot callbacks and existing integrations."""

# Keep the original import surface for callbacks, scheduled jobs and older callers.
# Domain modules import their dependencies directly and never import this facade.
import secrets
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from ..models import get_db
from .card_actions import (
    _REARRANGE_INFLIGHT,
    _apply_day_remark,
    _day_callback_card,
    _day_clear_amount_edit,
    _day_item_for,
    _day_note_key,
    _day_origin_panel,
    _day_page_of,
    _day_pair_guard,
    _day_priority_decide,
    _day_prompt,
    _day_resend_decide,
    _day_show,
    _day_unpriority_decide,
    _master_card_for_query,
    _master_priority_decide,
    _priority_only,
    _set_card_remark,
    back_day_list,
    cancel_day_resend,
    cancel_day_unpriority,
    card_withdrawn_noop,
    close_day_list,
    confirm_day_resend,
    confirm_day_unpriority,
    day_action_pick,
    day_amount_back,
    day_amount_cancel,
    day_amount_menu,
    day_amount_preset,
    day_page,
    day_priority,
    day_priority_cancel,
    day_priority_confirm,
    day_priority_toggle,
    day_resend_prompt,
    day_unpriority_prompt,
    day_withdrawn_noop,
    edit_day_remark,
    master_priority_cancel,
    master_priority_confirm,
    master_priority_prompt,
    master_remark_edit,
    open_day_card,
)
from .card_amount import (
    _amt_edit_key,
    _apply_amount_edit,
    _edit_notice_full,
    _update_archive_amount,
    edit_card_amount,
)
from .card_archive import (
    ARRANGED_EDIT_BLOCKED_HTML,
    ARRANGED_EDIT_BLOCKED_TEXT,
    _ARCHIVE_CMD_RE,
    _apply_archive_edit,
    _archive_callback_item,
    _archive_card,
    _archive_deleted_key,
    _archive_edit_key,
    _archive_key,
    _archive_online_status_map,
    _archive_scope,
    _forget_unused_photo,
    _has_active_arranged_card,
    _has_active_same_name_bank,
    _identity_detail_text,
    _load_archive,
    _missing_archive_entry,
    _private_pending_key,
    _resolve_a_group_id,
    arrange_archive_now,
    cancel_archive_delete,
    cancel_archive_input,
    close_card_archive,
    collect_private_archive,
    confirm_archive_delete,
    delete_archive_prompt,
    edit_archive_prompt,
    handle_private_card_archive,
    show_archive_list,
    show_card_archive,
    view_card_archive,
)
from .card_billing import (
    _B_PLUS_LEDGER_RE,
    _B_PLUS_PREFIX_RE,
    _b_plus_amount,
    _b_plus_ledger,
    _fmt_plus_amount,
)
from .card_buttons import (
    ARCHIVE_PAGE_SIZE,
    PAIKA_PAGE_SIZE,
    PENDING_AMOUNT_PRESETS,
    _archive_clamp_page,
    _archive_detail_keyboard,
    _archive_list_keyboard,
    _archive_list_text,
    _archive_pages,
    _archive_token,
    _confirm_keyboard,
    _identity_label,
    _input_cancel_keyboard,
    _missing_keyboard,
    _paika_cancel_keyboard,
    _paika_card_label,
    _paika_pages,
    _picker_item_arranged,
    _priority_confirm_keyboard,
    _resend_confirm_keyboard,
    _saved_identity_keyboard,
    _withdraw_a_receipt_keyboard,
    _withdraw_retry_keyboard,
    _withdraw_stage_keyboard,
)
from .card_collect import (
    _PENDING_AMOUNT_INFLIGHT,
    _clear_missing_prompts,
    _delete_missing_prompts,
    _direct_arrange_card,
    _find_group_pending,
    _finish_card,
    _looks_like_amount_attempt,
    _remember_missing_prompt,
    _send_standalone_card,
    back_from_saved_amount,
    back_to_paika_entry,
    cancel_paika_entry,
    collect_card_info,
    confirm_saved_identity,
    edit_saved_amount,
    new_card_entry,
    paika_entry_noop,
    paika_entry_page,
    pending_amount_preset,
    select_saved_identity,
    start_collect_card,
)
from .card_common import (
    CARD_A_GROUP_ID,
    CARD_B_GROUP_ID,
    CARD_PENDING_GRACE,
    CARD_PENDING_TTL,
    PAIR_TTL,
    _active_pair,
    _callback_guard,
    _cb_index,
    _edit_query_text,
    _group,
    _is_b_group,
    _is_private,
    _is_withdrawn,
    _safe_answer_query,
    card_voided_noop,
    deprecated_callback_noop,
    logger,
)
from .card_cut import expire_all_previous_day_cards, expire_previous_day_cards
from .card_day import (
    CARD_DAY_CUT_HOUR,
    _arranged_today,
    _business_window,
    _card_arranged_ts,
    _card_owner_gid,
    _card_past_day_cut,
    _card_tz,
    _card_withdraw_pending,
    _db_utc_epoch,
    _dedupe_by_name,
    _sort_active_items,
    ended_business_day_card_counts,
)
from .card_dispatch import (
    _AMBIGUOUS_REGIONS,
    _CITIES,
    _DISPATCH_BLOCK_RE,
    _DISPATCH_EXPLICIT_RE,
    _PROVINCES,
    _REGION_BANK_AFTER,
    _REGION_RE,
    _REGION_SUFFIX,
    _RELAY_FIVE_DIGIT,
    _RELAY_WAN,
    _SLIP_BANK_WORDS,
    _SLIP_METHOD_WORDS,
    _SLIP_NAME_RE,
    _SLIP_NOT_NAMES,
    _SLIP_SPLIT_RE,
    _SLIP_TAIL_RE,
    _extract_relay_amount,
    _relay_amount,
    _relay_region,
    _relay_text,
    _structured_dispatch_slip,
    relay_b_card_reply,
)
from .card_draft import (
    ARRANGE_NOTICE_HTML,
    _ARRANGING_INFLIGHT,
    _arrange_card_locked,
    _find_card_by_notice,
    _send_arrange_notice,
    arrange_card,
    arrange_card_cancel,
    arrange_card_prompt,
    cancel_card,
    cancel_void_card,
    confirm_void_card,
    record_card_only,
    void_card_prompt,
)
from .card_face import (
    _arrange_confirm_keyboard,
    _arrange_retry_keyboard,
    _b_note_ids,
    _b_note_keyboard,
    _b_remark,
    _card_face_toast,
    _card_keyboard,
    _card_text,
    _edit_card_by_id,
    _edit_query_card,
    _expired_card_keyboard,
    _identity_summary_text,
    _is_media_message,
    _refresh_all_card_buttons,
    _refresh_b_note_markups,
    _remark_label,
    _set_markup_by_id,
    _set_query_markup,
    _status_remark_row,
    _void_confirm_keyboard,
    _voided_card_keyboard,
    _withdraw_confirm_keyboard,
    card_completed_noop,
)
from .card_fields import (
    _AMOUNT_NUM,
    _AMOUNT_SUFFIX,
    _AMOUNT_VALUE,
    _BANK_SUFFIXES,
    _CARD_FIELDS,
    _CARD_LABEL,
    _FIELD_SEP,
    _LABELED_AMOUNT,
    _LINE_AMOUNT,
    _RANGE_PARTS,
    _RANGE_SEP,
    _SINGLE_PARTS,
    _absorb,
    _bank_from_branch,
    _card_bank,
    _clean_amount,
    _digits,
    _extra_remark_lines,
    _fill_bank,
    _has_card_info,
    _id_photo_keys,
    _identity_id,
    _is_identifier_number,
    _looks_like_card_number,
    _lookup_id_photo,
    _mask_card,
    _media_of,
    _missing,
    _missing_text,
    _name_bank_key,
    _norm_name,
    _normalize_amount,
    _parse_amount,
    _parse_card,
    _parse_card_fields,
    _parse_remark_amount,
    _resolve_photo,
    _save_id_photo,
)
from .card_messages import (
    ADMIN_ONLY_TEXT,
    A_GROUP_ONLY_TEXT,
    DISPATCH_NOTIFIED_TEXT,
    DUPLICATE_ACTIVE_TEXT,
    IN_FLIGHT_TEXT,
    PAIKA_ENTRY_TEXT,
    PENDING_AMOUNT_EXPIRED_TOAST,
    PRIVATE_ARRANGE_TEXT,
    WITHDRAW_COMPLETE_BLOCKED_TOAST,
    WITHDRAW_FOLLOWED_TEXT,
    WITHDRAW_SEND_FAILED_TEXT,
)
from .card_panel import (
    DAY_AMOUNT_PRESETS,
    DAY_PAGE_SIZE,
    _DAY_ACTION_META,
    _arranged_today_text,
    _clamp_page,
    _day_action_candidates,
    _day_amount_keyboard,
    _day_amount_text,
    _day_back_row,
    _day_card_line,
    _day_confirm_view,
    _day_drop_entry,
    _day_entries,
    _day_entry_of,
    _day_find,
    _day_finished_keyboard,
    _day_finished_text,
    _day_flat_items,
    _day_from_panel,
    _day_item_from_card,
    _day_list_keyboard,
    _day_lists_key,
    _day_name_button_label,
    _day_pages,
    _day_panel_keyboard,
    _day_panel_status,
    _day_panel_text,
    _day_picker_view,
    _day_render_entry,
    _day_row_label,
    _day_set_view,
    _day_status_button_label,
    _day_view_of,
    _day_window_label,
    _refresh_day_lists,
    _split_day_items,
    show_arranged_today,
)
from .card_picker import (
    _arranged_today_keys,
    _identity_pending,
    _picker_panel_key,
    _refresh_picker_panel,
    _remember_picker,
)
from .card_reception import (
    ACK_BARE_MAX_AGE, ACK_REPLY_TEXT, RECEIVED_TOAST, RECEPTION_EMOJIS,
    _ack_by_notice, _ack_dispatch, _ack_latest, _added_ack_reaction, _b_card_for_message,
    _chat_is_b_side, _dispatch_card_active, _mark_card_received, _norm_emoji, _reception_blocked,
    handle_dispatch_ack_text, handle_message_reaction, show_card_note,
    recover_dispatch_acks,
)
from .card_reminders import (
    WITHDRAW_AUTO_REMIND_MAX,
    WITHDRAW_REMIND_INTERVAL,
    _REMINDER_TASKS,
    _cancel_withdraw_reminder,
    _card_summary_line,
    _schedule_withdraw_reminder,
    _send_one_withdraw_reminder,
    _withdraw_in_business_window,
    _withdraw_next_delay,
    recover_withdraw_reminders,
    stop_withdraw_reminders,
)
from .card_resend import (
    _record_b_resend,
    _resend_card_context,
    _send_b_card_copy,
    cancel_resend_card,
    confirm_resend_card,
    resend_card_prompt,
)
from .card_rounds import (
    _day_complete_decide,
    _day_rearrange_decide,
    _day_rearrange_locked,
    _day_rearrange_send,
    cancel_day_complete,
    cancel_day_rearrange,
    confirm_day_complete,
    confirm_day_rearrange,
    day_complete_prompt,
    day_finished_list,
    day_rearrange_prompt,
    open_day_finished_card,
)
from .card_state import (
    STATUS_ARRANGED,
    STATUS_COMPLETED,
    STATUS_DISPATCHED,
    STATUS_VOIDED,
    STATUS_WITHDRAWN,
    STATUS_WITHDRAW_PENDING,
    card_status as _card_status,
    is_closed as _is_closed,
    is_received as _is_received,
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
)
from .card_store import (
    _DISPATCH_TABLE_NEW_COLUMNS,
    _ensure_dispatch_table,
    _clear_amount_edits,
    _DISPATCH_TABLE_SQL,
    _dispatch_message_card,
    _key,
    _read,
    _record_dispatch_message,
    _write,
)
from .card_ux import (
    ARRANGE_NOTICE_TEXT,
    ARRANGING_LABEL,
    CARD_STATUS_TOASTS as _CARD_STATUS_TOASTS,
    CARD_STATUS_TOAST_FALLBACK as _CARD_STATUS_TOAST_FALLBACK,
    COMPLETED_REMARK,
    EXPIRED_CUT_TOAST as _EXPIRED_CUT_TOAST,
    HTML,
    PRIORITY_SUFFIX,
    STATE_CHANGED_TOAST,
    VOIDED_REMARK,
    WITHDRAWN_REMARK,
    WITHDRAW_NOTICE_HTML,
    WITHDRAW_SENT_HTML,
    WITHDRAW_SENT_TEXT,
    archive_status_dot as _archive_status_dot,
    card_expired_button_label as _card_expired_button_label,
    card_ident_line as _card_ident_line,
    card_status_button_label as _card_status_button_label,
    card_status_button_row as _card_status_button_row,
    card_status_toast as _card_status_toast,
    compact_amount as _compact_amount,
    h as _h,
    short_bank_name as _short_bank_name,
    status_badge as _status_badge,
    status_title as _status_title,
    withdraw_done_html as _withdraw_done_html,
    withdraw_notice_html as _withdraw_notice_html,
    withdraw_sent_html as _withdraw_sent_html,
)
from .card_withdraw import (
    WITHDRAW_NUDGE_COOLDOWN,
    _day_withdraw_decide,
    _deliver_withdraw_feedback,
    _edit_withdraw_notice,
    _mark_card_withdrawn,
    _send_pause,
    _send_pause_request,
    _set_card_pending_withdraw,
    _stage_card_withdrawn,
    _withdraw_card_callback,
    _withdraw_nudge_text,
    cancel_day_withdraw,
    cancel_withdraw_card,
    confirm_day_withdraw,
    confirm_pause,
    confirm_withdraw_card,
    day_remind_withdraw,
    day_withdraw_prompt,
    follow_pause,
    request_pause,
    request_pause_button,
    retry_withdraw,
)
from .operator import require_manager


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
