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
