import { execFileSync } from "node:child_process";
import { readFileSync, writeFileSync, rmSync, mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomBytes } from "node:crypto";
const { BOT_TOKEN, TRONGRID_API_KEY, EXPECTED_BOT } = process.env;
if (!BOT_TOKEN || !EXPECTED_BOT)
  throw Error("Missing bot credential or expected bot username");
async function tg(method, body = {}) {
  const r = await fetch(
    "https://api.telegram.org/bot" + BOT_TOKEN + "/" + method,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    },
  ).catch(() => null);
  if (!r?.ok) throw Error("Telegram failed: " + method);
  let result = await r.json();
  if (!result.ok) throw Error(method);
  return result.result;
}
const bot = await tg("getMe");
if (bot.username.toLowerCase() !== EXPECTED_BOT.replace(/^@/, "").toLowerCase())
  throw Error("Unexpected bot");
const cfg = JSON.parse(readFileSync("wrangler.json", "utf8")),
  db = cfg.d1_databases[0];
const run = (...args) =>
  execFileSync("wrangler", args, {
    encoding: "utf8",
    env: {
      ...process.env,
      BOT_TOKEN: "",
      TRONGRID_API_KEY: "",
      WRANGLER_SEND_METRICS: "false",
      CI: "true",
    },
  });
const find = () =>
  JSON.parse(run("d1", "list", "--json")).find(
    (x) => x.name === db.database_name,
  );
if (!find()) run("d1", "create", db.database_name, "--no-update-config");
db.database_id = find()?.uuid;
if (!db.database_id) throw Error("D1 binding missing");
const dir = mkdtempSync(join(tmpdir(), "bot-")),
  secrets = join(dir, "secrets.json"),
  config = "wrangler.live.json";
const secret = randomBytes(32).toString("hex");
try {
  writeFileSync(config, JSON.stringify(cfg));
  writeFileSync(
    secrets,
    JSON.stringify({ BOT_TOKEN, HOOK_SECRET: secret, TRONGRID_API_KEY }),
    { mode: 0o600 },
  );
  run(
    "d1",
    "execute",
    "DB",
    "--config",
    config,
    "--remote",
    "--file",
    "schema.sql",
    "--yes",
  );
  let log = run("deploy", "--config", config, "--secrets-file", secrets);
  let url = log.match(/https:\/\/[\w.-]+\.workers\.dev/)?.[0];
  if (!url || !new URL(url).hostname.startsWith(cfg.name + "."))
    throw Error("Deployment URL missing");
  let ready = false;
  for (let n = 0; n < 12; n++) {
    let r = await fetch(url + "/health").catch(() => null);
    if (r?.ok && (await r.text()) === "ok") {
      ready = true;
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
  if (!ready) throw Error("Worker health check failed");
  const hook = url + "/telegram";
  await tg("setWebhook", {
    url: hook,
    secret_token: secret,
    allowed_updates: ["message", "callback_query"],
    max_connections: 1,
    drop_pending_updates: false,
  });
  if ((await tg("getWebhookInfo")).url !== hook)
    throw Error("Webhook verification failed");
  const flow = cfg.name.endsWith("flow");
  await tg("setMyCommands", {
    commands: flow
      ? [
          { command: "start", description: "流水通知" },
          { command: "myaddress", description: "我的地址" },
          { command: "bind", description: "绑定地址" },
        ]
      : [
          { command: "start", description: "开始记账" },
          { command: "help", description: "操作说明" },
        ],
  });
  console.log(
    bot.username,
    url,
    "webhook verified",
    bot.can_read_all_group_messages
      ? ""
      : "check bot admin rights for group text",
  );
} finally {
  rmSync(dir, { recursive: true, force: true });
  rmSync(config, { force: true });
}
