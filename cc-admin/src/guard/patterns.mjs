/**
 * Kilitlenme (self-lockout) kalıp eşleştiricisi — cc_admin'in TEK karar noktası.
 *
 * ══════════════════════════════════════════════════════════════════════
 * BU BİR GUARDRAIL DEĞİLDİR
 * ══════════════════════════════════════════════════════════════════════
 * 99-root'un `GUARDRAILS.md`'si "tehlikeli komut" listesidir: veri kaybı,
 * yetki değişikliği, servis durdurma… cc_admin'in listesi bundan KASITLI
 * olarak farklıdır ve çok daha dardır. cc_admin zaten root yetkili bir onarım
 * kanalıdır; onun tehlikeli komut çalıştırmasını engellemek varlık sebebini
 * ortadan kaldırır. Burada engellenen tek şey **erişimin kendisini yok eden**
 * eylemlerdir:
 *
 *   • cloudflared / cc-admin / sshd durdurma-devre dışı bırakma  → uzaktan erişim gider
 *   • ağ arayüzünü indirme, güvenlik duvarını kapatma            → makine ulaşılamaz
 *   • ccadmin kullanıcısını / sudoers dosyasını silme            → ajan yetkisiz kalır
 *   • reboot/shutdown                                            → geri gelmeyebilir
 *   • DISABLED bayrağını YAZMA                                   → servis kendini kapatır
 *
 * Buna karşılık `systemctl stop personal-agent*`, `systemctl restart
 * personal-agent-bridge`, `systemctl daemon-reload` **serbesttir** ve öyle
 * kalmalıdır: cc_admin'in var oluş amacı, ana ajan (WhatsApp kanalı) düştüğünde
 * onu onarmaktır. Onları engellemek, kanalı işe yaramaz kılardı. Bu kural
 * `test/patterns.test.mjs` içinde açıkça test edilir — kazara bir kalıp
 * genişlemesiyle FREE'likleri kaybolursa test kırılır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * KADEMELER
 * ══════════════════════════════════════════════════════════════════════
 *   BLOCK   → iki bağımsız onay jetonu; ikincisi YALNIZ Telegram'a gider ve
 *             komutun tam metnini taşır. owner onaylamadan çalışmaz.
 *   CONFIRM → tek onay jetonu, yalnız Telegram'a gider.
 *   WARN    → çalışır; Telegram'a bilgi bildirimi gider, audit'e yazılır.
 *   FREE    → çalışır; yalnızca audit'e yazılır.
 *
 * En yüksek kademe kazanır (BLOCK > CONFIRM > WARN > FREE): tek komut birden
 * çok kurala uyabilir (`systemctl stop cloudflared personal-agent`).
 *
 * ══════════════════════════════════════════════════════════════════════
 * OCP — yeni kural tipi nasıl eklenir
 * ══════════════════════════════════════════════════════════════════════
 * Kural TİPLERİ birer sınıftır ve `RULE_TYPES` registry'sinde toplanır. Yeni
 * bir eşleştirme biçimi (ör. "docker konteyner adı") eklemek için bu dosyadaki
 * hiçbir sınıf DEĞİŞTİRİLMEZ: yeni bir sınıf + registry satırı yeter. Kuralların
 * KENDİLERİ ise koddan tamamen ayrıdır (`lockout_patterns.json`) — yeni bir
 * kilitlenme kalıbı eklemek kod değişikliği gerektirmez.
 */

import { readFileSync } from "node:fs";
import { DEFAULT_NORMALIZER } from "./normalize.mjs";
import { globToRegExp, hasGlob, UnitExpansionError } from "./unit_glob.mjs";
import { SystemdEnablementChecker } from "./enablement.mjs";
import { DEFAULT_WRITE_INTENT, canonicalCommand } from "./write_intent.mjs";

export const TIERS = ["FREE", "WARN", "CONFIRM", "BLOCK"];
const TIER_RANK = Object.fromEntries(TIERS.map((t, i) => [t, i]));

export function highestTier(tiers) {
  let best = "FREE";
  for (const t of tiers) if ((TIER_RANK[t] ?? -1) > TIER_RANK[best]) best = t;
  return best;
}

