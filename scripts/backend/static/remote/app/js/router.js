/* RWEB-1: hash-router iskeleti. Gerçek view'lar (chat.js, projects.js, ...)
 * sonraki backlog item'larında (RWEB-CHAT-1, RWEB-PAGE-*, ...) eklenir; burada
 * her route için yer tutucu render edilir.
 *
 * RWEB-I18N-1: `label` yerine `key` tutulur — gerçek metin `RemoteApp.i18n.t()`
 * ile render anında çözülür, böylece dil değişince (backend bundle'ı) sonraki
 * view'lar baştan i18n uyumlu kalır (retrofit maliyeti yok).
 */
(function (global) {
  "use strict";

  var ROUTES = [
    { hash: "#/chat", key: "nav.chat" },
    { hash: "#/projects", key: "nav.projects" },
    { hash: "#/terminal", key: "nav.terminal" },
    { hash: "#/plans", key: "nav.plans" },
    { hash: "#/calendar", key: "nav.calendar" },
    { hash: "#/tasks", key: "nav.tasks" },
    { hash: "#/history", key: "nav.history" },
    { hash: "#/settings", key: "nav.settings" },
  ];
  var DEFAULT_HASH = "#/chat";

  function baseHash(hash) {
    // "#/projects/123" -> "#/projects" (proje detay sayfası RWEB-PROJ-2'de eklenir,
    // sidebar/alt-nav'da yine "Projeler" öğesi aktif kalmalı).
    var parts = hash.split("/");
    return parts.slice(0, 2).join("/");
  }

  function matchRoute(hash) {
    var base = baseHash(hash);
    for (var i = 0; i < ROUTES.length; i++) {
      if (ROUTES[i].hash === base) return ROUTES[i];
    }
    return null;
  }

  function renderPlaceholder(route) {
    var t = global.RemoteApp.i18n.t;
    var view = document.getElementById("view");
    view.innerHTML = "";
    var h1 = document.createElement("h1");
    h1.textContent = t(route.key);
    var p = document.createElement("p");
    p.className = "placeholder-note";
    p.textContent = t("placeholder_note");
    view.appendChild(h1);
    view.appendChild(p);
  }

  function highlightNav(route) {
    var items = document.querySelectorAll("[data-route]");
    for (var i = 0; i < items.length; i++) {
      var el = items[i];
      var isActive = !!route && el.getAttribute("data-route") === route.hash;
      el.classList.toggle("active", isActive);
    }
  }

  function renderRoute() {
    var hash = window.location.hash || DEFAULT_HASH;
    var route = matchRoute(hash);
    if (!route) {
      window.location.hash = DEFAULT_HASH;
      return;
    }
    renderPlaceholder(route);
    highlightNav(route);
  }

  function init() {
    window.addEventListener("hashchange", renderRoute);
    if (!window.location.hash) {
      window.location.hash = DEFAULT_HASH;
    } else {
      renderRoute();
    }
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router = { ROUTES: ROUTES, init: init };
})(window);
