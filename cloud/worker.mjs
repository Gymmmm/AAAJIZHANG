import { schema } from "./compat.mjs";
import {
  worker,
  telegram,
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

// Simple in-memory rate cache (isolate lifetime, 30s buckets)
const rateCache = new Map();
async function cachedLivePrice(source) {
  const key = source + ":" + Math.floor(Date.now() / 30000);
  if (rateCache.has(key)) return rateCache.get(key);
  const price = await livePrice(source);
  if (price) rateCache.set(key, price);
  if (rateCache.size > 16) rateCache.delete(rateCache.keys().next().value);
  return price;
}

export function parse(t, b) {
  let deposit = t.match(/^P([+-]\d+(?:\.\d+)?)(?:\s+(.+))?$/i);
  if (deposit) { const original = scaled(deposit[1].slice(1)) * (deposit[1][0] === "-" ? -1 : 1); if (!original) throw Error(); return {kind:"寄存",currency:"U",original,rate:b.rate,fee:0,net:original,note:deposit[2] || ""}; }
  let m = t.match(
    /^( 下发)?([+-]?)(\d+(?:\.\d+)?)([uUrR]?)(?:\/([\d.]+))?(?:\*(-?[\d.]+)%?)?(?:\s+(.+))?$/,
  );
  if (!m || (!m[1] && !m[2])) return null;
  let [, out, sign, value, unit, rate, fee, note = ""] = m;
  let currency = (unit || (out && !b.market ? "U" : "R")).toUpperCase();
  if (out && b.market && currency === "R" && unit) currency = "U";
  let original = scaled(value),
    r = rate ? scaled(rate) : b.rate,
    f = fee
      ? (fee.startsWith("-") ? -1 : 1) * scaled(fee.replace(/^-/, ""), 2) * (!t.includes("%") && b.market && Math.abs(Number(fee)) <= 1 ? 100 : 1)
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
const summary = async (e,id,start,end,subject=null,team=null) => sql(e,`SELECT COUNT(*) n,
COALESCE(SUM(CASE WHEN kind='入款' THEN net ELSE 0 END),0) due,
COALESCE(SUM(CASE WHEN kind='下发' THEN net ELSE 0 END),0) paid,
COALESCE(SUM(CASE WHEN kind='寄存' THEN net ELSE 0 END),0) deposit,
COALESCE(SUM(CASE WHEN kind='入款' THEN CASE WHEN currency='R' THEN original ELSE ROUND(original*1.0*rate/1000000) END ELSE 0 END),0) gross,
COALESCE(SUM(CASE WHEN kind='入款' THEN CASE WHEN currency='R' THEN ROUND(original*(10000-fee)/10000.0) ELSE ROUND(net*1.0*rate/1000000) END ELSE 0 END),0) dueR,
COALESCE(SUM(CASE WHEN kind='下发' THEN CASE WHEN currency='R' THEN ROUND(original*(10000-fee)/10000.0) ELSE ROUND(net*1.0*rate/1000000) END ELSE 0 END),0) paidR
FROM entries e LEFT JOIN ledger_entry_meta m ON e.chat=m.chat AND e.msg=m.msg WHERE e.chat=? AND stamp>=? AND stamp<? AND void=0 AND (? IS NULL OR COALESCE(m.subject,e.uid)=?) AND (? IS NULL OR m.team=?)`,id,start,end,subject,subject,team,team).first();
const money = n => {const x=Math.round(n/10000)/100; return x.toFixed(2).replace(/\.?0+$/, "") || "0"};
const defaultOptions = {in_limit:5,out_limit:5,mode:"double",display:"note",currency:"CNY",pinned:0,classification:0,market:0};
async function options(e,id){return {...defaultOptions,...await sql(e,"SELECT * FROM ledger_options WHERE chat=?",id).first()};}
function line(r,o) {
  let raw=money(r.original), u=money(r.net), rate=dec(r.rate), name=o.display==='actor'?r.actor:o.display==='reply'?r.name:r.note;
  let amount = r.kind==='下发' ? (r.currency==='U'?`${raw}U(${money(r.net*r.rate/1e6)})`:`${raw}/${rate}=${u}U`) : r.kind==='寄存'?`${u}U` : r.currency==='U'?`${raw}U(${money(r.net*r.rate/1e6)})`:`${raw}/${rate}=${u}`;
  if(o.mode==='single') amount=r.currency==='U'?raw+'U':raw;
  if(r.fee) amount+=` (${dec(r.fee,2)}%)`;
  if(o.classification&&r.team) name=[name,r.team].filter(Boolean).join(' · ');
  return local(r.stamp).slice(11,19)+'  '+amount+(name?'   '+String(name).slice(0,40):'');
}
export async function bill(e,b,t,key,subject=null,team=null) {
  const id=b.chat,day=midnight(t),o=await options(e,id); let start=period(b,t),end=t+1,opening=0,openingR=0;
  if(key==='昨日账单'){start=day-86400000;end=day;} else if(['日报','今日账单'].includes(key))start=day;
  else if(['月报','本月账单','上月账单'].includes(key)){let d=new Date(day+25200000);start=Date.UTC(d.getUTCFullYear(),d.getUTCMonth(),1)-25200000;if(key==='上月账单'){end=start;start=Date.UTC(d.getUTCFullYear(),d.getUTCMonth()-1,1)-25200000;}}
  else if(key==='全部账单') start=0; else if(b.carry!=null){let p=await summary(e,id,b.carry,start,subject,team);opening=p.due-p.paid;openingR=p.dueR-p.paidR;}
  const sum=await summary(e,id,start,end,subject,team), prefix=key==='昨日账单'?'昨日':key==='全部账单'?'全部':key.includes('月')?'本期':'今日';
  const out=[];
  for(const [kind,limit] of [['入款',o.in_limit],['下发',o.out_limit],['寄存',o.in_limit]]){
    const where=' FROM entries e LEFT JOIN ledger_entry_meta m ON e.chat=m.chat AND e.msg=m.msg WHERE e.chat=? AND stamp>=? AND stamp<? AND void=0 AND kind=? AND (? IS NULL OR COALESCE(m.subject,e.uid)=?) AND (? IS NULL OR m.team=?)';
    const args=[id,start,end,kind,subject,subject,team,team];
    let count=(await sql(e,'SELECT COUNT(*) n'+where,...args).first()).n;
    if(kind==='寄存'&&!count)continue;
    let recent=await rows(e,'SELECT e.*,m.name,m.actor,m.team'+where+' ORDER BY stamp DESC,e.msg DESC LIMIT ?',...args,Math.min(limit,15));
    if(o.mode!=='simple')out.push(prefix+kind+'（'+count+'笔）',...recent.reverse().map(r=>line(r,o)),...(count>limit?['（仅显示最近 '+limit+' 笔）']:[]),'');
  }
  const dual=(r,u)=>o.mode==='single'?money(r):money(r)+' | '+money(u)+'U';
  out.push('总入款金额：'+money(sum.gross)+(o.currency==='CNY'?'':' '+o.currency),'固定汇率：'+dec(b.rate));if(b.fee)out.push('费率：'+dec(b.fee,2)+'%');
  out.push('','应下发：'+dual(sum.dueR,sum.due),'已下发：'+dual(sum.paidR,sum.paid));if(opening||openingR)out.push('上期结转：'+dual(openingR,opening));out.push('未下发：'+dual(sum.dueR-sum.paidR+openingR,sum.due-sum.paid+opening));if(sum.deposit)out.push('寄存余额：'+money(sum.deposit)+'U');
  return out.join('\n');
}
const help = [
"📚 记账操作说明","开始 · 停止 · 上课 · 下课",
"添加/删除操作人 @用户名（或回复成员） · 显示操作人 · 设置全员 · 取消全员",
"设置汇率8.5 · 设置费率0 · 设置张三汇率8.5 · 设置张三费率3 · 费汇配置",
"+95000 龙 · +1000u · +1000/7.3 · +1000*12% · 张三+1000",
"下发11176U 备注 · 下发-1000 · P+2000 · P-1000",
"市场指令模式：下发1000为法币，r/U为USDT；旧指令模式：默认USDT，r为法币。",
"显示账单 / +0 · 全部账单 · 账单汇总 · /我 · 查账单张三 · 导出账单",
"撤销入款 · 撤销下发 · 回复记录撤销/恢复 · 保存账单",
"设置入款条数5 · 设置下发条数5 · 双币模式 · 单币模式 · 纯净模式 · 显示回复人 · 显示入账人",
"设置日切时间00:00 · 关闭日切 · 开启结转 · 关闭结转",
"创建团队xx · 团队列表 · 回复成员归档团队xx · 移出团队xx · 团队账单",
"设置下发地址T… · 下发地址 · 设置分组 AA · 网页账单"
].join("\n");
let initialized=new WeakSet();
async function ensure(e){if(!initialized.has(e.DB)){await e.DB.batch(schema.map(x=>sql(e,x)));initialized.add(e.DB);}}
const personName=u=>[u?.first_name,u?.last_name].filter(Boolean).join(' ')||u?.username||String(u?.id||'');
async function remember(e,id,u){if(u&&!u.is_bot)await sql(e,"INSERT INTO ledger_members VALUES(?,?,?,?) ON CONFLICT(chat,uid) DO UPDATE SET name=excluded.name,username=excluded.username",id,u.id,personName(u),u.username||'').run();}
async function resolve(e,id,name){let rs=await rows(e,"SELECT * FROM ledger_members WHERE chat=? AND (lower(username)=lower(?) OR name=?)",id,name.replace(/^@/,''),name);return rs.length===1?rs[0]:null;}
export async function handle(e, m) {
  let id = m.chat.id,
    uid = m.from.id,
    t = m.date * 1000,
    msg = m.message_id,
    s = m.text.trim().replace(/^\/start(?:@\w+)?(?: .*)?$/, "开始");
  await ensure(e);
  const reply = (text) => send(e, id, text),
    q = (query, ...a) => sql(e, query, ...a);
  if (m.chat.type === "private" || /^\/help(?:@\w+)?$/.test(s) || s === "帮助")
    return reply(help);
  await remember(e,id,m.from); await remember(e,id,m.reply_to_message?.from);
  if (
    !/^( 开始|停止|设置|开启|关闭|取消全员|h0$|z0$|法币汇率|上课|下课|市场指令模式|旧指令模式|双币模式|单币模式|纯净模式|显示回复人|显示入账人|简洁模式|记账置顶|置顶关闭|显示全局操作人|添加全局操作人|删除全局操作人|费汇配置|删除.+配置|创建团队|团队列表|归档团队|移出团队|团队账单|查账单|\/我|寄存|P[+-]|删除账单|删除全部账单|确认删除|下发地址|网页账单|计算|添加操作人|删除操作人|显示操作人|结账|保存账单|入款样式|[+-]\d|下发-?\d|撤销|恢复|导出|显示账单|账单|昨日账单|今日账单|本月账单|上月账单|全部账单|日报|月报)/.test(
      s,
    ) && !/^.+?(?:[+-]\d|下发-?\d)/.test(s)
  )
    return;
  if (await q("SELECT 1 FROM audit WHERE chat=? AND msg=?", id, msg).first())
    return;
  let b = await q("SELECT * FROM books WHERE chat=?", id).first();
  if (b && b.opened > t && b.opened - t < 1000) t = b.opened;
  const manager = await admin(e, m);
  const globalManager = String(e.LEDGER_ADMIN_IDS||"").split(",").includes(String(uid));
  const globalStaff = await q("SELECT 1 FROM ledger_global_staff WHERE uid=?",uid).first();
  let o=await options(e,id);
  if (
    !manager && !globalManager && !globalStaff &&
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
  if (s === "开始" && manager) {
    if(!b) await q("INSERT OR IGNORE INTO ledger_options(chat,market) VALUES(?,1)",id).run();
    return change(
      q(
        "INSERT INTO books(chat) VALUES(?) ON CONFLICT(chat) DO UPDATE SET active=1",
        id,
      ),
      "✅ 记账已开启。"+(!b||o.market?"入款及下发默认法币，U/r 表示USDT。":"旧指令模式：下发默认USDT，r 表示法币。"),
    );
  }
  if (!b) return reply("请管理员先发送「开始」。");
  if (
    [
      "账单",
      "账单汇总",
      "显示账单",
      "+0",
      "今日账单",
      "昨日账单",
      "本月账单",
      "上月账单",
      "全部账单",
      "日报",
      "月报",
    ].includes(s) && !(s==="账单"&&m.reply_to_message?.from)
  )
    return reply(await bill(e, b, t, s));
  if(s==='/我'||s==='账单'&&m.reply_to_message?.from||s.startsWith('查账单')||s==='团队账单'){
    const target=s==='/我'?m.from:s.startsWith('查账单')?await resolve(e,id,s.slice(3).trim()):m.reply_to_message?.from;
    if(!target)return reply('请回复群成员消息或指定准确姓名。');
    if(s==='团队账单'){const tm=await q("SELECT team FROM ledger_team_members WHERE chat=? AND uid=?",id,target.uid||target.id).first();if(!tm)return reply('此成员未归档团队。');return reply(await bill(e,b,t,'团队账单',null,tm.team));}
    return reply(await bill(e,b,t,'个人账单',target.uid||target.id));
  }
  if(s==='下发地址')return reply(o.address||'尚未设置下发地址。');
  if(s==='费汇配置'){const rs=await rows(e,"SELECT p.*,m.name FROM ledger_person p LEFT JOIN ledger_members m ON p.chat=m.chat AND p.uid=m.uid WHERE p.chat=?",id);return reply(rs.map(x=>(x.name||x.uid)+' 汇率 '+(x.rate==null?'默认':dec(x.rate))+' 费率 '+(x.fee==null?'默认':dec(x.fee,2)+'%')).join('\n')||'暂无个人费汇配置。');}
  if(s==='团队列表')return reply((await rows(e,"SELECT name FROM ledger_teams WHERE chat=?",id)).map(x=>x.name).join('\n')||'暂无团队。');
  if(s==='网页账单'){const expiry=Math.floor(Date.now()/1000)+3600,key=await reportSignature(e.HOOK_SECRET,id,expiry);return reply('完整账单（1小时有效，仅分享给对账人员）\nhttps://gymmmm-ledger.gymmmmm913.workers.dev/report?chat='+id+'&exp='+expiry+'&sig='+key);}
  if(s==='h0'||s==='z0'){const src=s==='h0'?'huobi':'okx';const rate=await cachedLivePrice(src);return reply(rate?((src==='okx'?'欧易':'火币')+' USDT/CNY：'+dec(rate)):'实时汇率暂不可用。');}
  if(s==='设置实时汇率'){if(!manager)return reply('需群管理员权限。');const rate=await cachedLivePrice('okx');if(!rate)return reply('实时汇率暂不可用，未修改现有设置。');return change(q("INSERT INTO ledger_live_rate VALUES(?,?) ON CONFLICT(chat) DO UPDATE SET source=excluded.source",id,'okx'),'已开启实时汇率。');}
  if(s.startsWith('计算')){const exp=s.slice(2).trim();const result=calculate(exp);return reply(result==null?'请发送如：计算100*7.3':exp+' = '+result);}

  if(s==='撤销入款'||s==='撤销下发'){
    const r=await q("SELECT * FROM entries WHERE chat=? AND kind=? AND void=0 AND (? OR uid=?) ORDER BY stamp DESC,msg DESC LIMIT 1",id,s.slice(2),+manager,uid).first();if(!r)return reply('暂无可撤销记录。');
    await e.DB.batch([audit,q("UPDATE entries SET void=1 WHERE chat=? AND msg=?",id,r.msg)]);return reply(await bill(e,b,t,'账单'));
  }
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
    let target = m.reply_to_message?.message_id;
    const meta=await q("SELECT msg FROM ledger_entry_meta WHERE chat=? AND receipt=?",id,target||0).first();if(meta)target=meta.msg;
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
  let txn=s,subject=m.reply_to_message?.from&&!m.reply_to_message.from.is_bot?m.reply_to_message.from:m.from;
  let named=s.match(/^(.+?)(下发-?\d|[+-]\d)(.*)$/);
  if(named&&!/^(?:下发|[+-]|P[+-])/i.test(s)&&!/^设置|^删除/.test(s)){const member=await resolve(e,id,named[1].trim());if(!member)return reply('未找到唯一群成员，请回复其消息操作。');subject={id:member.uid,first_name:member.name};txn=named[2]+named[3];}
  if (/^(?:下发-?|[+-]|P[+-])\d/i.test(txn)) {
    if(!b.active)return reply("已暂停记账。");
    const personal=await q("SELECT * FROM ledger_person WHERE chat=? AND uid=?",id,subject.id).first();
    const live=await q("SELECT source FROM ledger_live_rate WHERE chat=?",id).first();let rate=personal?.rate??b.rate;
    if(live&&!personal?.rate&&!txn.includes("/")){rate=await cachedLivePrice(live.source);if(!rate)return reply('实时汇率暂不可用，未入账。');}
    let r;try{r=parse(txn,{...b,market:o.market,rate,fee:personal?.fee??b.fee});}catch{}
    if(!r)return reply("金额或费汇格式错误，未入账。");
    const team=await q("SELECT team FROM ledger_team_members WHERE chat=? AND uid=?",id,subject.id).first();
    await e.DB.batch([audit,q("INSERT INTO entries(chat,msg,uid,stamp,kind,currency,original,rate,fee,net,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",id,msg,uid,t,r.kind,r.currency,r.original,r.rate,r.fee,r.net,r.note),q("INSERT INTO ledger_entry_meta(chat,msg,subject,name,actor,team) VALUES(?,?,?,?,?,?)",id,msg,subject.id,personName(subject),personName(m.from),team?.team||'')]);
    const receipt=await reply(await bill(e,b,t,'账单'));
    if(receipt?.message_id){await q("UPDATE ledger_entry_meta SET receipt=? WHERE chat=? AND msg=?",receipt.message_id,id,msg).run();if(o.pinned)await telegram(e,"pinChatMessage",{chat_id:id,message_id:receipt.message_id,disable_notification:true}).catch(()=>{});}
    return;
  }
  if(s==='显示全局操作人'&&globalManager)return reply((await rows(e,"SELECT uid FROM ledger_global_staff")).map(x=>x.uid).join('\n')||'暂无全局操作人。');
  if(/^( 添加|删除)全局操作人/.test(s)&&globalManager){let user=m.reply_to_message?.from||await resolve(e,id,s.slice(7).trim());if(!user)return reply('请指定已识别成员。');return change(q(s.startsWith('添加')?'INSERT OR IGNORE INTO ledger_global_staff VALUES(?)':'DELETE FROM ledger_global_staff WHERE uid=?',user.uid||user.id),'已更新全局操作人。');}
  if (!manager) return reply("需群管理员权限。");
  if (/^( 添加|删除)操作人(?:\s|$)/.test(s)) {
    let users=m.reply_to_message?.from?[m.reply_to_message.from]:await Promise.all(s.slice(5).trim().split(/\s+/).filter(Boolean).map(n=>resolve(e,id,n)));
    if(!users.length||users.some(u=>!u||u.is_bot))return reply('请回复群成员消息或指定已识别的 @用户名。');
    await e.DB.batch([audit,...users.map(u=>q(s.startsWith('添加')?'INSERT OR IGNORE INTO staff VALUES(?,?)':'DELETE FROM staff WHERE chat=? AND uid=?',id,u.uid||u.id))]);return reply('操作人已更新。');
  }
  if(s==='上课'||s==='下课'){const open=s==='上课';await telegram(e,'setChatPermissions',{chat_id:id,permissions:{can_send_messages:open,can_send_audios:open,can_send_documents:open,can_send_photos:open,can_send_videos:open,can_send_video_notes:open,can_send_voice_notes:open,can_send_polls:open,can_send_other_messages:open,can_add_web_page_previews:open,can_invite_users:true}}).catch(()=>{});return change(q("UPDATE books SET active=? WHERE chat=?",+open,id),open?'已开启群发言。':'已禁止群发言。');}
  if(s==='市场指令模式'||s==='旧指令模式')return change(q("UPDATE ledger_options SET market=? WHERE chat=?",+(s==='市场指令模式'),id),' 已切换指令模式。');
  if(s==='双币模式'||s==='单币模式'||s==='纯净模式'||s==='显示回复人'||s==='显示入账人'||s==='简洁模式'){const map={'双币模式':['mode','double'],'单币模式':['mode','single'],'纯净模式':['display','note'],'显示回复人':['display','reply'],'显示入账人':['display','actor'],'简洁模式':['mode','simple']};const [k,v]=map[s];return change(q(`UPDATE ledger_options SET ${k}=? WHERE chat=?`,v,id),'已更新显示设置。');}
  if(s==='记账置顶'||s==='置顶关闭')return change(q("UPDATE ledger_options SET pinned=? WHERE chat=?",+(s==='记账置顶'),id),' 已更新置顶设置。');
  if(s.startsWith('设置入款条数')||s.startsWith('设置下发条数')){const n=parseInt(s.replace(/\D/g,''));if(!n||n>20)return reply('条数需在1-20之间。');return change(q(`UPDATE ledger_options SET ${s.includes('入款')?'in_limit':'out_limit'}=? WHERE chat=?`,n,id),'已更新显示条数。');}
  if(s.startsWith('设置币种'))return change(q("UPDATE ledger_options SET currency=? WHERE chat=?",s.slice(4).trim().toUpperCase(),id),'已更新币种。');
  if(s.startsWith('设置日切时间')){const m=s.match(/(\d{1,2}):?(\d{2})?/);if(!m)return reply('格式如：设置日切时间00:00');const cut=parseInt(m[1])*60+parseInt(m[2]||0);if(cut>1439)return reply('时间无效。');return change(q("UPDATE books SET cut=? WHERE chat=?",cut,id),'已设置日切时间。');}
  if(s==='关闭日切')return change(q("UPDATE books SET cut=NULL WHERE chat=?",id),'已关闭日切。');
  if(s==='开启结转'||s==='关闭结转')return change(q("UPDATE books SET carry=? WHERE chat=?",s==='开启结转'?Date.now():null,id),'已更新结转设置。');
  if(s.startsWith('设置汇率')||s.startsWith('设置费率')||s.startsWith('设置他的汇率')||s.startsWith('设置他的费率')){
    const isRate=s.includes('汇率'),val=scaled(s.match(/[\d.]+/)?.[0]||'0',isRate?6:2);
    if(!val)return reply('数值无效。');
    if(s.includes('他的')){const u=m.reply_to_message?.from;if(!u)return reply('请回复成员消息。');return change(q(`INSERT INTO ledger_person(chat,uid,${isRate?'rate':'fee'}) VALUES(?,?,?) ON CONFLICT(chat,uid) DO UPDATE SET ${isRate?'rate':'fee'}=excluded.${isRate?'rate':'fee'}`,id,u.id,val),'已设置个人'+(isRate?'汇率':'费率')+'。');}
    const named=s.match(/^设置(.+?)(汇率|费率)/);if(named){const mem=await resolve(e,id,named[1]);if(!mem)return reply('未找到成员。');return change(q(`INSERT INTO ledger_person(chat,uid,${isRate?'rate':'fee'}) VALUES(?,?,?) ON CONFLICT(chat,uid) DO UPDATE SET ${isRate?'rate':'fee'}=excluded.${isRate?'rate':'fee'}`,id,mem.uid,val),'已设置个人配置。');}
    return change(q(`UPDATE books SET ${isRate?'rate':'fee'}=? WHERE chat=?`,val,id),'已更新默认'+(isRate?'汇率':'费率')+'。');
  }
  if(s.startsWith('删除')&&s.endsWith('配置')){const name=s.slice(2,-2).trim();const mem=name==='他的'?m.reply_to_message?.from:await resolve(e,id,name);if(!mem)return reply('请指定成员。');return change(q("DELETE FROM ledger_person WHERE chat=? AND uid=?",id,mem.uid||mem.id),'已删除个人配置。');}
  if(s.startsWith('创建团队'))return change(q("INSERT OR IGNORE INTO ledger_teams VALUES(?,?)",id,s.slice(4).trim()),'已创建团队。');
  if(s.startsWith('归档团队')||s.startsWith('移出团队')){const u=m.reply_to_message?.from;if(!u)return reply('请回复成员。');const team=s.slice(4).trim();return change(q(s.startsWith('归档')?'INSERT OR REPLACE INTO ledger_team_members VALUES(?,?,?)':'DELETE FROM ledger_team_members WHERE chat=? AND uid=?',id,u.id,team),'已更新团队成员。');}
  if(s.startsWith('设置下发地址'))return change(q("UPDATE ledger_options SET address=? WHERE chat=?",s.slice(6).trim(),id),'已设置下发地址。');
  if(s.startsWith('设置分组'))return change(q("UPDATE ledger_options SET group_name=? WHERE chat=?",s.slice(4).trim(),id),'已设置分组。');
  if(s==='删除账单'||s==='删除全部账单')return change(q("INSERT INTO ledger_confirmation VALUES(?,?,?,?)",id,uid,s,Date.now()+30000),'确认删除？请在30秒内回复「确认删除」');
  if(s==='确认删除'){const c=await q("SELECT * FROM ledger_confirmation WHERE chat=? AND uid=? AND expires>?",id,uid,Date.now()).first();if(!c)return reply('确认已过期。');await e.DB.batch([audit,q("DELETE FROM entries WHERE chat=?",id),q("DELETE FROM ledger_entry_meta WHERE chat=?",id),q("DELETE FROM ledger_confirmation WHERE chat=? AND uid=?",id,uid)]);return reply('已清空账单。');}
  if(s==='结账'||s==='保存账单')return change(q("UPDATE books SET carry=? WHERE chat=?",Date.now(),id),'已保存并开启结转。');
  return reply('未识别的指令。');
}
async function reportSignature(secret,chat,exp){const data=new TextEncoder().encode(secret+':'+chat+':'+exp);const buf=await crypto.subtle.digest('SHA-256',data);return Array.from(new Uint8Array(buf)).map(b=>b.toString(16).padStart(2,'0')).join('').slice(0,16);}
async function report(req,e){
  const u=new URL(req.url),chat=Number(u.searchParams.get('chat')),exp=Number(u.searchParams.get('exp')),sig=u.searchParams.get('sig');
  if(!chat||!exp||exp<Date.now()/1000||sig!==await reportSignature(e.HOOK_SECRET,chat,exp))return new Response('Forbidden',{status:403});
  await ensure(e);
  const b=await sql(e,"SELECT * FROM books WHERE chat=?",chat).first();
  if(!b)return new Response('Not found',{status:404});
  const rs=await rows(e,"SELECT e.*,m.name,m.actor,m.team FROM entries e LEFT JOIN ledger_entry_meta m ON e.chat=m.chat AND e.msg=m.msg WHERE e.chat=? ORDER BY stamp DESC LIMIT 1001",chat);
  const escapeHtml=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const body=rs.slice(0,1000).map(r=>'<tr>'+[local(r.stamp),r.kind,dec(r.original)+r.currency,dec(r.rate),dec(r.fee,2)+'%',dec(r.net),r.name,r.actor,r.team,r.note,r.void?'已撤销':'有效'].map(x=>'<td>'+escapeHtml(x)+'</td>').join('')+'</tr>').join('');
 return new Response('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>记账助手 · 完整账单</title><style>body{font:15px system-ui;margin:24px;color:#23344d;background:#f5f7fa}pre{background:white;padding:18px;white-space:pre-wrap;border-radius:12px}section{overflow:auto}table{border-collapse:collapse;background:white;width:100%;white-space:nowrap}td,th{padding:10px;border-bottom:1px solid #e2e8f0;text-align:left}</style><h1>完整账单</h1><pre>'+escapeHtml(await bill(e,b,Date.now(),'全部账单'))+'</pre>'+(rs.length>1000?'最近1000笔明细；更多记录请分期导出。':'')+'<section><table><thead><tr>'+['时间','类型','原币','汇率','费率','净额','归属','操作人','团队','备注','状态'].map(x=>'<th>'+x+'</th>').join('')+'</tr></thead><tbody>'+body+'</tbody></table></section></html>',{headers:{'content-type':'text/html; charset=utf-8','cache-control':'no-store','referrer-policy':'no-referrer','x-content-type-options':'nosniff','content-security-policy':"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}});
}
async function livePrice(source){
  const urls = source === "huobi"
    ? ["https://api.huobi.pro/market/detail/merged?symbol=usdtcny"]
    : [
        "https://www.okx.com/api/v5/market/ticker?instId=USDT-CNY",
        "https://www.okx.com/api/v5/market/index-tickers?instId=USDT-CNY"
      ];
  for (const url of urls) {
    try {
      const r = await fetch(url, { signal: AbortSignal.timeout(3500) });
      if (!r.ok) continue;
      const j = await r.json();
      let v = null;
      if (source === "huobi") v = j.tick?.close;
      else v = j.data?.[0]?.last || j.data?.[0]?.idxPx;
      v = Number(v);
      if (Number.isFinite(v) && v > 0) return scaled(v.toFixed(6));
    } catch {}
  }
  return null;
}
function calculate(exp){if(!exp||exp.length>100||!/^[\d.()+*/\s-]+$/.test(exp))return null;const tokens=exp.match(/\d+(?:\.\d+)?|[()+*/-]/g)||[];if(tokens.join('')!==exp.replace(/\s/g,''))return null;let i=0;const atom=()=>{let t=tokens[i++];if(t==='('){let v=add();if(tokens[i++]!==')')throw Error();return v;}if(t==='-')return -atom();if(!/^\d+(?:\.\d+)?$/.test(t||''))throw Error();return Number(t);},mul=()=>{let v=atom();while(['*','/'].includes(tokens[i])){let op=tokens[i++],r=atom();v=op==='*'?v*r:v/r;}return v;},add=()=>{let v=mul();while(['+','-'].includes(tokens[i])){let op=tokens[i++],r=mul();v=op==='+'?v+r:v-r;}return v;};try{const v=add();return i===tokens.length&&Number.isFinite(v)?Number(v.toFixed(8)):null;}catch{return null;}}
const base=worker(handle, async (e) => ensure(e), "books");
export default {...base,fetch(req,e){if(req.method==='GET'&&new URL(req.url).pathname==='/report')return report(req,e);return base.fetch(req,e);}};
