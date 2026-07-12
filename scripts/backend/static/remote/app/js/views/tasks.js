/* RWEB-PAGE-3: Zamanlanmış görevler view — liste + duraklat/devam/sil
 * aksiyonları. `RemoteApp.router.registerView("#/tasks", {render, destroy})`
 * sözleşmesine uyar (bkz. router.js/plans.js/calendar.js — aynı desen).
 * `.card`/`.list`/`.list-item`/`.badge`/`.empty-state`/`.projects-*`
 * (components.css) yeniden kullanılır — yeni CSS eklenmedi.
 *
 * Veri kaynağı `RWEB-PAGE-3` REST API'si (GET /remote/api/schedules,
 * POST /remote/api/schedules/{id}/pause|resume, DELETE /remote/api/schedules/{id})
 * — ince endpoint, iş mantığı `features/scheduler.py`'den yeniden kullanılır.
 * Oluşturma formu bu view'da yok (kapsam dışı — mevcut `/agent/schedule` POST
 * endpoint'i zaten var).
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
  // özgü ikon (⏰) gösterilir; yeni i18n key gerektirmez (emoji dilden bağımsız).
  function makeEmptyState(titleKey, noteKey) {
    var empty = document.createElement("div");
    empty.className = "empty-state";
    var icon = document.createElement("div");
    icon.className = "empty-state-icon";
    icon.textContent = titleKey.indexOf("load_error") !== -1 ? "\u26A0\uFE0F" : "\u23F0";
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

  function formatTime(value) {
    if (!value) return "";
    // next_run_time: ISO string; next_run/last_run: unix epoch (saniye)
    var d = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    if (isNaN(d.getTime())) return String(value);
    return d.toLocaleString();
  }

  // ── Görev listesi ──

  function taskItem(task) {
    var item = document.createElement("div");
    item.className = "list-item";

    var main = document.createElement("div");
    main.className = "projects-meta";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("span");
    titleEl.className = "list-item-title";
    titleEl.textContent = task.description || task.id;
    var badge = document.createElement("span");
    var isActive = !!task.active;
    badge.className = "badge " + (isActive ? "badge-success" : "badge-warning");
    badge.textContent = t(isActive ? "tasks.status_active" : "tasks.status_paused");
    titleRow.appendChild(titleEl);
    titleRow.appendChild(badge);
    main.appendChild(titleRow);

    if (task.cron_expr) {
      var cron = document.createElement("div");
      cron.className = "list-item-meta";
      cron.textContent = t("tasks.cron_label") + ": " + task.cron_expr;
      main.appendChild(cron);
    }

    var nextRun = task.next_run_time || task.next_run;
    if (nextRun) {
      var next = document.createElement("div");
      next.className = "list-item-meta";
      next.textContent = t("tasks.next_run_label") + ": " + formatTime(nextRun);
      main.appendChild(next);
    }

    if (task.last_run) {
      var last = document.createElement("div");
      last.className = "list-item-meta";
      last.textContent = t("tasks.last_run_label") + ": " + formatTime(task.last_run);
      main.appendChild(last);
    }

    item.appendChild(main);

    var actions = document.createElement("div");
    actions.className = "projects-actions";

    var toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "btn btn-ghost";
    toggleBtn.textContent = t(isActive ? "tasks.pause_btn" : "tasks.resume_btn");
    toggleBtn.addEventListener("click", function () {
      var action = isActive ? "pause" : "resume";
      api("/remote/api/schedules/" + encodeURIComponent(task.id) + "/" + action, { method: "POST" })
        .then(function (res) {
          if (!mounted) return;
          if (!res.ok) { window.alert(t("tasks.action_error")); return; }
          return loadList();
        }).catch(function () { if (mounted) window.alert(t("tasks.action_error")); });
    });
    actions.appendChild(toggleBtn);

    var deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "btn btn-danger";
    deleteBtn.textContent = t("tasks.delete_btn");
    deleteBtn.addEventListener("click", function () {
      if (!window.confirm(t("tasks.delete_confirm").replace("{title}", task.description || task.id))) return;
      api("/remote/api/schedules/" + encodeURIComponent(task.id), { method: "DELETE" })
        .then(function (res) {
          if (!mounted) return;
          if (!res.ok) { window.alert(t("tasks.action_error")); return; }
          return loadList();
        }).catch(function () { if (mounted) window.alert(t("tasks.action_error")); });
    });
    actions.appendChild(deleteBtn);

    item.appendChild(actions);
    return item;
  }

  function renderList(tasks) {
    if (!els.list) return;
    els.list.innerHTML = "";
    var visible = tasks.filter(function (task) { return task.status !== "deleted"; });
    if (!visible.length) {
      els.list.appendChild(makeEmptyState("tasks.empty_title", "tasks.empty_note"));
      return;
    }
    visible.forEach(function (task) {
      els.list.appendChild(taskItem(task));
    });
  }

  function loadList() {
    if (!els.list) return;
    return api("/remote/api/schedules").then(function (res) {
      if (!mounted) return;
      if (!res.ok) {
        els.list.innerHTML = "";
        els.list.appendChild(makeEmptyState("tasks.load_error", "tasks.empty_note"));
        return;
      }
      return res.json().then(function (data) {
        if (!mounted) return;
        renderList(data.tasks || []);
      });
    }).catch(function () {
      if (!mounted || !els.list) return;
      els.list.innerHTML = "";
      els.list.appendChild(makeEmptyState("tasks.load_error", "tasks.empty_note"));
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
    h1.textContent = t("tasks.title");
    root.appendChild(h1);

    var listCard = document.createElement("div");
    listCard.className = "card";
    var list = document.createElement("div");
    list.className = "list";
    listCard.appendChild(list);
    root.appendChild(listCard);

    container.appendChild(root);

    els.list = list;

    loadList();
  }

  function destroy() {
    mounted = false;
    els = {};
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/tasks", { render: render, destroy: destroy });
})(window);
