"""Sahip onayı (OWNER-APPROVAL-1): yerel bir sürecin sahibe Evet/Hayır sorması.

  registry — saf durum makinesi (PENDING → APPROVED | DENIED | EXPIRED)
  service  — soru gönderme + düğme cevabı; `get_owner_approval_service()` tek örnek

İç uç `routers/internal_approval_router.py`, düğme yönlendirmesi `_dispatcher`'ın
kilitsiz düğme kaydında (`oappr_ok:` / `oappr_no:`).
"""
from .registry import (
    AnswerOutcome,
    ApprovalRecord,
    ApprovalStatus,
    OwnerApprovalRegistry,
    TooManyPendingError,
)
from .service import (
    APPROVE_PREFIX,
    DENY_PREFIX,
    OwnerApprovalService,
    get_owner_approval_service,
    handle_owner_approval_button,
)

__all__ = [
    "APPROVE_PREFIX",
    "DENY_PREFIX",
    "AnswerOutcome",
    "ApprovalRecord",
    "ApprovalStatus",
    "OwnerApprovalRegistry",
    "OwnerApprovalService",
    "TooManyPendingError",
    "get_owner_approval_service",
    "handle_owner_approval_button",
]
