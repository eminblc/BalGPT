/* RWEB-1: tüm SPA fetch çağrıları için tek nokta — 401 alındığında oturum
 * düşmüş demektir, login sayfasına yönlendirir (bkz. plan §3.1).
 */
(function (global) {
  "use strict";

  function api(path, opts) {
    return fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opts || {}))
      .then(function (res) {
        if (res.status === 401) {
          window.location.href = "/remote";
          throw new Error("unauthorized");
        }
        return res;
      });
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.api = api;
})(window);
