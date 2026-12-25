"""Explicit, opt-in cross-group message/reply linking. No message deletion or ledger writes."""
import json
import secrets
import time
from contextlib import asynccontextmanager
from sqlalchemy import select
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from ..models import SystemConfig, get_db
from .operator import require_manager, is_operator

PAIR_TTL = 600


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
                return await msg.reply_text('本群已绑定；请先发送「解绑同步」。')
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
            await msg.reply_text('✅ 两群已绑定。回复指定消息发送「同步」；对已同步消息回复「删卡」会同步文字，不删除消息。')
            try:
                await context.bot.send_message(peer, '✅ 两群绑定成功。回复指定消息发送「同步」即可建立消息关联。')
            except TelegramError:
                pass
            return
        if command == '同步状态':
            if not pair:
                return await msg.reply_text('本群尚未绑定同步群。')
            active = await _active_pair(db, bid, gid)
            return await msg.reply_text('本群同步：' + ('开启' if pair['enabled'] else '关闭') + '\n双群同步：' + ('运行中' if active else '暂停'))
        if not pair:
            return await msg.reply_text('本群尚未绑定同步群。')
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
        await msg.reply_text('✅ 本群同步已' + ('开启（双方均开启才会传送）' if pair['enabled'] else '关闭') + '，记账状态不变。')


async def sync_message(update, context):
    if not _group(update):
        return
    msg, gid, bid = update.effective_message, update.effective_chat.id, context.bot.id
    original = msg.reply_to_message
    if not original:
        return await msg.reply_text('请回复要同步的那条消息，再发送「同步」。')
    async with asynccontextmanager(get_db)() as db:
        if not await is_operator(update.effective_user.id, gid, db):
            return await msg.reply_text('只有本群管理员或授权操作人可以同步消息。')
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await msg.reply_text('双群同步未开启。')
        source = _key(bid, 'msg', gid, original.message_id)
        previous = await _read(db, source)
        if previous and previous['id'] == pair['id']:
            return await msg.reply_text('该消息已同步。')
        try:
            copied = await context.bot.copy_message(chat_id=pair['peer'], from_chat_id=gid, message_id=original.message_id)
        except TelegramError:
            return await msg.reply_text('同步失败，消息可能受保护或机器人没有发送权限。')
        await _write(db, source, {'id': pair['id'], 'peer': pair['peer'], 'message': copied.message_id})
        await _write(db, _key(bid, 'msg', pair['peer'], copied.message_id),
                     {'id': pair['id'], 'peer': gid, 'message': original.message_id})
        await db.commit()
        await msg.reply_text('✅ 指定消息已同步。')


async def sync_card_reply(update, context):
    if not _group(update):
        return
    msg, gid, bid = update.effective_message, update.effective_chat.id, context.bot.id
    original = msg.reply_to_message
    if not original:
        return await msg.reply_text('请回复已同步的对应消息，再发送「删卡」。')
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await msg.reply_text('双群同步未开启。')
        mapped = await _read(db, _key(bid, 'msg', gid, original.message_id))
        if not mapped or mapped['id'] != pair['id'] or mapped['peer'] != pair['peer']:
            return await msg.reply_text('这条消息没有同步关联，未执行。')
        receipt = _key(bid, 'reply', gid, msg.message_id)
        previous = await _read(db, receipt)
        if previous and previous['id'] == pair['id']:
            return
        try:
            await context.bot.send_message(chat_id=pair['peer'], text='删卡',
                reply_to_message_id=mapped['message'], allow_sending_without_reply=False)
        except TelegramError:
            return await msg.reply_text('对方群回复失败，原消息可能已不存在；未删除任何消息。')
        await _write(db, receipt, {'id': pair['id']})
        await db.commit()
        await msg.reply_text('✅ 已同步「删卡」回复，未删除消息。')


async def request_pause(update, context):
    """Send a stop-only notice for an already linked message; never copy its content."""
    if not _group(update):
        return
    msg, gid, bid = update.effective_message, update.effective_chat.id, context.bot.id
    original = msg.reply_to_message
    if not original:
        return await msg.reply_text('请回复已关联的消息发送「撤卡」。')
    async with asynccontextmanager(get_db)() as db:
        pair = await _active_pair(db, bid, gid)
        if not pair:
            return await msg.reply_text('双群同步未开启，暂停通知未发送。')
        mapped = await _read(db, _key(bid, 'msg', gid, original.message_id))
        if not mapped or mapped['id'] != pair['id'] or mapped['peer'] != pair['peer']:
            return await msg.reply_text('没有有效的消息关联，暂停通知未发送。')
        index = _key(bid, 'pause_source', pair['id'], gid, original.message_id)
        previous = await _read(db, index)
        if previous:
            old = await _read(db, _key(bid, 'pause', previous))
            if old:
                return await msg.reply_text('已收到停止确认。' if old['confirmed'] else '暂停通知已发送，等待停止确认。')
        ident = secrets.token_hex(12)
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('✅ 确认已停止', callback_data='yampause:' + ident)]])
        try:
            notice = await context.bot.send_message(
                chat_id=pair['peer'], text='🛑 暂停通知\n请停止相关操作，实际停止后点击确认。',
                reply_to_message_id=mapped['message'], allow_sending_without_reply=False,
                reply_markup=keyboard)
        except TelegramError:
            return await msg.reply_text('暂停通知未送达，请人工联系确认。')
        await _write(db, _key(bid, 'pause', ident), {
            'pair': pair['id'], 'source': gid, 'original': original.message_id,
            'peer': pair['peer'], 'notice': notice.message_id, 'confirmed': False})
        await _write(db, index, ident)
        await db.commit()
        await msg.reply_text('🛑 暂停通知已发送，等待确认；原消息未删除。')


async def confirm_pause(update, context):
    """Report a human's explicit stop confirmation back to the requesting group."""
    query = update.callback_query
    if not query:
        return
    if not _group(update) or not query.message or not query.data:
        return await query.answer('仅限对应群成员确认。', show_alert=True)
    gid, bid, uid = update.effective_chat.id, context.bot.id, update.effective_user.id
    ident = query.data.removeprefix('yampause:')
    async with asynccontextmanager(get_db)() as db:
        key = _key(bid, 'pause', ident)
        request = await _read(db, key)
        pair = await _active_pair(db, bid, gid)
        if (not request or not pair or request['peer'] != gid
                or request['notice'] != query.message.message_id
                or request['pair'] != pair['id'] or request['source'] != pair['peer']):
            return await query.answer('暂停通知已失效或不属于本群。', show_alert=True)
        if request['confirmed']:
            return await query.answer('已记录确认。')
        try:
            member = await context.bot.get_chat_member(gid, uid)
        except TelegramError:
            return await query.answer('无法核实成员身份，未确认。', show_alert=True)
        if member.status not in ('member', 'administrator', 'creator') and not (
                member.status == 'restricted' and getattr(member, 'is_member', False)):
            return await query.answer('仅限本群成员确认。', show_alert=True)
        try:
            await context.bot.send_message(
                chat_id=request['source'], text='✅ 已收到成员停止确认。',
                reply_to_message_id=request['original'], allow_sending_without_reply=False)
        except TelegramError:
            return await query.answer('反馈未送达，请人工联系或重试。', show_alert=True)
        request['confirmed'] = True
        request['confirmed_by'] = uid
        await _write(db, key, request)
        await db.commit()
        await query.answer('停止确认已反馈。')
        try:
            await query.edit_message_text('✅ 已记录停止确认，并反馈请求方。')
        except TelegramError:
            pass