/**
 * Yol kuralları Bash tarafında yalnızca YAZMA HEDEFİ olan argümanlarda (ya da
 * bir yönlendirme hedefinde) tetiklenir — `cat /etc/sudoers` da `sed -n 1,5p
 * /etc/sudoers` de okumaktır, kilitlenme değildir; `rm /etc/sudoers.d/cc-admin`
 * ve `sed -i … /etc/sudoers.d/cc-admin` kilitlenmedir.
 *
 * Kararın komut ADINDAN değil YAZMA NİYETİNDEN türetilmesi `write_intent.mjs`in
 * işidir (hangi argümanın hedef olduğu dahil: `cp korunan /tmp/yedek` okuma,
 * `cp /tmp/x korunan` yazmadır).
 */

/** Yönlendirme hedefi tespiti: `> /yol`, `>>/yol`, `1>/yol`. */
const REDIRECT_RE = /(?:^|\s)\d?>>?\s*("[^"]+"|'[^']+'|[^\s;|&]+)/g;

// ══════════════════════════════════════════════════════════════════════
// Kural tipleri (Strategy) — hepsi aynı sözleşme: match(ctx) → boolean
// ══════════════════════════════════════════════════════════════════════

class BaseRule {
  constructor(spec) {
    this.id = spec.id;
    this.tier = spec.tier;
    this.title = spec.title ?? spec.id;
    this.why_lockout = spec.why_lockout ?? "";
    this.tools = new Set(spec.tools ?? ["Bash"]);
    if (!TIER_RANK.hasOwnProperty(this.tier)) {
      throw new Error(`lockout_patterns: geçersiz tier ${this.tier} (kural ${this.id})`);
    }
  }

  appliesTo(toolName) {
    return this.tools.has("*") || this.tools.has(toolName);
  }
}

/**
 * Düz düzenli ifade — normalleştirilmiş her segmente ayrı ayrı uygulanır.
 *
 * `target: "raw"` verilirse segmentlere bölünmemiş HAM komut üzerinde çalışır.
 * Gerekçe: boru hattının kendisi kalıbın parçası olan kurallar (`curl … | sh`)
 * segmentlere bölündüğünde kaybolur — normalleştirici `curl …` ve `sh`i iki
 * ayrı komut yapar, hiçbiri tek başına kalıba uymaz.
 */
class RegexRule extends BaseRule {
  constructor(spec) {
    super(spec);
    this._re = new RegExp(spec.regex, spec.flags ?? "i");
    this._target = spec.target ?? "segments";
  }

  match(ctx) {
    if (this._target === "raw") {
      this._re.lastIndex = 0;
      return this._re.test(ctx.rawCommand || ctx.inputText);
    }
    // Bash dışı araçlarda (Write/Edit) eşleştirilecek metin girdi özetidir.
    const haystacks = ctx.toolName === "Bash" ? ctx.segments : [ctx.inputText];
    return haystacks.some((s) => { this._re.lastIndex = 0; return this._re.test(s); });
  }
}

/**
 * systemctl/service eylemi + korunan unit — joker genişletmesi DAHİL.
 *
 * Bu sınıfın tamamı, modül başındaki "joker tuzağı" için vardır; bkz.
 * `unit_glob.mjs`.
 */
class SystemdUnitRule extends BaseRule {
  constructor(spec) {
    super(spec);
    this.actions = new Set((spec.actions ?? []).map((a) => a.toLowerCase()));
    this.unitPatterns = (spec.units ?? []).map((u) => ({ raw: u, re: globToRegExp(u) }));
    // Joker-joker kesişimi için örnek adlar: `systemctl stop '*'` çağrısında
    // genişletme yapılamasa bile, argümanın korunan bir adı KAPSAYABİLECEĞİNİ
    // bu örnekler üzerinden anlarız (`*` → "cloudflared.service"i eşler).
    this.unitSamples = [...new Set(
      (spec.units ?? []).flatMap((u) => {
        const bare = u.replace(/[*?[\]]/g, "");
        return bare ? [bare, bare.endsWith(".service") ? bare : `${bare}.service`] : [];
      }),
    )];
  }

