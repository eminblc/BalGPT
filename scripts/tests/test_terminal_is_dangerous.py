"""is_dangerous — shell metakarakteriyle TOTP kapısı atlatma regresyon testleri (SEC-INJ-2).

Komut `execute_command` içinde `shell=True` (create_subprocess_shell) ile
çalıştığı için, tehlike tespitinin de shell'in gördüğü komut sınırlarını
görmesi gerekir. Eski uygulama `shlex.split()` kullanıyordu; bu, metakarakteri
kelimenin içinde bıraktığından (`whoami;reboot` → tek token) zincirlenen
tehlikeli komutlar TOTP istenmeden çalışıyordu.
"""
import pytest

from backend.features.terminal import is_dangerous


# ── SEC-INJ-2: metakarakterle gizlenmiş zincirler ──────────────────

@pytest.mark.parametrize("cmd", [
    "true;reboot",                             # boşluksuz `;`
    "whoami&&rm -rf /",                        # boşluksuz `&&`
    "true||shutdown -h now",                   # boşluksuz `||`
    "uptime|sudo tee /etc/shadow",             # pipe
    "printf x$(reboot)",                       # $( ) komut ikamesi
    "printf x`reboot`",                        # backtick komut ikamesi
    "pwd>(reboot)",                            # process substitution
    "uptime\nreboot",                          # satır sonu
    "id;systemctl stop personal-agent.service",
    "pwd;dd if=/dev/zero of=/dev/sda",
])
def test_metacharacter_chain_is_dangerous(cmd):
    """Zararsız ilk token + metakarakter + tehlikeli komut → TOTP gerekir."""
    assert is_dangerous(cmd) is True


@pytest.mark.parametrize("cmd", [
    "whoami;/bin/rm -rf /",                    # mutlak yol ile gizleme
    "whoami;rm${IFS}-rf${IFS}/",               # ${IFS} ile boşluk gizleme
])
def test_obfuscated_command_name_is_dangerous(cmd):
    """Yol öneki / değişken genişletmesiyle gizlenen komut adı normalize edilir."""
    assert is_dangerous(cmd) is True


# ── Mevcut davranış korunuyor ──────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "rm -rf /",                                # ilk token tehlikeli
    "ls && rm -rf /tmp/x",                     # boşluklu zincir (eskiden de yakalanıyordu)
    'echo "kapanmamis tirnak',                 # IMP-FEAT-13: parse hatası → tehlikeli
])
def test_known_dangerous_still_detected(cmd):
    assert is_dangerous(cmd) is True


@pytest.mark.parametrize("cmd", [
    "whoami",
    "df -h",
    "grep -rn foo /tmp",
    "printf 'a;b'",                            # tırnak içi `;` → gerçek zincir değil
    'printf "chain: a && b"',                  # tırnak içi `&&` → gerçek zincir değil
])
def test_safe_commands_not_flagged(cmd):
    """Tırnak farkındalığı korunur — düz metin metakarakteri yanlış pozitif üretmez."""
    assert is_dangerous(cmd) is False


@pytest.mark.parametrize("cmd", ["", "   "])
def test_empty_command_is_safe(cmd):
    assert is_dangerous(cmd) is False


# ── AUDIT-013: yorumlayıcı ve kodlama kaçış yolları ────────────────

@pytest.mark.parametrize("cmd", [
    "base64 -d payload.b64 > /tmp/x",          # kodlanmış yükü çözme
    "cat p.b64 | base64 --decode",             # ilk token zararsız, çözücü boruda
    "xxd -r -p hex.txt",                       # hex → binary
    "od -c /etc/passwd",
    "uudecode payload.uu",
    "awk 'BEGIN{system(\"rm -rf /\")}'",       # tehlikeli komut tırnak içinde
    "gawk 'BEGIN{print 1}'",
    "source /tmp/setup.sh",                    # dosyayı mevcut shell'de çalıştır
    "npx some-package",
    "lua -e 'os.execute(\"id\")'",
    "deno run -A script.ts",
])
def test_interpreter_and_encoding_escapes_are_dangerous(cmd):
    """Yorumlayıcı/çözücü adları ipucu kelimesi görünmese de TOTP kapısına takılır."""
    assert is_dangerous(cmd) is True


# ── SEC-SKILL-P16A-006: sınıflandırıcı sh ile aynı token listesini görmeli ──

@pytest.mark.parametrize("cmd", [
    "echo a# ; reboot",                        # kelime içi `#` yorum değildir
    "echo a#;reboot",
    "uptime#x\nreboot",
    "echo ok#; sudo id",
])
def test_inword_hash_is_not_a_comment(cmd):
    """sh yalnız kelime BAŞINDAKİ `#`'i yorum sayar; kalanı silinmemeli."""
    assert is_dangerous(cmd) is True


@pytest.mark.parametrize("cmd", [
    "$X -rf /",                                # değişkenin kendisi komut adı
    "${IFS}reboot",                            # genişletmeyle başlayan ad
    "${a}rm -rf /",
    "r$@m -rf /",                              # ad ortasında genişletme
    "/bin/r? -rf /",                           # glob ile komut adı
    "~/bin/helper",                            # tilde genişletmesi
    "whoami; $CMD",
])
def test_expansion_in_command_name_is_dangerous(cmd):
    """Komut adı çalışma anında kurulacaksa statik olarak doğrulanamaz."""
    assert is_dangerous(cmd) is True


@pytest.mark.parametrize("cmd", [
    "A=1 reboot",                              # önek ataması komut adı değil
    "A=1 B=2 /bin/rm -rf /",
    "A=$(whoami) reboot",
    "if true; then reboot; fi",                # ayrılmış sözcüğün ardı komut konumu
    "! reboot",
    "{ reboot; }",
])
def test_assignment_prefix_and_reserved_words_do_not_hide_command(cmd):
    assert is_dangerous(cmd) is True


@pytest.mark.parametrize("cmd", [
    "A=1 whoami",
    "printf '$HOME'",                           # argüman konumu — yalnız komut adı denetlenir
    "printf a#b",
])
def test_assignment_prefix_safe_commands_not_flagged(cmd):
    assert is_dangerous(cmd) is False
