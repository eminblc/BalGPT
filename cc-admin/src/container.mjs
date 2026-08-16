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
import { GateService } from "./gate/gate_service.mjs";
import { ApprovalStore, ConfirmTicketService } from "./guard/confirm.mjs";
import { ToolCallGuard } from "./guard/decision.mjs";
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

export function buildGuard(config, { audit = buildAudit(config), notifier = buildNotifier(config) } = {}) {
  return new ToolCallGuard({
    matcher: buildMatcher(config),
    tickets: new ConfirmTicketService({
      secret: config.confirmSecret,
      ttlSeconds: config.confirmTtlSeconds,
      publicUrl: config.publicUrl,
    }),
    approvals: new ApprovalStore({ dir: config.approvalsDir, ttlSeconds: config.confirmTtlSeconds }),
    audit,
    notifier,
  });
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
