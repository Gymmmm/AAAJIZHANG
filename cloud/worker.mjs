import {
  worker,
  send,
  admin,
  rows,
  sql,
  local,
  midnight,
  file,
  excel,
} from "./shared.mjs";
const dec = (v, d = 6) => {
  let n = String(Math.abs(v)).padStart(d + 1, "0");
  return (
    (v < 0 ? "-" : "") +
    n.slice(0, -d) +
    ("." + n.slice(-d)).replace(/0+$/, "").replace(/\.$/, "")
  );
};
function scaled(s, d = 6) {
  if (!/^\d{1,9}(?:\.\d{1,6})?$/.test(s)) throw Error();
  const [a, f = ""] = s.split(".");
  if (f.length > d) throw Error();
  return Number(a + f.padEnd(d, "0"));
}
export function parse(t, b) {
  let m = t.match(
    /^(下发)?([+-]?)(\d+(?:\.\d+)?)([uUrR]?)(?:\/([\d.]+))?(?:\*(-?[\d.]+)%?)?(?:\s+(.+))?$/,
  );
  if (!m || (!m[1] && !m[2])) return null;
  let [, out, sign, value, unit, rate, fee, note = ""] = m;
  let currency = (unit || (out ? "U" : "R")).toUpperCase();
  let original = scaled(value),
    r = rate ? scaled(rate) : b.rate,
    f = fee
      ? (fee.startsWith("-") ? -1 : 1) * scaled(fee.replace(/^-/, ""), 2)
      : out
        ? 0
        : b.fee;
  if (
    !original ||
    !r ||
    Math.abs(f) > 10000 ||
    (currency === "R" && original % 10000) ||
    note.length > 100
  )
    throw Error();
  let numerator = BigInt(original) * BigInt(10000 - f) * 1000000n,
    denominator = BigInt(currency === "R" ? r : 1000000) * 10000n;
  let net = Number((numerator + denominator / 2n) / denominator);
  if (!Number.isSafeInteger(net)) throw Error();
  if (sign === "-") {
    net = -net;
    original = -original;
  }
  return {
    kind: out ? "下发" : "入款",
    currency,
    original,
    rate: r,
    fee: f,
    net,
    note,
  };
}
function period(b, t) {
  if (b.cut == null) return b.opened;
  let start = midnight(t) + b.cut * 60000;
  return Math.max(b.opened, start > t ? start - 86400000 : start);
}
const summary = async (e, id, start, end) =>
  sql(
    e,
    "SELECT COALESCE(SUM(CASE WHEN currency='R' THEN original*1.0*fee/10000 ELSE original*1.0*fee/10000*rate/1000000 END),0) fees,COUNT(*) n,COALESCE(SUM(CASE WHEN kind='入款' THEN net ELSE 0 END),0) due,COALESCE(SUM(CASE WHEN kind='下发' THEN net ELSE 0 END),0) paid,COALESCE(SUM(CASE WHEN kind='入款' AND currency='R' THEN original ELSE 0 END),0) yuan,COALESCE(SUM(CASE WHEN kind='入款' AND currency='U' THEN original ELSE 0 END),0) usdt FROM entries WHERE chat=? AND stamp>=? AND stamp<? AND void=0",
    id,
    start,
    end,
  ).first();
