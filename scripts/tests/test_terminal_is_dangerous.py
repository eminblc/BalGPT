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
