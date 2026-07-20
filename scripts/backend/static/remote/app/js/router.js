/* RWEB-1: hash-router iskeleti. Gerçek view'lar (chat.js, projects.js, ...)
 * sonraki backlog item'larında (RWEB-CHAT-1, RWEB-PAGE-*, ...) eklenir; burada
 * her route için yer tutucu render edilir.
 *
 * RWEB-I18N-1: `label` yerine `key` tutulur — gerçek metin `RemoteApp.i18n.t()`
 * ile render anında çözülür, böylece dil değişince (backend bundle'ı) sonraki
 * view'lar baştan i18n uyumlu kalır (retrofit maliyeti yok).
 *
 * RWEB-CHAT-1: `registerView(hash, {render, destroy})` — bir view modülü
 * (ör. views/chat.js) kendi route'u için gerçek render mantığı sağlayabilir;
 * kayıtlı view yoksa eskisi gibi placeholder render edilir (OCP: router
 * değişmeden yeni view'lar eklenir). `destroy()` route değişiminde önceki
 * view'ın kaynaklarını (WS bağlantısı, timer, ...) temizlemesi için çağrılır.
 *
 * RWEB-UX-1: `Alt+1..Alt+N` klavye kısayolları — ROUTES sırasına göre sayfa
 * geçişi. Bir input/textarea/select/contenteditable öğesine odaklanılmışken
 * (chat mesaj kutusu, terminal, form alanları) devre dışı bırakılır ki normal
 * yazım karakterleri (`1`, `2`, ...) etkilenmesin.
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
    { hash: "#/logs", key: "nav.logs" },
    { hash: "#/settings", key: "nav.settings" },
  ];
  var DEFAULT_HASH = "#/chat";
  var VIEWS = {};
  var currentView = null;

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

  function registerView(hash, view) {
    VIEWS[hash] = view;
  }

  function focusView() {
    // BUG-UX-006: route değişiminde focus body'ye düşüyordu (SPA geçişi ekran
    // okuyucu/klavye kullanıcısı için sessizce kayboluyordu); view başlığına
    // programatik focus vererek yeni sayfaya geçişi duyurulabilir/izlenebilir yapar.
    var view = document.getElementById("view");
    if (!view) return;
    var target = view.querySelector("h1") || view;
    target.setAttribute("tabindex", "-1");
    target.focus({ preventScroll: true });
  }

  function renderRoute() {
    var hash = window.location.hash || DEFAULT_HASH;
    var route = matchRoute(hash);
    if (!route) {
      window.location.hash = DEFAULT_HASH;
      return;
    }
    if (currentView && currentView.destroy) {
      currentView.destroy();
    }
    currentView = VIEWS[route.hash] || null;
    if (currentView && currentView.render) {
      currentView.render(document.getElementById("view"));
    } else {
      renderPlaceholder(route);
    }
    highlightNav(route);
    focusView();
  }

  function isTypingTarget(el) {
    if (!el) return false;
    var tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || !!el.isContentEditable;
  }

  function handleKeydown(ev) {
    if (!ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
    if (isTypingTarget(ev.target)) return;
    var n = parseInt(ev.key, 10);
    if (!n || n < 1 || n > ROUTES.length) return;
    ev.preventDefault();
    window.location.hash = ROUTES[n - 1].hash;
  }

  function init() {
    window.addEventListener("hashchange", renderRoute);
    window.addEventListener("keydown", handleKeydown);
    if (!window.location.hash) {
      window.location.hash = DEFAULT_HASH;
    } else {
      renderRoute();
    }
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router = { ROUTES: ROUTES, init: init, registerView: registerView };
})(window);
