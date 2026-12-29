"""Parse dispatch replies and associate them with the correct card."""
import re
import time
from contextlib import asynccontextmanager
from telegram.error import TelegramError
from . import card_messages as messages
from ..models import get_db
from .card_billing import _B_PLUS_PREFIX_RE, _b_plus_amount, _b_plus_ledger
from .card_common import _active_pair, _group
from .card_day import _card_withdraw_pending
from .card_face import _b_note_ids, _refresh_all_card_buttons
from .card_fields import _BANK_SUFFIXES
from .card_messages import dispatch_notice, dispatch_synced_receipt
from .card_panel import _refresh_day_lists
from .card_state import (
    is_completed as _is_completed,
    is_dispatched as _is_dispatched,
    is_withdrawn as _is_withdrawn_state,
    mark_dispatched,
)
from .card_store import _dispatch_message_card, _key, _read, _record_dispatch_message, _write
from .card_ux import HTML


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
# Common regional area names (not administrative divisions) used in dispatch locations.
_REGIONAL_AREAS = (
    '潮汕', '闽南', '粤东', '粤西', '珠三角', '苏南', '苏北', '皖南', '皖北', '浙南', '浙北', '胶东', '川西', '湘西', '赣南',
)
# Location-qualifier glue words allowed only alongside at least one recognized region.
_LOCATION_GLUE_WORDS = ('归属地', '人在', '户籍', '定位', '现居', '老家', 'IP', '在', '人')
_LOCATION_GLUE_RE = re.compile('|'.join(sorted(_LOCATION_GLUE_WORDS, key=len, reverse=True)), re.IGNORECASE)
# Names that are also ordinary words; only accept them with an explicit 省/市 suffix.
_AMBIGUOUS_REGIONS = {'朝阳', '黄山', '中山', '白银', '白山', '大同', '合作'}
_REGION_SUFFIX = r'(?:省|市|壮族自治区|回族自治区|维吾尔自治区|自治区|特别行政区)?'
_REGION_RE = re.compile(
    '(' + '|'.join(sorted(set(_PROVINCES + _CITIES + _REGIONAL_AREAS), key=len, reverse=True)) + ')('
    + _REGION_SUFFIX + ')'
)
_REGION_BANK_AFTER = re.compile(r'^\s*(?:银行|信用社|农商|农信|商行|村镇)')
_DISPATCH_BLOCK_RE = re.compile(
    r'(?:先别|别派|不要|不派|没派|未派|暂不|停止|暂停|取消|撤卡|尾号|卡号|查询|问一下|能派|可以派|吗|\?|？'
    r'|要不要|接不接|行不行|要不|接吗)'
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


def _parse_relay_amount(text: str):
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
    stripped, n_regions = _REGION_RE.subn(_strip_region, rem)
    rem = stripped
    if n_regions:
        # Pure location qualifiers (人在 / IP / 户籍 ...) are fine only next to a recognized region.
        rem = _LOCATION_GLUE_RE.sub('', rem)
    rem = re.sub(r'[\s,，。.:：;；、/\-+~（）()【】\[\]元块]+', '', rem)
    if rem and not _structured_dispatch_slip(raw, span):
        return None
    return amount


def _first_relay_region(text: str):
    """First province/city/area name in text, normalized without trailing 省/市. None if absent."""
    text = text or ''
    for m in _REGION_RE.finditer(text):
        name, suffix = m.group(1), m.group(2)
        if name in _AMBIGUOUS_REGIONS and not suffix:
            continue
        if _REGION_BANK_AFTER.match(text[m.end():]):
            continue  # e.g. 吉林银行, 北京银行
        return name
    return None


def _location_phrase(text: str):
    """Cleaned location phrase (amount removed, spaces collapsed, ip -> IP before a region) when the
    text is only recognized regions + location glue words; else None."""
    raw = (text or '').strip()
    amount, span = _extract_relay_amount(raw)
    if not amount:
        return None
    rest = raw[:span[0]] + ' ' + raw[span[1]:]
    if _structured_dispatch_slip(raw, span):
        return None
    phrase = re.sub(r'\s+', ' ', rest).strip()
    phrase = phrase.strip(',，。.:：;；、/\\|~（）()【】[]- ')
    if not phrase:
        return None
    # Validate: only regions, glue words and separators.
    check = phrase
    n_regions = 0

    def _strip_region(m):
        nonlocal n_regions
        name, suffix = m.group(1), m.group(2)
        if name in _AMBIGUOUS_REGIONS and not suffix:
            return m.group(0)
        n_regions += 1
        return ' '
    check = _REGION_RE.sub(_strip_region, check)
    if not n_regions:
        return None
    check = _LOCATION_GLUE_RE.sub('', check)
    check = re.sub(r'[\s,，。.:：;；、/\-+~（）()【】\[\]元块]+', '', check)
    if check:
        return None
    # Normalize 省/市 suffixes away, as the single-region display always did (襄阳市 -> 襄阳).
    def _drop_suffix(m):
        name, suffix = m.group(1), m.group(2)
        if name in _AMBIGUOUS_REGIONS and not suffix:
            return m.group(0)
        return name
    phrase = _REGION_RE.sub(_drop_suffix, phrase)
    region_alt = '|'.join(sorted(set(_PROVINCES + _CITIES + _REGIONAL_AREAS), key=len, reverse=True))
    phrase = re.sub(r'(?i)(?<![A-Za-z])ip(?=\s*(?:' + region_alt + '))', 'IP', phrase)
    return phrase


def _parse_relay_region(text: str):
    """Location shown as 地区：...: the cleaned multi-region / qualified location phrase when the
    message is purely location + amount, otherwise the first recognized region (structured slips)."""
    phrase = _location_phrase(text)
    if phrase:
        return phrase
    return _first_relay_region(text)


# Numeric expressions whose parts must not be detached as separate short numbers.
_COMPOUND_NUMBER_RE = re.compile(
    r'\d+(?:\s*[-~～—–]\s*\d+(?:\.\d+)?(?:\s*万(?:以内|内)?)?)+'
    r'|\d+(?:\.\d+)+(?:\s*万(?:以内|内)?)?'
    r'|\d{1,3}(?:[,，]\d{3})+'
    r'|\d+(?:[,，]\d+)+\s*万(?:以内|内)?'
    r'|(?<!\d)[-−]\s*\d{1,4}(?!\d)'
)


def _dispatch_text_without_short_numbers(text: str) -> str:
    """Ignore 1-4 digit numbers (age, birth year, etc.), preserving amount and range formats."""
    raw = (text or '').strip()
    if _B_PLUS_PREFIX_RE.match(raw):
        return raw
    amount, span = _extract_relay_amount(raw)
    if not amount:
        return raw
    protected = [span]
    protected.extend(m.span() for m in _RELAY_WAN.finditer(raw))
    protected.extend(m.span() for m in _COMPOUND_NUMBER_RE.finditer(raw))
    chars = list(raw)
    for m in re.finditer(r'(?<!\d)\d{1,4}(?!\d)', raw):
        start, end = m.span()
        if any(start < b and end > a for a, b in protected):
            continue
        for left, right in (('（', '）'), ('(', ')'), ('【', '】'), ('[', ']')):
            if start > 0 and end < len(raw) and raw[start - 1] == left and raw[end] == right:
                start -= 1
                end += 1
                break
        else:
            # Remove separators on both sides of an ignored number only when needed for the region.
            before, after = start, end
            while before > 0 and raw[before - 1] in ' \t,，;；、/+':
                before -= 1
            while after < len(raw) and raw[after] in ' \t,，;；、/+':
                after += 1
            for i in range(before, start):
                if not any(a <= i < b for a, b in protected):
                    chars[i] = ' '
            for i in range(end, after):
                if not any(a <= i < b for a, b in protected):
                    chars[i] = ' '
        for i in range(start, end):
            chars[i] = ' '
    return ''.join(chars)


def _dispatch_parse_input(text: str) -> str:
    raw = (text or '').strip()
    cleaned = _dispatch_text_without_short_numbers(raw)
    if cleaned != raw and _parse_relay_amount(cleaned):
        return cleaned
    # Existing structured slips may use a 3-4 digit field as their slip marker.
    return raw


def _relay_amount(text: str):
    raw = (text or '').strip()
    if not raw or _DISPATCH_BLOCK_RE.search(raw):
        return None
    if not _B_PLUS_PREFIX_RE.match(raw) and len(re.findall(r'\d{5,}', raw)) >= 2:
        return None
    return _parse_relay_amount(_dispatch_parse_input(raw))


def _relay_region(text: str):
    return _parse_relay_region(_dispatch_parse_input(text) if (text or '').strip() else text)


def _relay_text(text: str):
    amount = _relay_amount(text)
    if not amount:
        return None
    region = _relay_region(text)
    return dispatch_notice(region, amount)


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
                    await msg.reply_text(messages.BAD_DEPOSIT)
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
                    await msg.reply_text(messages.ALREADY_VOIDED)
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
                    await msg.reply_text(messages.BAD_DEPOSIT)
                except TelegramError:
                    pass
                return
            await _b_plus_ledger(db, context, msg, bid, gid, pair, a_gid, original_id, card, card_key, plus_amount)
            return
        if card.get('voided'):
            try:
                await msg.reply_text(messages.ALREADY_VOIDED)
            except TelegramError:
                pass
            return
        if _is_completed(card):
            try:
                await msg.reply_text(messages.ALREADY_COMPLETED)
            except TelegramError:
                pass
            return
        if _is_withdrawn_state(card):
            try:
                await msg.reply_text(messages.ALREADY_WITHDRAWN)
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
                await msg.reply_text(messages.WITHDRAW_BLOCKS_DISPATCH)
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
            mark_dispatched(card, time.time())
            await _write(db, card_key, card)
            changed_card = True
        await db.commit()
        if changed_card:
            await _refresh_all_card_buttons(
                context.bot, a_gid, gid, card.get('id') or pair['id'], original_id, card)
            await _refresh_day_lists(context.bot, db, bid, a_gid)
        # Relay to the peer succeeded: receipt back to the B dispatch sender (no A-side confirmation needed).
        try:
            await msg.reply_text(dispatch_synced_receipt(_relay_region(text), _relay_amount(text)))
        except TelegramError:
            pass