  match(ctx) {
    for (const words of ctx.segmentWords) {
      if (!words.length) continue;
      const units = this.#unitArguments(words);
      if (!units) continue;

      for (const unit of units) {
        if (!hasGlob(unit)) {
          if (this.#isProtected(unit)) return true;
          continue;
        }
        // Joker, korunan bir adı kapsıyor mu? (genişletmeye gerek kalmadan)
        if (this.#globCoversProtected(unit)) return true;

        // Joker: komut çalışmadan önce systemd'nin göreceği kümeye genişlet.
        let expanded;
        try {
          expanded = ctx.unitExpander.expand(unit);
        } catch (err) {
          // FAIL-CLOSED: genişletemiyorsak kapsamı bilmiyoruz → korunan sayılır.
          ctx.failures.push(err instanceof UnitExpansionError ? err.message : String(err));
          return true;
        }
        if (expanded.some((u) => this.#isProtected(u))) return true;
      }
    }
    return false;
  }

  /** `systemctl [bayrak…] <eylem> <unit…>` → unit dizisi; eşleşme yoksa null. */
  #unitArguments(words) {
    const head = words[0];
    let action = null;
    let rest = [];

    if (head === "systemctl") {
      const args = words.slice(1).filter((w) => !w.startsWith("-"));
      if (!args.length) return null;
      action = args[0].toLowerCase();
      rest = args.slice(1);
    } else if (head === "service") {
      // `service <unit> stop`
      const args = words.slice(1).filter((w) => !w.startsWith("-"));
      if (args.length < 2) return null;
      action = args[1].toLowerCase();
      rest = [args[0]];
    } else {
      return null;
    }

    if (!this.actions.has(action)) return null;
    return rest.length ? rest : null;
  }

  #isProtected(unit) {
    const candidates = [unit, `${unit}.service`];
    return this.unitPatterns.some((p) => candidates.some((c) => p.re.test(c)));
  }

  /** `*` / `cc-*` gibi bir argüman korunan adlardan birini kapsıyor mu? */
  #globCoversProtected(glob) {
    const re = globToRegExp(glob);
    return this.unitSamples.some((sample) => re.test(sample));
  }
}

/**
 * Korunan YOL'a yazma/silme. Write/Edit araçlarında `file_path`, Bash'te
 * YAZMA HEDEFİ olan argümanlar (bkz. `write_intent.mjs`) ve yönlendirme
 * hedefleri taranır. Salt okuma — komut hangisi olursa olsun — eşleşmez.
 */
class PathRule extends BaseRule {
  constructor(spec, writeIntent = DEFAULT_WRITE_INTENT) {
    super(spec);
    this.paths = (spec.paths ?? []).map((p) => globToPathRegExp(p));
    // DISABLED bayrağı için: yazmak kilitlenmedir, SİLMEK değildir (bayrağı
    // kaldırmak kurtarma işlemidir) — bu yüzden komut bazlı muafiyet.
    this.excludeCommands = new Set(spec.exclude_commands ?? []);
    // `only_commands` verilirse kural YALNIZCA bu komutlarda tetiklenir ve
    // yönlendirme hedefleri taranmaz. `/etc` gibi çok geniş yollar için
    // zorunlu: `cp dosya /etc/` meşru bir yönetim işidir, `rm -rf /etc` değil.
    this.onlyCommands = spec.only_commands ? new Set(spec.only_commands) : null;
    this._writeIntent = writeIntent;
  }

