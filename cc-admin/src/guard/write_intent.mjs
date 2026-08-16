/**
 * Yazma niyeti çözümleyicisi — "bu çağrı korunan yola YAZIYOR mu?" (SRP).
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN VAR
 * ══════════════════════════════════════════════════════════════════════
 * Yol (`type: "path"`) kuralları, kilitlenmeyi bir dosyaya YAZMAK/onu SİLMEK
 * üretir diye vardır. Okumak hiçbir şeyi kilitlemez. Eski sürüm kararı komutun
 * ADINA bakarak veriyordu (`MUTATING_COMMANDS` kümesi) ve bu, gerçek bir
 * kabul testinde yanlış-pozitif üretti:
 *
 *   grep -n '…' /opt/cc-admin/bin/acceptance_test.sh    → FREE   ✓
 *   sed -n '150,200p' /opt/cc-admin/bin/acceptance_test.sh → BLOCK ✗ (ikisi de OKUMA)
 *
 * `sed` listedeydi çünkü `sed -i` bir yazma aracıdır; oysa `-i` olmadan `sed`
 * `cat`ten farksızdır. Aşırı-kısıtlama güvenli yön gibi görünür ama bu kanalda
 * bedeli gerçektir: onarım kanalının ilk yaptığı iş kendi kodunu/kurallarını
 * OKUYUP teşhis koymaktır. Bunu engellemek, kanalı ihtiyaç anında kör bırakır.
 *
 * Bu modülün tek işi: normalleştirilmiş bir komutun sözcüklerinden YAZMA
 * HEDEFİ olan argümanları çıkarmak. Hangi yolun korunduğuna karar vermek
 * `patterns.mjs`'in (PathRule) işidir — burada yol listesi yoktur, kademe
 * yoktur, yasak yoktur.
 *
 * ══════════════════════════════════════════════════════════════════════
 * KARAR: KOMUT ADI DEĞİL, YAZMA NİYETİ
 * ══════════════════════════════════════════════════════════════════════
 *   rm/chmod/tee/truncate…  → her konumsal argüman hedeftir
 *   cp/install/rsync/ln     → yalnız HEDEF (son konumsal ya da `-t DIZIN`);
 *                             kaynak okunur, yazılmaz  (`cp korunan /tmp/yedek` serbest)
 *   mv                      → hem kaynak hem hedef (kaynak yok olur)
 *   sed                     → yalnız `-i` / `--in-place` varsa
 *   awk                     → yalnız program metninde `> dosya` yönlendirmesi varsa
 *   dd                      → yalnız `of=` değeri
 *   cat/grep/head/tail/…    → hiçbir zaman (registry'de yoklar)
 *
 * ══════════════════════════════════════════════════════════════════════
 * OCP — yeni komut nasıl eklenir
 * ══════════════════════════════════════════════════════════════════════
 * Var olan sınıflar DEĞİŞTİRİLMEZ: uygun çözücü sınıfından bir örnek + `WRITE_COMMANDS`
 * registry satırı yeter. Yeni bir NİYET BİÇİMİ (ör. "yalnız `--output` değeri")
 * gerekiyorsa yeni bir sınıf yazılır; sözleşme tek metottur: `resolve(args) → string[]`.
 *
 * Bilinen sınır: burada da kabuk yorumlanmaz. `sed -i` yerine `$EDITOR` ile
 * kurulan dolaylı yazmalar, `python -c "open(…, 'w')"` gibi çağrılar
 * görülmez — normalize.mjs'in başındaki aynı gerekçe geçerlidir (kalıp
 * eşleştirme tek savunma katmanı değildir).
 */

/** Bayrak mı? (`-` tek başına stdin'dir, bayrak değil.) */
function isFlag(word) {
  return word.length > 1 && word.startsWith("-");
}

/**
 * Konumsal argümanlar — bayraklar ve (biliniyorsa) DEĞER ALAN bayrakların
 * değerleri elenir. `--` sonrası her şey konumsaldır.
 */
function positionals(args, valueFlags = EMPTY_SET) {
  const out = [];
  let literal = false;

  for (let i = 0; i < args.length; i++) {
    const word = args[i];
    if (literal) { out.push(word); continue; }
    if (word === "--") { literal = true; continue; }
    if (isFlag(word)) {
      if (valueFlags.has(word) && i + 1 < args.length) i++;
      continue;
    }
    out.push(word);
  }
  return out;
}

const EMPTY_SET = new Set();

/** `-t DIZIN` / `--target-directory=DIZIN` → hedef dizin; yoksa null. */
function targetDirectory(args) {
  for (let i = 0; i < args.length; i++) {
    const word = args[i];
    if (word === "-t" || word === "--target-directory") return args[i + 1] ?? null;
    const eq = /^--target-directory=(.+)$/.exec(word);
    if (eq) return eq[1];
  }
  return null;
}

