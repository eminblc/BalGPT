/* RWEB-PAR-3: Log görüntüleyici view — dosya seçimi + seviye filtresi +
 * serbest metin arama ile `outputs/logs/*.log` dosyalarının son N satırını
 * gösterir (`/root-log` komutunun sabit 5-satırlık WhatsApp özetinden daha
 * detaylı web görünümü). `RemoteApp.router.registerView("#/logs",
 * {render, destroy})` sözleşmesine uyar (bkz. router.js/history.js — aynı
 * desen). `.card`/`.list`/`.list-item`/`.badge`/`.empty-state`/
 * `.projects-search`/`.projects-actions` (components.css) yeniden
 * kullanılır — yeni CSS eklenmedi.
 *
 * Veri kaynağı `GET /remote/api/logs/files` (dosya listesi) + `GET
 * /remote/api/logs?file=..&tail=..&level=..&q=..` (`routers/remote/_logs.py`)
 * — ince endpoint, iş mantığı yok (LOG_DIR altındaki JSON Lines dosyalarını
 * parse eder).
 */
(function (global) {
  "use strict";

  var LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"];
  var LEVEL_BADGE = { ERROR: "badge-danger", WARNING: "badge-warning", INFO: "badge-accent", DEBUG: "badge" };
  var SEARCH_DEBOUNCE_MS = 300;

  var els = {};
  var mounted = false;
  var searchTimer = null;
  var loadSeq = 0;

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  function makeEmptyState(titleKey, noteKey) {
    var empty = document.createElement("div");
    empty.className = "empty-state";
    var icon = document.createElement("div");
    icon.className = "empty-state-icon";
    icon.textContent = titleKey.indexOf("load_error") !== -1 ? "\u26A0\uFE0F" : "\uD83D\uDCC4";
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
    // asctime formatı: "2026-07-13 09:10:42,959" — tarayıcı Date'in ayrıştırabilmesi
    // için virgülü nokta ile değiştirip "T" ile birleştiriyoruz.
    var iso = ts.replace(" ", "T").replace(",", ".");
    var d = new Date(iso);
    if (isNaN(d.getTime())) return ts;
    return d.toLocaleTimeString();
  }

  // ── Filtre çubuğu ──

  function buildFilterCard() {
    var card = document.createElement("div");
    card.className = "card";

    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = t("logs.filter_title");
    card.appendChild(title);

    var row = document.createElement("div");
    row.className = "projects-detail-content";

    var fileSelect = document.createElement("select");
    fileSelect.addEventListener("change", function () { loadLogs(); });

    var levelSelect = document.createElement("select");
    var anyLevelOpt = document.createElement("option");
    anyLevelOpt.value = "";
    anyLevelOpt.textContent = t("logs.level_all");
    levelSelect.appendChild(anyLevelOpt);
    LEVELS.forEach(function (lvl) {
      var opt = document.createElement("option");
      opt.value = lvl;
      opt.textContent = lvl;
      levelSelect.appendChild(opt);
    });
    levelSelect.addEventListener("change", function () { loadLogs(); });

    var searchInput = document.createElement("input");
    searchInput.type = "text";
    searchInput.className = "projects-search";
    searchInput.placeholder = t("logs.search_placeholder");
    searchInput.addEventListener("input", function () {
      if (searchTimer) clearTimeout(searchTimer);
      searchTimer = setTimeout(function () { loadLogs(); }, SEARCH_DEBOUNCE_MS);
    });

    var actionsRow = document.createElement("div");
    actionsRow.className = "projects-actions";
    var refreshBtn = document.createElement("button");
    refreshBtn.type = "button";
    refreshBtn.className = "btn btn-ghost";
    refreshBtn.textContent = t("logs.refresh_btn");
    refreshBtn.addEventListener("click", function () { loadLogs(); });
    actionsRow.appendChild(refreshBtn);

    row.appendChild(fileSelect);
    row.appendChild(levelSelect);
    row.appendChild(searchInput);
    row.appendChild(actionsRow);
    card.appendChild(row);

    els.fileSelect = fileSelect;
    els.levelSelect = levelSelect;
    els.searchInput = searchInput;
    return card;
  }

  function loadFiles() {
    return api("/remote/api/logs/files").then(function (res) {
      if (!res.ok || !mounted) return;
      return res.json().then(function (data) {
        if (!mounted || !els.fileSelect) return;
        var files = data.files || [];
        els.fileSelect.innerHTML = "";
        files.forEach(function (f) {
          var opt = document.createElement("option");
          opt.value = f.name;
          opt.textContent = f.name + ".log";
          els.fileSelect.appendChild(opt);
        });
        var preferred = files.some(function (f) { return f.name === "app"; }) ? "app" : (files[0] && files[0].name);
        if (preferred) els.fileSelect.value = preferred;
        loadLogs();
      });
    }).catch(function () {});
  }

  // ── Log listesi ──

  function logItem(line) {
    var item = document.createElement("div");
    item.className = "list-item";

    var main = document.createElement("div");
    main.className = "projects-meta";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("span");
    titleEl.className = "list-item-title";
    titleEl.textContent = line.message || line.raw;
    titleRow.appendChild(titleEl);
    if (line.level) {
      var badge = document.createElement("span");
      badge.className = "badge " + (LEVEL_BADGE[line.level] || "badge");
      badge.textContent = line.level;
      titleRow.appendChild(badge);
    }
    main.appendChild(titleRow);

    var metaLine = document.createElement("div");
    metaLine.className = "list-item-meta";
    var metaText = formatTime(line.ts);
    if (line.logger) metaText += (metaText ? " · " : "") + line.logger;
    if (line.func) metaText += " · " + line.func + (line.lineno ? ":" + line.lineno : "");
    metaLine.textContent = metaText;
    main.appendChild(metaLine);

    item.appendChild(main);
    return item;
  }

  function loadLogs() {
    if (!els.list || !els.fileSelect || !els.fileSelect.value) return;
    var params = new URLSearchParams({
      file: els.fileSelect.value,
      tail: "200",
      level: els.levelSelect ? els.levelSelect.value : "",
      q: els.searchInput ? els.searchInput.value.trim() : "",
    });
    // RWEB-BUG-006: select/arama değişiklikleri örtüşen fetch'ler tetikleyebilir;
    // yalnızca en son başlatılan istek sonucu render edilsin diye monoton seq guard'ı.
    var seq = ++loadSeq;
    return api("/remote/api/logs?" + params.toString()).then(function (res) {
      if (!mounted || seq !== loadSeq) return;
      if (!res.ok) {
        els.list.innerHTML = "";
        els.list.appendChild(makeEmptyState("logs.load_error", "logs.empty_note"));
        return;
      }
      return res.json().then(function (data) {
        if (!mounted || seq !== loadSeq) return;
        var lines = data.lines || [];
        els.list.innerHTML = "";
        if (!lines.length) {
          els.list.appendChild(makeEmptyState("logs.empty_title", "logs.empty_note"));
          return;
        }
        // En yeni satır en üstte — ters yönde döngü, reverse() kopyası alloke edilmez.
        var frag = document.createDocumentFragment();
        for (var i = lines.length - 1; i >= 0; i--) {
          frag.appendChild(logItem(lines[i]));
        }
        els.list.appendChild(frag);
      });
    }).catch(function () {
      if (!mounted || !els.list || seq !== loadSeq) return;
      els.list.innerHTML = "";
      els.list.appendChild(makeEmptyState("logs.load_error", "logs.empty_note"));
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
    h1.textContent = t("logs.title");
    root.appendChild(h1);

    root.appendChild(buildFilterCard());

    var listCard = document.createElement("div");
    listCard.className = "card";
    var listTitle = document.createElement("div");
    listTitle.className = "card-title";
    listTitle.textContent = t("logs.list_title");
    var list = document.createElement("div");
    list.className = "list";
    listCard.appendChild(listTitle);
    listCard.appendChild(list);
    root.appendChild(listCard);

    container.appendChild(root);

    els.list = list;

    loadFiles();
  }

  function destroy() {
    mounted = false;
    if (searchTimer) clearTimeout(searchTimer);
    els = {};
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/logs", { render: render, destroy: destroy });
})(window);
