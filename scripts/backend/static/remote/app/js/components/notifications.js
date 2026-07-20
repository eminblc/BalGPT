/* RWEB-NOTIF-1: Bildirim aynası UI — zil + okunmamış sayaç + panel + toast.
 *
 * Backend (`adapters/messenger/mirroring_messenger.py`) her giden Telegram
 * mesajını `NotificationStore`'a yazıp `/remote/ws/notifications` soketlerine
 * push eder. Bu bileşen app kabuğu seviyesinde (main.js init'te) BİR KEZ
 * kurulur — chat/terminal WS'lerinin aksine belirli bir route'a bağlı değildir,
 * kullanıcı hangi sayfada olursa olsun açık kalır (bkz. index.html — #app-shell
 * dışında, sabit üst-sağ konumlu overlay).
 *
 * WS kopması: terminal.js ile aynı desen (üstel geri çekilme, 1.5s→15s);
 * bildirimler kritik olmadığından basit reconnect yeterli.
 *
 * RWEB-UX-1: sekme başlığında okunmamış sayaç — kullanıcı başka bir sekmede/
 * pencerede iken gelen bildirimleri kaçırmaması için `document.title`
 * "(N) <orijinal başlık>" olarak güncellenir; panel açılıp okunmamışlar
 * temizlenince (`setBadge(0)`) başlık orijinaline döner.
 *
 * RWEB-UI-3: başlık artık `RemoteApp.tabBadge` (tab_badge.js) üzerinden
 * paylaşımlı hesaplanıyor — chat.js da aynı otoriteye kendi (aktif olmayan
 * sekmeye gelen yanıt) sayacını bildiriyor, ikisi birbirinin rozetini ezmiyor.
 */
(function (global) {
  "use strict";

  var RECONNECT_DELAY_MS = 1500;
  var RECONNECT_MAX_DELAY_MS = 15000;
  var TOAST_TTL_MS = 6000;

  var bellBtn = null;
  var badgeEl = null;
  var panelEl = null;
  var panelTitleEl = null;
  var listEl = null;
  var toastContainer = null;

  var ws = null;
  var wsGeneration = 0;
  var reconnectTimer = null;
  var reconnectDelay = RECONNECT_DELAY_MS;
  var panelOpen = false;
  var unreadCount = 0;
  var BADGE_SOURCE = "bell";

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  function formatTime(ts) {
    try {
      return new Date(ts * 1000).toLocaleTimeString();
    } catch (e) {
      return "";
    }
  }

  function setBadge(count) {
    unreadCount = count;
    if (count > 0) {
      badgeEl.textContent = count > 99 ? "99+" : String(count);
      badgeEl.hidden = false;
    } else {
      badgeEl.hidden = true;
    }
    global.RemoteApp.tabBadge.setCount(BADGE_SOURCE, count);
  }

  function renderItem(item) {
    var row = document.createElement("div");
    row.className = "notif-item" + (item.read ? "" : " notif-item-unread");
    var text = document.createElement("div");
    text.className = "notif-item-text";
    text.textContent = item.text || "";
    var meta = document.createElement("div");
    meta.className = "notif-item-time";
    meta.textContent = formatTime(item.ts);
    row.appendChild(text);
    row.appendChild(meta);
    return row;
  }

  function renderList(items) {
    listEl.innerHTML = "";
    if (!items.length) {
      var empty = document.createElement("div");
      empty.className = "notif-empty";
      empty.textContent = t("notifications.empty");
      listEl.appendChild(empty);
      return;
    }
    // En yeni en üstte
    for (var i = items.length - 1; i >= 0; i--) {
      listEl.appendChild(renderItem(items[i]));
    }
  }

  function prependItem(item) {
    if (listEl.querySelector(".notif-empty")) {
      listEl.innerHTML = "";
    }
    listEl.insertBefore(renderItem(item), listEl.firstChild);
  }

  function loadHistory() {
    api("/remote/api/notifications")
      .then(function (res) {
        if (!res.ok) throw new Error("notifications fetch failed: " + res.status);
        return res.json();
      })
      .then(function (data) {
        renderList(data.notifications || []);
        setBadge(data.unread_count || 0);
      })
      .catch(function () {
        // 5xx/403/429 vb.: mevcut panel/rozet durumunu koru, sıfırlama.
      });
  }

  function togglePanel() {
    panelOpen = !panelOpen;
    panelEl.hidden = !panelOpen;
    if (panelOpen && unreadCount > 0) {
      api("/remote/api/notifications/read", { method: "POST" }).catch(function () {});
      setBadge(0);
      var unreadEls = listEl.querySelectorAll(".notif-item-unread");
      for (var i = 0; i < unreadEls.length; i++) {
        unreadEls[i].classList.remove("notif-item-unread");
      }
    }
  }

  function showToast(item) {
    var toast = document.createElement("div");
    toast.className = "toast";
    toast.textContent = item.text || "";
    toastContainer.appendChild(toast);
    setTimeout(function () {
      if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, TOAST_TTL_MS);
  }

  function handleIncoming(item) {
    prependItem(item);
    if (!panelOpen) {
      setBadge(unreadCount + 1);
    }
    showToast(item);
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      connectWs();
    }, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, RECONNECT_MAX_DELAY_MS);
  }

  function connectWs() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (ws) { try { ws.close(); } catch (e) {} }
    var myGen = ++wsGeneration;
    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    var socket = new WebSocket(proto + "//" + location.host + "/remote/ws/notifications");

    socket.addEventListener("open", function () {
      if (myGen !== wsGeneration) return;
      reconnectDelay = RECONNECT_DELAY_MS;
    });
    socket.addEventListener("close", function () {
      if (myGen !== wsGeneration) return;
      scheduleReconnect();
    });
    socket.addEventListener("error", function () {
      if (myGen !== wsGeneration) return;
      // RWEB stale-socket guard: kapatma işini "close" event'i zaten yapıyor
      // (spec gereği error sonrası close otomatik ateşlenir); burada manuel
      // ws.close() çağrısı çift close/duplicate reconnect tetikliyordu
      // (bkz. chat.js:connectWs aynı desen — BUG-UI-002/BUG-UX-004).
    });
    socket.addEventListener("message", function (ev) {
      if (myGen !== wsGeneration) return;
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === "notification" && msg.notification) {
        handleIncoming(msg.notification);
      }
    });
    ws = socket;
  }

  function init() {
    bellBtn = document.getElementById("notif-bell-btn");
    badgeEl = document.getElementById("notif-badge");
    panelEl = document.getElementById("notif-panel");
    panelTitleEl = document.getElementById("notif-panel-title");
    listEl = document.getElementById("notif-list");
    toastContainer = document.getElementById("toast-container");
    if (!bellBtn) return;

    panelTitleEl.textContent = t("notifications.title");
    bellBtn.setAttribute("aria-label", t("notifications.aria_bell"));
    bellBtn.addEventListener("click", togglePanel);

    loadHistory();
    connectWs();
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.notifications = { init: init };
})(window);