// ══════════════════════════════════════════════════════════════════════
// Çözücüler (Strategy) — sözleşme: resolve(args) → yazılan argümanlar
// ══════════════════════════════════════════════════════════════════════

/** `rm`, `chmod`, `tee`, `truncate`… — her konumsal argüman yazma hedefidir. */
export class AllArgumentsWriter {
  constructor(valueFlags = []) {
    this._valueFlags = new Set(valueFlags);
  }

  resolve(args) {
    return positionals(args, this._valueFlags);
  }
}

/**
 * `cp`, `install`, `rsync`, `ln` — yalnız HEDEF yazılır.
 *
 * Bu ayrım tek başına gerçek bir sürtünmeyi kaldırır: korunan bir dosyayı
 * DEĞİŞTİRMEDEN ÖNCE yedeklemek (`cp /etc/cloudflared/config.yml /tmp/bak`)
 * eski sürümde BLOCK'tu — yani ajan, güvenli çalışmanın ilk adımını
 * yapamıyordu.
 */
export class DestinationWriter {
  constructor(valueFlags = []) {
    this._valueFlags = new Set(valueFlags);
  }

  resolve(args) {
    const dir = targetDirectory(args);
    if (dir) return [dir];
    const pos = positionals(args, this._valueFlags);
    return pos.length ? [pos.at(-1)] : [];
  }
}

/**
 * `sed` — yalnız yerinde düzenleme bayrağı varsa yazar.
 *
 * `-i`, `--in-place`, `-i.bak`, `-ni` (küme içinde) hepsi sayılır; `-n`, `-e`,
 * `-E` saymaz. Betik ifadesi (`'s/a/b/'`) bir dosya adı değildir: `-e`/`-f`
 * verilmemişse İLK konumsal argüman betiktir ve hedef sayılmaz.
 */
export class InPlaceEditWriter {
  constructor({ inPlaceFlags, scriptFlags, valueFlags }) {
    this._inPlace = new RegExp(inPlaceFlags);
    this._scriptFlags = new Set(scriptFlags);
    this._valueFlags = new Set(valueFlags);
  }

  resolve(args) {
    if (!args.some((w) => isFlag(w) && this._inPlace.test(w))) return [];
    const pos = positionals(args, this._valueFlags);
    const scriptGiven = args.some((w) => this._scriptFlags.has(w) || [...this._scriptFlags].some((f) => w.startsWith(`${f}=`)));
    return scriptGiven ? pos : pos.slice(1);
  }
}

/**
 * `awk` — dosya işlenenleri OKUNUR; yazma yalnız program metnindeki
 * `print > "dosya"` / `>> dosya` yönlendirmesiyle olur.
 *
 * Not: `awk … > /yol` (kabuk yönlendirmesi) bu sınıfın işi değildir — onu
 * `PathRule` zaten yönlendirme tarayıcısıyla yakalar. Burada yakalanan,
 * tırnak içindeki program metnine GÖMÜLÜ yönlendirmedir.
 * `-f progfile` verilmişse program metni görülmez; o durumda hedef
 * çıkarılamaz (bilinen sınır, yukarıdaki modül notuna bakınız).
 */
export class ScriptRedirectWriter {
  constructor({ programFlags, valueFlags }) {
    this._programFlags = new Set(programFlags);
    this._valueFlags = new Set(valueFlags);
  }

  resolve(args) {
    if (args.some((w) => this._programFlags.has(w))) return [];
    const pos = positionals(args, this._valueFlags);
    if (!pos.length) return [];
    return redirectsInScript(pos[0]);
  }
}

/** Program metnindeki `> "dosya"` / `>> dosya` hedefleri. */
function redirectsInScript(script) {
  const out = [];
  const re = />>?\s*("([^"]{1,4096})"|'([^']{1,4096})'|([^\s;)}]{1,4096}))/g;
  let m;
  while ((m = re.exec(script)) !== null) {
    const value = m[2] ?? m[3] ?? m[4];
    if (value) out.push(value);
  }
  return out;
}

/** `dd of=/yol` — yalnız `of=` değeri yazılır, `if=` okunur. */
export class OptionValueWriter {
  constructor(optionNames) {
    this._options = optionNames;
  }

  resolve(args) {
    const out = [];
    for (const word of args) {
      for (const opt of this._options) {
        if (word.startsWith(`${opt}=`)) out.push(word.slice(opt.length + 1));
      }
    }
    return out;
  }
}

// ══════════════════════════════════════════════════════════════════════
// Registry — komut adı → çözücü
// ══════════════════════════════════════════════════════════════════════

const ALL = new AllArgumentsWriter();
const DESTINATION = new DestinationWriter();

