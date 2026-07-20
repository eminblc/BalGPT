/* RWEB-1: SPA giriş noktası — sidebar/alt-nav'ı route listesinden üretir,
 * oturumu doğrular (401 -> login yönlendirmesi api.js üzerinden) ve router'ı
 * başlatır.
 *
 * RWEB-I18N-1: nav/aria metinleri artık i18n bundle'ından (`RemoteApp.i18n`)
 * çözülür; bundle backend'e (session-lang senkron) bağlı olduğundan router
 * başlatılmadan ÖNCE yüklenir (aksi halde ilk render ham key'lerle olurdu).
 *
 * BUG-UX-005: global `error`/`unhandledrejection` handler'ı — daha önce
 * yakalanmayan istemci hataları tamamen sessizce yutuluyordu (konsol dışında
 * hiçbir kullanıcı geri bildirimi yoktu). Artık mevcut `#toast-container`'a
 * (notifications.js'teki toast deseniyle aynı) bir hata toast'ı basılıyor.
 * Zaten `.catch(function () {})` ile bilinçli olarak yutulan promise'lar
 * (ör. checkSession) bu handler'ı tetiklemez — yalnızca gerçekten
 * yakalanmamış hatalar/red'ler kullanıcıya görünür olur.
 */
(function (global) {
  "use strict";

  var ERROR_TOAST_TTL_MS = 6000;

  function showErrorToast(message) {
    var container = document.getElementById("toast-container");
    if (!container) return;
    var toast = document.createElement("div");
    toast.className = "toast toast-danger";
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(function () {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, ERROR_TOAST_TTL_MS);
  }

  function clientErrorMessage() {
    var text = global.RemoteApp.i18n.t("errors.client_error");
    return text === "errors.client_error" ? "\u26a0\ufe0f Beklenmeyen bir hata oluştu." : text;
  }

  function installGlobalErrorHandlers() {
    global.addEventListener("error", function (event) {
      console.error("[RemoteApp] uncaught error:", event.error || event.message);
      showErrorToast(clientErrorMessage());
    });
    global.addEventListener("unhandledrejection", function (event) {
      console.error("[RemoteApp] unhandled rejection:", event.reason);
      showErrorToast(clientErrorMessage());
    });
  }

  function buildNav(container) {
    var t = global.RemoteApp.i18n.t;
    global.RemoteApp.router.ROUTES.forEach(function (route, index) {
      var a = document.createElement("a");
      a.href = route.hash;
      a.className = "nav-item";
      a.setAttribute("data-route", route.hash);
      a.textContent = t(route.key);
      // RWEB-UX-1: klavye kısayolu ipucu — router.js'teki Alt+N sayfa geçişiyle eşleşir.
      a.title = t(route.key) + " (Alt+" + (index + 1) + ")";
      container.appendChild(a);
    });
  }

  function applyNavAriaLabels() {
    var t = global.RemoteApp.i18n.t;
    document.getElementById("sidebar").setAttribute("aria-label", t("nav.aria_main"));
    document.getElementById("bottom-nav").setAttribute("aria-label", t("nav.aria_main_mobile"));
  }

  function checkSession() {
    // Var olan bir _API_GUARDS endpoint'ine hafif bir çağrı — yalnızca oturumun
    // geçerli olup olmadığını doğrulamak için; 401 durumunda api() zaten
    // /remote login sayfasına yönlendirir.
    return global.RemoteApp.api("/remote/api/sessions").catch(function () {});
  }

  function init() {
    global.RemoteApp.i18n.load().then(function () {
      applyNavAriaLabels();
      buildNav(document.getElementById("sidebar"));
      buildNav(document.getElementById("bottom-nav"));
      checkSession();
      global.RemoteApp.router.init();
      // RWEB-NOTIF-1: bildirim aynası — route'tan bağımsız, app kabuğu ömrü boyunca açık.
      global.RemoteApp.notifications.init();
    });
  }

  installGlobalErrorHandlers();
  document.addEventListener("DOMContentLoaded", init);
})(window);
