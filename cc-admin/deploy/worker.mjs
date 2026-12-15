// Yalnız ayrı, yetkisiz ccadvisor hesabında. Bağımlılıklar Node standart kitaplığından.
// Codex sürümü ve hesap cc_admin ve ana Bridge'den bağımsızdır.
import { execFile } from "node:child_process";
import { statfsSync } from "node:fs";
import { freemem, totalmem, uptime, userInfo } from "node:os";
import { Socket } from "node:net";
import { pathToFileURL } from "node:url";

const BIN = "/opt/cc-advisor/bin/codex";
const HOME = "/var/lib/ccadvisor";
const args = ["exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
  "--skip-git-repo-check", "--sandbox", "read-only", "-m", "gpt-6-luna",
  "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
  "--disable", "shell_tool", "--disable", "unified_exec", "--disable", "apps",
  "--disable", "hooks", "--disable", "multi_agent", "--disable", "code_mode_host", "-"];

const models = new Map([
  ["codex", { file: BIN, args, parse: answerFrom }],
  ["claude", {
    file: "/opt/cc-advisor/bin/claude",
    args: ["-p", "--output-format", "json", "--tools", "", "--strict-mcp-config",
      "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
      "--no-session-persistence", "--max-turns", "1", "--permission-mode", "dontAsk"],
    parse(output) {
      const result = JSON.parse(output);
      if (result.type !== "result" || result.subtype !== "success" || result.is_error !== false ||
          typeof result.result !== "string") throw new Error("invalid");
      return result.result;
    },
  }],
]);

function proposal(output) {
  const value = JSON.parse(output);
  if (!value || Object.keys(value).length !== 2 || typeof value.answer !== "string" ||
      !value.answer.trim() || !["none", "restart-bridge", "restart-backend"].includes(value.action)) {
    throw new Error("invalid proposal");
  }
  return { answer: value.answer, action: value.action };
}

function snapshot() {
  const disk = statfsSync("/");
  return {
    uptimeMinutes: Math.floor(uptime() / 60),
    freeMemoryPercent: Math.round(100 * freemem() / totalmem()),
    availableDiskPercent: Math.round(100 * disk.bavail / disk.blocks),
  };
}

// Bridge'in Codex olay sözleşmesinin dar alt kümesi. Araç olayı veya
// tamamlanmamış tur yanıt olarak kabul edilmez. Ham hataları kanala taşıma.
export function answerFrom(output) {
  let answer = "";
  let complete = false;
  for (const line of output.trim().split("\n")) {
    const event = JSON.parse(line);
    if (complete) throw new Error("trailing");
    if (["thread.started", "turn.started"].includes(event.type)) continue;
    if (event.type === "turn.completed") { complete = true; continue; }
    if (!["item.started", "item.completed"].includes(event.type) ||
        !["agent_message", "reasoning"].includes(event.item?.type)) throw new Error("unexpected");
    if (event.type === "item.completed" && event.item.type === "agent_message") answer = event.item.text;
  }
  if (!complete || typeof answer !== "string" || !answer.trim()) throw new Error("incomplete");
  return answer;
}

export function serve(socket, execute = execFile) {
  let input = "";
  let running = false;
  const controller = new AbortController();
  socket.setEncoding("utf8");
  socket.on("error", () => socket.destroy());
  socket.once("close", () => controller.abort());
  socket.on("data", part => {
    input += part;
    if (running || Buffer.byteLength(input) > 65536) return socket.destroy();
    if (!input.includes("\n")) return;
    running = true;
    try {
      const { message, engine, services } = JSON.parse(input);
      const managed = engine !== undefined;
      const model = models.get(managed ? engine : "codex");
      if (!model) throw new Error("engine");
      if (typeof message !== "string" || !message.trim()) throw new Error("empty");
      const request = ["Sunucu danışmanısın. Yalnız Türkçe açıklama ve öneri ver.",
        "Araç kullanma. İşlem yaptığını iddia etme. Sır isteme.",
        "Anlık sistem özeti: " + JSON.stringify(snapshot()),
        managed ? "Servisler: " + JSON.stringify(services) +
          '\nYalnız JSON ver: {"answer":"Türkçe yorum","action":"none"}. ' +
          "Sadece açık bir yeniden başlatma talebi varsa action olarak restart-bridge (Bridge) veya " +
          "restart-backend (ana servis) önerebilirsin. Teşhiste, belirsizlikte ve diğer tüm taleplerde none seç." : "",
        message].join("\n");
      const child = execute(model.file, model.args, {
        cwd: "/", signal: controller.signal, timeout: 110000, maxBuffer: 1048576,
        env: { HOME, CODEX_HOME: HOME + "/.codex", PATH: "/usr/bin:/bin", LANG: "C.UTF-8" },
      }, (error, stdout) => {
        if (socket.destroyed) return;
        try {
          if (error) throw error;
          const answer = model.parse(stdout);
          socket.end(JSON.stringify(managed ? proposal(answer) : { answer }) + "\n");
        } catch { socket.destroy(); }
      });
      child.stdin.on("error", () => socket.destroy());
      child.stdin.end(request);
    } catch { socket.destroy(); }
  });
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const user = userInfo();
  if (user.uid === 0 || user.gid === 0 || user.username !== "ccadvisor" ||
      process.getgroups().some(group => group !== user.gid)) process.exit(77);
  serve(new Socket({ fd: 0, readable: true, writable: true }));
}
