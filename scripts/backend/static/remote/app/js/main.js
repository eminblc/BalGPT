/* RWEB-1: SPA giriş noktası — sidebar/alt-nav'ı route listesinden üretir,
 * oturumu doğrular (401 -> login yönlendirmesi api.js üzerinden) ve router'ı
 * başlatır.
 */
(function (global) {
  "use strict";

  function buildNav(container) {
    global.RemoteApp.router.ROUTES.forEach(function (route) {
      var a = document.createElement("a");
      a.href = route.hash;
      a.className = "nav-item";
      a.setAttribute("data-route", route.hash);
      a.textContent = route.label;
      container.appendChild(a);
    });
  }

  function checkSession() {
    // Var olan bir _API_GUARDS endpoint'ine hafif bir çağrı — yalnızca oturumun
    // geçerli olup olmadığını doğrulamak için; 401 durumunda api() zaten
    // /remote login sayfasına yönlendirir.
    return global.RemoteApp.api("/remote/api/sessions").catch(function () {});
  }

  function init() {
    buildNav(document.getElementById("sidebar"));
    buildNav(document.getElementById("bottom-nav"));
    checkSession();
    global.RemoteApp.router.init();
  }

  document.addEventListener("DOMContentLoaded", init);
})(window);
