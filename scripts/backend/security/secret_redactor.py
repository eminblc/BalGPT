"""Sır maskeleyici — projedeki TEK maskeleme deseni (SRP: yalnızca metin temizleme).

══════════════════════════════════════════════════════════════════════
NEDEN BURADA YAŞIYOR (RCC-DIAG-1'den taşındı, 2026-08-16)
══════════════════════════════════════════════════════════════════════
Bu desen ilk olarak `features/remote_cc/log_access.py` içinde, UZAKTAN LOG
OKUMA yolu için yazıldı: diskteki satırlar istemciye verilmeden önce
maskeleniyordu. Ölçülmüş bir açığı kapatıyordu — `root_actions.log`'da
`git remote -v` çıktısındaki GitHub PAT'ı, `docker exec … env` çıktısındaki
`POSTGRES_PASSWORD`, `remote_audit.log`'daki `MINIO_ROOT_PASSWORD` açık metin
duruyordu.

Ama o düzeltme yalnızca OKUMA yolundaydı. 2026-08-16'da yeniden görüldü:
bir `grep`, `JWT_SECRET` ve `JWT_REFRESH_SECRET` değerlerini tool çıktısına
bastı ve o çıktı olduğu gibi `data/conv_history/` altına düştü. Yani sır
diske girmeye devam ediyordu; okuma yolundaki maskeleme yalnızca onu
GÖRÜNMEZ kılıyordu, ORTADAN kaldırmıyordu — dosyayı doğrudan okuyabilen
(ya da yedeği eline geçiren) taraf için hiçbir koruma yoktu.

Doğru sıra: **maskele, sonra yaz.** Bu modül o kuralın uygulanabilmesi için
yaprak bir katmana taşındı; artık hem yazma yolu (`store/message_logger.py`,
Bridge'in `_redact.js` eşleniği) hem okuma yolu (`log_access.py`,
`routers/remote/_logs.py`) AYNI deseni kullanır.

Desen üç dilde/yerde kopyalanmak zorunda (Python, Bridge'in Node tarafı,
cc_admin'in kendi Node tarafı) — süreçler ayrı çalıştığı için ortak bir
kütüphane paylaşamıyorlar. Kopyaların ayrışmaması `scripts/tests/
test_redactor_parity.py` ile teste bağlandı: desen ADLARI üç dosyada da
aynı olmak zorunda.

Maskeleme yanlış-pozitif verebilir (ör. `"secret_feature_enabled": false` →
değer maskelenir). Bu bilinçli bir denge: okunabilirlik kaybı geri
alınabilir, sızan sır geri alınamaz. `$VAR` / `${VAR}` biçimindeki env
referansları ve `true/false/null/-` gibi anlamsız değerler maskelenmez —
gerçek sır olamayacakları için (bkz. `_SAFE_VALUES`).
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator

# Değeri sır OLAMAYACAK sabitler — genel `anahtar=değer` kuralı bunları atlar.
_SAFE_VALUES: frozenset[str] = frozenset({
    "true", "false", "null", "none", "nil", "0", "1", "-", "''", '""',
    "<redacted>", "***", "yes", "no", "on", "off", "enabled", "disabled",
})

# Sır adı olarak sayılan anahtar parçaları. `SECRET` tek başına
# `CF-Access-Client-Secret`i, `TOKEN` tek başına `GITHUB_ACCESS_TOKEN`i
# yakalar — önek `[A-Za-z0-9_.-]{0,64}` tarafından soğurulur.
# `AUTH` BİLEREK yok: `author`/`authorized` gibi masum alanları maskelerdi;
# yerine tam biçimleri (`AUTHORIZATION`, `AUTH_TOKEN`) listelenir.
_SECRET_KEY_WORDS = (
    r"TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|"
    r"API[-_]?KEY|APIKEY|ACCESS[-_]?KEY|PRIVATE[-_]?KEY|SIGNING[-_]?KEY|"
    r"SESSION[-_]?KEY|AUTHORIZATION|AUTH[-_]TOKEN|PWD|"
    r"PSSWRD|ENCRYPTION[-_]?KEY|_HASH"
)

_MASK = "<redacted>"

# Sabit önekli kimlik bilgileri — en yüksek güven, doğrudan tam eşleşme.
# Hepsi sınırlı yineleme kullanır (iç içe niceleyici yok) → ReDoS riski yok.
_PREFIXED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic_key",  re.compile(r"sk-ant-[A-Za-z0-9_-]{8,250}")),
    ("openai_key",     re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{20,250}")),
    ("github_pat",     re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,250}")),
    ("github_token",   re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,250}")),
    ("aws_key",        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token",    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,250}")),
    ("google_key",     re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    ("jwt",            re.compile(r"\beyJ[A-Za-z0-9_-]{6,600}\.[A-Za-z0-9_-]{6,600}\.[A-Za-z0-9_-]{4,600}")),
    ("private_key",    re.compile(r"-----BEGIN[A-Z ]{0,40}PRIVATE KEY-----")),
    # logging_config.py::_BOT_TOKEN_PATTERN ile aynı biçim; o filtre yalnızca
    # canlı log YAZIMINDA çalışır, diskte duran eski satırlar için burada tekrar.
    # `\b` YOK — token URL'ye `.../bot<id>:<sır>/...` biçiminde gömülü geliyor ve
    # `bot8123…`'de `t` ile `8` arasında sözcük sınırı olmadığı için `\b` kaçırırdı.
    ("telegram_token", re.compile(r"(?<!\d)\d{6,}:[A-Za-z0-9_-]{30,250}")),  # (?<!\d): doğrusal (S8786)
    ("bearer",         re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,600}")),
)

# `scheme://kullanıcı:PAROLA@host` — yalnızca parola kısmı maskelenir.
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,15}://[^\s:/@]{1,64}:)([^\s@/]{1,256})(@)")

# Genel `anahtar = değer` / `"anahtar": "değer"` biçimi.
#
# Neden iki desen + `_find_assignments` (S8786): eski `[…]{0,64}` öneki anahtar
# dizisinin HER konumundan yeniden başlıyor, her konumda 65 önek uzunluğu × sır
# sözcükleri deniyordu — doğrusal ama ağır: 50 bin rakamlık satır Mac'te ~150 ms,
# sunucuda ~420 ms (Python `re`'si; V8 aynı desende ~10 ms, JS kopyaları o yüzden
# eski biçimde). Şimdi eşleşme yalnız iki yerde denenir: önceki eşleşmenin bittiği
# yerde (`_ASSIGNED_SECRET.match`) ve bir anahtar dizisinin başında
# (`_ASSIGNED_SECRET_AT_KEY_START`, `(?<![…])`). Önek sınırsız olduğu için dil
# aynı kalır: dizinin ortasından başlayan her eski eşleşme bu iki noktadan birinden
# de tutar ve anahtar dizinin sonunda bittiği için maskelenen değer aynıdır
# (eski desenle eşdeğerlik: test_redactor_parity.py).
_KEY_CHARS = r"[A-Za-z0-9_.\[\]-]"
_ASSIGNED_SECRET_BODY = (
    r"(" + _KEY_CHARS + r"*(?:" + _SECRET_KEY_WORDS + r")[A-Za-z0-9_.-]{0,32}"  # anahtar
    r"\\?[\"']?\s*[:=]\s*\\?[\"']?)"                                             # ayırıcı
    r"([^\s\"',;)}\]\\]{4,512})"                                                 # değer
)
_ASSIGNED_SECRET = re.compile(r"(?i)" + _ASSIGNED_SECRET_BODY)
_ASSIGNED_SECRET_AT_KEY_START = re.compile(r"(?i)(?<!" + _KEY_CHARS + r")" + _ASSIGNED_SECRET_BODY)


def _find_assignments(text: str) -> Iterator[re.Match[str]]:
    """Eski `{0,64}` önekli desenin `finditer`'ıyla aynı eşleşmeler (bitiş + değer), doğrusal sürede.

    Önceki eşleşmenin sonunda (`pos`) bir anahtar dizisinin ortasında kalınmış
    olabilir (`a=xyz1]secret=…`: değer `]`'de biter, anahtar `]` ile başlar); orası
    önce `match` ile denenir. Tutmazsa aynı dizinin sonraki konumları da tutmaz
    (önek sınırsız), arama yalnız sonraki dizi başlarına bakar.
    """
    pos = 0
    while True:
        m = _ASSIGNED_SECRET.match(text, pos) or _ASSIGNED_SECRET_AT_KEY_START.search(text, pos)
        if m is None:
            return
        yield m
        pos = m.end()


def _sub_assignments(text: str, repl: Callable[[re.Match[str]], str]) -> str:
    """`re.sub(repl, text)` eşleniği, eşleşmeleri `_find_assignments` verir."""
    parts: list[str] = []
    last = 0
    for m in _find_assignments(text):
        parts.append(text[last:m.start()])
        parts.append(repl(m))
        last = m.end()
    parts.append(text[last:])
    return "".join(parts)


# SAYAÇ alanları — adı sır sözcüğü içerse de değeri sır DEĞİL.
# Gerçek gürültü kaynağı: `bridge.log`'daki `"input_tokens":33,"output_tokens":1200`
# satırları `TOKEN` sözcüğüne takılıp maskeleniyordu (ölçüldü: satırların
# %85'i). Token SAYISI teşhis için değerli, sır değil. Kural bilerek dar:
# yalnızca sayaç biçimli ad + tamamen sayısal değer birlikte muaf tutulur —
# `GITHUB_TOKEN=12345678` (tekil `TOKEN`) maskelenmeye devam eder.
_COUNTER_KEY = re.compile(r"(?i)(?:tokens|token_count|_count|_len|_size|_bytes|_ms)$")

# Sahibin telefon numarası log'larda `sender=<numara>` olarak açık geçiyor
# (`_auth_flows`, `security.log`). Sır değil ama PII — son 4 hane bırakılır,
# `store/message_logger.py`'nin maskeleme deseniyle aynı mantık.
_PHONE_FIELD = re.compile(r"(?i)\b(sender|to|from|phone|msisdn|chat_id)([\"']?\s*[:=]\s*[\"']?)(\d{7,15})\b")


class LogRedactor:
    """Metindeki sırları maskeler (SRP: yalnızca maskeleme).

    Çağıran, kaç maskeleme yapıldığını görebilsin diye `redact()` (metin, sayı)
    döndürür — istemci "bu çıktı temizlendi mi?" sorusunu yanıtlayabilir.
    """

    def redact(self, text: str) -> tuple[str, int]:
        if not text:
            return text, 0

        count = 0

        for _name, pattern in _PREFIXED_PATTERNS:
            text, n = pattern.subn(_MASK, text)
            count += n

        text, n = _URL_CREDENTIALS.subn(lambda m: f"{m.group(1)}{_MASK}{m.group(3)}", text)
        count += n

        def _mask_assignment(m: re.Match) -> str:
            nonlocal count
            key, value = m.group(1), m.group(2)
            if self._is_safe_value(value) or self._is_counter_field(key, value):
                return m.group(0)
            count += 1
            return f"{key}{_MASK}"

        text = _sub_assignments(text, _mask_assignment)

        def _mask_phone(m: re.Match) -> str:
            nonlocal count
            count += 1
            return f"{m.group(1)}{m.group(2)}{'*' * (len(m.group(3)) - 4)}{m.group(3)[-4:]}"

        text = _PHONE_FIELD.sub(_mask_phone, text)

        return text, count

    @staticmethod
    def _is_safe_value(value: str) -> bool:
        """Sır olamayacak değerler — env referansları ve anlamsız sabitler."""
        stripped = value.strip().strip("\"'")
        if not stripped:
            return True
        if stripped.startswith("$"):        # $CF_SECRET, ${TOKEN} — referans, değer değil
            return True
        if stripped.lower() in _SAFE_VALUES:
            return True
        if stripped.startswith("<") and stripped.endswith(">"):   # <redacted>, <MASKED>
            return True
        return False

    @staticmethod
    def _is_counter_field(key: str, value: str) -> bool:
        """`"output_tokens": 1200` gibi sayaçları muaf tutar (bkz. `_COUNTER_KEY`)."""
        if not value.strip().strip("\"'").isdigit():
            return False
        # Anahtar kısmı ayırıcıyı da taşır (`"output_tokens": `) — temizle.
        name = key.rstrip().rstrip(":=").rstrip().strip("\"'\\ ")
        return bool(_COUNTER_KEY.search(name))


#: Modül düzeyinde paylaşılan tekil örnek. Sınıf durumsuzdur; her çağrıda
#: yeni nesne üretmek, her log satırında gereksiz ayırma demek olurdu.
DEFAULT_REDACTOR = LogRedactor()


def redact(text: str) -> str:
    """Yalnızca maskelenmiş metni döndüren kısayol.

    Yazma yolundaki çağıranların çoğu maskeleme SAYISINI kullanmaz; sayıyı
    yok saymak için her çağrıda `[0]` yazmak, unutulduğunda demeti (tuple)
    diske yazma hatasına açık kapı bırakırdı.
    """
    return DEFAULT_REDACTOR.redact(text)[0]
