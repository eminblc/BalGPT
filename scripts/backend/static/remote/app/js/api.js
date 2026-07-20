/* RWEB-1: tüm SPA fetch çağrıları için tek nokta — 401 alındığında oturum
 * düşmüş demektir, login sayfasına yönlendirir (bkz. plan §3.1).
 * BUG-API-003: 401 dışındaki durum kodları da ayırt edilir — 429'da
 * `remoteapp:ratelimited` event'i (backoff sinyali) yayınlanır, 403/5xx
 * en azından console.warn ile görünür kılınır (önceden tamamen sessizdi).
 * `opts.noAuthRedirect: true` verilirse 401'de login'e yönlendirme yapılmaz;
 * çağıran taraf (ör. yanlış TOTP gibi iş kuralı 401'leri) durumu kendi ele alır.
 */
(function (global) {
  "use strict";

  function api(path, opts) {
    opts = opts || {};
    var noAuthRedirect = !!opts.noAuthRedirect;
    var fetchOpts = Object.assign({}, opts);
    delete fetchOpts.noAuthRedirect;

    return fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, fetchOpts))
      .then(function (res) {
        if (res.status === 401) {
          if (!noAuthRedirect) {
            window.location.href = "/remote";
            throw new Error("unauthorized");
          }
          return res;
        }
        if (res.status === 429) {
          var retryAfterHeader = parseInt(res.headers.get("Retry-After"), 10);
          res.retryAfterMs = isNaN(retryAfterHeader) ? null : retryAfterHeader * 1000;
          global.dispatchEvent(new CustomEvent("remoteapp:ratelimited", {
            detail: { path: path, retryAfterMs: res.retryAfterMs },
          }));
          return res;
        }
        if (res.status === 403 || res.status >= 500) {
          console.warn("[RemoteApp.api] " + res.status + " " + path);
        }
        return res;
      });
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.api = api;
})(window);
