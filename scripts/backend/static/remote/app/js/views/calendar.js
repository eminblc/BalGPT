/* RWEB-PAGE-2: Takvim view — yaklaşan etkinlikler listesi + ekleme formu +
 * sil aksiyonu. `RemoteApp.router.registerView("#/calendar", {render,
 * destroy})` sözleşmesine uyar (bkz. router.js/plans.js — aynı desen).
 * `.card`/`.list`/`.list-item`/`.empty-state`/`.projects-*` (components.css)
 * yeniden kullanılır — yeni CSS eklenmedi.
 *
 * Veri kaynağı `RWEB-PAGE-2` REST API'si (GET/POST /remote/api/calendar,
 * DELETE /remote/api/calendar/{id}) — ince endpoint, iş mantığı
 * `features/calendar.py`'den yeniden kullanılır.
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
  // özgü ikon (📅) gösterilir; yeni i18n key gerektirmez (emoji dilden bağımsız).
  function makeEmptyState(titleKey, noteKey) {
    var empty = document.createElement("div");
    empty.className = "empty-state";
    var icon = document.createElement("div");
    icon.className = "empty-state-icon";
    icon.textContent = titleKey.indexOf("feature_disabled") !== -1 ? "\uD83D\uDD12" :
      titleKey.indexOf("load_error") !== -1 ? "\u26A0\uFE0F" : "\uD83D\uDCC5";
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

  function formatEventTime(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000);
    return d.toLocaleString();
  }

  // ── Ekleme formu ──

  function buildAddForm() {
    var card = document.createElement("div");
    card.className = "card";

    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = t("calendar.add_title");
    card.appendChild(title);

    var form = document.createElement("form");
    form.className = "projects-detail-content";

    var titleInput = document.createElement("input");
    titleInput.type = "text";
    titleInput.className = "projects-search";
    titleInput.placeholder = t("calendar.title_placeholder");
    titleInput.required = true;

    var descInput = document.createElement("input");
    descInput.type = "text";
    descInput.className = "projects-search";
    descInput.placeholder = t("calendar.description_placeholder");

    var timeInput = document.createElement("input");
    timeInput.type = "datetime-local";
    timeInput.className = "projects-search";
    timeInput.required = true;

    var remindInput = document.createElement("input");
    remindInput.type = "number";
    remindInput.className = "projects-search";
    remindInput.min = "0";
    remindInput.value = "30";
    remindInput.placeholder = t("calendar.remind_placeholder");

    var row = document.createElement("div");
    row.className = "projects-actions";
    var submitBtn = document.createElement("button");
    submitBtn.type = "submit";
    submitBtn.className = "btn btn-primary";
    submitBtn.textContent = t("calendar.add_btn");
    row.appendChild(submitBtn);

    form.appendChild(titleInput);
    form.appendChild(descInput);
    form.appendChild(timeInput);
    form.appendChild(remindInput);
    form.appendChild(row);

    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var titleVal = titleInput.value.trim();
      if (!titleVal || !timeInput.value) return;
      var eventTs = new Date(timeInput.value).getTime() / 1000;
      submitBtn.disabled = true;
      api("/remote/api/calendar", {
        method: "POST",
        body: JSON.stringify({
          title: titleVal,
          description: descInput.value.trim(),
          event_time: eventTs,
          remind_before_minutes: parseInt(remindInput.value, 10) || 0,
        }),
      }).then(function (res) {
        if (!mounted) return;
        submitBtn.disabled = false;
        if (!res.ok) {
          window.alert(t("calendar.add_error"));
          return;
        }
        form.reset();
        remindInput.value = "30";
        return loadList();
      }).catch(function () {
        if (!mounted) return;
        submitBtn.disabled = false;
        window.alert(t("calendar.add_error"));
      });
    });

    card.appendChild(form);
    return card;
  }

  // ── Etkinlik listesi ──

  function eventItem(e) {
    var item = document.createElement("div");
    item.className = "list-item";

    var main = document.createElement("div");
    main.className = "projects-meta";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("span");
    titleEl.className = "list-item-title";
    titleEl.textContent = e.title;
    titleRow.appendChild(titleEl);
    main.appendChild(titleRow);

    if (e.description) {
      var desc = document.createElement("div");
      desc.className = "list-item-meta";
      desc.textContent = e.description;
      main.appendChild(desc);
    }

    var when = document.createElement("div");
    when.className = "list-item-meta";
    when.textContent = t("calendar.when_label") + ": " + formatEventTime(e.event_time);
    main.appendChild(when);

    item.appendChild(main);

    var actions = document.createElement("div");
    actions.className = "projects-actions";

    var deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "btn btn-danger";
    deleteBtn.textContent = t("calendar.delete_btn");
    deleteBtn.addEventListener("click", function () {
      if (!window.confirm(t("calendar.delete_confirm").replace("{title}", e.title))) return;
      api("/remote/api/calendar/" + encodeURIComponent(e.id), { method: "DELETE" })
        .then(function (res) {
          if (!mounted) return;
          if (!res.ok) { window.alert(t("calendar.action_error")); return; }
          return loadList();
        }).catch(function () { if (mounted) window.alert(t("calendar.action_error")); });
    });
    actions.appendChild(deleteBtn);

    item.appendChild(actions);
    return item;
  }

  function renderList(events) {
    if (!els.list) return;
    els.list.innerHTML = "";
    if (!events.length) {
      els.list.appendChild(makeEmptyState("calendar.empty_title", "calendar.empty_note"));
      return;
    }
    events.forEach(function (e) {
      els.list.appendChild(eventItem(e));
    });
  }

  function loadList() {
    if (!els.list) return;
    return api("/remote/api/calendar").then(function (res) {
      if (!mounted) return;
      if (!res.ok) {
        els.list.innerHTML = "";
        if (res.status === 503) {
          els.list.appendChild(makeEmptyState("calendar.feature_disabled", ""));
        } else {
          els.list.appendChild(makeEmptyState("calendar.load_error", "calendar.empty_note"));
        }
        return;
      }
      return res.json().then(function (data) {
        if (!mounted) return;
        renderList(data.events || []);
      });
    }).catch(function () {
      if (!mounted || !els.list) return;
      els.list.innerHTML = "";
      els.list.appendChild(makeEmptyState("calendar.load_error", "calendar.empty_note"));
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
    h1.textContent = t("calendar.title");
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
  global.RemoteApp.router.registerView("#/calendar", { render: render, destroy: destroy });
})(window);