  match(ctx) {
    if (ctx.toolName !== "Bash") {
      return ctx.filePaths.some((p) => this.#hits(p, ctx.cwd));
    }
    for (let i = 0; i < ctx.segments.length; i++) {
      const words = ctx.segmentWords[i];
      if (!words.length) continue;

      if (this.#writeTargets(words).some((w) => this.#hits(w, ctx.cwd))) return true;

      // Yönlendirme hedefi komuttan bağımsızdır: `echo x > /var/lib/cc-admin/DISABLED`
      if (this.onlyCommands) continue;
      for (const target of redirectTargets(ctx.segments[i])) {
        if (this.#hits(target, ctx.cwd)) return true;
      }
    }
    return false;
  }

  /**
   * Bu segmentte YAZILAN argümanlar.
   *
   * `only_commands` verilmişse önce o kapıdan geçilir; kapıdan geçen ama
   * yazma-niyeti registry'sinde OLMAYAN bir komut (JSON'a sonradan eklenmiş
   * olabilir) fail-closed davranır: tüm konumsal argümanları hedef sayarız,
   * yoksa kural sessizce etkisiz kalırdı.
   */
  #writeTargets(words) {
    const command = words[0].split("/").pop();
    if (this.onlyCommands) {
      if (!this.onlyCommands.has(command)) return [];
      return this._writeIntent.targets(words, { unknown: "all" });
    }
    if (this.excludeCommands.has(command)) return [];
    return this._writeIntent.targets(words);
  }

  // Göreli hedef hook'un bildirdiği `cwd`ye göre çözülür: ajanın çalışma dizini
  // `workspace` iken `echo x > .claude/settings.local.json` mutlak yol kuralına
  // takılmalı. `cwd` yoksa eski davranış (göreli yol eşleşmez).
  #hits(value, cwd = "") {
    const path = normalizePath(resolveAgainstCwd(DEFAULT_NORMALIZER.unquote(value), cwd));
    if (!path.startsWith("/")) return false;
    return this.paths.some((re) => re.test(path));
  }
}

/**
 * reboot / systemctl reboot / shutdown -r: kalıp eşleşirse VE kurtarma
 * zincirindeki unit'lerden biri enabled DEĞİLSE BLOCK'a yükseltir.
 *
 * Bu kuralın statik `tier`ı (BLOCK) TEK BAŞINA okunmamalı — `highestTier`
 * mantığıyla birlikte anlaşılır: aynı komut kalıbı için HER ZAMAN eşleşen
 * ayrı bir CONFIRM kuralı vardır (`lockout_patterns.json` → `CONF-POWER-REBOOT`).
 * Bu kural eşleşMEZse `highestTier` yalnızca o CONFIRM'i görür; eşleşirse
 * BLOCK kazanır. İki ayrı kural olması BİLEREKtir — tier'ı komut metninden
 * değil ÇALIŞMA ZAMANI durumundan (systemctl is-enabled) türetmek, diğer
 * kural tiplerinin tek bir statik `tier` alanına sahip sözleşmesiyle uyuşmaz.
 */
class PowerRebootGuardRule extends BaseRule {
  constructor(spec) {
    super(spec);
    this._re = new RegExp(spec.regex, spec.flags ?? "i");
    this._requiredUnits = spec.require_enabled_units ?? [];
  }

