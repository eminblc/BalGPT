/**
 * Kabuk komutu normalleştirme — kalıp eşleştiricinin TEK girdi hazırlayıcısı (SRP).
 *
 * `LockoutMatcher` ham komut dizesiyle çalışsaydı, kilitlenme kalıpları
 * önemsiz yazım farklarıyla atlatılabilirdi:
 *
 *   sudo systemctl stop cloudflared
 *   echo ok && systemctl  stop   cloudflared
 *   bash -c "systemctl stop cloudflared"
 *   echo $(systemctl stop cloudflared)
 *   SYSTEMD_LOG_LEVEL=debug sudo -n systemctl stop 'cloudflared'
 *
 * Beşi de aynı eylemdir. Bu modülün tek işi, hepsini eşleştiricinin
 * göreceği ortak biçime indirgemektir: tırnak durumunu bilen bir ayırıcı ile
 * segmentlere böl, satır devamlarını/çoklu boşluğu topla, `sudo`/`env`/`nohup`
 * gibi ÖN EKLERİ soy, komut ikamesi (`$( )`, backtick) ve `sh -c` yüklerine
 * özyinele.
 *
 * **Kural: burada karar verilmez.** Bu modül hiçbir şeyi yasaklamaz, tehlikeli
 * bulmaz, tier atamaz — yalnızca metni sadeleştirir. Karar `patterns.mjs`'te.
 *
 * Bilinen sınır: bu bir kabuk yorumlayıcısı değildir. Değişken genişletmesi
 * (`$UNIT`), `eval` ile kurulan dizeler ve base64 ile kodlanmış yükler
 * çözülmez — çözülemez de (durma problemi). Kalıp eşleştirme bu yüzden tek
 * savunma katmanı değildir; ikinci katman `cc_admin`'in kendi CLAUDE.md'sindeki
 * "kendi ayağına sıkma" talimatı, üçüncüsü de watchdog'un geri getirmesidir.
 */

/** Özyineleme derinliği tavanı — `bash -c "bash -c \"...\""` zincirleri için. */
const MAX_DEPTH = 4;

/**
 * Komuttan soyulan ön ekler. Soyulmalarının gerekçesi: hiçbiri EYLEMİ
 * değiştirmez, yalnızca onu sarmalar. `sudo` özellikle önemli — kalıpların
 * `sudo` varyantını ayrıca yazmak zorunda kalması, birinin unutulması demekti.
 */
const PREFIX_COMMANDS = new Set([
  "sudo", "doas", "nohup", "command", "builtin", "exec", "time", "nice",
  "ionice", "setsid", "stdbuf", "env", "eatmydata", "unbuffer",
]);

/** Ön ek komutlarının argüman ALAN bayrakları (değeri de atlanmalı). */
const PREFIX_FLAGS_WITH_VALUE = new Set([
  "-u", "--user", "-g", "--group", "-n", "--adjustment", "-c", "--chdir",
  "-C", "-i", "--ionice-class", "-o", "-e", "-O",
]);

/** `timeout 30s cmd` gibi "ilk argümanı süre" olan sarmalayıcılar. */
const PREFIX_COMMANDS_WITH_ARG = new Set(["timeout"]);

/** `sh -c "<yük>"` biçiminde yükü ayrı bir komut olarak çalıştıran kabuklar. */
const SHELL_COMMANDS = new Set(["sh", "bash", "zsh", "dash", "ksh", "busybox"]);

