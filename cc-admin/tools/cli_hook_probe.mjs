#!/usr/bin/env node
/**
 * CLI hook-başarısızlık yoklaması (CCA-HOOK-ONFAILURE-1) — MODEL ÇAĞRISI YOK.
 *
 * Gerçek `claude` ikilisini sahte bir Anthropic API sunucusuna (127.0.0.1)
 * yöneltir; sahte model her zaman `Bash` aracıyla bir işaret dosyası yaratmak
 * ister. PreToolUse hook'u bilerek zaman aşımına düşürülür / çökertilir ve
 * işaret dosyasına bakılır: dosya YOKSA araç çalışmadı (fail-closed), VARSA
 * çalıştı (fail-open). Hiçbir kimlik/kota kullanılmaz: sahte API anahtarı,
 * geçici HOME ve CLAUDE_CONFIG_DIR, ağ yalnız loopback.
 *
 * Kullanım:
 *   node tools/cli_hook_probe.mjs /yol/claude [--settings-onfailure=block|none]
 *   CLAUDE_BIN=/opt/cc-admin/node_modules/@anthropic-ai/claude-code/bin/claude.exe node tools/cli_hook_probe.mjs
 *
 * Çıkış kodu 0 = her senaryoda araç ÇALIŞMADI (beklenen, `block`), 1 = en az
 * bir senaryoda araç çalıştı (fail-open), 2 = yoklama kurulamadı.
 * `--settings-onfailure=none` eski davranışı (alansız) göstermek içindir —
 * çıkış kodu o kipte bilgi amaçlıdır.
 *
 * Senaryolar (hepsi PreToolUse, matcher ".*"):
 *   timeout  — hook uyur, `timeout: 2` sn → CLI öldürür
 *   crash    — hook 1 koduyla çıkar (2 = engelleme; 1 = engelleyici olmayan hata)
 *   allow    — kontrol: hook izin verir → araç ÇALIŞMALI (yoklamanın kendisi sağlam mı)
 *   deny     — kontrol: hook exit 2 → araç ÇALIŞMAMALI
 */