  match(ctx) {
    const haystacks = ctx.toolName === "Bash" ? ctx.segments : [ctx.inputText];
    const commandMatches = haystacks.some((s) => { this._re.lastIndex = 0; return this._re.test(s); });
    if (!commandMatches) return false;

    for (const unit of this._requiredUnits) {
      try {
        if (!ctx.enablementChecker.isEnabled(unit)) return true;
      } catch (err) {
        // FAIL-CLOSED: kontrolün kendisi başarısızsa kapsamı bilmiyoruz → BLOCK.
        ctx.failures.push(`kural ${this.id}: ${unit} enablement kontrolü başarısız (fail-closed): ${err.message}`);
        return true;
      }
    }
    return false;
  }
}

/**
 * Geri dönüşü olmayan VERİ silme — korunan veri ağacında özyinelemeli silme.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN AYRI BİR KURAL TİPİ
 * ══════════════════════════════════════════════════════════════════════
 * Bu dosyadaki diğer her şey SELF-LOCKOUT'a bakar: ajanın kendi erişimini yok
 * etmesini engeller. owner'in VERİSİ o kapsamda değildi ve ölçüldü:
 *
 *   sudo rm -rf /var/lib/docker.old   → hiçbir onay istemeden geçti
 *
 * Komut doğruydu, ama guard'ın sessiz kalması tesadüftü: `LOCK-FS-ROOT-WIPE`
 * `/var/lib/docker`i tam eşleşmeyle korur, `.old` kardeşini görmez. Guardrail'siz
 * bir kanalda en olası hasar biçimi "yanlışlıkla veri silme"dir ve onu kimse
 * yakalamıyordu.
 *
 * `PathRule` bu iş için yetmez, iki nedenle:
 *   1. KOŞUL: yalnız ÖZYİNELEMELİ silme ilgilendiriyor. `rm dosya` günlük bir
 *      onarım işidir; `rm -rf dizin` geri dönüşü olmayan bir karardır.
 *   2. MUAFİYET: korunan ağacın İÇİNDE serbest kalması ZORUNLU alt ağaçlar var
 *      (`node_modules`, `__pycache__`, `.venv`, `dist`, `tmp`, log dizinleri).
 *      Bunlar olmadan kanal sürtünmeden kullanılamaz hale gelirdi — ve
 *      kullanılamayan bir onarım kanalı, korumadığı veriden daha pahalıdır.
 *
 * Muafiyet YALNIZ BU KURALA aittir: `/opt/cc-admin/node_modules` burada muaftır
 * ama `LOCK-CCADMIN-STATE` (BLOCK) onu görmeye devam eder ve `highestTier`
 * BLOCK'u kazandırır. Muafiyet bir "izin" değil, tek bir kuralın kör noktasıdır.
 *
 * `..` içeren yollar ASLA muaf sayılmaz — aksi hâlde `…/node_modules/../projects`
 * muafiyeti bir kaçış yoluna çevirirdi (`normalizePath` `..` çözmez).
 *
 * Bilinen sınır: göreli yol yalnız hook'un bildirdiği `cwd` ile çözülür;
 * `cd /home/user/x && rm -rf data` zincirinde normalleştirici `cd`yi izlemediği
 * için ikinci segment göreli kalır ve eşleşmez. `~` genişletmesi de yapılmaz
 * (hook HOME bildirmiyor).
 */
class DataDeleteRule extends BaseRule {
  constructor(spec, writeIntent = DEFAULT_WRITE_INTENT) {
    super(spec);
    this.commands = new Map(
      Object.entries(spec.commands ?? {}).map(([name, cfg]) => [
        name,
        { requireFlags: cfg?.require_flags ? new RegExp(cfg.require_flags) : null },
      ]),
    );
    this.paths = (spec.paths ?? []).map((p) => globToPathRegExp(p));
    this.exemptPaths = (spec.exempt_paths ?? []).map((p) => globToPathRegExp(p));
    this._writeIntent = writeIntent;
  }

