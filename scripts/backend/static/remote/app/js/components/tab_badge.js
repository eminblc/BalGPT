/* RWEB-UI-3: Paylaşılan sekme başlığı rozeti — bildirim zili (notifications.js,
 * RWEB-NOTIF-1/RWEB-UX-1) ve chat view'ı (chat.js, aktif olmayan sekmeye
 * gelen yanıtlar) `document.title`'ı bağımsız güncellerse birbirinin
 * rozetini ezer. Bu modül tek otorite: her kaynak kendi sayacını
 * `setCount(source, n)` ile bildirir, başlık toplam üzerinden hesaplanır.
 */
(function (global) {
  "use strict";

  var baseTitle = document.title;
  var counts = {};

  function total() {
    var sum = 0;
    for (var key in counts) {
      if (Object.prototype.hasOwnProperty.call(counts, key)) sum += counts[key];
    }
    return sum;
  }

  function refresh() {
    var n = total();
    document.title = n > 0 ? "(" + (n > 99 ? "99+" : n) + ") " + baseTitle : baseTitle;
  }

  function setCount(source, n) {
    counts[source] = n > 0 ? n : 0;
    refresh();
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.tabBadge = { setCount: setCount };
})(window);
