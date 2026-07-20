/* RWEB-PAGE-4: Geçmiş view — son mesajlar (maskeli) + session özetleri, salt
 * okunur liste. `RemoteApp.router.registerView("#/history", {render, destroy})`
 * sözleşmesine uyar (bkz. router.js/tasks.js — aynı desen). `.card`/`.list`/
 * `.list-item`/`.badge`/`.empty-state` (components.css) yeniden kullanılır —
 * yeni CSS eklenmedi.
 *
 * Veri kaynağı `RWEB-PAGE-4` REST API'si (GET /remote/api/history?limit=N) —
 * ince endpoint, iş mantığı `features/history.py`'den yeniden kullanılır.
 * Aksiyon (sil/düzenle) yok — salt görüntüleme.
 */
(function (global) {
  "use strict";

  var els = {};
  var mounted = false;

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  // RWEB-UX-1: boş-durum illüstrasyonu — hata durumunda ⚠️, aksi halde sayfaya
  // özgü ikon (🕓) gösterilir; yeni i18n key gerektirmez (emoji dilden bağımsız).
  function makeEmptyState(titleKey, noteKey) {
    var empty = document.createElement("div");
    empty.className = "empty-state";
    var icon = document.createElement("div");
    icon.className = "empty-state-icon";
    icon.textContent = titleKey.indexOf("load_error") !== -1 ? "\u26A0\uFE0F" : "\uD83D\uDD53";
    var title = document.createElement("div");
    title.className = "empty-state-title";
    title.textContent = t(titleKey);
    var note = document.createElement("div");
    note.className = "empty-state-note";
    note.textContent = t(noteKey);
    empty.appendChild(icon);
    empty.appendChild(title);
    empty.appendChild(note);
    return empty;
  }

  function formatTime(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000);
    if (isNaN(d.getTime())) return String(ts);
    return d.toLocaleString();
  }

  // ── Mesaj listesi ──

  function messageItem(m) {
    var item = document.createElement("div");
    item.className = "list-item";

    var main = document.createElement("div");
    main.className = "projects-meta";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("span");
    titleEl.className = "list-item-title";
    titleEl.textContent = m.content || ("[" + m.msg_type + "]");
    var badge = document.createElement("span");
    var isIn = m.direction === "in";
    badge.className = "badge " + (isIn ? "badge-accent" : "badge-success");
    badge.textContent = t(isIn ? "history.direction_in" : "history.direction_out");
    titleRow.appendChild(titleEl);
    titleRow.appendChild(badge);
    main.appendChild(titleRow);

    var metaLine = document.createElement("div");
    metaLine.className = "list-item-meta";
    var metaText = formatTime(m.ts) + " · " + m.sender_masked;
    if (m.has_media) metaText += " · 📎";
    metaLine.textContent = metaText;
    main.appendChild(metaLine);

    item.appendChild(main);
    return item;
  }

  function renderMessages(messages) {
    if (!els.list) return;
    els.list.innerHTML = "";
    if (!messages.length) {
      els.list.appendChild(makeEmptyState("history.empty_title", "history.empty_note"));
      return;
    }
    var frag = document.createDocumentFragment();
    messages.forEach(function (m) {
      frag.appendChild(messageItem(m));
    });
    els.list.appendChild(frag);
  }

  // ── Session özetleri ──

  function summaryItem(s) {
    var item = document.createElement("div");
    item.className = "list-item";

    var main = document.createElement("div");
    main.className = "projects-meta";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("span");
    titleEl.className = "list-item-title";
    titleEl.textContent = formatTime(s.started_at) + " → " + formatTime(s.ended_at);
    var badge = document.createElement("span");
    badge.className = "badge";
    badge.textContent = s.context_id;
    titleRow.appendChild(titleEl);
    titleRow.appendChild(badge);
    main.appendChild(titleRow);

    var countLine = document.createElement("div");
    countLine.className = "list-item-meta";
    countLine.textContent = t("history.msg_count_label") + ": " + s.msg_count;
    main.appendChild(countLine);

    if (s.summary) {
      var summaryLine = document.createElement("div");
      summaryLine.className = "list-item-meta";
      summaryLine.textContent = s.summary;
      main.appendChild(summaryLine);
    }

    item.appendChild(main);
    return item;
  }

  function renderSummaries(summaries) {
    if (!els.summaryList) return;
    els.summaryList.innerHTML = "";
    if (!summaries.length) {
      els.summaryList.appendChild(makeEmptyState("history.summaries_empty_title", "history.summaries_empty_note"));
      return;
    }
    summaries.forEach(function (s) {
      els.summaryList.appendChild(summaryItem(s));
    });
  }

  function loadHistory() {
    if (!els.list || !els.summaryList) return;
    return api("/remote/api/history?limit=30").then(function (res) {
      if (!mounted) return;
      if (!res.ok) {
        els.list.innerHTML = "";
        els.list.appendChild(makeEmptyState("history.load_error", "history.empty_note"));
        els.summaryList.innerHTML = "";
        return;
      }
      return res.json().then(function (data) {
        if (!mounted) return;
        renderMessages(data.messages || []);
        renderSummaries(data.summaries || []);
      });
    }).catch(function () {
      if (!mounted || !els.list) return;
      els.list.innerHTML = "";
      els.list.appendChild(makeEmptyState("history.load_error", "history.empty_note"));
      if (els.summaryList) els.summaryList.innerHTML = "";
    });
  }

  // ── Genel API (router.registerView sözleşmesi) ──

  function render(container) {
    mounted = true;
    els = {};
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "projects-view projects-detail-content";

    var h1 = document.createElement("h1");
    h1.textContent = t("history.title");
    root.appendChild(h1);

    var listCard = document.createElement("div");
    listCard.className = "card";
    var listTitle = document.createElement("div");
    listTitle.className = "card-title";
    listTitle.textContent = t("history.messages_title");
    var list = document.createElement("div");
    list.className = "list";
    listCard.appendChild(listTitle);
    listCard.appendChild(list);
    root.appendChild(listCard);

    var summaryCard = document.createElement("div");
    summaryCard.className = "card";
    var summaryTitle = document.createElement("div");
    summaryTitle.className = "card-title";
    summaryTitle.textContent = t("history.summaries_title");
    var summaryList = document.createElement("div");
    summaryList.className = "list";
    summaryCard.appendChild(summaryTitle);
    summaryCard.appendChild(summaryList);
    root.appendChild(summaryCard);

    container.appendChild(root);

    els.list = list;
    els.summaryList = summaryList;

    loadHistory();
  }

  function destroy() {
    mounted = false;
    els = {};
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/history", { render: render, destroy: destroy });
})(window);
