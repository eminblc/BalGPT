/* RWEB-1: hash-router iskeleti. Gerçek view'lar (chat.js, projects.js, ...)
 * sonraki backlog item'larında (RWEB-CHAT-1, RWEB-PAGE-*, ...) eklenir; burada
 * her route için yer tutucu render edilir.
 */
(function (global) {
  "use strict";

  var ROUTES = [
    { hash: "#/chat", label: "Sohbet" },
    { hash: "#/projects", label: "Projeler" },
    { hash: "#/terminal", label: "Terminal" },
    { hash: "#/plans", label: "Planlar" },
    { hash: "#/calendar", label: "Takvim" },
    { hash: "#/tasks", label: "Görevler" },
    { hash: "#/history", label: "Geçmiş" },
    { hash: "#/settings", label: "Ayarlar" },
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
    var view = document.getElementById("view");
    view.innerHTML = "";
    var h1 = document.createElement("h1");
    h1.textContent = route.label;
    var p = document.createElement("p");
    p.className = "placeholder-note";
    p.textContent = "Bu görünüm yakında eklenecek.";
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
