"""Card field parsing, normalization and identity photo lookup."""
import re
from .card_common import _key, _read, _write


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
