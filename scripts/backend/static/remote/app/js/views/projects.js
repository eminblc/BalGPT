/* RWEB-PROJ-2: Projeler view — kart listesi (arama) + proje detay sayfası.
 * `RemoteApp.router.registerView("#/projects", {render, destroy})` sözleşmesine
 * uyar (bkz. router.js/chat.js — aynı desen); router zaten `#/projects/<id>`
 * hash'ini `#/projects` route'una eşliyor (baseHash), bu yüzden proje id'si
 * burada hash'ten elle ayrıştırılır (chat.js::initialSessionIdFromHash ile
 * aynı desen).
 *
 * Veri kaynağı `RWEB-PROJ-1` REST API'si (GET /remote/api/projects,
 * GET /remote/api/projects/{id}, POST /remote/api/projects/{id}/services/{action}) —
 * yeni endpoint eklenmedi.
 *
 * Servis start/stop/restart doğrudan REST üzerinden çalışır (TOTP gerektirmez,
 * `menu_project.py` project_start_/stop_/restart_ handler'larıyla simetrik). Root
 * context atama / beta / scan / backlog / silme gibi çok-adımlı veya TOTP
 * gerektiren akışlar tekrar yazılmaz — `RemoteApp.actionConsole.open()` ile
 * mevcut reply_id akışları tetiklenir:
 *   - root_set_<id>            (menu_project.py::_hp_root_set)
 *   - beta_start_<id>          (menu_project.py::_hp_beta_start)
 *   - cmd_scan / cmd_backlog   (scan_cmd.py / backlog_cmd.py button_id — aktif
 *                                root context'e göre çalışır, WhatsApp'taki
 *                                davranışla birebir aynı)
 *   - project_delete_confirm_<id> (menu_project.py::_hp_project_delete_confirm
 *                                   → math challenge + owner TOTP)
 */
