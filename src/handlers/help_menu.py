"""Read-only, categorized Telegram help; examples are copyable, not executable buttons."""
from html import escape
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

PAGES = {
    'record': ('🧾 记账操作', [
        ('开启 / 停止本群记账','开始','停止'),
        ('人民币入款 / USDT入款','+1000','+1000u'),
        ('单笔汇率、百分比费率','+1000/7.8','+1000*0.1','+1000/7.8*0.1'),
        ('指定成员（已在本群发言）','张三+1000/7.8*0.1'),
        ('备注：金额后加空格','+1000 备注'),
        ('也可回复目标成员消息再记账','+1000'),
        ('下发（USDT / 人民币）','下发5000','下发5000r'),
        ('入款 / 下发修正','-1000','-1000/7.8','下发-1000'),
        ('寄存增减','P+1000','P-1000'),
        ('余额调整','余额+1000','余额-1000'),
        ('回复原记录或机器人回执','撤销','撤销恢复'),
        ('撤销上一笔','撤销入款','撤销下发'),
    ]),
    'bills': ('📊 查账与导出', [
        ('当前账期','账单','+0','账单汇总'),
        ('日期明细','今日账单','昨日账单','本月账单','上月账单'),
        ('历史与个人账单','全部账单','/my','/我','查账单张三'),
        ('保存当前账期（历史保留）','结账'),
        ('是否累计未下发','开启结转','关闭结转'),
        ('完整历史导出（含撤销记录）','导出账单','网页账单'),
        ('作废记录，会影响账单统计；原记录保留','删除账单','删除全部账单'),
    ]),
    'rates': ('💱 汇率与费率', [
        ('本群固定汇率、费率（费率支持负数）','设置汇率8.5','设置费率3','设置费率-1'),
        ('按姓名单独配置','设置张三汇率7.8','设置张三费率3'),
        ('回复成员消息配置','设置他的汇率7.8','设置他的费率3','删除他的配置'),
        ('查看个人配置','费汇配置'),
        ('实时汇率采用欧易指数参考价','设置实时汇率','关闭实时汇率'),
        ('欧易 / 火币参考价（火币不可用会标注备用来源）','z0','h0'),
        ('法币参考汇率、四则计算','法币汇率CNY','计算 100*7.8'),
        ('日切时间（当地时区）','设置日切时间06:00','设置日切时间12','关闭日切'),
    ]),
    'display': ('🎨 账单显示', [
        ('分别设置明细条数','设置入款条数5','设置下发条数5'),
        ('模式1最近3笔、模式2最近1笔、模式3仅汇总','显示模式1','显示模式2','显示模式3'),
        ('币种显示模式','双币模式','单币模式','设置币种CNY'),
        ('姓名 / 实际操作人 / 隐藏姓名','显示入账人','显示操作人','纯净模式'),
        ('入款样式选择','入款样式'),
        ('置顶（需机器人权限）','记账置顶','置顶关闭'),
        ('分类及群配置','开启分类','关闭分类','群组配置'),
    ]),
    'access': ('🔐 操作人权限', [
        ('群管理员添加 / 删除本群操作人','添加操作人 @aaa @bbb','删除操作人 @aaa @bbb'),
        ('也可回复成员消息（不必知道用户名）','添加操作人','删除操作人'),
        ('查看本群操作人','显示操作人'),
        ('群管理员调整全员权限','设置全员','取消全员'),
        ('机器人所有者管理全局操作人','添加全局操作人 @aaa','删除全局操作人 @aaa'),
        ('查看全局操作人','显示全局操作人'),
        ('群管理员控制发言（机器人需禁言权限）','上课','下课'),
    ]),
    'other': ('🛠️ 其他工具', [
        ('团队管理','创建团队xx','团队列表','归档团队xx'),
        ('群组分组','设置分组 AA'),
        ('账务模式','设置代收','设置代付','拉停'),
        ('群组绑定及同步开关（管理员）','绑定群组','同步状态','开启同步','关闭同步','解绑同步'),
        ('仅同步明确选择的消息；需授权','同步'),
        ('回复关联消息同步文字，不删除消息','删卡'),
    ]),
}

NOTES = {
    'record': '金额指令只登记账目，不执行实际资金转移。费率 0.1 表示 0.1%。',
    'rates': '未指定单笔或个人汇率时才使用实时或群固定汇率；实时接口失败不自动按固定价记账。',
    'access': '本群操作人可记账和调整账单参数；全局操作人不因此拥有群管理员权限。@用户名需在本群发过言。',
    'display': '显示模式及样式仅影响展示，不改变原始账目。',
    'other': '同步与记账独立运行；仅同步获授权的内容。',
}


def render(page='home', private=False, username=None):
    if page not in PAGES:
        body = ('<b>📚 Yam · 使用说明</b>\n\n'
                '常用指令\n'
                '<code>开始</code> 开启记账\n'
                '<code>+1000</code> 入款人民币\n'
                '<code>下发100</code> 下发 USDT\n'
                '<code>账单</code> 查看本期\n'
                '<code>z0</code> 查询欧易参考汇率\n\n'
                '按下方分类查看完整指令。指令文字可复制。')
        if private:
            body += '\n\n记账在群组内操作。私聊只提供帮助、汇率查询。'
    else:
        title, items = PAGES[page]
        lines = ['<b>'+escape(title)+'</b>', '']
        for label, *examples in items:
            lines.append(escape(label))
            lines.append(' · '.join('<code>'+escape(example)+'</code>' for example in examples))
            lines.append('')
        if page in NOTES:
            lines.append(escape(NOTES[page]))
        body = '\n'.join(lines).rstrip()
    keys = list(PAGES)
    buttons = [[InlineKeyboardButton(PAGES[key][0], callback_data='yamhelp:'+key) for key in keys[i:i+2]]
               for i in range(0,len(keys),2)]
    if page in PAGES:
        buttons.append([InlineKeyboardButton('返回目录', callback_data='yamhelp:home')])
    if private and username and page not in PAGES:
        buttons.insert(0, [InlineKeyboardButton('添加到群组', url=f'https://t.me/{username}?startgroup=ledger')])
    return body, InlineKeyboardMarkup(buttons)


async def choose_help(update, context):
    query = update.callback_query
    page = query.data.removeprefix('yamhelp:')
    if page != 'home' and page not in PAGES:
        await query.answer('无效分类')
        return
    await query.answer()
    body, keyboard = render(page, update.effective_chat.type == 'private', context.bot.username)
    from telegram.error import BadRequest
    try:
        await query.edit_message_text(body, parse_mode='HTML', reply_markup=keyboard)
    except BadRequest as exc:
        if 'Message is not modified' not in str(exc):
            raise


def bill_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton('完整账单', callback_data='yamledger:report'),
                                  InlineKeyboardButton('使用说明', callback_data='yamledger:help')]])


async def bill_action(update, context):
    """Open a new read-only view without editing the original ledger receipt."""
    query = update.callback_query
    await query.answer()
    if query.data == 'yamledger:help':
        body, keyboard = render(username=context.bot.username)
        await query.message.reply_text(body, parse_mode='HTML', reply_markup=keyboard)
    elif query.data == 'yamledger:report':
        from .reports import web_bills
        await web_bills(update, context)
