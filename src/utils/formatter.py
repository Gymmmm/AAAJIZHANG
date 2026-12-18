"""
格式化工具
"""
from datetime import datetime
from typing import List, Optional
import pytz
from config import config
from .deposit_style import render_deposit, deposit_usdt


class Formatter:
    """消息格式化器"""

    @staticmethod
    def format_transaction(trans, display_mode: str = "pure", currency_mode: str = "single", deposit_style=None) -> str:
        """格式化单条交易记录（优化版）"""
        if deposit_style and trans.transaction_type == 'deposit':
            return render_deposit(trans, deposit_style)
        type_map = {
            'deposit': '💰入款',
            'withdraw': '💸下发',
        }
        type_mark = type_map.get(trans.transaction_type, '📋记录')

        user_display = (trans.first_name or trans.username or f"用户{trans.user_id}")[:12]

        def fmt_amount(value, currency):
            if currency == 'USDT':
                return format(float(value), '.6f').rstrip('0').rstrip('.')
            return f"{float(value):.2f}"

        if currency_mode == "dual" and trans.currency == "USDT":
            amount_display = f"{fmt_amount(trans.amount, 'USDT')}U ≈ ¥{trans.cny_amount:.2f}"
        elif trans.currency == "USDT":
            amount_display = f"{fmt_amount(trans.amount, 'USDT')}U"
        else:
            amount_display = f"¥{fmt_amount(trans.amount, 'CNY')}"

        name_part = f" {user_display}" if display_mode in ('reply', 'operator') else ""
        main = f"{type_mark}{name_part} {amount_display}"
        # 不再默认显示 #id，避免"123"式编号

        extras = []
        if trans.exchange_rate is not None:
            extras.append(f"汇率{trans.exchange_rate}")
        if trans.fee_rate is not None and float(trans.fee_rate) != 0:
            extras.append(f"费率{trans.fee_rate}%")
        if extras:
            main += f" ({' '.join(extras)})"

        lines = [main]

        if trans.fee_amount and float(trans.fee_amount) != 0:
            lines.append(f"  手续费 ¥{trans.fee_amount:.2f} → 实际 ¥{trans.final_amount:.2f}")

        if trans.note:
            note = trans.note[:30] + ("…" if len(trans.note) > 30 else "")
            lines.append(f"  备注: {note}")

        if display_mode == "operator":
            op = (trans.operator_first_name or trans.operator_username or f"ID{trans.operator_id}")[:10]
            lines.append(f"  操作: {op}")
        elif display_mode == "reply" and trans.reply_to_message_id:
            lines.append(f"  回复ID: {trans.reply_to_message_id}")

        stamp = trans.transaction_date
        if stamp.tzinfo is None:
            stamp = pytz.utc.localize(stamp)
        time_display = stamp.astimezone(pytz.timezone(config.TIMEZONE)).strftime("%m-%d %H:%M")
        lines.append(f"  {time_display}")

        return "\n".join(lines)

    @staticmethod
    def format_classic_bill(transactions: List, summary: dict, group, display_limit: int = 0) -> str:
        """经典记账机器人账单格式
        入款 (X笔):
        HH:MM 金额/汇率=U
        ...
        下发 (X笔):
        HH:MM 金额/汇率=U
        ...

        总入款: xxx
        费率: x%
        汇率: x.xx
        应下发: xxx | xxU
        已下发: xxx | xxU
        未下发: xxx | xxU
        """
        deposits = [t for t in transactions if t.transaction_type == 'deposit' and not t.is_deleted]
        withdraws = [t for t in transactions if t.transaction_type == 'withdraw' and not t.is_deleted]

        # 限制显示条数
        if display_limit > 0:
            deposits = deposits[:display_limit]
            withdraws = withdraws[:getattr(group, "withdraw_display_count", display_limit)]

        lines = []

        def fmt_line(t, is_deposit=True):
            if is_deposit and getattr(group, 'deposit_style', None):
                return render_deposit(t, group.deposit_style)
            stamp = t.transaction_date
            if stamp.tzinfo is None:
                stamp = pytz.utc.localize(stamp)
            time_str = stamp.astimezone(pytz.timezone(config.TIMEZONE)).strftime("%H:%M")
            rate = float(t.exchange_rate or group.exchange_rate or 1)
            if t.currency == 'USDT':
                # USDT 入款/下发直接显示 U
                return f"{time_str}  {float(t.amount):.2f}U"
            else:
                cny = float(t.amount)
                usdt = cny / rate if rate else 0
                if is_deposit:
                    usdt = float(deposit_usdt(t))
                amount = format(cny, '.2f').rstrip('0').rstrip('.')
                fee_part = f" × {1 - float(t.fee_rate or 0) / 100:g}" if is_deposit and t.fee_rate else ''
                return f"{time_str}  {amount} / {rate:g}{fee_part} = {usdt:.2f}"

        if display_limit != -1:
            # 入款列表
            lines.append(f"入款：（{len([t for t in transactions if t.transaction_type == 'deposit' and not t.is_deleted])}笔）")
            if deposits:
                for t in deposits:
                    lines.append(fmt_line(t, True))
            else:
                lines.append(" 暂无入款")

            lines.append("")

            # 下发列表
            lines.append(f"下发：（{len([t for t in transactions if t.transaction_type == 'withdraw' and not t.is_deleted])}笔）")
            if withdraws:
                for t in withdraws:
                    lines.append(fmt_line(t, False))
            else:
                lines.append(" 暂无下发")

            lines.append("")

        # 汇总
        total_cny = float(summary.get('deposit_cny', 0))
        withdraw_usdt = float(summary.get('withdraw_amount', 0))
        rate = float(group.exchange_rate or 0)
        fee = float(group.fee_rate or 0)

        # 按每笔保存的净额及原始汇率汇总，避免群参数变更后重算历史费用。
        should_pay_usdt = float(sum(deposit_usdt(t) for t in transactions
            if t.transaction_type == 'deposit' and not t.is_deleted))

        def total(value):
            return f"{value:.2f}".rstrip('0').rstrip('.') if value else '0'

        lines.append(f"总入款：{total(total_cny)}")
        lines.append(f"当前费率：{fee:g}%")
        lines.append(f"固定汇率：{rate:g}")
        lines.append("")
        lines.append(f"应下发：{total(should_pay_usdt)} USDT")
        lines.append(f"已下发：{total(withdraw_usdt)} USDT")
        opening = getattr(group, 'opening_usdt', None)
        if opening is not None:
            lines.append(f"上期结转：{total(opening)} USDT")
        unpaid_usdt = should_pay_usdt - withdraw_usdt + float(opening or 0)
        lines.append(f"未下发：{total(unpaid_usdt)} USDT")

        return "\n".join(lines)

    @staticmethod
    def format_transaction_list(
        transactions: List,
        title: str = "明细",
        display_mode: str = "pure",
        currency_mode: str = "single",
        limit: Optional[int] = None,
        deposit_style=None
    ) -> str:
        """格式化交易列表（更紧凑，不显示序号）"""
        if not transactions:
            return f"📋 {title}\n暂无记录"

        lines = [f"📋 {title}", "—" * 24]

        display_transactions = transactions[:limit] if limit else transactions

        for trans in display_transactions:
            lines.append(Formatter.format_transaction(trans, display_mode, currency_mode, deposit_style))
            lines.append("")  # 空行分隔

        if limit and len(transactions) > limit:
            lines.append(f"… 还有 {len(transactions) - limit} 条")

        return "\n".join(lines).rstrip()

    @staticmethod
    def format_summary(summary: dict, title: str = "账单汇总") -> str:
        """格式化账单汇总（更清晰）"""
        lines = [
            f"📊 {title}",
            "—" * 24,
            f"💰 入款 {summary['deposit_count']}笔  {summary['deposit_amount']:.4f}U  ¥{summary['deposit_cny']:.2f}",
            f"💸 下发 {summary['withdraw_count']}笔  {summary['withdraw_amount']:.4f}U  ¥{summary['withdraw_cny']:.2f}",
            f"💵 手续费 ¥{summary['total_fee']:.2f}",
            "—" * 24,
            f"📈 净额 ¥{summary['net_amount']:.2f}",
        ]
        return "\n".join(lines)

    @staticmethod
    def format_group_config(group) -> str:
        """格式化群组配置信息"""
        status = "✅开启" if group.is_active else "❌停止"
        mute = "🔇禁言" if group.is_muted else "🔊可发言"

        display_modes = {"pure": "纯净", "reply": "显示回复人", "operator": "显示操作人"}
        currency_modes = {"single": "单币", "dual": "双币"}

        lines = [
            f"⚙️ 群组配置 · {group.group_name}",
            "—" * 24,
            f"状态: {status}  |  {mute}",
            f"汇率: {group.exchange_rate}  费率: {group.fee_rate}%",
            f"显示: {display_modes.get(group.display_mode, group.display_mode)}  |  {currency_modes.get(group.currency_mode, group.currency_mode)}",
            f"币种: {group.currency_display}  置顶: {'开' if group.pin_enabled else '关'}",
            f"入款显示{group.deposit_display_count}条  下发显示{group.withdraw_display_count}条",
        ]

        if group.day_cut_time:
            lines.append(f"日切: {group.day_cut_time.strftime('%H:%M')}")
        if group.group_tag:
            lines.append(f"分组: {group.group_tag}")
        if group.withdraw_address:
            lines.append(f"下发地址: {group.withdraw_address[:20]}...")

        return "\n".join(lines)

    @staticmethod
    def format_operators(operators: List, global_operators: List = None) -> str:
        """格式化操作人列表"""
        lines = ["👥 操作人", "—" * 24]

        if global_operators:
            lines.append("🌐 全局:")
            for op in global_operators:
                user_display = (op.first_name or op.username or f"ID{op.user_id}")[:12]
                lines.append(f"  • {user_display}")

        if operators:
            lines.append("👤 本群:")
            for op in operators:
                user_display = (op.first_name or op.username or f"ID{op.user_id}")[:12]
                lines.append(f"  • {user_display}")

        if not operators and not global_operators:
            lines.append("暂无")

        return "\n".join(lines)

    @staticmethod
    def format_user_configs(configs: List) -> str:
        """格式化用户配置列表（费汇配置）"""
        if not configs:
            return "📋 费汇配置\n暂无个人配置"

        lines = ["📋 费汇配置", "—" * 24]

        for cfg in configs:
            user_display = (cfg.first_name or cfg.username or f"ID{cfg.user_id}")[:12]
            parts = []
            if cfg.exchange_rate:
                parts.append(f"汇率{cfg.exchange_rate}")
            if cfg.fee_rate is not None:
                parts.append(f"费率{cfg.fee_rate}%")
            lines.append(f"{user_display}: {' '.join(parts)}")

        return "\n".join(lines)

    @staticmethod
    def escape_markdown(text: str) -> str:
        """转义Markdown特殊字符"""
        special_chars = ['_', '*', '[', ']', '(', ')', '~', '`', '>', '#', '+', '-', '=', '|', '{', '}', '.', '!']
        for char in special_chars:
            text = text.replace(char, f'\\{char}')
        return text