/**
 * BİLEREK DIŞARIDA: `cat`, `less`, `more`, `head`, `tail`, `grep`, `awk`
 * (yönlendirmesiz), `sed -n`, `diff`, `file`, `stat`, `wc`, `md5sum`,
 * `strings`, `xxd`, `od`, `tar`, `git`, `ls`, `test`… Hepsi okuma aracıdır.
 * Bunlarla korunan yola yazmak yalnız kabuk yönlendirmesiyle mümkündür
 * (`cat x > /etc/sudoers`) ve onu `PathRule` ayrıca tarar.
 */
export const WRITE_COMMANDS = new Map([
  // — her argüman hedeftir —
  ["rm", ALL],
  ["rmdir", ALL],
  ["unlink", ALL],
  ["shred", ALL],
  ["mv", ALL],                                   // kaynak da yok olur → ikisi de hedef
  ["truncate", new AllArgumentsWriter(["-s", "--size", "-r", "--reference"])],
  ["touch", new AllArgumentsWriter(["-d", "--date", "-r", "--reference", "-t"])],
  ["tee", ALL],
  ["chmod", new AllArgumentsWriter(["--reference"])],
  ["chown", new AllArgumentsWriter(["--reference", "--from"])],
  ["chgrp", new AllArgumentsWriter(["--reference"])],
  ["chattr", ALL],
  ["mkfs", ALL],
  ["wipefs", ALL],
  ["umount", ALL],
  ["sponge", ALL],
  ["gpasswd", ALL],
  ["visudo", new AllArgumentsWriter(["-f", "--file"])],
  // İnteraktif editörler: açtıkları dosyayı yazma niyetiyle açarlar.
  ["nano", ALL],
  ["vi", ALL],
  ["vim", ALL],
  ["nvim", ALL],
  ["emacs", ALL],
  ["ed", ALL],

  // — yalnız hedef —
  ["cp", new DestinationWriter(["--reference", "-S", "--suffix"])],
  ["install", new DestinationWriter(["-m", "--mode", "-o", "--owner", "-g", "--group", "-S", "--suffix"])],
  ["rsync", new DestinationWriter(["-e", "--rsh", "--exclude", "--include", "--files-from", "--log-file", "--chmod"])],
  ["ln", DESTINATION],

  // — koşullu —
  ["sed", new InPlaceEditWriter({
    inPlaceFlags: "^(--in-place(=.*)?$|-[a-zA-Z]*i)",
    scriptFlags: ["-e", "--expression", "-f", "--file"],
    valueFlags: ["-e", "--expression", "-f", "--file", "-l", "--line-length"],
  })],
  ["perl", new InPlaceEditWriter({
    inPlaceFlags: "^(-[a-zA-Z]*i)",
    scriptFlags: ["-e", "-E"],
    valueFlags: ["-e", "-E", "-F", "-I", "-m", "-M"],
  })],
  ["awk", new ScriptRedirectWriter({
    programFlags: ["-f", "--file", "--source"],
    valueFlags: ["-v", "--assign", "-F", "--field-separator", "-f", "--file"],
  })],
  ["dd", new OptionValueWriter(["of"])],
]);

/** `gsed` → `sed`, `mkfs.ext4` → `mkfs`, `/usr/bin/rm` → `rm`. */
export function canonicalCommand(word) {
  const base = String(word ?? "").split("/").pop();
  if (base.startsWith("mkfs.")) return "mkfs";
  if (base === "gsed") return "sed";
  if (base === "gawk" || base === "mawk" || base === "nawk") return "awk";
  if (base === "gcp") return "cp";
  return base;
}

export class WriteIntentResolver {
  constructor(registry = WRITE_COMMANDS) {
    this._registry = registry;
  }

  /** Komut, herhangi bir koşulda yazabilen bir araç mı? (yapısal testler için) */
  knows(command) {
    return this._registry.has(canonicalCommand(command));
  }

  /**
   * @param {string[]} words     Normalleştirilmiş segmentin sözcükleri (`words[0]` komut).
   * @param {object}  [opts]
   * @param {"none"|"all"} [opts.unknown="none"]
   *        Registry'de OLMAYAN komut için davranış. `"all"` yalnız kuralın
   *        `only_commands` listesiyle zaten daralttığı yerlerde kullanılır:
   *        oraya JSON'dan tanımadığımız bir komut eklenirse kural sessizce
   *        etkisiz kalmasın (fail-closed).
   * @returns {string[]} yazma hedefi olan argümanlar
   */
  targets(words, { unknown = "none" } = {}) {
    if (!Array.isArray(words) || !words.length) return [];
    const resolver = this._registry.get(canonicalCommand(words[0]));
    const args = words.slice(1);
    if (!resolver) return unknown === "all" ? positionals(args) : [];
    return resolver.resolve(args);
  }
}

export const DEFAULT_WRITE_INTENT = new WriteIntentResolver();
