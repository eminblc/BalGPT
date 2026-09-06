"""Çalışma zamanı state sınıfları (AUDIT-024).

`guards/runtime_state.py` 889 satıra ulaşmıştı: public kapı, remote-cc kapısı,
backlog sayaç+iptal bayrağı, login onayı ve cancelled-job seti tek modülde ve
tek `threading.Lock` altındaydı. Bu paket her birini kendi kilidine sahip tek
sorumluluklu bir sınıfa ayırır (SRP). `runtime_state` bu sınıfların
singleton'larına delege eden ince fonksiyonları geriye dönük uyumlu biçimde
dışa aktarmaya devam eder — çağıran hiçbir modül değişmez.
"""
from .backlog_runs import BacklogRunState, backlog_run_state
from .login_approval import LoginApprovalState, PendingLoginApproval, login_approval_state
from .public_gate import (
    PUBLIC_GATE_IDLE_TIMEOUT_SECONDS,
    PUBLIC_GATE_MAX_EXTENDS,
    PUBLIC_GATE_WARNING_LEAD_SECONDS,
    PublicGateState,
    public_gate_state,
)
from .remote_cc_gate import RemoteCcGateState, remote_cc_gate_state

__all__ = [
    "BacklogRunState", "backlog_run_state",
    "LoginApprovalState", "PendingLoginApproval", "login_approval_state",
    "PublicGateState", "public_gate_state",
    "PUBLIC_GATE_IDLE_TIMEOUT_SECONDS", "PUBLIC_GATE_WARNING_LEAD_SECONDS",
    "PUBLIC_GATE_MAX_EXTENDS",
    "RemoteCcGateState", "remote_cc_gate_state",
]
