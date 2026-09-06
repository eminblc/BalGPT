"""BacklogExecutorAgent — BACKLOG item'larını Bridge üzerinden implement eder.

Her item için Bridge /query endpoint'ine implementation promptu gönderir.
Paralel çalışma asyncio.Semaphore ile sınırlanır.

SRP: Yalnızca orchestration ve Bridge iletişimi — parse/güncelleme parser.py'de.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from pathlib import Path
from typing import TypedDict

import httpx

from ...config import get_settings
from ...store.repositories.project_repo import project_get
from ..orchestrator.core import AgentLifecycleManager
from ._failures import FailureClassifier, FailureKind, FailureVerdict, RunAbort
from .parser import BacklogItem, BacklogParser

logger = logging.getLogger(__name__)

# Bridge'in HTTP 200 + boş `answer` ile sahte tamamlama döndürmesini engellemek
# için minimum kabul edilebilir cevap uzunluğu. Claude Code gerçek iş yaptığında
# en azından bir özet cümle (>= ~40 karakter) döner; bunun altı sessiz exit kabul
# edilir ve item failed olarak işaretlenir.
_MIN_ANSWER_LEN = 40

# EXEC-TIMEOUT-1: Tek bir backlog item'ının Bridge üzerinde çalışabileceği azami süre.
# 30 dk'dan 60 dk'ya çıkarıldı — büyük/karmaşık item'lar (çok dosyalı refactor, geniş
# test suite'i) 30 dk sınırında yarım kalıp failed işaretleniyordu. httpx client
# timeout'u Bridge'e gönderilen timeout_ms ile birebir eşleşmeli, aksi halde client
# Bridge'den önce timeout olur (veya tam tersi, Bridge süresiz beklenir).
_ITEM_TIMEOUT_SECONDS = 3600

# CONC-PROJ-1: Proje bazlı serialization. Eskiden tek process-wide asyncio.Lock
# vardı — bu, farklı projeler için başlatılan executor'ları da birbirinin
# ardına kuyruklu yordu (99-root çalışırken başka bir proje başlatılamıyordu).
# Artık her proje kendi Lock'unu alır: aynı projenin run()'ları hâlâ seri
# çalışır (aynı BACKLOG.md/progress dosyasına yazma race'i engellenir — bkz.
# "Tümü" dosya seçiminde menu.py'nin attığı ardışık POST'lar), ama farklı
# projelerin run()'ları birbirini beklemeden paralel ilerleyebilir.
_RUN_LOCKS: dict[str, asyncio.Lock] = {}


def _get_run_lock(project_id: str) -> asyncio.Lock:
    """Proje için asyncio.Lock döndürür; yoksa oluşturur.

    dict.setdefault + get, aralarında await olmadan çalıştığı için CPython
    GIL altında atomik — eşzamanlı coroutine'ler arasında race oluşmaz.
    """
    lock = _RUN_LOCKS.get(project_id)
    if lock is None:
        lock = asyncio.Lock()
        _RUN_LOCKS[project_id] = lock
    return lock


def _progress_file_path(project_id: str) -> Path:
    """Projeye özel ilerleme dosyasının yolunu döndürür.

    CONC-PROJ-1: Eskiden tek global data/backlog_progress.json vardı — iki
    proje paralel çalışınca aynı dosyaya yazıp birbirini eziyordu. project_id
    zaten DB'de slugify_project_name() ile üretilmiş dosya-sistemi-güvenli bir
    slug olduğu için doğrudan dosya adına gömülebilir.
    """
    data_dir = Path(__file__).parent.parent.parent.parent.parent / "data"
    return data_dir / f"backlog_progress_{project_id}.json"


def _resolve_model(model: str | None) -> str:
    """Alias'ı ("haiku"|"sonnet"|"sonnet5"|"opus"|"opus5"|"fable") tam model ID'sine çevir.

    Tek doğruluk kaynağı llm_factory.resolve_model_alias — alias listesi
    iki yerde ayrı ayrı bakım gerektirmez.
    """
    from ...adapters.llm.llm_factory import resolve_model_alias
    return resolve_model_alias(model)


# EXEC-LIMIT-GUARD-1: Bilinen Claude kota/limit duyurusu kalıpları.
# CLI kotası bitince STATUS satırı olmayan, 40+ karakterlik bir limit mesajı
# dönebiliyor; uzunluk-eşiği fallback'i bunu "done" sayıyordu
# (2026-07-10 ARCH-DIP-PRISMA-002 sahte-done vakası). STATUS: ok yoksa bu
# kalıplarla eşleşen yanıt failed kabul edilir.
_LIMIT_MESSAGE_RE = re.compile(
    r"usage limit reached"
    r"|\b(?:5-hour|session|weekly|monthly|daily) limit reached"
    r"|you'?(?:ve| have) reached your"
    r"|credit balance is too low"
    r"|out of extra usage"
    r"|limit will reset"
    r"|upgrade to (?:pro|max)",
    re.IGNORECASE,
)

# Gerçek bir iş özetinin içinde 'limit reached' geçme ihtimaline karşı yalnızca
# kısa yanıtlar taranır: kota duyuruları tek-iki satırlık kısa metinlerdir.
_LIMIT_MESSAGE_MAX_LEN = 400


def _looks_like_limit_message(answer: str) -> bool:
    """Yanıt, iş özeti değil bilinen bir kota/limit duyurusu gibi mi görünüyor?"""
    return len(answer) <= _LIMIT_MESSAGE_MAX_LEN and bool(_LIMIT_MESSAGE_RE.search(answer))


def _extract_status(answer: str) -> str:
    """Cevabın son boş olmayan satırındaki STATUS sözleşme değerini döndürür.

    Dönüş: "ok" | "failed" | "" (STATUS satırı yok/uyumsuz).
    Model satırı `**STATUS: ok**` gibi markdown ile sarabildiği için
    baş/son süsleme karakterleri toleranslı soyulur.
    """
    for line in reversed(answer.splitlines()):
        stripped = line.strip().strip("*_`").strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "STATUS: OK":
            return "ok"
        if upper == "STATUS: FAILED":
            return "failed"
        return ""
    return ""


class ExecutorResult(TypedDict):
    project_id: str
    prefix: str
    total: int
    completed: int
    failed: int
    skipped: int
    run_id: str
    # RCC-BACKLOG-FK-1: lifecycle'ın ürettiği `agent_runs.id`. `run_id` yalnızca
    # progress-dosyası UUID'sidir ve agent_runs'ta YOKTUR — remote_cc_jobs.run_id
    # (REFERENCES agent_runs(id)) sütununa yazılacak değer BUDUR.
    agent_run_id: str


class BacklogExecutorAgent:
    """BACKLOG item'larını sırayla veya paralel olarak Bridge'e gönderir.

    DIP: settings ve repo bağımlılıkları factory/accessor üzerinden alınır;
    concrete sınıflara doğrudan bağımlılık yoktur.
    """

    async def run(
        self,
        project_id: str,
        prefix: str = "",
        max_items: int = 0,
        parallel: int = 2,
        dry_run: bool = False,
        model: str | None = None,
        backlog_path: str | None = None,
        effort: str | None = None,
        thinking: bool = False,
    ) -> ExecutorResult:
        """BACKLOG item'larını çalıştır.

        Args:
            project_id:   DB'deki proje ID'si.
            prefix:       Yalnızca bu prefix'li item'ları işle (boşsa tümü).
            max_items:    Tek çalışmada işlenecek maksimum item sayısı (0 = tümü).
            parallel:     Eşzamanlı Bridge istekleri (Semaphore büyüklüğü).
            dry_run:      True ise Bridge'e istek atmadan item'ları done olarak işaretle.
            model:        Opsiyonel model alias ("haiku" | "sonnet" | "sonnet5" | "opus" | "opus5" | "fable")
                          veya tam ad. Verilmezse Claude Code CLI varsayılan modeli kullanır.
            backlog_path: Belirli BACKLOG.md dosyasının tam yolu. None → proje kökündeki BACKLOG.md.
            effort:       Opsiyonel Claude Code CLI effort seviyesi
                          ("low" | "medium" | "high" | "max").
            thinking:     Extended Thinking on/off toggle. False (varsayılan) iken
                          effort seviyesi seçili olsa bile Bridge'e gönderilmez
                          (VS Code UX'iyle birebir aynı davranış).

        Returns:
            ExecutorResult — tamamlama istatistikleri.

        Raises:
            ValueError: Proje DB'de bulunamazsa.
            FileNotFoundError: Projede BACKLOG.md yoksa.
        """
        from ...guards.runtime_state import (
            clear_backlog_cancel,
            enter_backlog_run,
            exit_backlog_run,
            is_backlog_cancel_requested,
        )

        # Kuyruk sayacı + cancel-all-queued semantiği (proje bazlı, CONC-PROJ-1):
        #  - enter_backlog_run(project_id) True döndürdüyse bu run, BU PROJENİN
        #    kuyruğuna giren ilk run'dır → cancel flag'ini temizleyebilir (taze başlangıç).
        #  - False döndürdüyse aynı projenin kuyruğunda bekleyen başka run(lar) var;
        #    cancel state'ini miras alır → flag set ise hemen atlayacak.
        is_first = enter_backlog_run(project_id)
        try:
            # Proje bazlı serialization: aynı proje için birden çok eşzamanlı
            # run() (örn. "Tümü" dosya seçimi aynı projede N paralel
            # BackgroundTask başlatır) burada kuyruğa girer — progress.json +
            # cancel race böylece elenir. Farklı bir projenin run()'ı ayrı bir
            # Lock kullandığı için bunu beklemez.
            async with _get_run_lock(project_id):
                if is_first:
                    clear_backlog_cancel(project_id)
                # Eğer bu run kuyrukta beklerken bir önceki run cancel
                # alıp flag'i set ettiyse, hiç başlamadan dön.
                if is_backlog_cancel_requested(project_id):
                    logger.info(
                        "BacklogExecutorAgent.run: %s — kuyrukta iken cancel "
                        "görüldü, run atlandı (backlog_path=%s).",
                        project_id, backlog_path or "BACKLOG.md",
                    )
                    return ExecutorResult(
                        project_id=project_id,
                        prefix=prefix,
                        total=0,
                        completed=0,
                        failed=0,
                        skipped=0,
                        run_id="",
                        agent_run_id="",
                    )
                return await self._run_locked(
                    project_id, prefix, max_items, parallel, dry_run, model,
                    backlog_path, effort, thinking,
                )
        finally:
            exit_backlog_run(project_id)

    async def _run_locked(
        self,
        project_id: str,
        prefix: str,
        max_items: int,
        parallel: int,
        dry_run: bool,
        model: str | None,
        backlog_path: str | None,
        effort: str | None,
        thinking: bool,
    ) -> ExecutorResult:
        """run()'ın gerçek gövdesi — _RUN_LOCK altında tek seferde bir kez koşar.

        Cancel flag'i artık run() tarafından (kuyruk semantiğine uygun şekilde)
        yönetiliyor; bu metot içeride flag'e dokunmaz, sadece okur.
        """
        started_at = time.time()

        # 1. Proje kontrolü
        project = await project_get(project_id)
        if project is None:
            raise ValueError(f"Proje bulunamadı: {project_id!r}")

        project_root: str = project["path"]

        # 2. BACKLOG.md kontrolü — belirtilen yol varsa kullan, yoksa varsayılan
        resolved_backlog = Path(backlog_path) if backlog_path else Path(project_root) / "BACKLOG.md"
        if not resolved_backlog.exists():
            raise FileNotFoundError(
                f"BACKLOG.md bulunamadı: {resolved_backlog}"
            )

        # 2b. Önceki run'dan kalan in_progress orphan'ları pending'e geri çevir.
        # Çökme/iptal sonucu `- [~]` veya 🔄 prefix'li satırlar kalıyorsa,
        # `get_pending_items` onları görmüyordu (sadece `- [ ]` döndürüyor).
        try:
            BacklogParser().reset_stranded_items(resolved_backlog)
        except Exception as _reset_err:  # noqa: BLE001
            logger.warning(
                "BacklogExecutorAgent.run: stranded item recovery başarısız (%s) — %s",
                resolved_backlog.name, _reset_err,
            )

        # 3. Run kaydı oluştur
        run_id = str(uuid.uuid4())
        lifecycle = AgentLifecycleManager()
        agent_run_id = await lifecycle.start_run(
            agent_type="backlog_executor",
            session_id=f"executor_{project_id}_{prefix or 'all'}",
            project_id=project_id,
            source="internal",
        )
        await lifecycle.mark_running(agent_run_id)

        # 4. Pending item'ları al
        parser = BacklogParser()
        items = parser.get_pending_items(resolved_backlog, prefix)
        if max_items and max_items > 0:
            items = items[:max_items]

        # İlerleme takibi — projeye özel progress dosyasına yaz (status endpoint okur)
        _PROGRESS_FILE = _progress_file_path(project_id)
        import json as _json
        _progress = {
            "run_id":        run_id,
            "project_id":    project_id,
            "backlog_file":  resolved_backlog.name,
            "total_items":   len(items),
            "completed":     0,
            "failed":        0,
            # AUDIT-004: altyapı hatası nedeniyle hiç denenmeden atlanan item'lar.
            "skipped":       0,
            "started_at":    started_at,
            "status":        "running",
        }
        try:
            _PROGRESS_FILE.write_text(_json.dumps(_progress, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

        if not items:
            await lifecycle.mark_completed(agent_run_id, output="0 item — işlenecek görev yok")
            logger.info(
                "BacklogExecutorAgent: %r için pending item bulunamadı (prefix=%r).",
                project_id, prefix,
            )
            # Progress dosyası 'running'de kalmasın — status endpoint'i sonsuza
            # dek koşuyor gösteriyordu (2026-08-16 sampleapp, prefix='STRUCT-').
            try:
                _progress.update({"status": "completed"})
                _PROGRESS_FILE.write_text(_json.dumps(_progress, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
            return ExecutorResult(
                project_id=project_id,
                prefix=prefix,
                total=0,
                completed=0,
                failed=0,
                skipped=0,
                run_id=run_id,
                agent_run_id=agent_run_id,
            )

        # 5. Paralel çalıştır
        sem = asyncio.Semaphore(parallel)
        file_lock = asyncio.Lock()  # BACKLOG.md concurrent yazma koruması
        progress_lock = asyncio.Lock()  # progress.json eşzamanlı yazma koruması
        resolved_model = _resolve_model(model)
        # Effort whitelist — geçersiz/None → "" (Bridge body'ye eklenmez)
        resolved_effort = effort if effort in {"low", "medium", "high", "max"} else ""
        # Thinking off iken effort gönderilmez (VS Code UX'iyle birebir aynı)
        effective_effort = resolved_effort if thinking else ""
        # AUDIT-004: ilk altyapı hatasında set edilir; kuyrukta bekleyen item'lar
        # BACKLOG.md'ye hiç dokunmadan atlanır.
        abort = RunAbort()
        tasks = [
            self._execute_item(
                item, resolved_backlog, project_root, sem, dry_run, file_lock,
                _progress, _PROGRESS_FILE, progress_lock, resolved_model,
                effective_effort, bool(thinking), run_id, project_id, abort,
            )
            for item in items
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 6. Sonuçları say
        completed = sum(1 for r in results if r is True)
        failed = sum(1 for r in results if r is False or isinstance(r, Exception))
        skipped = len(items) - completed - failed
        # AUDIT-004: altyapı hatası koşuyu iptal ettiyse run 'failed' kapanır;
        # denenmemiş item'lar skipped'tır ve BACKLOG.md'de pending kalmıştır.
        aborted = abort.triggered

        # Progress.json'u kapanış durumuna göre güncelle
        try:
            _progress.update({
                "completed": completed,
                "failed":    failed,
                "skipped":   skipped,
                "status":    "failed" if aborted else "completed",
            })
            if aborted:
                _progress["error"] = abort.reason
            _PROGRESS_FILE.write_text(_json.dumps(_progress, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

        summary = (
            f"completed={completed} failed={failed} skipped={skipped} total={len(items)}"
        )
        if aborted:
            summary = f"aborted ({abort.reason}) — {summary}"
            await lifecycle.mark_failed(agent_run_id, error_msg=summary)
            logger.error("BacklogExecutorAgent.run: %s — %s", project_id, summary)
        else:
            await lifecycle.mark_completed(agent_run_id, output=summary)
            logger.info("BacklogExecutorAgent.run: %s — %s", project_id, summary)

        # BACKLOG.md dışındaki dosyalar tamamen bitince backlog_dones/ klasörüne taşı.
        # İptal edilmiş koşuda arşivleme yapılmaz — item'lar denenmedi.
        if not aborted:
            self._maybe_archive_backlog(resolved_backlog, project_root, parser)

        # Kapanış bildirimi — tüm işler bittikten sonra tek seferde
        try:
            from ...adapters.messenger import get_messenger
            from ...config import settings
            from ...i18n import t

            lang     = "tr"
            owner    = settings.owner_id
            duration = max(1, int((time.time() - started_at) / 60))
            project_name = project.get("name") or project_id
            if aborted:
                text = t(
                    "backlog.run_aborted",
                    lang,
                    project=project_name,
                    reason=abort.reason,
                    completed=completed,
                    total=len(items),
                    skipped=skipped,
                    minutes=duration,
                )
            else:
                text = t(
                    "backlog.done_summary",
                    lang,
                    project=project_name,
                    completed=completed,
                    total=len(items),
                    failed=failed,
                    minutes=duration,
                )
            await get_messenger().send_text(owner, text)
        except Exception as _notify_err:
            logger.warning("BacklogExecutorAgent: bildirim gönderilemedi: %s", _notify_err)

        return ExecutorResult(
            project_id=project_id,
            prefix=prefix,
            total=len(items),
            completed=completed,
            failed=failed,
            skipped=skipped,
            run_id=run_id,
            agent_run_id=agent_run_id,
        )

    async def _execute_item(
        self,
        item: BacklogItem,
        backlog_path: Path,
        project_root: str,
        sem: asyncio.Semaphore,
        dry_run: bool,
        file_lock: asyncio.Lock,
        progress: dict,
        progress_file: Path,
        progress_lock: asyncio.Lock,
        model: str = "",
        effort: str = "",
        thinking: bool = False,
        run_id: str = "",
        project_id: str = "",
        abort: RunAbort | None = None,
    ) -> bool | None:
        """Tek bir BACKLOG item'ını işle.

        Args:
            item:          İşlenecek BacklogItem.
            backlog_path:  BACKLOG.md dosyasının Path'i.
            project_root:  Proje kök dizini.
            sem:           Eşzamanlılık sınırlayıcı Semaphore.
            dry_run:       True ise Bridge çağrısı yapılmadan done olarak işaretlenir.
            file_lock:     BACKLOG.md dosyasına eşzamanlı yazma koruması için Lock.
            progress:      Paylaşılan ilerleme dict'i (run() tarafından oluşturulur).
            progress_file: progress.json Path'i.
            progress_lock: progress dict/dosyasına eşzamanlı erişim kilidi.
            model:         Bridge'e gönderilecek Claude Code CLI model ID'si (alias çözülmüş).
                           Boş string → Bridge default'unu kullanır.
            project_id:    CONC-PROJ-1 — proje bazlı cancel flag kontrolü için.
            abort:         AUDIT-004 — koşu düzeyinde iptal bayrağı. Set ise item
                           hiç denenmeden atlanır; altyapı hatasında bu item set eder.

        Returns:
            True → başarı, False → item hatası, None → iptal/altyapı hatası
            nedeniyle atlandı (failed sayılmaz; BACKLOG satırı pending kalır).
        """
        abort = abort if abort is not None else RunAbort()
        async with sem:
            from ...guards.runtime_state import is_backlog_cancel_requested
            if is_backlog_cancel_requested(project_id):
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s — iptal nedeniyle atlandı",
                    item["item_id"],
                )
                return None

            # AUDIT-004: Önceki bir item altyapı hatası aldıysa (kota bitti,
            # Bridge düştü, OAuth bozuk) bu item'ı denemenin anlamı yok —
            # denenirse sayacı boşuna artar ve [!] kilidine yaklaşır.
            if abort.triggered:
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s — koşu iptali (%s) "
                    "nedeniyle atlandı, item'a dokunulmadı.",
                    item["item_id"], abort.reason,
                )
                return None

            parser = BacklogParser()
            async with file_lock:
                parser.mark_in_progress(backlog_path, item["item_id"])

            if dry_run:
                async with file_lock:
                    parser.mark_done(backlog_path, item["item_id"])
                async with progress_lock:
                    progress["completed"] += 1
                    try:
                        import json as _json
                        progress_file.write_text(_json.dumps(progress, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s dry_run ile done.",
                    item["item_id"],
                )
                return True

            try:
                settings = get_settings()
                prompt = self._build_prompt(item, project_root)
                url = f"{settings.claude_bridge_url}/query"
                headers = {
                    "X-Api-Key": settings.api_key.get_secret_value(),
                    "Content-Type": "application/json",
                }
                # Bridge allowedRoots yalnızca ROOT_DIR altındaki yolları kabul eder.
                # Harici projeler için project_path gönderilmez; Bridge active_context.json
                # üzerinden active_root_project.path'i zaten kullanır.
                _root_dir = Path(__file__).parent.parent.parent.parent.parent
                body: dict = {
                    "session_id": f"executor_{item['item_id']}",
                    "message": prompt,
                    "init_prompt": "",
                    "silent": True,
                    # PERF-INIT-1: Bridge'in 15KB'lık agentIntro init prompt'unu atla —
                    # executor prompt'u zaten dosya bağlamını + kuralları kendi sağlıyor.
                    "bare": True,
                    # EXEC-TIMEOUT-1: Bridge'in global 30dk varsayılanı yerine executor'a
                    # özgü 60dk sınırı kullanılsın.
                    "timeout_ms": _ITEM_TIMEOUT_SECONDS * 1000,
                }
                if model:
                    body["model"] = model
                # Effort + thinking iki bağımsız ayar: thinking off iken Bridge'e
                # effort gönderilmez (yukarıda effective_effort=""ye düşürüldü).
                if effort and thinking:
                    body["effort"] = effort
                    body["thinking"] = True
                _pp = Path(project_root).resolve()
                if str(_pp).startswith(str(_root_dir.resolve()) + "/") or _pp == _root_dir.resolve():
                    body["project_path"] = str(_pp)
                # +60s buffer: Bridge'in kendi timeout_ms süresi dolup temiz bir hata
                # dönmesine fırsat ver; client bundan önce kesmesin.
                async with httpx.AsyncClient(timeout=_ITEM_TIMEOUT_SECONDS + 60.0) as client:
                    response = await client.post(url, json=body, headers=headers)

                if response.status_code != 200:
                    # AUDIT-004: 401/5xx gibi altyapı kodları item'ın suçu değil.
                    verdict = FailureClassifier().classify_http_status(response.status_code)
                    logger.error(
                        "BacklogExecutorAgent._execute_item: %s — HTTP %d (%s hatası)",
                        item["item_id"], response.status_code, verdict.kind.value,
                    )
                    return await self._handle_failure(
                        verdict, item, backlog_path, parser, file_lock,
                        progress, progress_file, progress_lock, abort,
                    )

                # HTTP 200 yeterli değil: Bridge, Claude Code CLI exit code 0 ile
                # boş cevap verirse de 200 döner (server.js:988). Sahte tamamlamayı
                # önlemek için response body'sini doğrula.
                try:
                    payload = response.json()
                except Exception as parse_err:  # noqa: BLE001
                    logger.error(
                        "BacklogExecutorAgent._execute_item: %s — JSON parse hatası: %s",
                        item["item_id"], parse_err,
                    )
                    return await self._handle_failure(
                        FailureVerdict(FailureKind.ITEM, f"JSON parse: {parse_err}"),
                        item, backlog_path, parser, file_lock,
                        progress, progress_file, progress_lock, abort,
                    )

                answer = (payload.get("answer") or "").strip()
                cancelled = bool(payload.get("cancelled"))
                # EXEC-PROMPT-001: Prompt sözleşmesi modelden son satırda
                # `STATUS: ok` veya `STATUS: failed` ister. Bu satır mevcutsa
                # mekanik olarak okunur; yoksa eski davranış (uzunluk eşiği)
                # geriye-uyumluluk için korunur. Açık `STATUS: ok` varken kısa
                # ama geçerli bir özet uzunluk eşiğine takılmaz.
                status = _extract_status(answer)
                status_failed = status == "failed"
                status_ok = status == "ok"
                # EXEC-LIMIT-GUARD-1: STATUS: ok yokken yanıt bilinen bir kota
                # duyurusuysa "done" sayma — uzunluk eşiğini geçse bile failed.
                limit_hit = not status_ok and _looks_like_limit_message(answer)
                if cancelled or status_failed or limit_hit or (
                    not status_ok and len(answer) < _MIN_ANSWER_LEN
                ):
                    logger.error(
                        "BacklogExecutorAgent._execute_item: %s — Bridge boş/eksik yanıt, "
                        "STATUS: failed veya kota/limit mesajı döndü (cancelled=%s, "
                        "answer_len=%d, status_failed=%s, limit_hit=%s). "
                        "Sahte tamamlama önlendi.",
                        item["item_id"], cancelled, len(answer), status_failed, limit_hit,
                    )
                    # AUDIT-004: kota/limit duyurusu koşu düzeyinde bir hatadır —
                    # item'ın sayacına yazılırsa kota bitmiş bir koşuda sırayla
                    # tüm item'lar [!] kilidine düşer. Diğerleri (STATUS: failed,
                    # boş/iptal yanıt) gerçek item hatasıdır.
                    verdict = (
                        FailureClassifier().classify_limit_message()
                        if limit_hit
                        else FailureVerdict(
                            FailureKind.ITEM,
                            f"cancelled={cancelled} status_failed={status_failed} "
                            f"answer_len={len(answer)}",
                        )
                    )
                    return await self._handle_failure(
                        verdict, item, backlog_path, parser, file_lock,
                        progress, progress_file, progress_lock, abort,
                    )

                async with file_lock:
                    parser.mark_done(backlog_path, item["item_id"])
                async with progress_lock:
                    progress["completed"] += 1
                    try:
                        import json as _json
                        progress_file.write_text(_json.dumps(progress, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
                logger.info(
                    "BacklogExecutorAgent._execute_item: %s tamamlandı "
                    "(answer_len=%d, status_ok=%s).",
                    item["item_id"], len(answer), status_ok,
                )
                await self._announce_item_progress(item, progress)
                # TOKEN-PER-ITEM-1: Bridge'den dönen usage verisini kaydet
                await self._record_item_token_usage(item["item_id"], run_id, payload)
                return True

            except Exception as exc:  # noqa: BLE001
                # AUDIT-004: Bridge'e hiç ulaşılamaması (ConnectError vb.) koşu
                # hatasıdır; onun dışındaki istisnalar item hatası sayılır.
                verdict = FailureClassifier().classify_exception(exc)
                logger.exception(
                    "BacklogExecutorAgent._execute_item: %s için istisna (%s hatası) — %s",
                    item["item_id"], verdict.kind.value, exc,
                )
                return await self._handle_failure(
                    verdict, item, backlog_path, parser, file_lock,
                    progress, progress_file, progress_lock, abort,
                )

    async def _handle_failure(
        self,
        verdict: FailureVerdict,
        item: BacklogItem,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: dict,
        progress_file: Path,
        progress_lock: asyncio.Lock,
        abort: RunAbort,
    ) -> bool | None:
        """AUDIT-004: Sınıflandırılmış hatayı doğru yola yönlendir.

        Returns:
            False → item hatası (sayaç arttı, ``failed`` sayılır).
            None  → koşu hatası (item'a dokunulmadı, ``skipped`` sayılır).
        """
        if verdict.aborts_run:
            await self._record_run_failure(
                verdict, item, backlog_path, parser, file_lock,
                progress, progress_file, progress_lock, abort,
            )
            return None
        await self._record_failure(
            item, backlog_path, parser, file_lock,
            progress, progress_file, progress_lock,
        )
        return False

    async def _record_run_failure(
        self,
        verdict: FailureVerdict,
        item: BacklogItem,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: dict,
        progress_file: Path,
        progress_lock: asyncio.Lock,
        abort: RunAbort,
    ) -> None:
        """AUDIT-004: Altyapı hatası — item'ı sayaca yazmadan pending'e geri al.

        Item'ın retry sayacı ARTIRILMAZ: hata item'la ilgili değildir, bu yüzden
        item'ı ``[!]`` kilidine yaklaştırmak yanlış olur (OAuth bozukken tek
        koşuda birden çok item'ın kalıcı kilitlenmesine yol açıyordu). Koşu
        iptal bayrağı set edilir → kalan item'lar hiç denenmeden atlanır.
        """
        abort.trigger(verdict.reason)
        async with file_lock:
            parser.revert_to_pending(backlog_path, item["item_id"])
        async with progress_lock:
            progress["skipped"] = progress.get("skipped", 0) + 1
            progress["error"] = verdict.reason
            try:
                import json as _json
                progress_file.write_text(_json.dumps(progress, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        logger.error(
            "BacklogExecutorAgent._record_run_failure: %s — altyapı hatası (%s); "
            "item sayacına yazılmadı, koşu iptal ediliyor.",
            item["item_id"], verdict.reason,
        )

    async def _record_failure(
        self,
        item: BacklogItem,
        backlog_path: Path,
        parser: BacklogParser,
        file_lock: asyncio.Lock,
        progress: dict,
        progress_file: Path,
        progress_lock: asyncio.Lock,
    ) -> None:
        """Item'ı failed olarak işaretle ve progress.json'ı güncelle.

        SRP: Hata yolu üç ayrı şube tarafından kullanılıyordu (HTTP error,
        boş yanıt doğrulaması, exception). Tek helper hâline alındı.
        """
        async with file_lock:
            parser.mark_failed(backlog_path, item["item_id"])
        async with progress_lock:
            progress["failed"] += 1
            try:
                import json as _json
                progress_file.write_text(_json.dumps(progress, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        await self._announce_item_progress(item, progress)

    async def _announce_item_progress(self, item: BacklogItem, progress: dict) -> None:
        """RVOICE-13: sesli oturuma ara ilerleme bildirimi gönderir (best-effort).

        `VoiceAnnouncer.announce_progress()` pasif modda veya aktif sesli WS
        soketi yokken zaten no-op'tur; burada sadece metni hazırlayıp iletiyoruz.
        Hata durumunda ana yürütme akışını asla bloklamaz/başarısız kılmaz.
        """
        try:
            from ...features.voice.announcer import get_voice_announcer
            from ...i18n import t
            completed = progress.get("completed", 0) + progress.get("failed", 0)
            total = progress.get("total_items", 0)
            text = t(
                "voice.item_progress",
                "tr",
                item=item["item_id"],
                completed=completed,
                total=total,
            )
            await get_voice_announcer().announce_progress(text)
        except Exception as exc:
            logger.debug("BacklogExecutorAgent: sesli ilerleme bildirimi başarısız: %s", exc)

    async def _record_item_token_usage(
        self,
        item_id: str,
        run_id: str,
        payload: dict,
    ) -> None:
        """Bridge yanıtından usage verisini okuyarak task_token_usage tablosuna yazar.

        TOKEN-PER-ITEM-1: hata durumunda sessizce atlar — token kaydı kritik değil.
        """
        usage = payload.get("usage") or {}
        input_tokens: int = usage.get("input_tokens", 0)
        if input_tokens <= 0:
            return  # usage bilgisi yok — eski Bridge sürümü veya dry-run

        try:
            from ...store.repositories import token_stat_repo
            model_id: str = payload.get("model_id") or "(unknown)"
            await token_stat_repo.record_task_usage(
                task_id=item_id,
                task_type="backlog_item",
                run_id=run_id or None,
                model_id=model_id,
                model_name=model_id,
                backend="bridge",
                input_tokens=input_tokens,
                output_tokens=usage.get("output_tokens", 0),
                cache_read=usage.get("cache_read_input_tokens", 0),
                cache_write=usage.get("cache_creation_input_tokens", 0),
            )
        except Exception as _te:
            logger.warning(
                "BacklogExecutorAgent: per-item token kaydı başarısız (%s): %s",
                item_id, _te,
            )

    def _maybe_archive_backlog(
        self,
        backlog_file: Path,
        project_root: str,
        parser: BacklogParser,
    ) -> None:
        """BACKLOG.md dışındaki dosyayı, hiç pending item kalmadıysa backlog_dones/ klasörüne taşır.

        Koşullar:
          - Dosya adı tam olarak "BACKLOG.md" değil (proje ana backlog'u korunur).
          - Dosyada hâlâ `- [ ]` pending item yok (tamamlanmış ya da başarısız olmuş).
        """
        if backlog_file.name == "BACKLOG.md":
            return

        remaining = parser.get_pending_items(backlog_file, prefix="")
        if remaining:
            logger.debug(
                "_maybe_archive_backlog: %s içinde %d pending item kaldı — taşınmıyor",
                backlog_file.name, len(remaining),
            )
            return

        done_dir = Path(project_root) / "backlog_dones"
        try:
            done_dir.mkdir(parents=True, exist_ok=True)
            dest = done_dir / backlog_file.name
            # Aynı isimli dosya zaten varsa üzerine yaz
            backlog_file.rename(dest)
            logger.info(
                "_maybe_archive_backlog: %s → backlog_dones/%s",
                backlog_file.name, backlog_file.name,
            )
        except Exception as _err:
            logger.warning(
                "_maybe_archive_backlog: taşıma başarısız %s — %s",
                backlog_file.name, _err,
            )

    def _build_prompt(self, item: BacklogItem, project_root: str) -> str:
        """Bridge'e gönderilecek implementation promptunu oluştur.

        Args:
            item:         Implement edilecek BacklogItem.
            project_root: Proje kök dizini (context için).

        Returns:
            Prompt metni.
        """
        comments_path = str(Path(project_root) / "EXECUTORS_COMMENTS.md")
        return (
            f"Proje: `{project_root}`\n\n"
            f"Görev:\n{item['text']}\n\n"
            f"Kurallar:\n"
            f"- Minimal değişiklik yap. Yalnızca görev için gerekli olanı düzenle.\n"
            f"- İş bitiminde 1–3 cümlelik ANLAMLI özet yaz: ne değiştirdiğini, hangi dosyaları "
            f"etkilediğini ya da yapılamadıysa nedenini (engel, eksik bilgi, halüsinasyon) net "
            f"açıkla. \"yapıldı.\" / \"yapılamadı.\" gibi tek kelimelik cevaplar YASAK — "
            f"yanıtın < 40 karakter ise executor item'ı failed kabul eder.\n"
            f"- Mesajın SON SATIRI mutlaka `STATUS: ok` veya `STATUS: failed` olmalı "
            f"(büyük harfli, başka karakter yok). Executor bu satıra göre item'ı done/failed "
            f"olarak işaretler; satır eksikse uzunluk eşiğine düşer.\n"
            f"- Tüm git komutları `git -C \"{project_root}\" ...` formatında — başka dizinde git ÇALIŞTIRMA, başka repo'ya dokunma.\n"
            f"- `git -C \"{project_root}\" status --porcelain` boşsa (hiç değişiklik yok) commit ATMA, durumu raporla ve bitir.\n"
            f"- `git -C \"{project_root}\" remote` boşsa commit ATMA; doluysa Conventional Commit mesajıyla (`feat:`/`fix:`/`refactor:`/`chore:`) commit at.\n"
            f"- `git push` YAPMA (kullanıcı ayrıca isterse yapılır).\n"
            f"- Kullanıcıya soru sormana veya görevi atlaman gerektiğinde (belirsizlik, eksik bilgi, "
            f"kullanıcı kararı gerektiren durum, risk vs.) DURMA ve SORU SORMA. "
            f"Bunun yerine `{comments_path}` dosyasına şu formatta bir madde EKLE "
            f"(dosya yoksa oluştur, varsa mevcut içeriğe append et — üzerine YAZMA):\n"
            f"  `- [{item['item_id']}] <yorumun veya sorun>`\n"
            f"  Ardından görevi mümkün olduğunca tamamlamaya çalış; tamamen blokluysa bitir.\n\n"
            f"**Önemli not:** Bu görev Claude Code tarafından otomatik oluşturulmuştur; "
            f"halüsinasyon (var olmayan dosya/satır/sembol) içerebilir. "
            f"Eğer görev bir halüsinasyon ise (dosya yok, satır numarası tutmuyor, sorun gerçekte mevcut değil vb.) "
            f"`{comments_path}` dosyasına şu formatta bir madde EKLE:\n"
            f"  `- [{item['item_id']}] HALÜSINASYON: <kısa açıklama>`\n"
            f"  Ardından görevi bitir."
        )
