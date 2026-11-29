"""Katmanlı remote web-login akışı — REMOTE-CF-3.

Sıralı akış (REMOTE-2 router'ı bu modülü kullanacak şekilde yazıldığında):

  1. `_cf_guard` doğrulaması (REMOTE-CF-2) — `routers/_cf_guard.py`.
     Bu adım router seviyesinde `Depends(cf_guard)` ile tüm `/remote/*`
     route'larına zaten uygulanır (bkz. REMOTE-2 spec); bu modül router'a
     bağımlı olmadığı için (Router → Guards yönü ihlal edilmesin diye)
     cf_guard'ı burada import etmez — `RemoteAuthGuard.login()` çağrıldığında
     istek zaten cf_guard'dan geçmiş olmalıdır.
  2. Argon2id parola doğrulaması — `settings.remote_user` + `remote_password_hash`.
  3. TOTP doğrulaması — önce `totp_secret_admin`, boşsa `totp_secret` (±30 sn tolerans).
     Her kod bir kez tüketilir (SEC-REMOTE-TOTP-REPLAY-1): `TotpReplayGuard`
     mesajlaşma kanalıyla (`perm_mgr`) paylaşılır — orada kullanılan bir kod
     burada (ve tersi) yeniden kabul edilmez. Replay reddi brute-force ban
     sayacına yazılmaz; bu kanalın kendi `TotpReplayLimiter`'ı sayar.
  4. Her adımda (başarılı/başarısız) Telegram'a IP + User-Agent + timestamp
     içeren anlık bildirim.

Ban: IP+hesap anahtarıyla art arda 3 başarısız denemede 15 dk, 3. banda 24 saat
(`store/repositories/remote_ban_repo.py`, restart sonrası kalıcı).

Session: HMAC-SHA256 imzalı opak token (`remote_session_secret`).
HttpOnly + Secure + SameSite=Strict cookie; login akışının her adımında
token rotasyonu (session fixation önlemi); idle timeout 60 dk
(RWEB-SESS-2), mutlak ömür 8 saat.

RWEB-SESS-1 (kayan oturum): token'daki `last_activity` damgası eskiden
YALNIZCA login anında basılıyordu — hiçbir route `rotate()`/`refresh()`
çağırmadığı için "30 dk hareketsizlik" pratikte "mutlak 30 dk" gibi
davranıyor, 8 saatlik tavana hiç ulaşılamıyordu. Artık
`routers/remote/_sliding_session.py` middleware'i geçerli cookie taşıyan
her `/remote/*` isteğinde `refresh()` çağırıp cookie'yi yeniden basar;
mutlak ömür çapası (`issued_at`) korunduğu için 8 saatlik tavan aynen
geçerlidir.
"""
from __future__ import annotations

import base64
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from hashlib import sha256

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Response
import pyotp

from ..config import settings
from .permission import TotpVerdict
from .totp_match import match_timestep, replay_ttl_seconds
from .totp_replay import TotpReplayGuard
from .totp_replay_limiter import TotpReplayLimiter

logger = logging.getLogger(__name__)

_SESSION_COOKIE_NAME = "remote_session"
# RWEB-SESS-2: 30 dk → 60 dk. Telefon bir süre kilitli kalınca (ekran kapalı,
# sekme arka planda) oturumun düşmemesi için. Mutlak ömür tavanı (8 saat)
# değişmedi — hareketsizlik penceresi uzadı, oturumun toplam ömrü değil.
_IDLE_TIMEOUT_SECONDS = 60 * 60      # 60 dk
_ABSOLUTE_LIFETIME_SECONDS = 8 * 3600  # 8 saat
# RWEB-SESS-1: kayan oturumda cookie'yi HER istekte yeniden basmak gereksiz —
# sayfa yüklenirken onlarca statik asset isteği aynı anda gider. `last_activity`
# bu eşikten daha yeniyse token dokunulmadan bırakılır (idle timeout'a göre
# ihmal edilebilir hassasiyet kaybı: en fazla 60 sn erken düşme).
_REFRESH_MIN_INTERVAL_SECONDS = 60
_TOTP_VALID_WINDOW = 1  # saat kayması toleransı — mevcut + önceki + sonraki pencere (±30 sn)