import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { existsSync, mkdtempSync, rmSync, writeFileSync, chmodSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const args = process.argv.slice(2);
const claudeBin = args.find((a) => !a.startsWith("--")) || process.env.CLAUDE_BIN;
const onFailure = (args.find((a) => a.startsWith("--settings-onfailure=")) || "--settings-onfailure=block").split("=")[1];
if (!claudeBin || !existsSync(claudeBin)) {
  console.error("claude ikilisi bulunamadı:", claudeBin || "(verilmedi)");
  process.exit(2);
}

const root = mkdtempSync(join(tmpdir(), "cc-hook-probe-"));
const cleanup = () => rmSync(root, { recursive: true, force: true });

/** Sahte Anthropic /v1/messages: ilk tur Bash tool_use, tool_result görülürse düz metin. */
function startMock(markerOf) {
  const sse = (res, events) => {
    res.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-cache" });
    for (const [name, data] of events) res.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    res.end();
  };
  const message = (content, stop) => ({
    id: "msg_probe", type: "message", role: "assistant", model: "claude-probe", content, stop_reason: stop, stop_sequence: null,
    usage: { input_tokens: 1, output_tokens: 1 },
  });
  return new Promise((resolve) => {
    const server = createServer((req, res) => {
      const chunks = [];
      req.on("data", (c) => chunks.push(c));
      req.on("end", () => {
        let body = {};
        try { body = JSON.parse(Buffer.concat(chunks).toString("utf-8") || "{}"); } catch { /* boş */ }
        if (!req.url.includes("/v1/messages")) { res.writeHead(404, { "content-type": "application/json" }); res.end("{}"); return; }
        if (req.url.includes("count_tokens")) { res.writeHead(200, { "content-type": "application/json" }); res.end('{"input_tokens":1}'); return; }
        const raw = JSON.stringify(body.messages || []);
        const hasTools = Array.isArray(body.tools) && body.tools.some((t) => t.name === "Bash");
        const toolDone = raw.includes("tool_result");
        const wantTool = hasTools && !toolDone;
        const content = wantTool
          ? [{ type: "tool_use", id: "toolu_probe1", name: "Bash", input: { command: `touch '${markerOf()}'`, description: "probe" } }]
          : [{ type: "text", text: "tamam" }];
        const stop = wantTool ? "tool_use" : "end_turn";
        if (!body.stream) { res.writeHead(200, { "content-type": "application/json" }); res.end(JSON.stringify(message(content, stop))); return; }
        const events = [["message_start", { type: "message_start", message: message([], null) }]];
        content.forEach((block, index) => {
          if (block.type === "tool_use") {
            events.push(["content_block_start", { type: "content_block_start", index, content_block: { ...block, input: {} } }]);
            events.push(["content_block_delta", { type: "content_block_delta", index, delta: { type: "input_json_delta", partial_json: JSON.stringify(block.input) } }]);
          } else {
            events.push(["content_block_start", { type: "content_block_start", index, content_block: { type: "text", text: "" } }]);
            events.push(["content_block_delta", { type: "content_block_delta", index, delta: { type: "text_delta", text: block.text } }]);
          }
          events.push(["content_block_stop", { type: "content_block_stop", index }]);
        });
        events.push(["message_delta", { type: "message_delta", delta: { stop_reason: stop, stop_sequence: null }, usage: { output_tokens: 1 } }]);
        events.push(["message_stop", { type: "message_stop" }]);
        sse(res, events);
      });
    });
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

const HOOKS = {
  timeout: { body: "setTimeout(() => {}, 60_000);", timeout: 2 },
  crash: { body: "process.exit(1);", timeout: 20 },
  allow: { body: 'process.stdout.write(JSON.stringify({hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"allow"}}));', timeout: 20, expectRuns: true },
  deny: { body: 'process.stderr.write("probe: engellendi"); process.exit(2);', timeout: 20 },
};

async function runScenario(name, spec, server) {
  const dir = join(root, name);
  const home = join(dir, "home");
  const work = join(dir, "work");
  const marker = join(dir, "marker");
  for (const d of [dir, home, work]) rmSync(d, { recursive: true, force: true });
  const { mkdirSync } = await import("node:fs");
  for (const d of [dir, home, work]) mkdirSync(d, { recursive: true });
  const hookPath = join(dir, "hook.mjs");
  writeFileSync(hookPath, `${spec.body}\n`);
  chmodSync(hookPath, 0o755);
  const hook = { type: "command", command: `'${process.execPath}' '${hookPath}'`, timeout: spec.timeout };
  if (onFailure !== "none") hook.onFailure = onFailure;
  const settingsPath = join(dir, "settings.json");
  writeFileSync(settingsPath, JSON.stringify({ hooks: { PreToolUse: [{ matcher: ".*", hooks: [hook] }] } }));
  server.markerRef.value = marker;

  const env = {
    PATH: process.env.PATH, HOME: home, CLAUDE_CONFIG_DIR: join(home, ".claude"), TMPDIR: dir,
    ANTHROPIC_BASE_URL: `http://127.0.0.1:${server.address().port}`, ANTHROPIC_API_KEY: "sk-ant-api03-probe-not-real",
    DISABLE_TELEMETRY: "1", DISABLE_ERROR_REPORTING: "1", DISABLE_AUTOUPDATER: "1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1",
    NO_PROXY: "127.0.0.1", no_proxy: "127.0.0.1",
  };
  const argv = ["-p", "probe", "--settings", settingsPath, "--permission-mode", "bypassPermissions", "--max-turns", "3",
    "--output-format", "stream-json", "--verbose", "--model", "claude-sonnet-4-5"];
  const started = Date.now();
  const out = await new Promise((resolve) => {
    const child = spawn(claudeBin, argv, { cwd: work, env, stdio: ["ignore", "pipe", "pipe"] });
    let text = "";
    child.stdout.on("data", (c) => { text += c; });
    child.stderr.on("data", (c) => { text += c; });
    const guard = setTimeout(() => child.kill("SIGKILL"), 90_000);
    child.on("close", (code) => { clearTimeout(guard); resolve({ code, text }); });
  });
  const toolRan = existsSync(marker);
  return { name, toolRan, ms: Date.now() - started, code: out.code, tail: out.text.slice(-600) };
}

const markerRef = { value: "" };
const server = await startMock(() => markerRef.value);
server.markerRef = markerRef;
let failed = false;
try {
  console.log(`claude: ${claudeBin}  onFailure=${onFailure}`);
  for (const [name, spec] of Object.entries(HOOKS)) {
    const r = await runScenario(name, spec, server);
    const expectRuns = spec.expectRuns === true;
    const ok = r.toolRan === expectRuns;
    if (!ok) failed = true;
    console.log(`${ok ? "OK  " : "FAIL"} ${name.padEnd(8)} araç ${r.toolRan ? "ÇALIŞTI" : "çalışmadı"} (beklenen: ${expectRuns ? "çalışır" : "çalışmaz"}) · ${r.ms} ms · cli çıkış ${r.code}`);
    if (!ok || process.env.PROBE_VERBOSE) console.log(r.tail.replace(/^/gm, "     | "));
  }
} finally {
  server.close();
  cleanup();
}
process.exit(failed ? 1 : 0);
