/**
 * Composition root — somut bağımlılıkların TEK kurulduğu yer (DIP).
 *
 * `ToolCallGuard`, `LockoutMatcher`, `RemoteJobService`… hiçbiri kendi
 * bağımlılığını `new` ile üretmez; hepsi constructor'dan alır. Bu dosya o
 * bağlantıları kuran tek noktadır — testler aynı sınıfları sahte bağımlılıkla
 * kurabildiği için burası test edilmez, yalnızca üretimde kullanılır.
 *
 * 99-root'taki `get_llm()` / `get_messenger()` fabrikalarının karşılığı;
 * fark, cc_admin'in tek süreçli olması nedeniyle singleton yerine açık
 * `build*` fonksiyonları kullanılmasıdır.
 */

import { AuditLog } from "./audit/audit_log.mjs";
import { JournalMirror, NullJournalMirror } from "./audit/journal.mjs";
import { SizeRotator } from "./audit/rotation.mjs";
import { StorageStats } from "./audit/storage_stats.mjs";
import { ActivityTracker } from "./gate/activity.mjs";
import { GateApprovalService } from "./gate/approval.mjs";
import { BreakGlassVerifier } from "./gate/break_glass.mjs";
import { HardLockWatcher } from "./gate/hard_lock_watcher.mjs";
import { IdleCloser } from "./gate/idle_closer.mjs";
import { GateService } from "./gate/gate_service.mjs";
import { ApprovalStore, ConfirmTicketService } from "./guard/confirm.mjs";
import { ApprovalWaiter } from "./guard/approval_wait.mjs";
import { ToolCallGuard } from "./guard/decision.mjs";
import { NullSessionContextStore, SessionContextStore } from "./guard/session_context.mjs";
import { ApprovalSpool, NullApprovalSpool } from "./notify/approval_spool.mjs";
import { guardedMatcher } from "./cli/service_operations.mjs";
import { LockoutMatcher, LockoutPatternSet } from "./guard/patterns.mjs";
import { SystemdUnitExpander } from "./guard/unit_glob.mjs";
import { SystemdEnablementChecker } from "./guard/enablement.mjs";
import { NullNotifier, TelegramNotifier } from "./notify/telegram.mjs";

export function buildAudit(config) {
  return new AuditLog(config.auditPath, {
    rotator: new SizeRotator({ maxBytes: config.auditMaxBytes, keep: config.auditKeep }),
    mirror: config.auditJournal
      ? new JournalMirror({ tag: config.auditJournalTag })
      : new NullJournalMirror(),
  });
}

/** Sağlık uçlarının yayınladığı depolama ölçümü (bkz. audit/storage_stats.mjs). */
export function buildStorageStats(config) {
  return new StorageStats({
    auditPath: config.auditPath,
    notifyQueuePath: config.notifyQueuePath,
    auditMaxBytes: config.auditMaxBytes,
    auditKeep: config.auditKeep,
  });
}

export function buildNotifier(config) {
  if (!config.telegramBotToken || !config.telegramChatId) return new NullNotifier();
  return new TelegramNotifier({
    botToken: config.telegramBotToken,
    chatId: config.telegramChatId,
    queuePath: config.notifyQueuePath,
    maxQueueBytes: config.notifyQueueMaxBytes,
  });
}

export function buildMatcher(config) {
  return new LockoutMatcher({
    patternSet: LockoutPatternSet.load(config.patternsPath),
    unitExpander: new SystemdUnitExpander(),
    enablementChecker: new SystemdEnablementChecker(),
  });
}

/**
 * Guard — hook sürecinde kurulur. `confirmWaitSeconds > 0` ise BEKLEME kipi
 * (CCA-CONFIRM-WAIT): CONFIRM/BLOCK çağrısı reddedilmez, aynı çağrıda onay
 * beklenir. Onay turu penceresi bekleme süresidir; panik kilidi ve sahipsiz
 * kalma (CLI öldü) beklemeyi RED ile keser.
 *
 * @param {object} [opts]
 * @param {() => boolean} [opts.isAbandoned]  hook'un üst süreci (CLI) öldü mü
 * @param {number|null} [opts.waitDeadlineAt] hook bütçesinin mutlak sonu (ms)
 */