# Argon2id parametreleri — spec: time_cost=3, memory_cost=65536, parallelism=4
_password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4)

# Kullanıcı adı hatalı olduğunda bile argon2 doğrulamasının çalışması için
# kullanılan sabit dummy hash (timing side-channel önleme — hesap var/yok
# bilgisi parola doğrulama süresinden sızmasın).
_DUMMY_HASH = _password_hasher.hash(secrets.token_hex(32))


@dataclass(frozen=True)
class RemoteLoginResult:
    """Login akışının sonucu — client'a yalnızca `success` sızdırılmalı."""
    success: bool
    session_token: str | None = None
    reason: str = ""  # yalnızca loglama/telemetri için; client'a gösterilmez


class _RemotePasswordAuthenticator:
    """Kullanıcı adı + Argon2id parola doğrulaması (SRP)."""

    def verify(self, username: str, password: str) -> bool:
        expected_user = settings.remote_user
        # Timing-safe kullanıcı adı karşılaştırması.
        user_ok = hmac.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))

        stored_hash = settings.remote_password_hash or _DUMMY_HASH
        try:
            password_ok = _password_hasher.verify(stored_hash, password)
        except VerificationError:
            password_ok = False
        except Exception:
            # Bozuk/boş hash — fail-closed, ama argon2 maliyeti yine de harcanmış olur.
            password_ok = False

        return user_ok and password_ok and bool(expected_user) and bool(settings.remote_password_hash)


class _RemoteTotpAuthenticator:
    """TOTP doğrulaması — önce admin secret, boşsa genel owner secret (SRP).

    SEC-REMOTE-TOTP-REPLAY-1: eşleşen zaman adımı `replay_guard`'da tüketilir.
    `replay_guard` guards tekilindeki ortak örnektir (`guards/__init__.py`);
    anahtar secret parmak izi olduğu için `totp_secret_admin` boşken mesajlaşma
    kanalında kullanılan kod burada da tüketilmiş sayılır. `replay_limiter`
    ise bilinçli olarak bu kanala özeldir: internete açık girişteki replay
    denemeleri `perm_mgr`'ın kilidini (dolayısıyla `/restart` TOTP'sini)
    tetiklemesin.
    """

    def __init__(
        self,
        replay_guard: TotpReplayGuard | None = None,
        replay_limiter: TotpReplayLimiter | None = None,
    ) -> None:
        self._replay_guard = replay_guard or TotpReplayGuard()
        self._replay_limiter = replay_limiter or TotpReplayLimiter()

    def verify(self, code: str) -> bool:
        """Geriye dönük uyumlu bool arayüz — yalnızca OK kabul edilir."""
        return self.verify_verdict(code) is TotpVerdict.OK

    def verify_verdict(self, code: str) -> TotpVerdict:
        """Çağıran yalnızca INVALID'i brute-force ban sayacına yazmalıdır (AUDIT-009)."""
        if not code or len(code) < 6 or not code.isdigit():
            return TotpVerdict.INVALID
        secret = (
            settings.totp_secret_admin.get_secret_value().strip()
            or settings.totp_secret.get_secret_value().strip()
        )
        if not secret:
            logger.warning("remote_auth_guard: totp_secret_admin/totp_secret tanımlı değil")
            return TotpVerdict.INVALID
        try:
            secret.encode("ascii")
        except UnicodeEncodeError:
            logger.error("remote_auth_guard: TOTP secret ASCII olmayan karakter içeriyor")
            return TotpVerdict.INVALID

        if self._replay_limiter.locked_for():
            logger.warning("remote_auth_guard: TOTP replay kilidi aktif — doğrulama yapılmadı")
            return TotpVerdict.REPLAY_LOCKED

        totp = pyotp.TOTP(secret)
        timestep = match_timestep(totp, code, _TOTP_VALID_WINDOW)
        if timestep is None:
            return TotpVerdict.INVALID

        if not self._replay_guard.try_consume(
            TotpReplayGuard.fingerprint(secret), timestep, replay_ttl_seconds(totp, _TOTP_VALID_WINDOW),
        ):
            logger.warning("remote_auth_guard: TOTP replay reddedildi — kod bu pencerede zaten kullanılmış")
            locked = self._replay_limiter.record()
            return TotpVerdict.REPLAY_LOCKED if locked else TotpVerdict.REPLAY

        self._replay_limiter.reset()
        return TotpVerdict.OK


