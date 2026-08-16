"""Güvenlik yardımcıları — bağımlılık taşımayan yaprak katman.

Bu paket `config`, `store`, `features` ya da `routers`tan **hiçbir şey**
import etmez. Sebep, bağımlılık yönü kuralının (`Router → Guards → Features
→ Store`) ta kendisi: buradaki maskeleyiciyi HEM `store/message_logger.py`
HEM `features/remote_cc/log_access.py` kullanır. Ortak kod bu iki taraftan
birinde yaşasaydı, diğeri ters yönde bir bağımlılık kurmak zorunda kalırdı
(Store → Features).
"""
