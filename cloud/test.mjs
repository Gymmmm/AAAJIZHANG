import { env, mock, sent, message, request } from "./harness.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { parse } from "./worker.mjs";
test("currencies", () => {
  let b = { rate: 7200000, fee: 300 };
  assert.equal(parse("下发500", b).net, 500000000);
  assert.equal(parse("下发720r", b).net, 100000000);
  assert.equal(parse("+720", b).net, 97000000);
  assert.throws(() => parse("+720/0", b));
});
test("totals, repeated delivery, carry, same-second close", async () => {
  let e = env();
  mock();
  for (let [i, t] of [
    "开始",
    "设置汇率7.2",
    "设置费率3",
    "开启结转",
    "+11000",
    "+5000",
    "+2000",
    "下发1000U",
    "账单",
    "结账",
    "下发25U",
    "账单",
  ].entries()) {
    let m = message(t, i + 1);
    assert.equal((await request(e, m)).status, 200);
    if (t === "+5000") await request(e, m);
  }
  assert.match(sent[8].text, /未下发：10260 \| 1425U/);
  assert.match(sent.at(-1).text, /未下发：10080 \| 1400U/);
});
test("group isolation and undo", async () => {
  let e = env();
  mock();
  await request(e, message("开始", 1));
  await request(e, message("+100", 2));
  await request(e, message("开始", 1, -6));
  await request(e, message("账单", 2, -6));
  assert.match(sent.at(-1).text, /今日入款（0笔）/);
  await request(e, {
    ...message("撤销", 3),
    reply_to_message: message("+100", 2),
  });
  await request(e, message("账单", 4));
  assert.match(sent.at(-1).text, /今日入款（0笔）/);
});
test("deny member", async () => {
  let e = env();
  mock();
  await request(e, message("开始", 1));
  mock([], "member");
  await request(e, message("+100", 2));
  assert.match(sent.at(-1).text, /授权/);
});
test("dashboard activation verifies webhook once, refuses foreign destination", async () => {
  const { default: worker } = await import("./worker.mjs");
  const e = env();
  delete e.HOOK_SECRET;
  delete e.BOT_TOKEN;
  const flow = !!e.db
    .prepare("SELECT 1 FROM sqlite_master WHERE name='watch'")
    .get();
  const key = flow ? "FLOW_BOT_TOKEN" : "LEDGER_BOT_TOKEN";
  let calls = 0,
    url = "https://foreign.invalid",
    value;
  e[key] = "123456:" + "x".repeat(35);
  global.fetch = async (addr, opt) => {
    const method = addr.split("/").at(-1);
    if (method === "setWebhook") {
      calls++;
      value = JSON.parse(opt.body);
      url = value.url;
    }
    return Response.json({
      ok: true,
      result:
        method === "getMe"
          ? { id: 123456, is_bot: true, username: "TestBot" }
          : method === "getWebhookInfo"
            ? { url }
            : true,
    });
  };
  await assert.rejects(
    worker.scheduled({ scheduledTime: 1800000000000 }, e),
    /Existing webhook/,
  );
  assert.equal(calls, 0);
  url = "";
  await worker.scheduled({ scheduledTime: 1800000000000 }, e);
  await worker.scheduled({ scheduledTime: 1800000060000 }, e);
  assert.equal(calls, 1);
  assert.equal(value.drop_pending_updates, false);
  assert.equal(
    value.url,
    "https://gymmmm-" +
      (flow ? "flow" : "ledger") +
      ".gymmmmm913.workers.dev/telegram",
  );
  assert.equal(
    (await request(e, message("/help", 1), value.secret_token)).status,
    200,
  );
});
test("market example exact dual currency and historical rates",async()=>{
 const e=env();mock();
 for (const [i,t] of ["开始","设置汇率8.5","设置费率0","+95000 龙","下发11176U 此号不收款"].entries())assert.equal((await request(e,message(t,i+1))).status,200);
 assert.match(sent.at(-1).text,/应下发：95000 \| 11176.47U/);
 assert.match(sent.at(-1).text,/已下发：94996 \| 11176U/);
 assert.match(sent.at(-1).text,/未下发：4 \| 0.47U/);
 await request(e,message("设置汇率7.2",6));await request(e,message("+0",7));
 assert.match(sent.at(-1).text,/未下发：4 \| 0.47U/);
});
test("existing groups keep old payout semantics, records retained",async()=>{
 const e=env();mock();e.db.exec("INSERT INTO books(chat) VALUES(-5)");
 await request(e,message("下发100",1));
 assert.equal(e.db.prepare("SELECT currency FROM entries").get().currency,"U");
 await request(e,message("撤销下发",2));assert.equal(e.db.prepare("SELECT void FROM entries").get().void,1);
});
test("personal fee, reply subject and team",async()=>{
 const e=env();mock(); const person={id:40,first_name:"张三",username:"zhang"};
 await request(e,message("开始",1));
 const reply=(text,i)=>request(e,{...message(text,i),reply_to_message:{...message("hi",99),from:person}});
 await reply("设置他的汇率8.5",2);await reply("设置他的费率0",3);
 await request(e,message("创建团队甲",4));await reply("归档团队甲",5);
 await request(e,message("张三+850",6));
 assert.equal(e.db.prepare("SELECT net FROM entries").get().net,100000000);
 assert.equal(e.db.prepare("SELECT team FROM ledger_entry_meta").get().team,"甲");
 await request(e,message("P+100",7));
 assert.match(sent.at(-1).text,/寄存余额：100U/);
});
test("signed web report isolates groups and never renders markup",async()=>{
 const e=env();mock();
 await request(e,message("开始",1));await request(e,message("+100 <script>bad()</script>",2));await request(e,message("网页账单",3));
 const url=sent.at(-1).text.match(/https:\/\/\S+/)[0];
 const {default: worker}=await import("./worker.mjs");
 const response=await worker.fetch(new Request(url),e);assert.equal(response.status,200);assert.match(await response.text(),/&lt;script&gt;bad\(\)&lt;\/script&gt;/);
 assert.equal((await worker.fetch(new Request(url.replace("chat=-5","chat=-6")),e)).status,403);
});
test("market fee fraction and explicit payout units",()=>{
 const b={rate:8500000,fee:0,market:1};
 assert.equal(parse("+1000*0.12",b).fee,1200);
 assert.equal(parse("下发1000r",b).currency,"U");
 assert.equal(parse("下发1000",b).currency,"R");
});
test("Chinese start, deposit, payout and operator commands with whitespace",async()=>{
 const e=env();mock();
 const person={id:40,first_name:"张三",username:"zhang"};
 for(const [i,t] of [" 开始 "," +100 "," 下发100 "].entries())assert.equal((await request(e,message(t,i+1))).status,200);
 assert.equal(e.db.prepare("SELECT COUNT(*) n FROM entries").get().n,2);
 await request(e,{...message(" 添加操作人 ",4),reply_to_message:{...message("hi",99),from:person}});
 assert.equal(e.db.prepare("SELECT uid FROM staff").get().uid,40);
 await request(e,message("删除账单",5));await request(e,message("确认删除",6));
 assert.equal(e.db.prepare("SELECT COUNT(*) n FROM entries WHERE void=1").get().n,2);
});
test("z0 uses OKX fallback and caches successful response",async()=>{
 const e=env();mock();await request(e,message("开始",1));
 const original=global.fetch;let calls=0;
 global.fetch=async(url,opts)=>{
   if(url.includes("www.okx.com")){calls++;return Response.json(url.includes("index-tickers")?{data:[{idxPx:"7.25"}]}:{data:[]});}
   return original(url,opts);
 };
 await request(e,message("z0",2));assert.match(sent.at(-1).text,/欧易 USDT\/CNY：7.25/);
 await request(e,message("z0",3));assert.equal(calls,2);
});