class _RemoteAuthNotifier:
    """Her adımda (başarılı/başarısız) Telegram'a IP + UA + timestamp bildirimi (SRP)."""

    async def notify(self, key: str, account: str, ip: str, user_agent: str) -> None:
        """`key` ∈ {auth_password_ok, auth_password_fail, auth_totp_ok, auth_totp_fail}."""
        if not settings.owner_id:
            return
        try:
            from ..adapters.messenger.messenger_factory import get_messenger
            from ..i18n import t
            ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
            await get_messenger().send_text(
                settings.owner_id,
                t(f"remote.{key}", settings.default_language, account=account, ip=ip, ua=user_agent, ts=ts),
            )
        except Exception as exc:
            logger.debug("remote_auth_guard: bildirim gönderilemedi: %s", exc)

    async def notify_banned(
        self, account: str, ip: str, user_agent: str, remaining_seconds: float, *, permanent: bool = False,
    ) -> None:
        if not settings.owner_id:
            return
        try:
            from ..adapters.messenger.messenger_factory import get_messenger
            from ..i18n import t
            ts = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime())
            if permanent:
                text = t(
                    "remote.auth_banned_permanent", settings.default_language,
                    account=account, ip=ip, ua=user_agent, ts=ts, ban_key=f"{ip}:{account}",
                )
            else:
                text = t(
                    "remote.auth_banned", settings.default_language,
                    account=account, ip=ip, ua=user_agent, ts=ts,
                    remaining_min=max(1, int(remaining_seconds // 60)),
                )
            await get_messenger().send_text(settings.owner_id, text)
        except Exception as exc:
            logger.debug("remote_auth_guard: ban bildirimi gönderilemedi: %s", exc)


class RemoteSessionTokenManager:
    """HMAC-SHA256 imzalı opak session token — SRP.

    Token formatı: base64url(session_id|issued_at|last_activity).hex(hmac)
    Doğrulama: imza + idle timeout (60 dk) + mutlak ömür (8 saat) kontrolü.
    Rotasyon (`rotate`): login akışının her adımında yeni session_id üretilir
    (session fixation önlemi); issued_at (mutlak ömür çapası) korunur.
    Kayan oturum (`refresh` — RWEB-SESS-1): session_id ve issued_at KORUNUR,
    yalnızca last_activity yenilenir.

    Neden istek başına `rotate()` DEĞİL `refresh()`:
      1. `session_id`, `runtime_state.is_terminal_totp_verified()` bayrağının
         anahtarıdır — her istekte döndürülse PTY terminal TOTP doğrulaması
         sürekli sıfırlanır ve kullanıcıdan durmadan TOTP istenir.
      2. SPA aynı anda paralel istek gönderir; her biri farklı bir session_id
         üretirse tarayıcıdaki cookie yarışa girer.
      3. Sunucu tarafında iptal listesi tutulmadığından eski token idle
         penceresi boyunca zaten geçerli kalır — istek başına rotasyon ek bir
         fixation koruması sağlamaz. Rotasyon asıl gerektiği yerde, yetki
         sınırında (login), yapılmaya devam eder.
    """

    def _secret(self) -> bytes:
        return settings.remote_session_secret.get_secret_value().encode("utf-8")

    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret(), payload.encode("utf-8"), sha256).hexdigest()

    def _encode(self, session_id: str, issued_at: float, last_activity: float) -> str:
        payload = f"{session_id}|{issued_at}|{last_activity}"
        b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
        return f"{b64}.{self._sign(payload)}"

    def _decode(self, token: str) -> tuple[str, float, float] | None:
        try:
            b64, sig = token.split(".", 1)
            padding = "=" * (-len(b64) % 4)
            payload = base64.urlsafe_b64decode(b64 + padding).decode("utf-8")
            expected_sig = self._sign(payload)
            if not hmac.compare_digest(sig, expected_sig):
                return None
            session_id, issued_at, last_activity = payload.split("|")
            return session_id, float(issued_at), float(last_activity)
        except Exception:
            return None

    def issue(self) -> str:
        """Yeni oturum — auth akışının her adımında çağrılır (rotasyon)."""
        now = time.time()
        return self._encode(secrets.token_urlsafe(32), now, now)

    def rotate(self, token: str) -> str | None:
        """Var olan token'ı doğrular, geçerliyse yeni session_id ile yeniden imzalar.

        `issued_at` (mutlak ömür çapası) korunur; `last_activity` yenilenir.
        Geçersiz/süresi dolmuş token → None.
        """
        decoded = self.verify(token)
        if decoded is None:
            return None
        _session_id, issued_at, _last_activity = decoded
        now = time.time()
        return self._encode(secrets.token_urlsafe(32), issued_at, now)

    def refresh(self, token: str) -> str | None:
        """Kayan oturum (RWEB-SESS-1): `last_activity`'yi yeniler, kimliği korur.

        `session_id` ve `issued_at` DEĞİŞMEZ — bkz. sınıf docstring'indeki
        "neden rotate() değil" gerekçesi. Geçersiz/süresi dolmuş token → None.
        """
        decoded = self.verify(token)
        if decoded is None:
            return None
        session_id, issued_at, _last_activity = decoded
        return self._encode(session_id, issued_at, time.time())

    def needs_refresh(self, last_activity: float) -> bool:
        """Cookie'nin yeniden basılması gerekiyor mu (gereksiz Set-Cookie'yi önler)."""
        return time.time() - last_activity >= _REFRESH_MIN_INTERVAL_SECONDS

    def verify(self, token: str) -> tuple[str, float, float] | None:
        """Token geçerliyse (session_id, issued_at, last_activity) döner, değilse None."""
        if not settings.remote_session_secret.get_secret_value():
            logger.error("remote_auth_guard: remote_session_secret tanımlı değil")
            return None
        decoded = self._decode(token)
        if decoded is None:
            return None
        session_id, issued_at, last_activity = decoded
        now = time.time()
        if now - issued_at > _ABSOLUTE_LIFETIME_SECONDS:
            return None
        if now - last_activity > _IDLE_TIMEOUT_SECONDS:
            return None
        return session_id, issued_at, last_activity

    def set_cookie(self, response: Response, token: str) -> None:
        response.set_cookie(
            key=_SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            secure=True,
            samesite="strict",
            max_age=_ABSOLUTE_LIFETIME_SECONDS,
        )

    def cookie_set_headers(self, token: str) -> list[tuple[bytes, bytes]]:
        """`set_cookie` ile birebir aynı cookie'yi ham ASGI header çifti olarak üretir.

        RWEB-SESS-1 middleware'i `Response` nesnesine sahip olmadığı için gerekli;
        cookie özniteliklerinin (HttpOnly/Secure/SameSite/Max-Age) tek bir yerde
        kalması adına `set_cookie`'yi bir sonda-nesne üzerinde çağırıp header'ı
        oradan okur — kopyalanmış ikinci bir cookie tanımı oluşmaz.
        """
        probe = Response()
        self.set_cookie(probe, token)
        return [(k, v) for k, v in probe.raw_headers if k.lower() == b"set-cookie"]

    def clear_cookie(self, response: Response) -> None:
        response.delete_cookie(key=_SESSION_COOKIE_NAME, httponly=True, secure=True, samesite="strict")


class RemoteAuthGuard:
    """Adım 2-4'ü sırayla uygulayan orkestratör (adım 1 = cf_guard, router seviyesinde).

    Kullanım (REMOTE-2 router'ı yazıldığında):
        from ..guards import get_remote_auth_guard
        guard = get_remote_auth_guard()
        result = await guard.login(username, password, totp_code, ip, user_agent)
        if result.success:
            guard.sessions.set_cookie(response, result.session_token)
    """

    def __init__(
        self,
        replay_guard: TotpReplayGuard | None = None,
        replay_limiter: TotpReplayLimiter | None = None,
    ) -> None:
        self._password_auth = _RemotePasswordAuthenticator()
        self._totp_auth = _RemoteTotpAuthenticator(replay_guard, replay_limiter)
        self._notifier = _RemoteAuthNotifier()
        self.sessions = RemoteSessionTokenManager()

    def verify_totp(self, code: str) -> bool:
        """Oturum içi (WS bağlıyken) TOTP yeniden-doğrulaması — REMOTE-6.

        `/remote/terminal` WS kanalında tehlikeli bir komut çalıştırılmadan
        önce owner'dan TOTP kodu yeniden istenir (WhatsApp `/terminal`
        komutundaki owner TOTP akışının WS karşılığı). Login akışıyla aynı
        `_RemoteTotpAuthenticator`'ı kullanır; ban/lockout mantığına dokunmaz.
        """
        return self._totp_auth.verify(code)

    def verify_totp_verdict(self, code: str) -> TotpVerdict:
        """`verify_totp`'un ayrıntılı hâli — replay'i yanlış koddan ayırır.

        SEC-REMOTE-TOTP-REPLAY-1: çağıran (PTY terminal açma) yalnızca INVALID'i
        brute-force ban sayacına yazar; REPLAY meşru kullanıcının tekrar
        gönderdiği ya da başka kanalda zaten kullanılmış doğru koddur.
        """
        return self._totp_auth.verify_verdict(code)

    @staticmethod
    def _ban_key(ip: str, account: str) -> str:
        return f"{ip}:{account}"

    async def is_banned(self, ip: str, account: str) -> tuple[bool, float, bool]:
        """Returns: (banlı mı, kalan saniye, kalıcı mı)."""
        from ..store.sqlite_store import remote_ban_get, remote_ban_is_permanent
        _count, banned_until = await remote_ban_get(self._ban_key(ip, account))
        now = time.time()
        banned = banned_until > now
        permanent = await remote_ban_is_permanent(self._ban_key(ip, account)) if banned else False
        return (banned, banned_until - now if banned else 0.0, permanent)

    async def login(
        self, username: str, password: str, totp_code: str, ip: str, user_agent: str,
    ) -> RemoteLoginResult:
        """Adım 2 (parola) → adım 3 (TOTP) → adım 4 (bildirim) sırasıyla uygular.

        Her adımda ban kontrolü tekrarlanır (erken çıkış). Art arda 3 başarısız
        denemede ban uygulanır (`remote_ban_repo.py` — ilk 2 yanlış deneme hakkı var).
        """
        from ..store.sqlite_store import remote_ban_record_failure

        ban_key = self._ban_key(ip, username)

        banned, remaining, permanent = await self.is_banned(ip, username)
        if banned:
            await self._notifier.notify_banned(username, ip, user_agent, remaining, permanent=permanent)
            return RemoteLoginResult(success=False, reason="banned")

        # ── Adım 2: Argon2id parola ──────────────────────────────
        if not self._password_auth.verify(username, password):
            await remote_ban_record_failure(ban_key)
            await self._notifier.notify("auth_password_fail", username, ip, user_agent)
            return RemoteLoginResult(success=False, reason="bad_password")

        await self._notifier.notify("auth_password_ok", username, ip, user_agent)
        # Session fixation önlemi: parola doğrulandıktan sonra token rotasyonu.
        _pre_totp_token = self.sessions.issue()

        # ── Adım 3: TOTP ──────────────────────────────────────────
        verdict = self._totp_auth.verify_verdict(totp_code)
        if verdict is not TotpVerdict.OK:
            # SEC-REMOTE-TOTP-REPLAY-1 / AUDIT-009: tüketilmiş (doğru) kod ban
            # sayacına yazılmaz — replay'in kendi sayacı authenticator'da.
            if verdict is TotpVerdict.INVALID:
                await remote_ban_record_failure(ban_key)
            await self._notifier.notify("auth_totp_fail", username, ip, user_agent)
            reason = "bad_totp" if verdict is TotpVerdict.INVALID else "totp_replay"
            return RemoteLoginResult(success=False, reason=reason)

        # ── Adım 4: başarı — oturumu rotasyonla aç ────────────────
        # Ban geçmişi (özellikle `reject_count`) BURADA silinmez: owner onayı
        # henüz verilmedi. Sıfırlama yalnızca onaydan sonra `_auth.py`'de yapılır;
        # aksi halde red → süre dolumu → giriş → red akışında reject_count
        # kaybolur ve "2. red = kalıcı ban" kuralı erişilmez olur (SEC-SKILL-P16A-014).
        session_token = self.sessions.rotate(_pre_totp_token) or self.sessions.issue()
        await self._notifier.notify("auth_totp_ok", username, ip, user_agent)

        return RemoteLoginResult(success=True, session_token=session_token)
