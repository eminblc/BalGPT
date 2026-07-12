"""`/remote/api/*` endpoint güvenlik zinciri denetimi — RWEB-SEC-1.

Her `/remote/api/*` HTTP route'unun (rate-limit + Cloudflare + oturum) guard
zincirinden geçtiğini doğrular. Çoğu route `_shared._API_GUARDS`'ı doğrudan
kullanır; `_terminal.py` ise `_HTTP_GUARDS` + ayrı bir `Depends(_require_remote_session_id)`
parametresiyle AYNI denetimi (rate-limit, cf_guard, oturum doğrulama) sağlar
(bkz. `_terminal.py` docstring — `session_id` değerine ihtiyaç duyduğu için
`_API_GUARDS` yerine bu varyantı kullanır). Bu test, gelecekte guard zincirinden
yoksun yeni bir `/remote/api/*` route eklenirse regresyonu yakalamak için
FastAPI route introspection'ı ile TÜM route'ları tarar (tek tek elle listelemek
yerine — yeni route eklendiğinde otomatik kapsanır).
"""
from __future__ import annotations

from fastapi.routing import APIRoute

from backend.routers.remote import (
    _auth, _calendar, _chat, _history, _media, _notifications,
    _pages, _plans, _projects, _schedules, _terminal, _voice,
)

_REMOTE_SUBMODULES = [
    _auth, _calendar, _chat, _history, _media, _notifications,
    _pages, _plans, _projects, _schedules, _terminal, _voice,
]

_SESSION_GUARD_NAMES = {"_require_remote_session", "_require_remote_session_id"}


def _remote_api_routes() -> list[tuple[str, APIRoute]]:
    routes: list[tuple[str, APIRoute]] = []
    for mod in _REMOTE_SUBMODULES:
        for route in mod.router.routes:
            if isinstance(route, APIRoute) and route.path.startswith("/remote/api/"):
                routes.append((mod.__name__, route))
    return routes


def test_remote_api_routes_are_discovered():
    """Denetimin gerçekten route'ları bulduğunu doğrular (yanlış-pozitif boş tarama koruması)."""
    routes = _remote_api_routes()
    assert len(routes) >= 30, f"Beklenenden az /remote/api/* route bulundu: {len(routes)}"


def test_every_remote_api_route_enforces_rate_limit_and_cf_guard():
    routes = _remote_api_routes()
    missing = []
    for mod_name, route in routes:
        dep_names = {d.call.__name__ for d in route.dependant.dependencies if hasattr(d.call, "__name__")}
        if "remote_rate_limit_guard" not in dep_names or "cf_guard" not in dep_names:
            missing.append((mod_name, route.path, sorted(dep_names)))
    assert not missing, f"rate_limit/cf_guard eksik route'lar: {missing}"


def test_every_remote_api_route_enforces_session_guard():
    routes = _remote_api_routes()
    missing = []
    for mod_name, route in routes:
        dep_names = {d.call.__name__ for d in route.dependant.dependencies if hasattr(d.call, "__name__")}
        if not (_SESSION_GUARD_NAMES & dep_names):
            missing.append((mod_name, route.path, sorted(dep_names)))
    assert not missing, f"oturum guard'ı eksik route'lar (session hijack riski): {missing}"
