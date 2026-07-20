/* RWEB-PAGE-1: Planlar view — liste (aktif/tamamlanan/tümü filtresi) + ekleme
 * formu + tamamla/sil aksiyonları. `RemoteApp.router.registerView("#/plans",
 * {render, destroy})` sözleşmesine uyar (bkz. router.js/projects.js — aynı
 * desen). `.card`/`.list`/`.list-item`/`.badge`/`.empty-state`/`.projects-*`
 * (components.css) yeniden kullanılır — yeni CSS eklenmedi.
 *
 * Veri kaynağı `RWEB-PAGE-1` REST API'si (GET/POST /remote/api/plans,
 * POST /remote/api/plans/{id}/complete, DELETE /remote/api/plans/{id}) —
 * ince endpoint, iş mantığı `features/plans.py`'den yeniden kullanılır.
 */
(function (global) {
  "use strict";

  var PRIORITY_BADGE_CLASS = { 1: "badge-danger", 2: "badge-accent", 3: "badge-success" };
  var FILTERS = ["active", "completed", "all"];

  var els = {};
  var mounted = false;
  var currentFilter = "active";

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  // RWEB-UX-1: boş-durum illüstrasyonu — hata durumunda ⚠️, aksi halde sayfaya
  // özgü ikon (📝) gösterilir; yeni i18n key gerektirmez (emoji dilden bağımsız).
  function makeEmptyState(titleKey, noteKey) {
    var empty = document.createElement("div");
    empty.className = "empty-state";
    var icon = document.createElement("div");
    icon.className = "empty-state-icon";
    icon.textContent = titleKey.indexOf("feature_disabled") !== -1 ? "\uD83D\uDD12" :
      titleKey.indexOf("load_error") !== -1 ? "\u26A0\uFE0F" : "\uD83D\uDCDD";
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

  function priorityLabel(priority) {
    var key = "plans.priority_" + priority;
    var label = t(key);
    return label === key ? String(priority) : label;
  }

  function formatDue(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000);
    return d.toLocaleDateString();
  }

  // ── Ekleme formu ──

  function buildAddForm() {
    var card = document.createElement("div");
    card.className = "card";

    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = t("plans.add_title");
    card.appendChild(title);

    var form = document.createElement("form");
    form.className = "projects-detail-content";

    var titleInput = document.createElement("input");
    titleInput.type = "text";
    titleInput.className = "projects-search";
    titleInput.placeholder = t("plans.title_placeholder");
    titleInput.required = true;

    var descInput = document.createElement("input");
    descInput.type = "text";
    descInput.className = "projects-search";
    descInput.placeholder = t("plans.description_placeholder");

    var prioritySelect = document.createElement("select");
    [1, 2, 3].forEach(function (p) {
      var opt = document.createElement("option");
      opt.value = String(p);
      opt.textContent = priorityLabel(p);
      if (p === 2) opt.selected = true;
      prioritySelect.appendChild(opt);
    });

    var dueInput = document.createElement("input");
    dueInput.type = "date";
    dueInput.className = "projects-search";

    var row = document.createElement("div");
    row.className = "projects-actions";
    var submitBtn = document.createElement("button");
    submitBtn.type = "submit";
    submitBtn.className = "btn btn-primary";
    submitBtn.textContent = t("plans.add_btn");
    row.appendChild(submitBtn);

    form.appendChild(titleInput);
    form.appendChild(descInput);
    form.appendChild(prioritySelect);
    form.appendChild(dueInput);
    form.appendChild(row);

    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var titleVal = titleInput.value.trim();
      if (!titleVal) return;
      var dueTs = dueInput.value ? new Date(dueInput.value + "T00:00:00").getTime() / 1000 : null;
      submitBtn.disabled = true;
      api("/remote/api/plans", {
        method: "POST",
        body: JSON.stringify({
          title: titleVal,
          description: descInput.value.trim(),
          priority: parseInt(prioritySelect.value, 10),
          due_date: dueTs,
        }),
      }).then(function (res) {
        if (!mounted) return;
        submitBtn.disabled = false;
        if (!res.ok) {
          window.alert(t("plans.add_error"));
          return;
        }
        form.reset();
        return loadList();
      }).catch(function () {
        if (!mounted) return;
        submitBtn.disabled = false;
        window.alert(t("plans.add_error"));
      });
    });

    card.appendChild(form);
    return card;
  }

  // ── Filtre sekmeleri ──

  function buildFilterTabs() {
    var row = document.createElement("div");
    row.className = "projects-actions";
    els.tabButtons = {};
    FILTERS.forEach(function (f) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn" + (f === currentFilter ? " btn-primary" : "");
      btn.textContent = t("plans.filter_" + f);
      btn.addEventListener("click", function () {
        if (currentFilter === f) return;
        currentFilter = f;
        updateFilterTabsActiveState();
        loadList();
      });
      row.appendChild(btn);
      els.tabButtons[f] = btn;
    });
    return row;
  }

  // RWEB-UX: sekmeler tek seferde kurulur; filtre değişiminde sadece
  // aktif sınıf toggle edilir (DOM node'lar yeniden oluşturulmaz).
  function updateFilterTabsActiveState() {
    if (!els.tabButtons) return;
    FILTERS.forEach(function (f) {
      var btn = els.tabButtons[f];
      if (!btn) return;
      btn.className = "btn" + (f === currentFilter ? " btn-primary" : "");
    });
  }

  // ── Plan listesi ──

  function planItem(p) {
    var item = document.createElement("div");
    item.className = "list-item";

    var main = document.createElement("div");
    main.className = "projects-meta";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("span");
    titleEl.className = "list-item-title";
    titleEl.textContent = p.title;
    var badge = document.createElement("span");
    badge.className = "badge " + (PRIORITY_BADGE_CLASS[p.priority] || "badge");
    badge.textContent = priorityLabel(p.priority);
    titleRow.appendChild(titleEl);
    titleRow.appendChild(badge);
    main.appendChild(titleRow);

    if (p.description) {
      var desc = document.createElement("div");
      desc.className = "list-item-meta";
      desc.textContent = p.description;
      main.appendChild(desc);
    }

    if (p.due_date) {
      var due = document.createElement("div");
      due.className = "list-item-meta";
      due.textContent = t("plans.due_label") + ": " + formatDue(p.due_date);
      main.appendChild(due);
    }

    item.appendChild(main);

    var actions = document.createElement("div");
    actions.className = "projects-actions";

    if (p.status !== "completed") {
      var completeBtn = document.createElement("button");
      completeBtn.type = "button";
      completeBtn.className = "btn btn-ghost";
      completeBtn.textContent = t("plans.complete_btn");
      completeBtn.addEventListener("click", function () {
        api("/remote/api/plans/" + encodeURIComponent(p.id) + "/complete", { method: "POST" })
          .then(function (res) {
            if (!mounted) return;
            if (!res.ok) { window.alert(t("plans.action_error")); return; }
            return loadList();
          }).catch(function () { if (mounted) window.alert(t("plans.action_error")); });
      });
      actions.appendChild(completeBtn);
    }

    var deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "btn btn-danger";
    deleteBtn.textContent = t("plans.delete_btn");
    deleteBtn.addEventListener("click", function () {
      if (!window.confirm(t("plans.delete_confirm").replace("{title}", p.title))) return;
      api("/remote/api/plans/" + encodeURIComponent(p.id), { method: "DELETE" })
        .then(function (res) {
          if (!mounted) return;
          if (!res.ok) { window.alert(t("plans.action_error")); return; }
          return loadList();
        }).catch(function () { if (mounted) window.alert(t("plans.action_error")); });
    });
    actions.appendChild(deleteBtn);

    item.appendChild(actions);
    return item;
  }

  function renderList(plans) {
    if (!els.list) return;
    els.list.innerHTML = "";
    if (!plans.length) {
      els.list.appendChild(makeEmptyState("plans.empty_title", "plans.empty_note"));
      return;
    }
    plans.forEach(function (p) {
      els.list.appendChild(planItem(p));
    });
  }

  function loadList() {
    if (!els.tabsRow || !els.list) return;

    return api("/remote/api/plans?status=" + encodeURIComponent(currentFilter)).then(function (res) {
      if (!mounted) return;
      if (!res.ok) {
        els.list.innerHTML = "";
        if (res.status === 503) {
          els.list.appendChild(makeEmptyState("plans.feature_disabled", ""));
        } else {
          els.list.appendChild(makeEmptyState("plans.load_error", "plans.empty_note"));
        }
        return;
      }
      return res.json().then(function (data) {
        if (!mounted) return;
        renderList(data.plans || []);
      });
    }).catch(function () {
      if (!mounted || !els.list) return;
      els.list.innerHTML = "";
      els.list.appendChild(makeEmptyState("plans.load_error", "plans.empty_note"));
    });
  }

  // ── Genel API (router.registerView sözleşmesi) ──

  function render(container) {
    mounted = true;
    currentFilter = "active";
    els = {};
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "projects-view projects-detail-content";

    var h1 = document.createElement("h1");
    h1.textContent = t("plans.title");
    root.appendChild(h1);

    root.appendChild(buildAddForm());

    var listCard = document.createElement("div");
    listCard.className = "card";
    var tabsRow = buildFilterTabs();
    var list = document.createElement("div");
    list.className = "list";
    listCard.appendChild(tabsRow);
    listCard.appendChild(list);
    root.appendChild(listCard);

    container.appendChild(root);

    els.tabsRow = tabsRow;
    els.list = list;

    loadList();
  }

  function destroy() {
    mounted = false;
    els = {};
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/plans", { render: render, destroy: destroy });
})(window);
