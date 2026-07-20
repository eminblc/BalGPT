/* RWEB-PAGE-3: Zamanlanmış görevler view — liste + duraklat/devam/sil
 * aksiyonları. `RemoteApp.router.registerView("#/tasks", {render, destroy})`
 * sözleşmesine uyar (bkz. router.js/plans.js/calendar.js — aynı desen).
 * `.card`/`.list`/`.list-item`/`.badge`/`.empty-state`/`.projects-*`
 * (components.css) yeniden kullanılır — yeni CSS eklenmedi.
 *
 * Veri kaynağı `RWEB-PAGE-3` + `RWEB-PAR-2` REST API'si (GET/POST
 * /remote/api/schedules, POST /remote/api/schedules/{id}/pause|resume,
 * DELETE /remote/api/schedules/{id}) — ince endpoint, iş mantığı
 * `features/scheduler.py`'den yeniden kullanılır.
 *
 * RWEB-PAR-2: Oluşturma formu — `plans.js::buildAddForm` ile aynı desen.
 * "Tekrarlayan (cron)" / "Tek seferlik" seçimine göre `cron_expr` veya
 * `run_at` (datetime-local → unix saniye) gönderilir; ikisi birlikte
 * gönderilmez (backend XOR doğrular).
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
    icon.textContent = titleKey.indexOf("feature_disabled") !== -1 ? "\uD83D\uDD12" :
      titleKey.indexOf("load_error") !== -1 ? "\u26A0\uFE0F" : "\u23F0";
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

  // ── Ekleme formu (RWEB-PAR-2) ──

  function buildAddForm() {
    var card = document.createElement("div");
    card.className = "card";

    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = t("tasks.add_title");
    card.appendChild(title);

    var form = document.createElement("form");
    form.className = "projects-detail-content";

    var descInput = document.createElement("input");
    descInput.type = "text";
    descInput.className = "projects-search";
    descInput.placeholder = t("tasks.description_placeholder");
    descInput.required = true;

    var typeSelect = document.createElement("select");
    [
      { value: "cron", key: "tasks.type_cron" },
      { value: "once", key: "tasks.type_once" },
    ].forEach(function (opt) {
      var o = document.createElement("option");
      o.value = opt.value;
      o.textContent = t(opt.key);
      typeSelect.appendChild(o);
    });

    var cronInput = document.createElement("input");
    cronInput.type = "text";
    cronInput.className = "projects-search";
    cronInput.placeholder = t("tasks.cron_placeholder");

    var runAtInput = document.createElement("input");
    runAtInput.type = "datetime-local";
    runAtInput.className = "projects-search";
    runAtInput.style.display = "none";

    typeSelect.addEventListener("change", function () {
      var isCron = typeSelect.value === "cron";
      cronInput.style.display = isCron ? "" : "none";
      runAtInput.style.display = isCron ? "none" : "";
    });

    var actionTypeSelect = document.createElement("select");
    [
      { value: "run_bridge", key: "tasks.action_run_bridge" },
      { value: "send_message", key: "tasks.action_send_message" },
    ].forEach(function (opt) {
      var o = document.createElement("option");
      o.value = opt.value;
      o.textContent = t(opt.key);
      actionTypeSelect.appendChild(o);
    });

    var messageInput = document.createElement("input");
    messageInput.type = "text";
    messageInput.className = "projects-search";
    messageInput.placeholder = t("tasks.message_placeholder");

    var row = document.createElement("div");
    row.className = "projects-actions";
    var submitBtn = document.createElement("button");
    submitBtn.type = "submit";
    submitBtn.className = "btn btn-primary";
    submitBtn.textContent = t("tasks.add_btn");
    row.appendChild(submitBtn);

    form.appendChild(descInput);
    form.appendChild(typeSelect);
    form.appendChild(cronInput);
    form.appendChild(runAtInput);
    form.appendChild(actionTypeSelect);
    form.appendChild(messageInput);
    form.appendChild(row);

    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var descVal = descInput.value.trim();
      if (!descVal) return;

      var body = {
        description: descVal,
        action_type: actionTypeSelect.value,
        message: messageInput.value.trim(),
      };
      if (typeSelect.value === "cron") {
        var cronVal = cronInput.value.trim();
        if (!cronVal) { window.alert(t("tasks.cron_required")); return; }
        body.cron_expr = cronVal;
      } else {
        if (!runAtInput.value) { window.alert(t("tasks.datetime_required")); return; }
        body.run_at = new Date(runAtInput.value).getTime() / 1000;
      }

      submitBtn.disabled = true;
      api("/remote/api/schedules", {
        method: "POST",
        body: JSON.stringify(body),
      }).then(function (res) {
        if (!mounted) return;
        submitBtn.disabled = false;
        if (!res.ok) {
          window.alert(t("tasks.add_error"));
          return;
        }
        form.reset();
        cronInput.style.display = "";
        runAtInput.style.display = "none";
        return loadList();
      }).catch(function () {
        if (!mounted) return;
        submitBtn.disabled = false;
        window.alert(t("tasks.add_error"));
      });
    });

    card.appendChild(form);
    return card;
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
        if (res.status === 503) {
          els.list.appendChild(makeEmptyState("tasks.feature_disabled", ""));
        } else {
          els.list.appendChild(makeEmptyState("tasks.load_error", "tasks.empty_note"));
        }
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

    root.appendChild(buildAddForm());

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
