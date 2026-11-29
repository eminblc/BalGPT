"""Koşu başlamadan verilen retlerin türleri — kayıt, ilerleme dosyası ve bildirim aynı yoldan geçer.

Her ret türü (worktree modu, canlı işlem kilidi …) yalnız etiketini, bildirim anahtarını ve
ilerleme dosyasındaki worktree bayrağını taşır; kaydı runner'ın tek yöntemi yazar. Yeni ret türü =
bu dosyada yeni sabit (OCP), kayıt kodu değişmez.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RunRefusal:
    label: str          # agent_runs hata metninin öneki
    message_key: str    # sahibine giden bildirimin i18n anahtarı (`{project}`, `{reason}`)
    worktree_mode: bool  # ilerleme dosyası / kayıt metadata'sındaki `worktree_mode`


WORKTREE_REFUSAL = RunRefusal("worktree modu", "backlog.worktree_refused", worktree_mode=True)
# OPS-EXEC-LIVE-LOCK-002: hedef projenin canlı işlem kilidi tutuluyor.
LIVE_OP_REFUSAL = RunRefusal("canlı işlem kilidi", "backlog.live_op_refused", worktree_mode=False)
# EXEC-BRIDGE-ROOTS-1: proje kökü Bridge'in izinli köklerinin dışında.
PATH_ROOTS_REFUSAL = RunRefusal("izinli kök dışı proje", "backlog.path_roots_refused", worktree_mode=False)
# EXEC-PREFLIGHT-GIT-IDENTITY-1: ana klonda git commit kimliği (user.name/user.email) yok.
GIT_IDENTITY_REFUSAL = RunRefusal("git kimliği yok", "backlog.git_identity_refused", worktree_mode=False)
