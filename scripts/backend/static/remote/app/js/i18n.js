/* RWEB-I18N-1: SPA i18n — backend'den `web.*` bundle'ını (`GET /remote/api/i18n`)
 * çeker, nokta-notasyonlu key'lerle senkron `t(key)` lookup sağlar (backend'deki
 * `i18n.py::_lookup` ile aynı mantık). Dil, owner'ın session'ındaki `lang`
 * alanıyla senkronize edilir — WhatsApp/Telegram'daki `/lang` komutuyla aynı
 * kaynak (bkz. `_pages.py::i18n_bundle`).
 */
(function (global) {
  "use strict";

  var _strings = {};
  var _lang = "tr";

  function load() {
    return global.RemoteApp.api("/remote/api/i18n")
      .then(function (res) {
        if (!res.ok) throw new Error("i18n fetch failed: " + res.status);
        return res.json();
      })
      .then(function (data) {
        _strings = (data && data.strings) || {};
        _lang = (data && data.lang) || "tr";
        document.documentElement.lang = _lang;
        return _strings;
      })
      .catch(function (err) {
        // Son bilinen iyi sözlüğü koru (BUG-API-002); tek seferlik retry planla.
        console.warn("[i18n] load failed, keeping last known dictionary:", err);
        setTimeout(load, 5000);
        return _strings;
      });
  }

  function t(key) {
    var parts = key.split(".");
    var node = _strings;
    for (var i = 0; i < parts.length; i++) {
      if (node === null || typeof node !== "object") return key;
      node = node[parts[i]];
    }
    return typeof node === "string" ? node : key;
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.i18n = { load: load, t: t };
})(window);