export class CommandNormalizer {
  /**
   * Ham komut dizesini normalleştirilmiş segmentlere böler.
   *
   * @param {string} raw  Bash tool'una gelen `command` alanı.
   * @returns {string[]}  Her biri tek bir komut çağrısı olan normalleştirilmiş dizeler.
   */
  segments(raw, depth = 0) {
    if (typeof raw !== "string" || !raw.trim() || depth > MAX_DEPTH) return [];

    const out = [];
    for (const piece of this.#split(raw)) {
      const collapsed = this.#collapse(piece);
      if (!collapsed) continue;

      const stripped = this.#stripPrefixes(collapsed);
      if (stripped) out.push(stripped);

      // Komut ikamesi: `$(systemctl stop x)` / `` `systemctl stop x` ``
      for (const inner of this.#substitutions(piece)) {
        out.push(...this.segments(inner, depth + 1));
      }

      // `bash -c "…"` yükü ayrı bir komuttur. DİKKAT: `collapsed` (tırnakları
      // duran hâl) üzerinden çıkarılır — `stripped` tırnaksızdır ve yük orada
      // sözcüklere dağılmış olur (`bash -c systemctl stop x` → yük "systemctl").
      const payload = this.#shellPayload(collapsed);
      if (payload) out.push(...this.segments(payload, depth + 1));
    }
    return out;
  }

  /**
   * Segmenti kabuk sözcüklerine ayırır (tırnaklar soyulur).
   *
   * `systemctl stop 'cc-admin.service'` → ["systemctl", "stop", "cc-admin.service"]
   */
  words(segment) {
    const out = [];
    let current = "";
    let started = false;
    let quote = null;

    for (let i = 0; i < segment.length; i++) {
      const ch = segment[i];

      if (quote) {
        if (ch === "\\" && quote === '"' && i + 1 < segment.length) {
          current += segment[++i];
          continue;
        }
        if (ch === quote) { quote = null; continue; }
        current += ch;
        continue;
      }

      if (ch === "'" || ch === '"') { quote = ch; started = true; continue; }
      if (ch === "\\" && i + 1 < segment.length) { current += segment[++i]; started = true; continue; }
      if (/\s/.test(ch)) {
        if (started || current) { out.push(current); current = ""; started = false; }
        continue;
      }
      current += ch;
      started = true;
    }
    if (started || current) out.push(current);
    return out;
  }

  /** Tek bir sözcüğün tırnaklarını soyar (yol kuralları için). */
  unquote(word) {
    const w = String(word ?? "").trim();
    if (w.length >= 2 && ((w[0] === "'" && w.at(-1) === "'") || (w[0] === '"' && w.at(-1) === '"'))) {
      return w.slice(1, -1);
    }
    return w;
  }

  // ── iç yardımcılar ──────────────────────────────────────────────────────

  /**
   * Tırnak/parantez durumunu izleyerek `;`, `&&`, `||`, `|`, `&`, satır sonu
   * ayırıcılarından böler.
   *
   * `2>&1` tuzağı: tek `&`, kendisinden önceki boşluk-olmayan karakter `>` ise
   * ayırıcı DEĞİLDİR (yönlendirme parçası).
   */
  #split(raw) {
    const parts = [];
    let current = "";
    let quote = null;
    let parenDepth = 0;

    const flush = () => { if (current.trim()) parts.push(current); current = ""; };