(function (global) {
  "use strict";

  var STATUS_BADGE_CLASS = { running: "badge-success", stopped: "badge-danger", beta: "badge-accent" };

  var els = {};
  var mounted = false;
  var allProjects = [];

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  function projectIdFromHash() {
    var parts = (window.location.hash || "").split("/");
    return parts.length > 2 && parts[2] ? decodeURIComponent(parts[2]) : null;
  }

  function statusBadgeClass(status) {
    return STATUS_BADGE_CLASS[status] || "badge";
  }

  function statusLabel(status) {
    var key = "projects.status_" + status;
    var label = t(key);
    return label === key ? status : label;
  }

  // ── Liste görünümü ──

  function buildListDom(container) {
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "projects-view";

    var header = document.createElement("div");
    header.className = "projects-header";

    var h1 = document.createElement("h1");
    h1.textContent = t("projects.title");

    var newBtn = makeActionBtn(t("projects.new_project_btn"), "btn", function () {
      global.RemoteApp.actionConsole.open({ replyId: "project_new", label: t("projects.new_project_btn") });
    });

    var search = document.createElement("input");
    search.type = "search";
    search.className = "projects-search";
    search.placeholder = t("projects.search_placeholder");
    search.addEventListener("input", function () {
      applyFilter(search.value);
    });

    header.appendChild(h1);
    header.appendChild(newBtn);
    header.appendChild(search);

    var grid = document.createElement("div");
    grid.className = "projects-grid";

    root.appendChild(header);
    root.appendChild(grid);
    container.appendChild(root);

    els = { grid: grid, search: search };
  }

  // RWEB-UX-1: boş-durum illüstrasyonu — hata durumunda ⚠️, "bulunamadı"
  // durumunda 🔍, aksi halde sayfaya özgü ikon (📁); yeni i18n key gerektirmez
  // (emoji dilden bağımsız).
  function emptyStateIcon(titleKey) {
    if (titleKey.indexOf("load_error") !== -1) return "\u26A0\uFE0F";
    if (titleKey.indexOf("not_found") !== -1) return "\uD83D\uDD0D";
    return "\uD83D\uDCC1";
  }

  function makeEmptyState(titleKey, noteKey) {
    var empty = document.createElement("div");
    empty.className = "empty-state";
    var icon = document.createElement("div");
    icon.className = "empty-state-icon";
    icon.textContent = emptyStateIcon(titleKey);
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

  function renderCards(list) {
    if (!els.grid) return;
    els.grid.innerHTML = "";
    if (list.length === 0) {
      els.grid.appendChild(makeEmptyState("projects.empty_title", "projects.empty_note"));
      return;
    }
    list.forEach(function (p) {
      var card = document.createElement("div");
      card.className = "card project-card";
      card.tabIndex = 0;

      var titleRow = document.createElement("div");
      titleRow.className = "project-card-title-row";

      var title = document.createElement("span");
      title.className = "card-title";
      title.textContent = p.emoji + " " + p.name;

      var badge = document.createElement("span");
      badge.className = "badge " + statusBadgeClass(p.status);
      badge.textContent = statusLabel(p.status);

      titleRow.appendChild(title);
      titleRow.appendChild(badge);

      var subtitle = document.createElement("div");
      subtitle.className = "card-subtitle";
      subtitle.textContent = p.port ? "port " + p.port : "";

      card.appendChild(titleRow);
      if (p.port) card.appendChild(subtitle);

      var open = function () {
        window.location.hash = "#/projects/" + encodeURIComponent(p.id);
      };
      card.addEventListener("click", open);
      card.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(); }
      });

      els.grid.appendChild(card);
    });
  }

  function applyFilter(query) {
    var q = (query || "").trim().toLowerCase();
    var filtered = !q ? allProjects : allProjects.filter(function (p) {
      return (p.name || "").toLowerCase().indexOf(q) !== -1;
    });
    renderCards(filtered);
  }

  function loadList() {
    return api("/remote/api/projects").then(function (res) {
      if (!mounted) return;
      if (!res.ok) {
        els.grid.innerHTML = "";
        els.grid.appendChild(makeEmptyState("projects.load_error", "projects.empty_note"));
        return;
      }
      return res.json().then(function (data) {
        if (!mounted) return;
        allProjects = data.projects || [];
        applyFilter(els.search.value);
      });
    }).catch(function () {
      if (!mounted || !els.grid) return;
      els.grid.innerHTML = "";
      els.grid.appendChild(makeEmptyState("projects.load_error", "projects.empty_note"));
    });
  }

  // ── Detay görünümü ──

  function buildDetailDom(container) {
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "projects-view projects-detail";

    var backBtn = document.createElement("button");
    backBtn.type = "button";
    backBtn.className = "btn btn-ghost projects-back";
    backBtn.textContent = t("projects.back");
    backBtn.addEventListener("click", function () {
      window.location.hash = "#/projects";
    });

    var content = document.createElement("div");
    content.className = "projects-detail-content";

    root.appendChild(backBtn);
    root.appendChild(content);
    container.appendChild(root);

    els = { content: content };
  }

  function metaLine(label, value) {
    var line = document.createElement("div");
    line.className = "projects-meta-line";
    var l = document.createElement("span");
    l.className = "projects-meta-label";
    l.textContent = label;
    var v = document.createElement("span");
    v.className = "projects-meta-value";
    v.textContent = value || "\u2014";
    line.appendChild(l);
    line.appendChild(v);
    return line;
  }

  function makeContextBadge(text) {
    var badge = document.createElement("span");
    badge.className = "badge badge-accent";
    badge.textContent = text;
    return badge;
  }

  function makeActionBtn(label, cls, onClick) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = cls;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function serviceAction(id, action) {
    return api("/remote/api/projects/" + encodeURIComponent(id) + "/services/" + action, { method: "POST" })
      .then(function (res) {
        if (!mounted) return;
        if (!res.ok) {
          window.alert(t("projects.service_action_error"));
          return;
        }
        return loadDetail(id);
      }).catch(function () {
        if (mounted) window.alert(t("projects.service_action_error"));
      });
  }

  function renderDetail(p) {
    if (!els.content) return;
    var content = els.content;
    content.innerHTML = "";

    var card = document.createElement("div");
    card.className = "card projects-detail-card";

    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var titleEl = document.createElement("h1");
    titleEl.className = "card-title";
    titleEl.textContent = p.emoji + " " + p.name;
    var badge = document.createElement("span");
    badge.className = "badge " + statusBadgeClass(p.status);
    badge.textContent = statusLabel(p.status);
    titleRow.appendChild(titleEl);
    titleRow.appendChild(badge);
    card.appendChild(titleRow);

    var ctx = p.context || {};
    var ctxRow = document.createElement("div");
    ctxRow.className = "projects-context-badges";
    if (ctx.is_root_active) ctxRow.appendChild(makeContextBadge(t("projects.context_root")));
    if (ctx.is_beta) ctxRow.appendChild(makeContextBadge(t("projects.context_beta")));
    if (ctx.is_focus) ctxRow.appendChild(makeContextBadge(t("projects.context_focus")));
    if (ctxRow.children.length) card.appendChild(ctxRow);

    if (p.description) {
      var desc = document.createElement("p");
      desc.className = "card-subtitle";
      desc.textContent = p.description;
      card.appendChild(desc);
    }

    var meta = document.createElement("div");
    meta.className = "projects-meta";
    meta.appendChild(metaLine(t("projects.path_label"), p.path));
    if (p.created_at) meta.appendChild(metaLine(t("projects.created_label"), p.created_at));
    if (p.updated_at) meta.appendChild(metaLine(t("projects.updated_label"), p.updated_at));
    card.appendChild(meta);

    content.appendChild(card);

    var svcCard = document.createElement("div");
    svcCard.className = "card";
    var svcTitle = document.createElement("div");
    svcTitle.className = "card-title";
    svcTitle.textContent = t("projects.services_title");
    svcCard.appendChild(svcTitle);

    if (!p.services || p.services.length === 0) {
      var noSvc = document.createElement("p");
      noSvc.className = "card-subtitle";
      noSvc.textContent = t("projects.no_services");
      svcCard.appendChild(noSvc);
    } else {
      var list = document.createElement("div");
      list.className = "list";
      p.services.forEach(function (s) {
        var item = document.createElement("div");
        item.className = "list-item projects-service-item";
        var svcTitleEl = document.createElement("span");
        svcTitleEl.className = "list-item-title";
        svcTitleEl.textContent = s.name || s.type || "\u2014";
        var svcMeta = document.createElement("span");
        svcMeta.className = "list-item-meta";
        svcMeta.textContent = s.port ? "port " + s.port : "";
        item.appendChild(svcTitleEl);
        item.appendChild(svcMeta);
        list.appendChild(item);
      });
      svcCard.appendChild(list);
    }
    content.appendChild(svcCard);

    var actions = document.createElement("div");
    actions.className = "projects-actions";
    actions.appendChild(makeActionBtn(t("projects.action_start"), "btn", function () {
      serviceAction(p.id, "start");
    }));
    actions.appendChild(makeActionBtn(t("projects.action_stop"), "btn", function () {
      serviceAction(p.id, "stop");
    }));
    actions.appendChild(makeActionBtn(t("projects.action_restart"), "btn", function () {
      serviceAction(p.id, "restart");
    }));
    actions.appendChild(makeActionBtn(t("projects.action_root_set"), "btn", function () {
      global.RemoteApp.actionConsole.open({ replyId: "root_set_" + p.id, label: t("projects.action_root_set") });
    }));
    actions.appendChild(makeActionBtn(t("projects.action_beta"), "btn", function () {
      global.RemoteApp.actionConsole.open({ replyId: "beta_start_" + p.id, label: t("projects.action_beta") });
    }));
    actions.appendChild(makeActionBtn(t("projects.action_scan"), "btn", function () {
      global.RemoteApp.actionConsole.open({ replyId: "cmd_scan", label: t("projects.action_scan") });
    }));
    actions.appendChild(makeActionBtn(t("projects.action_backlog"), "btn", function () {
      global.RemoteApp.actionConsole.open({ replyId: "cmd_backlog", label: t("projects.action_backlog") });
    }));
    actions.appendChild(makeActionBtn(t("projects.action_delete"), "btn btn-danger", function () {
      if (!window.confirm(t("projects.delete_confirm").replace("{name}", p.name))) return;
      global.RemoteApp.actionConsole.open({
        replyId: "project_delete_confirm_" + p.id,
        label: t("projects.action_delete"),
      });
    }));
    content.appendChild(actions);
  }

  function loadDetail(id) {
    return api("/remote/api/projects/" + encodeURIComponent(id)).then(function (res) {
      if (!mounted) return;
      if (res.status === 404) {
        els.content.innerHTML = "";
        els.content.appendChild(makeEmptyState("projects.not_found_title", "projects.not_found_note"));
        return;
      }
      if (!res.ok) {
        els.content.innerHTML = "";
        els.content.appendChild(makeEmptyState("projects.load_error", "projects.empty_note"));
        return;
      }
      return res.json().then(function (data) {
        if (!mounted) return;
        renderDetail(data);
      });
    }).catch(function () {
      if (!mounted || !els.content) return;
      els.content.innerHTML = "";
      els.content.appendChild(makeEmptyState("projects.load_error", "projects.empty_note"));
    });
  }

  // ── Genel API (router.registerView sözleşmesi) ──

  function render(container) {
    mounted = true;
    var id = projectIdFromHash();
    if (id) {
      buildDetailDom(container);
      loadDetail(id);
    } else {
      allProjects = [];
      buildListDom(container);
      loadList();
    }
  }

  function destroy() {
    mounted = false;
    els = {};
    allProjects = [];
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/projects", { render: render, destroy: destroy });
})(window);