export function buildGuard(config, {
  audit = buildAudit(config), notifier = buildNotifier(config),
  isAbandoned = () => false, waitDeadlineAt = null, managedOperation = null,
} = {}) {
  const waiting = config.confirmWaitSeconds > 0;
  const approvals = new ApprovalStore({
    dir: config.approvalsDir,
    ttlSeconds: waiting ? config.confirmWaitSeconds : config.confirmTtlSeconds,
  });
  const gate = waiting ? buildGate(config, { audit, notifier }) : null;
  return new ToolCallGuard({
    matcher: managedOperation ? guardedMatcher(buildMatcher(config), managedOperation) : buildMatcher(config),
    ownerOnly: Boolean(managedOperation),
    tickets: new ConfirmTicketService({
      secret: config.confirmSecret,
      ttlSeconds: waiting ? config.confirmWaitSeconds : config.confirmTtlSeconds,
      publicUrl: config.publicUrl,
    }),
    approvals,
    audit,
    notifier,
    spool: buildApprovalSpool(config),
    sessionContext: buildSessionContext(config),
    waiter: waiting
      ? new ApprovalWaiter({
        approvals,
        pollMs: config.confirmPollMs,
        isHardLocked: () => { const st = gate.state(); return !st.open && st.hard; },
        isAbandoned,
      })
      : null,
    roundTtlSeconds: waiting ? config.confirmWaitSeconds : null,
    waitDeadlineAt,
  });
}

/** İkinci (bağımsız) bildirim yolu — bkz. notify/approval_spool.mjs. */
export function buildApprovalSpool(config) {
  if (!config.approvalSpoolDir) return new NullApprovalSpool();
  return new ApprovalSpool({ dir: config.approvalSpoolDir });
}

/** Onay sayfasının "isteyen kim?" alanı — bkz. guard/session_context.mjs. */
export function buildSessionContext(config) {
  if (!config.sessionContextDir) return new NullSessionContextStore();
  return new SessionContextStore({ dir: config.sessionContextDir });
}

/**
 * Kapı servisi. `canceller` GEÇ BAĞLANIR (closure): runner, kapıdan sonra
 * kurulur ve testler `deps.runner`ı sonradan değiştirir — doğrudan referans
 * alınsaydı hard close, değiştirilen runner'ı değil eskisini keserdi.
 */
export function buildGate(config, { audit, notifier, canceller } = {}) {
  return new GateService({
    flagPath: config.disabledFlag,
    audit,
    notifier,
    canceller: canceller ?? { cancelAll: () => 0 },
  });
}

/**
 * Kapı onay akışı. `required` false ise servis yine kurulur ama hiç soru
 * sormaz ve `consume()` daima başarılı döner — çağıran tarafta "akış açık mı?"
 * dallanması olmasın diye (null nesne yerine null davranış).
 */
export function buildApproval(config, { notifier = null, audit = null } = {}) {
  return new GateApprovalService({
    required: config.gateApprovalRequired,
    windowSeconds: config.gateApprovalWindowSeconds,
    notifier,
    audit,
  });
}

export function buildBreakGlass(config) {
  return new BreakGlassVerifier({ hash: config.breakGlassHash });
}

export function buildActivity() {
  return new ActivityTracker();
}

/**
 * Boştalık kapatıcısı. `busy` ve `onClose` GEÇ BAĞLANIR (closure): runner ve
 * onay servisi bu noktada henüz kurulmuş olmayabilir; `buildGate`taki
 * `canceller` ile aynı gerekçe.
 */
export function buildIdleCloser(config, { gate, activity, audit = null, busy, onClose } = {}) {
  return new IdleCloser({
    gate,
    activity,
    // Onay akışıyla birlikte açılır (bkz. gate/idle_closer.mjs docstring'i).
    enabled: config.gateApprovalRequired,
    idleSeconds: config.gateIdleCloseSeconds,
    tickMs: Math.max(1, config.gateIdleTickSeconds) * 1000,
    busy,
    onClose,
    audit,
  });
}

/**
 * Panik kilidi gözcüsü. `canceller` GEÇ BAĞLANIR — `buildGate`taki gerekçe.
 */
export function buildHardLockWatcher(config, { gate, audit = null, canceller } = {}) {
  return new HardLockWatcher({
    gate,
    canceller,
    audit,
    tickMs: Math.max(0.1, config.gateHardLockTickSeconds) * 1000,
  });
}

export function buildConfirmServices(config) {
  return {
    tickets: new ConfirmTicketService({
      secret: config.confirmSecret,
      ttlSeconds: config.confirmTtlSeconds,
      publicUrl: config.publicUrl,
    }),
    approvals: new ApprovalStore({ dir: config.approvalsDir, ttlSeconds: config.confirmTtlSeconds }),
  };
}
