#!/usr/bin/env node
/**
 * Break-glass kodu üretici.
 *
 * Kullanım:
 *   node bin/cc-admin-break-glass.mjs             → yeni kod + hash üret
 *   node bin/cc-admin-break-glass.mjs --check     → stdin'den okunan kodu hash'e karşı doğrula
 *
 * Kod EKRANA BİR KEZ basılır ve hiçbir yere yazılmaz — parola yöneticisine
 * kaydet. Kaybedersen yeni kod üretip hash'i değiştirmen gerekir; kodu geri
 * getirmenin yolu yoktur (hash tek yönlüdür, kasıtlı).
 */

import { readFileSync } from "node:fs";
import { generateBreakGlass, BreakGlassVerifier } from "../src/gate/break_glass.mjs";

const args = process.argv.slice(2);

if (args.includes("--check")) {
  const hash = process.env.CC_ADMIN_BREAK_GLASS_HASH || "";
  if (!hash) {
    console.error("CC_ADMIN_BREAK_GLASS_HASH tanımlı değil — doğrulanacak hash yok.");
    process.exit(2);
  }
  const verifier = new BreakGlassVerifier({ hash });
  if (verifier.configError) {
    console.error(verifier.configError);
    process.exit(2);
  }
  const code = readStdin().trim();
  const ok = verifier.verify(code);
  console.log(ok ? "EŞLEŞTİ" : "eşleşmedi");
  process.exit(ok ? 0 : 1);
}

const { code, hash } = generateBreakGlass();

console.log(`
══════════════════════════════════════════════════════════════════════
  cc_admin BREAK-GLASS KODU — BİR KEZ GÖSTERİLİR
══════════════════════════════════════════════════════════════════════

1) Bu kodu PAROLA YÖNETİCİNE kaydet (başka hiçbir yere yazma):

     ${code}

2) Bu satırı /etc/cc-admin.env dosyasına ekle (kodun KENDİSİNİ DEĞİL):

     CC_ADMIN_BREAK_GLASS_HASH='${hash}'

3) Servisi yeniden başlat.

Kullanım (Telegram çöktüğünde, kapıyı açmak için):

     POST /gate/open  {"break_glass":"<kod>"}

Not: bu kod YALNIZCA kapıyı açar. Komut çalıştırma yetkisi vermez ve HARD
(panik) kilidini AÇMAZ. Her kullanımı denetim izine ve Telegram'a düşer.
══════════════════════════════════════════════════════════════════════
`);

function readStdin() {
  try {
    return readFileSync(0, "utf-8");   // fd 0 = stdin
  } catch {
    return "";
  }
}