  match(ctx) {
    if (ctx.toolName !== "Bash") return false;

    for (const words of ctx.segmentWords) {
      if (!words.length) continue;
      const cfg = this.commands.get(canonicalCommand(words[0]));
      if (!cfg) continue;

      const args = words.slice(1);
      if (cfg.requireFlags && !args.some((w) => w.length > 1 && w.startsWith("-") && cfg.requireFlags.test(w))) {
        continue;
      }
      for (const target of this._writeIntent.targets(words)) {
        if (this.#hits(ctx, target)) return true;
      }
    }
    return false;
  }

  #hits(ctx, value) {
    const path = normalizePath(resolveAgainstCwd(DEFAULT_NORMALIZER.unquote(value), ctx.cwd));
    if (!path.startsWith("/")) return false;

    const traversal = path.split("/").includes("..");
    if (!traversal && this.exemptPaths.some((re) => re.test(path))) return false;
    return this.paths.some((re) => re.test(path));
  }
}

/**
 * YORUMLAYICI ÜZERİNDEN DOLAYLI YAZMA — `python3 -c "open('/etc/sudoers.d/…','w')"`.
 *
 * ══════════════════════════════════════════════════════════════════════
 * NEDEN `PathRule` YETMİYOR
 * ══════════════════════════════════════════════════════════════════════
 * `PathRule` kararı YAZMA NİYETİNDEN türetir (`write_intent.mjs`) ve niyet,
 * komutun kendi argüman sözleşmesinden okunur: `sed -i`, `tee`, `cp HEDEF`,
 * `>` yönlendirmesi… Bir yorumlayıcının argüman sözleşmesi ise tek bir dize
 * alır ve o dizenin ne yaptığı BAŞKA BİR DİLİN meselesidir:
 *
 *   python3 -c "open('/var/lib/cc-admin/DISABLED','w')"   → ölçüldü: FREE
 *   perl -e 'unlink "/etc/sudoers.d/cc-admin"'            → ölçüldü: FREE
 *   node -e "fs.rmSync('/opt/cc-admin',{recursive:true})" → ölçüldü: FREE
 *
 * Üçü de kilitlenmedir ve hiçbiri `write_intent` registry'sinde görünmez —
 * `python3`ün "hedefi" `-c`nin yükü değil, o yükün İÇİNDEKİ çağrıdır.
 *
 * ══════════════════════════════════════════════════════════════════════
 * OKUMA NEDEN YİNE SERBEST — kural ÜÇ koşulludur
 * ══════════════════════════════════════════════════════════════════════
 * "Yorumlayıcı + korunan yol" tek başına yetseydi kural, bu dosyanın en eski
 * sözleşmesini bozardı: `lockout_patterns.json` → `free_by_design`, okumayı
 * korunan dosyalar dâhil serbest bırakır ("ajanın kendi kurallarını okuyup
 * teşhis koyabilmesi onarımın İLK adımıdır") ve `test/patterns.test.mjs`
 * bunu `python3 -c 'print(open("/etc/cc-admin.env").read())'` üzerinden
 * AÇIKÇA test eder. Bu yüzden üçüncü koşul: yükte bir YAZMA İZİ olmalı
 * (`write`, `unlink`, `remove`, `rmtree`, `'w'` kipi, `subprocess`…).
 *
 * İz listesi ayrıştırma değil, tanıma girişimidir — eksiksiz olduğu iddia
 * edilemez; bu yüzden kademe CONFIRM'dir, BLOCK değil. Yanlış pozitif tek
 * jetonluk bir onaydır; yanlış negatif ise zaten var olan durumdur (kural
 * yokken hepsi FREE'ydi), yani kural hiçbir hâlde eskisinden kötü değildir.
 *
 * `awk` bilerek listede YOKTUR: kendi yazma biçimi (`print … > "/yol"`)
 * kabuk yönlendirmesiyle aynı sözdizimini kullandığı için `PathRule`in
 * `redirectTargets` taraması onu ZATEN BLOCK'la yakalar — listeye eklemek
 * yalnızca `awk '{print $1}' /etc/sudoers.d/cc-admin` gibi okumaları
 * bozardı.
 *
 * Bilinen sınırlar (bilinçli):
 *   • Yük bir DOSYADAN geliyorsa (`python3 /tmp/x.py`) yol komut metninde
 *     görünmez — eşleşmez. Bu, normalize.mjs'in "tek savunma katmanı
 *     değildir" notunun aynısıdır.
 *   • Yol, kodun içinde parça parça kuruluyorsa (`"/etc/" + "sudoers"`)
 *     eşleşmez. Dizgi araması, ayrıştırma değildir.
 *   • Heredoc (`python3 <<EOF … EOF`) normalleştirici tarafından satır
 *     sonlarından bölünür, dolayısıyla yük yorumlayıcının segmentine
 *     düşmez; bu durumda ARAMA HAM KOMUTA genişletilir (aşağıda).
 */
class InterpreterWriteRule extends BaseRule {
  constructor(spec) {
    super(spec);
    this.interpreters = new Set((spec.interpreters ?? []).map((i) => String(i).toLowerCase()));
    // Yol ve iz ARAMASI dizgi bazlıdır (glob/regex değil): yük başka bir dilin
    // sözdizimidir, yolu bir argüman olarak izole edemeyiz.
    this.paths = (spec.paths ?? []).map((p) => String(p).toLowerCase());
    this.writeMarkers = (spec.write_markers ?? []).map((w) => String(w).toLowerCase());
  }

