import { zipSync, strToU8 } from "fflate";
export function sql(e, q, ...args) {
  let s = e.DB.prepare(q);
  return args.length ? s.bind(...args) : s;
}
export async function rows(e, q, ...args) {
  return (await sql(e, q, ...args).all()).results;
}
export async function telegram(e, method, body) {
  const form = body instanceof FormData;
  const r = await fetch(
    "https://api.telegram.org/bot" + e.BOT_TOKEN + "/" + method,
    {
      method: "POST",
      headers: form ? {} : { "Content-Type": "application/json" },
      body: form ? body : JSON.stringify(body),
      signal: AbortSignal.timeout(9000),
    },
  );
  const data = await r.json();
  if (!data.ok) throw Error("Telegram " + method + " " + r.status);
  return data.result;
}
export const send = (e, chat_id, text, keys) =>
  telegram(e, "sendMessage", {
    chat_id,
    text,
    link_preview_options: { is_disabled: true },
    reply_markup: keys ? { inline_keyboard: keys } : undefined,
  });
export const button = (text, callback_data) => ({ text, callback_data });
export async function admin(e, m) {
  if (m.chat.type === "private") return true;
  if (!m.from || m.from.is_bot) return false;
  const member = await telegram(e, "getChatMember", {
    chat_id: m.chat.id,
    user_id: m.from.id,
  });
  return ["administrator", "creator"].includes(member.status);
}
export const local = (t) =>
  new Date(t + 7 * 3600000).toISOString().replace("T", " ").slice(0, 19);
export const midnight = (t) =>
  Math.floor((t + 25200000) / 86400000) * 86400000 - 25200000;
export function excel(data) {
  const esc = (v) =>
    String(v ?? "")
      .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f]/g, "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  const ns = "http://schemas.openxmlformats.org/";
  const rel = ns + "officeDocument/2006/relationships";
  const sheet = ns + "spreadsheetml/2006/main";
  const link = (type, target) =>
    strToU8(
      '<Relationships xmlns="' +
        ns +
        'package/2006/relationships"><Relationship Id="r1" Type="' +
        rel +
        "/" +
        type +
        '" Target="' +
        target +
        '"/></Relationships>',
    );
  return zipSync(
    {
      "[Content_Types].xml": strToU8(
        '<Types xmlns="' +
          ns +
          'package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
      ),
      "_rels/.rels": link("officeDocument", "xl/workbook.xml"),
      "xl/workbook.xml": strToU8(
        '<workbook xmlns="' +
          sheet +
          '" xmlns:r="' +
          rel +
          '"><sheets><sheet name="明细" sheetId="1" r:id="r1"/></sheets></workbook>',
      ),
      "xl/_rels/workbook.xml.rels": link("worksheet", "worksheets/sheet1.xml"),
      "xl/worksheets/sheet1.xml": strToU8(
        '<worksheet xmlns="' +
          sheet +
          '"><cols><col min="1" max="12" width="24" customWidth="1"/></cols><sheetData>' +
          data
            .map(
              (row) =>
                "<row>" +
                row
                  .map((v) =>
                    typeof v === "number"
                      ? "<c><v>" + v + "</v></c>"
                      : '<c t="inlineStr"><is><t>' + esc(v) + "</t></is></c>",
                  )
                  .join("") +
                "</row>",
            )
            .join("") +
          "</sheetData></worksheet>",
      ),
    },
    { level: 0 },
  );
}
export async function file(e, id, name, bytes, caption = "") {
  let body = new FormData();
  body.set("chat_id", String(id));
  body.set("caption", caption);
  body.set("document", new Blob([bytes]), name);
  return telegram(e, "sendDocument", body);
}
export function worker(handle, cron, table) {
  return {
    async fetch(req, e) {
      const path = new URL(req.url).pathname;
      if (req.method === "GET" && path === "/health") {
        await sql(e, "SELECT 1 FROM " + table + " LIMIT 1").first();
        return new Response(
          e.BOT_TOKEN && e.HOOK_SECRET ? "ok" : "unconfigured",
          { status: e.BOT_TOKEN && e.HOOK_SECRET ? 200 : 503 },
        );
      }
      if (
        path != "/telegram" ||
        req.method !== "POST" ||
        !e.HOOK_SECRET ||
        req.headers.get("X-Telegram-Bot-Api-Secret-Token") !== e.HOOK_SECRET
      )
        return new Response("Forbidden", { status: 403 });
      const u = await req.json(),
        cb = u.callback_query;
      const m = cb?.message
        ? { ...cb.message, from: cb.from, text: cb.data }
        : u.message;
      if (
        !m?.text ||
        !m.from ||
        m.from.is_bot ||
        !["private", "group", "supergroup"].includes(m.chat.type)
      )
        return new Response("ignored");
      if (cb)
        await telegram(e, "answerCallbackQuery", {
          callback_query_id: cb.id,
        }).catch(() => {});
      try {
        await handle(e, m, u.update_id);
        return new Response("ok");
      } catch {
        console.error("Update failed", u.update_id);
        return new Response("retry", { status: 503 });
      }
    },
    async scheduled(event, e) {
      await cron(e, event.scheduledTime);
    },
  };
}