    for (let i = 0; i < raw.length; i++) {
      const ch = raw[i];
      const next = raw[i + 1];

      if (quote) {
        current += ch;
        if (ch === "\\" && quote === '"' && next !== undefined) { current += raw[++i]; continue; }
        if (ch === quote) quote = null;
        continue;
      }

      if (ch === "\\" && next !== undefined) { current += ch + raw[++i]; continue; }
      if (ch === "'" || ch === '"') { quote = ch; current += ch; continue; }

      // `$(` … `)` içi bölünmez; içerik #substitutions tarafından ayrıca işlenir.
      if (ch === "$" && next === "(") { parenDepth++; current += "$("; i++; continue; }
      if (ch === ")" && parenDepth > 0) { parenDepth--; current += ch; continue; }
      if (parenDepth > 0) { current += ch; continue; }

      if (ch === "\n" || ch === ";") { flush(); continue; }
      if (ch === "&" && next === "&") { flush(); i++; continue; }
      if (ch === "|" && next === "|") { flush(); i++; continue; }
      if (ch === "|") { flush(); continue; }
      if (ch === "&") {
        const prev = current.trimEnd().at(-1);
        if (prev === ">") { current += ch; continue; }   // 2>&1
        flush();
        continue;
      }
      current += ch;
    }
    flush();
    return parts;
  }

  /** Satır devamlarını ve çoklu boşluğu tek boşluğa indirger. */
  #collapse(piece) {
    return piece.replace(/\\\r?\n/g, " ").replace(/\s+/g, " ").trim();
  }

  /** `sudo -n env FOO=1 timeout 30 systemctl …` → `systemctl …` */
  #stripPrefixes(segment) {
    let words = this.words(segment);
    let guard = 0;

    while (words.length && guard++ < 12) {
      const head = words[0];

      // Ortam ataması: FOO=bar
      if (/^[A-Za-z_][A-Za-z0-9_]*=/.test(head)) { words = words.slice(1); continue; }

      if (!PREFIX_COMMANDS.has(head) && !PREFIX_COMMANDS_WITH_ARG.has(head)) break;

      // `sh -c "…"` bir ön ek DEĞİL — yükü #shellPayload ayrı ele alır.
      if (SHELL_COMMANDS.has(head)) break;

      let i = 1;
      if (PREFIX_COMMANDS_WITH_ARG.has(head) && words[i] && !words[i].startsWith("-")) i++;
      while (i < words.length && words[i].startsWith("-")) {
        const flag = words[i];
        i++;
        if (PREFIX_FLAGS_WITH_VALUE.has(flag) && i < words.length) i++;
        if (flag === "--") break;
      }
      // `env` argümansız da gelebilir: `env FOO=1 cmd`
      if (i >= words.length) return words.join(" ");
      words = words.slice(i);
    }

    return words.join(" ");
  }

  /** `$( … )` ve backtick içeriklerini çıkarır. */
  #substitutions(piece) {
    const found = [];

    for (let i = 0; i < piece.length - 1; i++) {
      if (piece[i] !== "$" || piece[i + 1] !== "(") continue;
      let depth = 1;
      let j = i + 2;
      let inner = "";
      while (j < piece.length && depth > 0) {
        if (piece[j] === "(") depth++;
        else if (piece[j] === ")") { depth--; if (depth === 0) break; }
        inner += piece[j];
        j++;
      }
      if (inner.trim()) found.push(inner);
      i = j;
    }

    const backticks = piece.split("`");
    for (let k = 1; k < backticks.length; k += 2) {
      if (backticks[k].trim()) found.push(backticks[k]);
    }

    return found;
  }

  /**
   * `bash -c "<yük>"` → yük; değilse null.
   *
   * Tırnaklarını KORUYAN bir bölme kullanır: yük tek bir sözcüktür ve
   * içindeki boşluklar tırnakla korunur — normal `words()` ile bölünseydi
   * `bash -c "systemctl stop x"` yükü yalnızca "systemctl" olurdu.
   * `sudo bash -lc '…'` gibi ön ekli biçimler için kabuk komutu segmentin
   * başında değil, herhangi bir yerinde aranır.
   */
  #shellPayload(segment) {
    const raw = this.#rawWords(segment);
    const shellIdx = raw.findIndex((w) => SHELL_COMMANDS.has(w.split("/").pop()));
    if (shellIdx === -1) return null;
    for (let i = shellIdx + 1; i < raw.length; i++) {
      if (["-c", "-lc", "-cl", "-ic"].includes(raw[i]) && raw[i + 1]) return this.unquote(raw[i + 1]);
    }
    return null;
  }

  /** Boşluktan böler ama tırnakları SİLMEZ (yük çıkarımı için). */
  #rawWords(segment) {
    const out = [];
    let current = "";
    let quote = null;
    for (let i = 0; i < segment.length; i++) {
      const ch = segment[i];
      if (quote) {
        current += ch;
        if (ch === "\\" && quote === '"' && segment[i + 1] !== undefined) { current += segment[++i]; continue; }
        if (ch === quote) quote = null;
        continue;
      }
      if (ch === "'" || ch === '"') { quote = ch; current += ch; continue; }
      if (/\s/.test(ch)) { if (current) { out.push(current); current = ""; } continue; }
      current += ch;
    }
    if (current) out.push(current);
    return out;
  }
}

export const DEFAULT_NORMALIZER = new CommandNormalizer();
