import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.mjs";
import { excel } from "./shared.mjs";
import { unzipSync } from "fflate";
export const sent = [];
export let chain = [];
export function mock(txs = [], role = "administrator", fail = false) {
  chain = txs;
  sent.length = 0;
  global.fetch = async (url, opts) => {
    if (url.includes("trongrid.io"))
      return Response.json({
        data: url.includes("/transactions/") ? chain : [{ trc20: [] }],
      });
    if (url.endsWith("getChatMember"))
      return Response.json({ ok: true, result: { status: role } });
    sent.push(JSON.parse(opts.body));
    return Response.json({ ok: !fail, result: {} });
  };
}
export function env() {
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync("schema.sql", "utf8"));
  function statement(s, args = []) {
    return {
      bind: (...params) => statement(s, params),
      first: async () => s.get(...args),
      all: async () => ({ results: s.all(...args) }),
      run: async () => ({ meta: s.run(...args) }),
    };
  }
  return {
    BOT_TOKEN: "test",
    HOOK_SECRET: "key",
    db,
    DB: {
      prepare: (q) => statement(db.prepare(q)),
      batch: async (list) => {
        db.exec("BEGIN");
        try {
          for (let x of list) await x.run();
          db.exec("COMMIT");
        } catch (err) {
          db.exec("ROLLBACK");
          throw err;
        }
      },
    },
  };
}
export function message(text, i, chat = -5) {
  return {
    text,
    chat: { id: chat, type: "group" },
    date: 1800000000,
    message_id: i,
    from: { id: 30 },
  };
}
export function request(e, m, key = "key") {
  return worker.fetch(
    new Request("https://test/telegram", {
      method: "POST",
      headers: { "X-Telegram-Bot-Api-Secret-Token": key },
      body: JSON.stringify({ message: m, update_id: m.message_id }),
    }),
    e,
  );
}
test("reject invalid webhook", async () =>
  assert.equal(
    (await request(env(), message("/start", 1), "wrong")).status,
    403,
  ));
test("Excel strings cannot invoke formulas", () =>
  assert.match(
    new TextDecoder().decode(
      unzipSync(excel([["=123&"]]))["xl/worksheets/sheet1.xml"],
    ),
    /inlineStr.*=123&amp;/,
  ));