function line(r, style) {
  let ts = local(r.stamp).slice(11, 16),
    raw = dec(r.original) + r.currency,
    u = dec(r.net) + "U";
  let body = [
    raw,
    u,
    raw + " | " + u,
    raw +
      (r.currency === "R" ? " / " + dec(r.rate) : "") +
      (r.fee ? " 费率 " + dec(r.fee, 2) + "%" : "") +
      " = " +
      u,
    raw + " → " + u + " 操作人 " + r.uid,
    raw + " · " + u + " #" + r.msg,
  ][style - 1];
  return ts + " " + r.kind + " " + body + " " + r.note;
}
export async function bill(e, b, t, key) {
  const id = b.chat,
    day = midnight(t);
  let start = period(b, t),
    end = t + 1,
    opening = 0;
  if (key === "昨日账单") {
    start = day - 86400000;
    end = day;
  } else if (["日报", "今日账单"].includes(key)) {
    start = day;
  } else if (["月报", "本月账单", "上月账单"].includes(key)) {
    let d = new Date(day + 25200000);
    start = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), 1) - 25200000;
    if (key === "上月账单") {
      end = start;
      start = Date.UTC(d.getUTCFullYear(), d.getUTCMonth() - 1, 1) - 25200000;
    }
  } else if (key === "全部账单") start = 0;
  else if (b.carry != null) {
    let prior = await summary(e, id, b.carry, start);
    opening = prior.due - prior.paid;
  }
  let sum = await summary(e, id, start, end);
  let recent = await rows(
    e,
    "SELECT * FROM entries WHERE chat=? AND stamp>=? AND stamp<? AND void=0 ORDER BY stamp DESC,msg DESC LIMIT 12",
    id,
    start,
    end,
  );
  let money = (n) => (n / 1e6).toFixed(2);
  return [
    key + " · " + sum.n + " 笔",
    ...recent.reverse().map((r) => line(r, b.style)),
    sum.n > 12 ? "仅列最近12笔，汇总含全部记录。" : "",
    "总入款 " + dec(sum.yuan) + " 元 + " + dec(sum.usdt) + " U",
    "当前费率 " + dec(b.fee, 2) + "% · 汇率 " + dec(b.rate),
    "手续费合计 " + money(sum.fees) + " 元",
    "应下发 " + money(sum.due) + " USDT",
    "已下发 " + money(sum.paid) + " USDT",
    "上期结转 " + money(opening) + " USDT",
    "未下发 " + money(sum.due - sum.paid + opening) + " USDT",
  ].join("\n");
}
const help =
  "📝 群组记账助手\n管理员在群里发送「开始」\n+10000 张三 · +500u · -100\n下发500 默认 USDT，人民币用 下发500r\n设置汇率7.2 · 设置费率3 · 入款样式1至6\n账单 · 昨日账单 · 本月账单 · 全部账单 · 导出\n回复原消息撤销或恢复，回复成员消息添加操作人或删除操作人。\n设置日切06:00 · 关闭日切 · 开启结转 · 关闭结转 · 结账";
