"""SQLite kalıcı depolama — şema, bağlantı ve repository re-export'ları.

Veri erişim implementasyonları store/repositories/ altında entity bazında ayrılmıştır (SRP).
Bu modül geriye dönük uyum için tüm public API'yi re-export eder;
mevcut `from ..store import sqlite_store as db` çağrıları değişmeden çalışır.

AUD-K2: Tüm public DB fonksiyonları asyncio.to_thread() sarmalayıcılar üzerinden
erişilir; event loop bloke edilmez. Sync implementasyonlar `_sync_*` prefix ile özel
kalır; message_logger ve deduplication gibi sync bağlamlar bunları doğrudan kullanır.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import sqlite3
from zoneinfo import ZoneInfo

from ..config import settings
from ._connection import _conn, _resolve_db_path  # noqa: F401 — re-export

logger = logging.getLogger(__name__)

# ── Şema (init_db) — tablolar ve indeksler ────────────────────────


def init_db() -> None:
    """Şemayı oluştur — idempotent, her startup'ta çağrılır."""
    with _conn() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS projects (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            description TEXT DEFAULT '',
            status      TEXT DEFAULT 'idle',
            path        TEXT NOT NULL,
            created_at  REAL NOT NULL,
            updated_at  REAL NOT NULL,
            source_pdf  TEXT,
            metadata    TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS work_plans (
            id           TEXT PRIMARY KEY,
            title        TEXT NOT NULL,
            description  TEXT DEFAULT '',
            status       TEXT DEFAULT 'active',
            priority     INTEGER DEFAULT 2,
            due_date     REAL,
            created_at   REAL NOT NULL,
            completed_at REAL,
            project_id   TEXT REFERENCES projects(id)
        );

        CREATE TABLE IF NOT EXISTS calendar_events (
            id                     TEXT PRIMARY KEY,
            title                  TEXT NOT NULL,
            description            TEXT DEFAULT '',
            event_time             REAL NOT NULL,
            remind_before_minutes  INTEGER DEFAULT 30,
            recurring              TEXT,
            notified               INTEGER DEFAULT 0,
            created_at             REAL NOT NULL,
            anchor_day             INTEGER  -- CAL-RECUR-MISSED-1: aylık tekrarın asıl günü (1-31)
        );

        CREATE TABLE IF NOT EXISTS scheduled_tasks (
            id             TEXT PRIMARY KEY,
            description    TEXT NOT NULL,
            cron_expr      TEXT,
            next_run       REAL,
            last_run       REAL,
            active         INTEGER DEFAULT 1,
            action_type    TEXT NOT NULL,
            action_payload TEXT DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS agent_runs (
            id              TEXT PRIMARY KEY,
            agent_type      TEXT NOT NULL,
            project_id      TEXT REFERENCES projects(id),
            session_id      TEXT NOT NULL,
            task_id         TEXT REFERENCES scheduled_tasks(id),
            source          TEXT DEFAULT 'internal',
            sender          TEXT,
            prompt          TEXT,
            status          TEXT DEFAULT 'pending',
            started_at      REAL,
            completed_at    REAL,
            duration_ms     INTEGER,
            output          TEXT,
            error_msg       TEXT,
            exit_code       INTEGER,
            metadata        TEXT DEFAULT '{}',
            created_at      REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_plans_status   ON work_plans(status);
        CREATE INDEX IF NOT EXISTS idx_events_time    ON calendar_events(event_time);
        CREATE INDEX IF NOT EXISTS idx_tasks_active   ON scheduled_tasks(active, next_run);
        CREATE INDEX IF NOT EXISTS idx_agent_runs_project ON agent_runs(project_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_agent_runs_session ON agent_runs(session_id, status);
        CREATE INDEX IF NOT EXISTS idx_agent_runs_status  ON agent_runs(status, started_at DESC);

        -- ── Mesaj geçmişi ─────────────────────────────────────────
        CREATE TABLE IF NOT EXISTS messages (
            id          TEXT PRIMARY KEY,
            direction   TEXT NOT NULL,
            sender      TEXT NOT NULL,
            msg_type    TEXT NOT NULL,
            content     TEXT DEFAULT '',
            media_id    TEXT,
            media_path  TEXT,
            mime_type   TEXT,
            context_id  TEXT DEFAULT 'main',
            ts          REAL NOT NULL,
            raw_json    TEXT DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_messages_sender ON messages(sender, ts);

        CREATE TABLE IF NOT EXISTS session_summaries (
            id          TEXT PRIMARY KEY,
            sender      TEXT NOT NULL,
            context_id  TEXT NOT NULL,
            started_at  REAL NOT NULL,
            ended_at    REAL NOT NULL,
            msg_count   INTEGER DEFAULT 0,
            summary     TEXT DEFAULT '',
            created_at  REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_summaries_sender ON session_summaries(sender, ended_at);

        CREATE TABLE IF NOT EXISTS bridge_calls (
            id          TEXT PRIMARY KEY,
            sender      TEXT NOT NULL,
            session_id  TEXT NOT NULL,
            prompt      TEXT DEFAULT '',
            response    TEXT DEFAULT '',
            latency_ms  INTEGER DEFAULT 0,
            success     INTEGER DEFAULT 1,
            error_msg   TEXT DEFAULT '',
            ts          REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_bridge_sender ON bridge_calls(sender, ts);

        -- ── TOTP kilitleri ────────────────────────────────────────
        CREATE TABLE IF NOT EXISTS totp_lockouts (
            sender      TEXT NOT NULL,
            totp_type   TEXT NOT NULL,
            fail_count  INTEGER DEFAULT 0,
            locked_until REAL DEFAULT 0,
            PRIMARY KEY (sender, totp_type)
        );

        -- ── Mesaj tekrarı önleme ──────────────────────────────────
        CREATE TABLE IF NOT EXISTS seen_messages (
            message_id  TEXT PRIMARY KEY,
            seen_at     REAL NOT NULL
        );

        -- ── Kullanıcı ayarları — FEAT-6 ───────────────────────────
        -- Restart sonrası da korunan kullanıcı tercihleri (/lang, /model vb.)
        CREATE TABLE IF NOT EXISTS user_settings (
            sender      TEXT NOT NULL,
            key         TEXT NOT NULL,
            value       TEXT NOT NULL,
            updated_at  REAL NOT NULL,
            PRIMARY KEY (sender, key)
        );

        -- ── Token kullanım istatistikleri — TOKEN-STATS-1 ────────────
        CREATE TABLE IF NOT EXISTS token_usage (
            id            TEXT PRIMARY KEY,
            timestamp     TEXT NOT NULL,
            model_id      TEXT NOT NULL,
            model_name    TEXT NOT NULL,
            backend       TEXT NOT NULL,
            input_tokens  INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            total_tokens  INTEGER NOT NULL,
            session_id    TEXT,
            context       TEXT DEFAULT 'bridge_query',
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_token_usage_ts      ON token_usage(timestamp);
        CREATE INDEX IF NOT EXISTS idx_token_usage_backend ON token_usage(backend, timestamp);

        -- ── Telegram install wizard state ─────────────────────────
        -- Stage-2 wizard runs after install.sh; collects LLM/TZ/caps via inline buttons.
        -- Single row per chat_id; deleted on completion or reset.
        CREATE TABLE IF NOT EXISTS install_wizard_state (
            chat_id        TEXT PRIMARY KEY,
            step           TEXT NOT NULL,
            data           TEXT NOT NULL DEFAULT '{}',
            awaiting_text  TEXT,
            updated_at     REAL NOT NULL
        );

        -- ── Per-item token kullanımı — TOKEN-PER-ITEM-1 ───────────
        -- Backlog item, scanner chunk, reviewer batch gibi tek bir
        -- "iş birimine" ait token tüketimini kayıt altına alır.
        -- token_usage tablosunun per-call kaydıyla tamamlayıcı (birbirini dışlamaz).
        CREATE TABLE IF NOT EXISTS task_token_usage (
            id            TEXT PRIMARY KEY,
            task_id       TEXT NOT NULL,
            task_type     TEXT NOT NULL,
            run_id        TEXT,
            model_id      TEXT NOT NULL DEFAULT '',
            model_name    TEXT NOT NULL DEFAULT '',
            backend       TEXT NOT NULL DEFAULT '',
            input_tokens  INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read    INTEGER NOT NULL DEFAULT 0,
            cache_write   INTEGER NOT NULL DEFAULT 0,
            started_at    REAL,
            finished_at   REAL,
            created_at    REAL NOT NULL,
            -- EXEC-TOKEN-RECORD-1: deneme ölçümü (eski satırlarda NULL; bkz. _MIGRATE_TASK_TOKEN_USAGE_COLUMNS)
            attempt       INTEGER,
            outcome       TEXT,
            num_turns     INTEGER,
            ctx_first     INTEGER,
            ctx_last      INTEGER,
            cost_usd      REAL,
            context_flags TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_task_token_type_ts ON task_token_usage(task_type, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_task_token_run_id  ON task_token_usage(run_id);

        -- ── Remote web login ban listesi — REMOTE-CF-3 ────────────
        -- Anahtar: "ip:hesap". Restart sonrası da korunur (kalıcı SQLite).
        -- fail_count: son ban'dan bu yana art arda başarısız deneme sayısı (3'te ban tetiklenir).
        -- ban_count: kaç kez fiilen ban yendiği (escalasyon — 3. ban'da 24 saat).
        -- reject_count: REMOTE-CF-6 — parola+TOTP doğru geçip Telegram'dan
        --   açıkça "Hayır" denen sayısı (fail_count'tan bağımsız, çok daha
        --   ciddi bir sinyal: kimlik bilgileri sızmış demektir).
        -- permanent: 1 ise banned_until'a bakılmaksızın kalıcı — yalnızca
        --   `/remote-unban` (owner TOTP) ile açılır.
        CREATE TABLE IF NOT EXISTS remote_bans (
            ban_key      TEXT PRIMARY KEY,
            ban_count    INTEGER DEFAULT 0,
            banned_until REAL DEFAULT 0,
            updated_at   REAL DEFAULT 0,
            fail_count   INTEGER DEFAULT 0,
            reject_count INTEGER DEFAULT 0,
            permanent    INTEGER DEFAULT 0
        );

        -- ── Uzak Claude Code async job kayıtları — RCC-3 ──────────
        -- `/remote-cc/chat` ve `/remote-cc/tools/*` (RCC-4/5) tarafından
        -- oluşturulan uzun işler. job_type: 'chat' | 'tool'.
        -- status: 'queued' | 'running' | 'done' | 'failed'.
        -- run_id: işi fiilen yürüten agent_runs kaydına referans (AgentLifecycleManager) —
        -- job henüz bir run başlatmadıysa NULL.
        CREATE TABLE IF NOT EXISTS remote_cc_jobs (
            id             TEXT PRIMARY KEY,
            job_type       TEXT NOT NULL,
            status         TEXT DEFAULT 'queued',
            params_summary TEXT DEFAULT '',
            result         TEXT,
            run_id         TEXT REFERENCES agent_runs(id),
            created_at     REAL NOT NULL,
            finished_at    REAL,
            -- RCC-JOBOWN-1: job'ı oluşturan JWT'nin `sub`'ı. `GET /remote-cc/jobs*`
            -- yalnızca çağıranın kendi client_id'sine ait kayıtları döndürür —
            -- MCP token'ının (`sub="mcp"`, chat scope'u YOK) client_credentials
            -- token'ıyla açılmış chat job'larının TAM cevap metnini okuması
            -- bu kolonla engellenir. NULL = bu kolondan önce oluşmuş kayıt;
            -- fail-closed, hiçbir istemciye görünmez.
            client_id      TEXT,
            -- RCC-JOBCANCEL-1: `POST /jobs/{id}/cancel`'ın job_type'a göre
            -- dallanması için gereken hedef bilgisi. chat job'ları
            -- conversation_id taşır (→ Bridge session_id türetimi,
            -- `features/remote_cc/session_naming.py`); backlog_run job'ları
            -- project_id taşır (→ `runtime_state.request_backlog_cancel`).
            -- İkisi de bu özellikten ÖNCE oluşmuş kayıtlarda NULL —
            -- `_job_cancel.py` bunu null-safe ele alır (detail mesajıyla
            -- best-effort'a düşer, hata fırlatmaz).
            conversation_id TEXT,
            project_id     TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_remote_cc_jobs_created ON remote_cc_jobs(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_remote_cc_jobs_status  ON remote_cc_jobs(status);

        -- ── Remote CC client_credentials başarısız deneme kilidi — RCC-6 ──
        -- `totp_lockouts` ile aynı atomik UPSERT deseni, escalasyon YOK
        -- (research doc §4 katman 5 yalnızca "geçici kilit" istiyor).
        -- Anahtar: istemci IP'si (client_id değil — kimlik doğrulanmadan önce
        -- güvenilir tek eksen budur, bkz. store/repositories/remote_cc_auth_repo.py).
        CREATE TABLE IF NOT EXISTS remote_cc_auth_lockouts (
            ip           TEXT PRIMARY KEY,
            fail_count   INTEGER DEFAULT 0,
            locked_until REAL DEFAULT 0
        );
        """)


_MIGRATE_SCHEDULED_TASKS_COLUMNS: dict[str, str] = {
    "status":       "TEXT DEFAULT 'scheduled'",
    "deleted_at":   "REAL",
    "project_id":   "TEXT",
    "scope":        "TEXT DEFAULT 'global'",
    "output":       "TEXT",
    "error_detail": "TEXT",
}


def _migrate_scheduled_tasks(con: sqlite3.Connection) -> None:
    """scheduled_tasks tablosuna soft-delete kolonlarını ekle (idempotent)."""
    for col, definition in _MIGRATE_SCHEDULED_TASKS_COLUMNS.items():
        if col not in _MIGRATE_SCHEDULED_TASKS_COLUMNS:
            raise ValueError(f"Bilinmeyen migration kolonu: {col!r}")
        ddl = f"ALTER TABLE scheduled_tasks ADD COLUMN {col} {definition}"  # col whitelist'te
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            msg = str(e)
            if "already exists" not in msg and "duplicate column name" not in msg:
                raise  # beklenmedik hata — yutma


_MIGRATE_REMOTE_BANS_COLUMNS: dict[str, str] = {
    "fail_count": "INTEGER DEFAULT 0",
    "reject_count": "INTEGER DEFAULT 0",
    "permanent": "INTEGER DEFAULT 0",
}


def _migrate_remote_bans(con: sqlite3.Connection) -> None:
    """remote_bans tablosuna 3-deneme-once-ban sayaç kolonunu ekle (idempotent)."""
    for col, definition in _MIGRATE_REMOTE_BANS_COLUMNS.items():
        if col not in _MIGRATE_REMOTE_BANS_COLUMNS:
            raise ValueError(f"Bilinmeyen migration kolonu: {col!r}")
        ddl = f"ALTER TABLE remote_bans ADD COLUMN {col} {definition}"  # col whitelist'te
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            msg = str(e)
            if "already exists" not in msg and "duplicate column name" not in msg:
                raise  # beklenmedik hata — yutma


_MIGRATE_REMOTE_CC_JOBS_COLUMNS: dict[str, str] = {
    "client_id": "TEXT",
    "conversation_id": "TEXT",
    "project_id": "TEXT",
}


def _migrate_remote_cc_jobs(con: sqlite3.Connection) -> None:
    """remote_cc_jobs tablosuna sahiplik + cancel hedef kolonlarını ekle (idempotent).

    RCC-JOBOWN-1: `client_id`. RCC-JOBCANCEL-1: `conversation_id`/`project_id`
    (bkz. CREATE TABLE yorumu) — eski satırlarda üçü de NULL kalır.
    """
    for col, definition in _MIGRATE_REMOTE_CC_JOBS_COLUMNS.items():
        if col not in _MIGRATE_REMOTE_CC_JOBS_COLUMNS:
            raise ValueError(f"Bilinmeyen migration kolonu: {col!r}")
        ddl = f"ALTER TABLE remote_cc_jobs ADD COLUMN {col} {definition}"  # col whitelist'te
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            msg = str(e)
            if "already exists" not in msg and "duplicate column name" not in msg:
                raise  # beklenmedik hata — yutma


# EXEC-TOKEN-RECORD-1 — task_token_usage deneme ölçümü. Hepsi NULL'a izin verir: eski
# satırlar ve ölçüm taşımayan kayıtçılar (tarayıcı, rcc sohbeti) değişmeden çalışır.
#   attempt       — maddenin bu koşudaki kaçıncı denemesi (1'den)
#   outcome       — "ok" | "blocked" | "failed:<tür>[:<neden>]"
#   num_turns     — CLI'nin tur sayısı (bütün result olaylarının toplamı)
#   ctx_first/ctx_last — ana döngünün ilk / son API çağrısının girdi bağlamı (token)
#   cost_usd      — CLI'nin oturum maliyet tahmini (alt ajanlar dahil; ana satırda)
#   context_flags — oturumun bağlam bayrakları ("minimal", "exclude_dynamic" …; A/B kolu)
_MIGRATE_TASK_TOKEN_USAGE_COLUMNS: dict[str, str] = {
    "attempt": "INTEGER",
    "outcome": "TEXT",
    "num_turns": "INTEGER",
    "ctx_first": "INTEGER",
    "ctx_last": "INTEGER",
    "cost_usd": "REAL",
    "context_flags": "TEXT",
}


def _migrate_task_token_usage(con: sqlite3.Connection) -> None:
    """task_token_usage tablosuna deneme ölçümü kolonlarını ekle (idempotent)."""
    for col, definition in _MIGRATE_TASK_TOKEN_USAGE_COLUMNS.items():
        if col not in _MIGRATE_TASK_TOKEN_USAGE_COLUMNS:
            raise ValueError(f"Bilinmeyen migration kolonu: {col!r}")
        ddl = f"ALTER TABLE task_token_usage ADD COLUMN {col} {definition}"  # col whitelist'te
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            msg = str(e)
            if "already exists" not in msg and "duplicate column name" not in msg:
                raise  # beklenmedik hata — yutma


# CAL-RECUR-MISSED-1 — aylık tekrarın asıl günü. Kısa ayda kırpılan oluşum
# (31 Ocak → 28 Şubat) sonraki aylara kırpılmış günü taşımasın diye saklanır.
# Mevcut satırlar `event_time`'ın yerel gününden doldurulur; zaten kırpılmış
# bir aylık satırın asıl günü bilinemez (28'de kalır), yeni oluşturulanlar doğru.
_MIGRATE_CALENDAR_EVENTS_COLUMNS: dict[str, str] = {
    "anchor_day": "INTEGER",
}


def _migrate_calendar_events(con: sqlite3.Connection) -> None:
    """calendar_events.anchor_day ekle + boş satırları doldur (idempotent, veri silmez)."""
    for col, definition in _MIGRATE_CALENDAR_EVENTS_COLUMNS.items():
        if col not in _MIGRATE_CALENDAR_EVENTS_COLUMNS:
            raise ValueError(f"Bilinmeyen migration kolonu: {col!r}")
        ddl = f"ALTER TABLE calendar_events ADD COLUMN {col} {definition}"  # col whitelist'te
        try:
            con.execute(ddl)
        except sqlite3.OperationalError as e:
            msg = str(e)
            if "already exists" not in msg and "duplicate column name" not in msg:
                raise  # beklenmedik hata — yutma

    rows = con.execute(
        "SELECT id, event_time FROM calendar_events WHERE anchor_day IS NULL"
    ).fetchall()
    if not rows:
        return
    try:
        tz: datetime.tzinfo = ZoneInfo(settings.timezone)
    except Exception as e:
        logger.warning("Geçersiz TIMEZONE (%s), UTC ile dolduruluyor: %s", settings.timezone, e)
        tz = datetime.timezone.utc
    con.executemany(
        "UPDATE calendar_events SET anchor_day=? WHERE id=? AND anchor_day IS NULL",
        [(datetime.datetime.fromtimestamp(r["event_time"], tz).day, r["id"]) for r in rows],
    )
    logger.info("CAL-RECUR-MISSED-1 migration: %d etkinliğe anchor_day yazıldı", len(rows))


# BUG-DATA-4 — `PRAGMA foreign_keys` bu projede uzun süre kapalı çalıştı; şemadaki
# REFERENCES bildirimleri uygulanmadığı için silinen ebeveynlerin ardında yetim
# satırlar birikti. Pragma artık açık (store/_connection.py) ama SQLite mevcut
# satırları geriye dönük denetlemez — bu birikmiş artığı bir kez temizliyoruz.
# (çocuk_tablo, kolon, ebeveyn_tablo) — hepsi sabit, kullanıcı girdisi değil.
_ORPHAN_FK_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("work_plans", "project_id", "projects"),
    ("agent_runs", "project_id", "projects"),
    ("agent_runs", "task_id", "scheduled_tasks"),
    ("remote_cc_jobs", "run_id", "agent_runs"),
)


def _migrate_orphan_fk_rows(con: sqlite3.Connection) -> None:
    """Var olmayan ebeveyne işaret eden kolonları NULL'a çeker (idempotent).

    Satırın kendisi silinmez: work_plans ve agent_runs geçmiş/denetim verisidir,
    yalnızca kopuk referans temizlenir.
    """
    for child, col, parent in _ORPHAN_FK_COLUMNS:
        sql = (
            f"UPDATE {child} SET {col}=NULL "  # noqa: S608 — adlar sabit demetten
            f"WHERE {col} IS NOT NULL "
            f"AND {col} NOT IN (SELECT id FROM {parent})"
        )
        cur = con.execute(sql)
        if cur.rowcount > 0:
            logger.info(
                "BUG-DATA-4 migration: %s.%s — %d yetim referans NULL'landı",
                child, col, cur.rowcount,
            )


def init_db_migrations() -> None:
    """init_db() sonrası çalışan incremental migration'lar — idempotent."""
    with _conn() as con:
        _migrate_scheduled_tasks(con)
        _migrate_remote_bans(con)
        _migrate_remote_cc_jobs(con)
        _migrate_task_token_usage(con)
        _migrate_calendar_events(con)
        _migrate_orphan_fk_rows(con)


async def db_ping() -> bool:
    """DB bağlantısı sağlıklı mı? /health endpoint'i için."""
    def _check():
        with _conn() as con:
            con.execute("SELECT 1")
    try:
        await asyncio.to_thread(_check)
        return True
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════
# Repository re-export'ları — geriye dönük uyum
# Tüm `from ..store import sqlite_store as db; db.<fn>()` çağrıları
# değişmeden çalışmaya devam eder.
# ══════════════════════════════════════════════════════════════════

from .repositories.project_repo import (  # noqa: E402, F401
    slugify_project_name,
    _PROJECT_ID_RE,
    _sync_project_create,
    _sync_project_get,
    _sync_project_list,
    _sync_project_update_status,
    _sync_project_delete,
    _sync_project_update_metadata,
    project_create,
    project_get,
    project_list,
    project_update_status,
    project_delete,
    project_update_metadata,
)

from .repositories.plan_repo import (  # noqa: E402, F401
    _sync_plan_create,
    _sync_plan_get,
    _sync_plan_list,
    _sync_plan_complete,
    _sync_plan_delete,
    plan_create,
    plan_get,
    plan_list,
    plan_complete,
    plan_delete,
)

from .repositories.event_repo import (  # noqa: E402, F401
    _sync_event_create,
    _sync_event_get,
    _sync_event_list_upcoming,
    _sync_event_mark_notified,
    _sync_event_reschedule,
    _sync_event_delete,
    _sync_events_due_for_reminder,
    _sync_events_missed_recurring,
    event_create,
    event_get,
    event_list_upcoming,
    event_mark_notified,
    event_reschedule,
    event_delete,
    events_due_for_reminder,
    events_missed_recurring,
)

from .repositories.task_repo import (  # noqa: E402, F401
    _sync_task_create,
    _sync_task_get,
    _sync_task_list_active,
    _sync_task_deactivate,
    _sync_task_activate,
    _sync_task_delete,
    _sync_task_list_all,
    _sync_task_find_by_prefix,
    _sync_task_update_last_run,
    _sync_task_soft_delete,
    _sync_task_update_status,
    task_create,
    task_get,
    task_list_active,
    task_deactivate,
    task_activate,
    task_delete,
    task_list_all,
    task_find_by_prefix,
    task_update_last_run,
    task_soft_delete,
    task_update_status,
)

from .repositories.message_repo import (  # noqa: E402, F401
    _sync_message_log,
    _sync_message_list,
    _sync_message_count,
    _sync_message_count_since,
    _sync_session_summary_save,
    _sync_session_summaries_list,
    _sync_bridge_call_log,
    _sync_bridge_calls_list,
    message_log,
    message_list,
    message_count,
    session_summary_save,
    session_summaries_list,
    bridge_call_log,
    bridge_calls_list,
)

from .repositories.totp_repo import (  # noqa: E402, F401
    _sync_totp_get_lockout,
    _sync_totp_record_failure,
    _sync_totp_reset_lockout,
    totp_get_lockout,
    totp_record_failure,
    totp_reset_lockout,
)

from .repositories.dedup_repo import (  # noqa: E402, F401
    _sync_dedup_is_seen,
    _sync_dedup_load_recent,
    dedup_is_seen,
    dedup_load_recent,
)

from .repositories.settings_repo import (  # noqa: E402, F401
    _sync_user_setting_get,
    _sync_user_setting_set,
    _sync_user_settings_get_all,
    _sync_user_setting_delete,
    user_setting_get,
    user_setting_set,
    user_settings_get_all,
    user_setting_delete,
)

from .repositories.remote_ban_repo import (  # noqa: E402, F401
    _sync_remote_ban_force,
    _sync_remote_ban_get,
    _sync_remote_ban_is_permanent,
    _sync_remote_ban_list_active,
    _sync_remote_ban_record_failure,
    _sync_remote_ban_reject,
    _sync_remote_ban_reset,
    remote_ban_force,
    remote_ban_get,
    remote_ban_is_permanent,
    remote_ban_list_active,
    remote_ban_record_failure,
    remote_ban_reject,
    remote_ban_reset,
)

from .repositories.agent_run_repo import (  # noqa: E402, F401
    _sync_agent_run_create,
    _sync_agent_run_update_status,
    _sync_agent_run_get,
    _sync_agent_run_list,
    _sync_agent_run_cancel,
    _sync_agent_run_list_active,
    _sync_agent_run_list_by_project,
    _sync_agent_run_latest_running,
    _sync_agent_run_running_exists,
    agent_run_create,
    agent_run_update_status,
    agent_run_get,
    agent_run_list,
    agent_run_cancel,
    agent_run_list_active,
    agent_run_list_by_project,
    agent_run_latest_running,
    agent_run_running_exists,
)

from .repositories.retention_repo import (  # noqa: E402, F401
    RETENTION_POLICIES,
    RetentionPolicy,
    _sync_prune_expired,
    prune_expired,
)

from .repositories.remote_cc_job_repo import (  # noqa: E402, F401
    _sync_remote_cc_job_create,
    _sync_remote_cc_job_update_status,
    _sync_remote_cc_job_get,
    _sync_remote_cc_job_list,
    remote_cc_job_create,
    remote_cc_job_update_status,
    remote_cc_job_get,
    remote_cc_job_list,
)
