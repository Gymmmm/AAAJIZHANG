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
    "下发1000",
    "账单",
    "结账",
    "下发25",
    "账单",
  ].entries()) {
    let m = message(t, i + 1);
    assert.equal((await request(e, m)).status, 200);
    if (t === "+5000") await request(e, m);
  }
  assert.match(sent[8].text, /未下发 1425.00/);
  assert.match(sent.at(-1).text, /未下发 1400.00/);
});
test("group isolation and undo", async () => {
  let e = env();
  mock();
  await request(e, message("开始", 1));
  await request(e, message("+100", 2));
  await request(e, message("开始", 1, -6));
  await request(e, message("账单", 2, -6));
  assert.match(sent.at(-1).text, /0 笔/);
  await request(e, {
    ...message("撤销", 3),
    reply_to_message: message("+100", 2),
  });
  await request(e, message("账单", 4));
  assert.match(sent.at(-1).text, /0 笔/);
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