export async function handle(e, m) {
  let id = m.chat.id,
    uid = m.from.id,
    t = m.date * 1000,
    msg = m.message_id,
    s = m.text.trim().replace(/^\/start(?:@\w+)?(?: .*)?$/, "开始");
  const reply = (text) => send(e, id, text),
    q = (query, ...a) => sql(e, query, ...a);
  if (m.chat.type === "private" || s === "/help" || s === "帮助")
    return reply(help);
  if (
    !/^(开始|停止|设置|开启|关闭|取消全员|添加操作人|删除操作人|显示操作人|结账|保存账单|入款样式|[+-]\d|下发-?\d|撤销|恢复|导出|显示账单|账单|昨日账单|今日账单|本月账单|上月账单|全部账单|日报|月报)/.test(
      s,
    )
  )
    return;
  if (await q("SELECT 1 FROM audit WHERE chat=? AND msg=?", id, msg).first())
    return;
  let b = await q("SELECT * FROM books WHERE chat=?", id).first();
  if (b && b.opened > t && b.opened - t < 1000) t = b.opened;
  const manager = await admin(e, m);
  if (
    !manager &&
    (!b ||
      (!b.everyone &&
        !(await q(
          "SELECT 1 FROM staff WHERE chat=? AND uid=?",
          id,
          uid,
        ).first())))
  )
    return reply("仅管理员和授权操作人可用。");
  const audit = q("INSERT INTO audit VALUES(?,?,?,?,?)", id, msg, uid, t, s);
  async function change(stmt, text) {
    await e.DB.batch([audit, stmt]);
    return reply(text);
  }
  if (s === "开始" && manager)
    return change(
      q(
        "INSERT INTO books(chat) VALUES(?) ON CONFLICT(chat) DO UPDATE SET active=1",
        id,
      ),
      "✅ 记账已开启，入款默认人民币，下发默认 USDT。",
    );
  if (!b) return reply("请管理员先发送「开始」。");
  if (
    [
      "账单",
      "显示账单",
      "+0",
      "今日账单",
      "昨日账单",
      "本月账单",
      "上月账单",
      "全部账单",
      "日报",
      "月报",
    ].includes(s)
  )
    return reply(await bill(e, b, t, s));
  if (/^导出(账单|Excel)?$/.test(s)) {
    const rs = await rows(
      e,
      "SELECT * FROM entries WHERE chat=? ORDER BY stamp DESC LIMIT 1001",
      id,
    );
    if (rs.length > 1000)
      return reply("超过单次1000笔导出上限，未生成不完整报表。");
    return file(
      e,
      id,
      "ledger.xlsx",
      excel([
        [
          "金边时间",
          "类别",
          "原金额",
          "单位",
          "汇率",
          "费率%",
          "净额U",
          "操作人",
          "备注",
          "状态",
        ],
        ...rs.map((r) => [
          local(r.stamp),
          r.kind,
          +dec(r.original),
          r.currency,
          +dec(r.rate),
          +dec(r.fee, 2),
          +dec(r.net),
          String(r.uid),
          r.note,
          r.void ? "撤销" : "有效",
        ]),
      ]),
    );
  }
  if (["撤销", "撤销恢复", "恢复"].includes(s)) {
    const target = m.reply_to_message?.message_id;
    if (!target) return reply("请回复原记账消息操作。");
    let r = await q(
      "SELECT * FROM entries WHERE chat=? AND msg=?",
      id,
      target,
    ).first();
    if (!r || (!manager && r.uid !== uid)) return reply("未找到可操作记录。");
    return change(
      q(
        "UPDATE entries SET void=? WHERE chat=? AND msg=?",
        +(s === "撤销"),
        id,
        target,
      ),
      "✅ 已" + s + " #" + target,
    );
  }
  if (/^(?:下发-?|[+-])\d/.test(s)) {
    if (!b.active) return reply("已暂停记账。");
    let r;
    try {
      r = parse(s, b);
    } catch {}
    if (!r) return reply("金额或费汇格式错误，未入账。");
    return change(
      q(
        "INSERT INTO entries(chat,msg,uid,stamp,kind,currency,original,rate,fee,net,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        id,
        msg,
        uid,
        t,
        r.kind,
        r.currency,
        r.original,
        r.rate,
        r.fee,
        r.net,
        r.note,
      ),
      "✅ " + r.kind + " #" + msg + " · " + dec(r.net) + " USDT",
    );
  }
  if (!manager) return reply("需群管理员权限。");
  if (["添加操作人", "删除操作人"].includes(s)) {
    let user = m.reply_to_message?.from;
    if (!user || user.is_bot) return reply("请回复群成员的消息。");
    return change(
      q(
        s === "添加操作人"
          ? "INSERT OR IGNORE INTO staff VALUES(?,?)"
          : "DELETE FROM staff WHERE chat=? AND uid=?",
        id,
        user.id,
      ),
      "已" + s + " " + user.id,
    );
  }
  if (s === "显示操作人")
    return reply(
      "操作人\n" +
        (await rows(e, "SELECT uid FROM staff WHERE chat=?", id))
          .map((x) => x.uid)
          .join("\n"),
    );
  if (["结账", "保存账单"].includes(s)) {
    const stamp = await q(
      "SELECT MAX(stamp) last FROM entries WHERE chat=? AND stamp>=?",
      id,
      period(b, t),
    ).first();
    const until = Math.max(t, stamp.last ?? 0);
    return change(
      q("UPDATE books SET opened=? WHERE chat=?", until + 1, id),
      await bill(e, b, until, "已结账"),
    );
  }
  let config = {
    停止: ["active", 0],
    设置全员: ["everyone", 1],
    取消全员: ["everyone", 0],
    关闭日切: ["cut", null],
    开启结转: ["carry", b.carry ?? period(b, t)],
    关闭结转: ["carry", null],
  }[s];
  let match = s.match(/^设置日切(?:时间)?([01]\d|2[0-3]):([0-5]\d)$/);
  if (match) config = ["cut", +match[1] * 60 + Number(match[2])];
  if (/^入款样式[1-6]$/.test(s)) config = ["style", +s.at(-1)];
  try {
    if (s.startsWith("设置汇率")) {
      let rate = scaled(s.slice(4));
      if (rate) config = ["rate", rate];
    }
    if (s.startsWith("设置费率")) {
      let f = s.slice(4).replace(/%$/, ""),
        n = scaled(f.replace(/^-/, ""), 2);
      if (n <= 10000) config = ["fee", f.startsWith("-") ? -n : n];
    }
  } catch {}
  if (!config) return reply(help);
  return change(
    q("UPDATE books SET " + config[0] + "=? WHERE chat=?", config[1], id),
    "✅ " + s,
  );
}
export default worker(handle, async () => {}, "books");