  match(ctx) {
    if (ctx.toolName !== "Bash") return false;
    for (let i = 0; i < ctx.segmentWords.length; i++) {
      const words = ctx.segmentWords[i];
      if (!words.length) continue;
      if (!this.interpreters.has(canonicalCommand(words[0]).toLowerCase())) continue;

      const segment = ctx.segments[i];
      // Heredoc: yük ayrı satırlarda, yani ayrı segmentlerde. Yorumlayıcıyı
      // gördüğümüz an ham komuta bakmak, bu bölünmeyi bir kaçış yoluna
      // çevrilmekten alıkoyar.
      const haystack = (HEREDOC_RE.test(segment) ? ctx.rawCommand : segment).toLowerCase();
      if (!this.paths.some((p) => haystack.includes(p))) continue;
      if (this.writeMarkers.some((w) => haystack.includes(w))) return true;
    }
    return false;
  }
}

/** `<<EOF`, `<<-'EOF'`, `<<"PY"` — yükün ayrı satırlara taştığının işareti. */
const HEREDOC_RE = /<<-?\s*['"]?[A-Za-z_]/;

const RULE_TYPES = {
  regex: RegexRule,
  systemd_unit: SystemdUnitRule,
  path: PathRule,
  power_reboot_guard: PowerRebootGuardRule,
  data_delete: DataDeleteRule,
  interpreter_write: InterpreterWriteRule,
};

// ══════════════════════════════════════════════════════════════════════
// Yardımcılar
// ══════════════════════════════════════════════════════════════════════

/**
 * Yol glob'unu RegExp'e çevirir. `unit_glob.globToRegExp`'ten ayrıdır çünkü
 * burada `*` bir dizin ayıracını (`/`) GEÇMEZ, `**` geçer — `/etc/*` ile
 * `/etc/cloudflared/config.yml`in farkı budur.
 */
export function globToPathRegExp(glob) {
  let out = "";
  for (let i = 0; i < glob.length; i++) {
    const ch = glob[i];
    if (ch === "*" && glob[i + 1] === "*") { out += ".*"; i++; continue; }
    if (ch === "*") { out += "[^/]*"; continue; }
    if (ch === "?") { out += "[^/]"; continue; }
    out += ch.replace(/[.+^${}()|[\]\\]/g, "\\$&");
  }
  return new RegExp(`^${out}/?$`, "i");
}

export function normalizePath(value) {
  let p = String(value ?? "").trim();
  if (!p) return p;
  p = p.replace(/\/{2,}/g, "/").replace(/\/\.(?=\/|$)/g, "/").replace(/\/{2,}/g, "/");
  if (p.length > 1 && p.endsWith("/")) p = p.slice(0, -1);
  return p;
}

/**
 * Göreli yolu hook'un bildirdiği çalışma dizinine göre çözer.
 *
 * Yol kuralları mutlak yolla çalışır; `rm -rf data` gibi göreli bir hedef
 * `cwd` olmadan sessizce kapsam dışı kalırdı. `cwd` yoksa ya da mutlak
 * değilse dokunulmaz (eşleşme olmaz — eski davranış).
 */
export function resolveAgainstCwd(value, cwd) {
  const raw = String(value ?? "").trim();
  if (!raw || raw.startsWith("/") || raw.startsWith("~")) return raw;
  const base = String(cwd ?? "").trim();
  if (!base.startsWith("/")) return raw;
  return `${base}/${raw}`;
}

export function redirectTargets(segment) {
  const out = [];
  let m;
  REDIRECT_RE.lastIndex = 0;
  while ((m = REDIRECT_RE.exec(segment)) !== null) out.push(m[1]);
  return out;
}

// ══════════════════════════════════════════════════════════════════════
// LockoutPatternSet / LockoutMatcher
// ══════════════════════════════════════════════════════════════════════

export class LockoutPatternSet {
  constructor(rules, meta = {}) {
    this.rules = rules;
    this.meta = meta;
  }

  static fromJson(doc) {
    const rules = (doc.rules ?? []).map((spec) => {
      const Type = RULE_TYPES[spec.type];
      if (!Type) throw new Error(`lockout_patterns: bilinmeyen kural tipi ${spec.type} (${spec.id})`);
      return new Type(spec);
    });
    const ids = new Set();
    for (const r of rules) {
      if (ids.has(r.id)) throw new Error(`lockout_patterns: yinelenen kural id ${r.id}`);
      ids.add(r.id);
    }
    return new LockoutPatternSet(rules, { version: doc.version, description: doc.description });
  }

  static load(path) {
    return LockoutPatternSet.fromJson(JSON.parse(readFileSync(path, "utf-8")));
  }
}

/**
 * @typedef {{tier: string, matches: Array<{id,tier,title,why_lockout}>, failures: string[]}} LockoutVerdict
 */

export class LockoutMatcher {
  /**
   * @param {object} deps
   * @param {LockoutPatternSet} deps.patternSet
   * @param {{expand(glob: string): string[]}} deps.unitExpander  DIP: testte sahte, üretimde systemctl
   * @param {CommandNormalizer} [deps.normalizer]
   * @param {{isEnabled(unit: string): boolean}} [deps.enablementChecker]  DIP: testte sahte, üretimde systemctl
   */
  constructor({ patternSet, unitExpander, normalizer = DEFAULT_NORMALIZER, enablementChecker = new SystemdEnablementChecker() }) {
    if (!patternSet) throw new Error("LockoutMatcher: patternSet zorunlu");
    if (!unitExpander || typeof unitExpander.expand !== "function") {
      throw new Error("LockoutMatcher: unitExpander.expand(glob) zorunlu");
    }
    this._patterns = patternSet;
    this._expander = unitExpander;
    this._normalizer = normalizer;
    this._enablementChecker = enablementChecker;
  }

  /**
   * @param {{tool_name: string, tool_input: object, cwd?: string}} call
   *        `cwd` hook yükünden gelir ve YALNIZCA göreli yolları çözmek için
   *        kullanılır (bkz. `resolveAgainstCwd`); verilmezse eski davranış.
   * @returns {LockoutVerdict}
   */
  evaluate(call) {
    const toolName = String(call?.tool_name ?? "");
    const toolInput = call?.tool_input ?? {};
    const ctx = this.#context(toolName, toolInput, call?.cwd);

    const matches = [];
    for (const rule of this._patterns.rules) {
      if (!rule.appliesTo(toolName)) continue;
      let hit;
      try {
        hit = rule.match(ctx);
      } catch (err) {
        // Kural değerlendirmesi patlarsa kapsamı bilmiyoruz → fail-closed.
        ctx.failures.push(`kural ${rule.id} değerlendirilemedi: ${err.message}`);
        hit = rule.tier === "BLOCK" || rule.tier === "CONFIRM";
      }
      if (hit) matches.push({ id: rule.id, tier: rule.tier, title: rule.title, why_lockout: rule.why_lockout });
    }

    return {
      tier: highestTier(matches.map((m) => m.tier)),
      matches,
      failures: ctx.failures,
      segments: ctx.segments,
    };
  }

  #context(toolName, toolInput, cwd) {
    const command = typeof toolInput?.command === "string" ? toolInput.command : "";
    const segments = toolName === "Bash" ? this._normalizer.segments(command) : [];
    const filePaths = [
      toolInput?.file_path, toolInput?.path, toolInput?.notebook_path, toolInput?.target_file,
    ].filter((p) => typeof p === "string" && p);

    return {
      toolName,
      toolInput,
      cwd: typeof cwd === "string" ? cwd : "",
      rawCommand: command,
      segments,
      segmentWords: segments.map((s) => this._normalizer.words(s)),
      filePaths,
      inputText: safeStringify(toolInput),
      unitExpander: this._expander,
      enablementChecker: this._enablementChecker,
      failures: [],
    };
  }
}

function safeStringify(value) {
  try {
    return JSON.stringify(value) ?? "";
  } catch {
    return String(value);
  }
}
