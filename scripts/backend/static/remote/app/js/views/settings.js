/* RWEB-PAGE-5: Durum + Ayarlar view — en sık kullanılan panel (ÖNE ALINDI).
 * `RemoteApp.router.registerView("#/settings", {render, destroy})` sözleşmesine
 * uyar (bkz. router.js/projects.js — aynı desen).
 *
 * Kapsam:
 *   - Servis sağlığı: `GET /health` (main.py — public, guard'sız; aynı origin'den
 *     çağrılır, ayrı bir /remote/api endpoint'i eklenmedi).
 *   - Model/Effort/Thinking: chat.js'in topbar'ıyla BİREBİR aynı REST'ler
 *     (`/remote/api/models`, `/remote/api/status`, `/remote/api/model`,
 *     `/remote/api/thinking`, `/remote/api/effort` — RWEB-CHAT-1), burada tam
 *     genişlikte kalıcı kontrol olarak sunulur.
 *   - Sesli asistan aç/kapa: `GET`/`POST /remote/api/voice/enabled`
 *     (RVOICE-3 §5.9, `routers/remote/_voice.py`) — hazır endpoint.
 *   - Dil: mevcut dil `GET /remote/api/i18n`'den okunur (RWEB-I18N-1); değişiklik
 *     için ayrı bir REST eklenmedi — `/lang` komutunun kendi buton akışı
 *     (`lang_select_tr`/`lang_select_en`, bkz. `guards/commands/lang_cmd.py` +
 *     `routers/_dispatcher.py::_route_interactive`) Action Console üzerinden
 *     tetiklenir (projects.js'in root_set/beta_start deseniyle aynı).
 *   - Saat dilimi / token istatistikleri: dedike REST'leri yok — `/timezone` ve
 *     `/tokens` komutlarının mevcut buton akışları (`cmd_tokens` button_id,
 *     `timezone_cmd.py`) Action Console'da açılır.
 *   - Tema: tamamen istemci-taraflı — `<html data-theme>` (bkz. base.css) +
 *     localStorage; SPA hash-navigasyonu sırasında kalıcı (sayfa yeniden
 *     yüklenmediği sürece), sert reload'da index.html'in varsayılanına
 *     (`dark`) döner.
 *   - Lock/Restart/Shutdown: Action Console üzerinden `/lock`, `/unlock` (metin
 *     tetikleyici — button_id yok) ve `cmd_restart`/`cmd_shutdown` (button_id,
 *     `_dispatcher.py::_CMD_SHORTCUTS`) — TOTP akışı WhatsApp'taki ile birebir.
 */
(function (global) {
  "use strict";

  var THEME_STORAGE_KEY = "balgpt_theme";
  var EFFORT_LEVELS = ["low", "medium", "high", "max"];
  var HEALTH_BADGE_CLASS = { ok: "badge-success", down: "badge-danger", disabled: "badge", degraded: "badge-warning" };

  var els = {};
  var mounted = false;

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  function openConsole(trigger) {
    global.RemoteApp.actionConsole.open(trigger);
  }

  // ── Ortak yapı yardımcıları ──

  function makeCard(titleKey) {
    var card = document.createElement("div");
    card.className = "card";
    var titleRow = document.createElement("div");
    titleRow.className = "project-card-title-row";
    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = t(titleKey);
    titleRow.appendChild(title);
    card.appendChild(titleRow);
    return { card: card, titleRow: titleRow };
  }

  function makeRow(labelKey, control) {
    var row = document.createElement("div");
    row.className = "projects-meta-line";
    var label = document.createElement("span");
    label.className = "projects-meta-label";
    label.textContent = t(labelKey);
    var value = document.createElement("span");
    value.className = "projects-meta-value";
    value.appendChild(control);
    row.appendChild(label);
    row.appendChild(value);
    return row;
  }

  function makeBtn(text, cls, onClick) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = cls;
    btn.textContent = text;
    btn.addEventListener("click", onClick);
    return btn;
  }

  // ── Acil Kill-Switch (RWEB-SEC-1) ──
  // `/public-off` Perm.OWNER_CONFIRM (PUBGATE-CONFIRM-1, guards/commands/public_gate_cmd.py)
  // — TOTP'suz, yalnızca evet/hayır onayı ister. openConsole({text:...}) tetikleyicisi
  // metni `/remote/ws`'e chat mesajı gibi gönderir (action_console.js), GuardChain'den
  // WhatsApp/Telegram ile birebir aynı şekilde geçer; sunucunun döndürdüğü evet/hayır
  // butonları konsolda otomatik render edilir (addButtons) — ekstra window.confirm()
  // eklenmedi, PUBGATE-CONFIRM-1 akışının kendisi zaten tek onay adımı.

  function buildKillSwitchCard() {
    var parts = makeCard("settings.kill_switch_title");
    var note = document.createElement("p");
    note.className = "card-subtitle";
    note.textContent = t("settings.kill_switch_note");
    var btn = makeBtn(t("settings.kill_switch_btn"), "btn btn-danger", function () {
      openConsole({ text: "/public-off", label: t("settings.kill_switch_btn") });
    });
    parts.card.appendChild(note);
    parts.card.appendChild(btn);
    return parts.card;
  }

  // ── Servis Sağlığı ──

  function buildHealthCard() {
    var parts = makeCard("settings.health_title");
    var refreshBtn = makeBtn(t("settings.health_refresh"), "btn btn-ghost", function () {
      loadHealth();
    });
    parts.titleRow.appendChild(refreshBtn);

    var list = document.createElement("div");
    list.className = "list";
    parts.card.appendChild(list);

    els.healthList = list;
    return parts.card;
  }

  function healthItem(labelText, statusKey, detail) {
    var item = document.createElement("div");
    item.className = "list-item";
    var title = document.createElement("span");
    title.className = "list-item-title";
    title.textContent = labelText;
    var meta = document.createElement("span");
    meta.className = "list-item-meta";
    var badge = document.createElement("span");
    badge.className = "badge " + (HEALTH_BADGE_CLASS[statusKey] || "badge");
    var badgeKey = "settings.health_" + statusKey;
    var badgeText = t(badgeKey);
    badge.textContent = badgeText === badgeKey ? statusKey : badgeText;
    meta.appendChild(badge);
    if (detail) {
      var detailSpan = document.createElement("span");
      detailSpan.textContent = " " + detail;
      meta.appendChild(detailSpan);
    }
    item.appendChild(title);
    item.appendChild(meta);
    return item;
  }

  function loadHealth() {
    if (!els.healthList) return;
    els.healthList.innerHTML = "";
    fetch("/health").then(function (res) {
      if (!res.ok) throw new Error("health_error");
      return res.json();
    }).then(function (data) {
      if (!mounted || !els.healthList) return;
      els.healthList.innerHTML = "";
      var overallKey = data.status === "ok" ? "ok" : "degraded";
      els.healthList.appendChild(healthItem(t("settings.health_overall"), overallKey));
      els.healthList.appendChild(healthItem(t("settings.health_bridge"), data.bridge === "ok" ? "ok" : "down", data.bridge_detail));
      els.healthList.appendChild(healthItem(t("settings.health_db"), data.db === "ok" ? "ok" : "down"));
      var schedulerKey = data.scheduler === "ok" ? "ok" : (data.scheduler === "disabled" ? "disabled" : "down");
      els.healthList.appendChild(healthItem(t("settings.health_scheduler"), schedulerKey));
      if (data.public_url) {
        var urlItem = document.createElement("div");
        urlItem.className = "list-item";
        var urlTitle = document.createElement("span");
        urlTitle.className = "list-item-title";
        urlTitle.textContent = t("settings.health_public_url");
        var urlMeta = document.createElement("span");
        urlMeta.className = "list-item-meta";
        urlMeta.textContent = data.public_url;
        urlItem.appendChild(urlTitle);
        urlItem.appendChild(urlMeta);
        els.healthList.appendChild(urlItem);
      }
    }).catch(function () {
      if (!mounted || !els.healthList) return;
      els.healthList.innerHTML = "";
      var errItem = document.createElement("div");
      errItem.className = "list-item";
      errItem.textContent = t("settings.health_load_error");
      els.healthList.appendChild(errItem);
    });
  }

  // ── Model / Effort / Thinking ──

  function buildModelCard() {
    var parts = makeCard("settings.model_title");

    var modelSelect = document.createElement("select");
    modelSelect.addEventListener("change", function () {
      api("/remote/api/model", { method: "POST", body: JSON.stringify({ alias: modelSelect.value }) });
    });

    var thinkingBtn = document.createElement("button");
    thinkingBtn.type = "button";
    thinkingBtn.className = "btn btn-ghost chat-thinking-toggle";
    thinkingBtn.textContent = t("chat.thinking");
    thinkingBtn.addEventListener("click", function () {
      var enabled = !thinkingBtn.classList.contains("on");
      api("/remote/api/thinking", { method: "POST", body: JSON.stringify({ enabled: enabled }) })
        .then(function () { if (mounted) thinkingBtn.classList.toggle("on", enabled); });
    });

    var effortSelect = document.createElement("select");
    var defaultOpt = document.createElement("option");
    defaultOpt.value = "";
    defaultOpt.textContent = t("chat.effort_default");
    effortSelect.appendChild(defaultOpt);
    EFFORT_LEVELS.forEach(function (level) {
      var opt = document.createElement("option");
      opt.value = level;
      opt.textContent = t("chat.effort_" + level);
      effortSelect.appendChild(opt);
    });
    effortSelect.addEventListener("change", function () {
      if (!effortSelect.value) return;
      api("/remote/api/effort", { method: "POST", body: JSON.stringify({ level: effortSelect.value }) });
    });

    parts.card.appendChild(makeRow("settings.model_label", modelSelect));
    parts.card.appendChild(makeRow("settings.thinking_label", thinkingBtn));
    parts.card.appendChild(makeRow("settings.effort_label", effortSelect));

    els.modelSelect = modelSelect;
    els.thinkingBtn = thinkingBtn;
    els.effortSelect = effortSelect;
    return parts.card;
  }

  function loadModelSection() {
    return Promise.all([api("/remote/api/models"), api("/remote/api/status")])
      .then(function (results) {
        var modelsRes = results[0], statusRes = results[1];
        if (!modelsRes.ok || !statusRes.ok || !mounted) return;
        return Promise.all([modelsRes.json(), statusRes.json()]).then(function (data) {
          if (!mounted || !els.modelSelect) return;
          var models = data[0].models || [];
          var status = data[1];
          els.modelSelect.innerHTML = "";
          models.forEach(function (m) {
            var opt = document.createElement("option");
            opt.value = m.alias;
            opt.textContent = m.model;
            if (m.model === status.model) opt.selected = true;
            els.modelSelect.appendChild(opt);
          });
          els.thinkingBtn.classList.toggle("on", !!status.thinking);
          els.effortSelect.value = EFFORT_LEVELS.indexOf(status.effort) !== -1 ? status.effort : "";
        });
      }).catch(function () {});
  }

  // ── Dil ──

  function buildLangCard() {
    var parts = makeCard("settings.lang_title");

    var currentBadge = document.createElement("span");
    currentBadge.className = "badge badge-accent";
    currentBadge.textContent = "\u2014";

    var trBtn = makeBtn(t("settings.lang_tr_btn"), "btn", function () {
      openConsole({ replyId: "lang_select_tr", label: t("settings.lang_tr_btn") });
    });
    var enBtn = makeBtn(t("settings.lang_en_btn"), "btn", function () {
      openConsole({ replyId: "lang_select_en", label: t("settings.lang_en_btn") });
    });

    var row = document.createElement("div");
    row.className = "projects-actions";
    row.appendChild(currentBadge);
    row.appendChild(trBtn);
    row.appendChild(enBtn);
    parts.card.appendChild(row);

    els.langBadge = currentBadge;
    return parts.card;
  }

  function loadLangSection() {
    return api("/remote/api/i18n").then(function (res) {
      if (!res.ok || !mounted) return;
      return res.json().then(function (data) {
        if (!mounted || !els.langBadge) return;
        els.langBadge.textContent = (data.lang || "tr").toUpperCase();
      });
    }).catch(function () {});
  }

  // ── Saat Dilimi ──

  function buildTimezoneCard() {
    var parts = makeCard("settings.timezone_title");
    var note = document.createElement("p");
    note.className = "card-subtitle";
    note.textContent = t("settings.timezone_note");
    var btn = makeBtn(t("settings.timezone_manage_btn"), "btn", function () {
      openConsole({ text: "/timezone", label: t("settings.timezone_manage_btn") });
    });
    parts.card.appendChild(note);
    parts.card.appendChild(btn);
    return parts.card;
  }

  // ── Token İstatistikleri ──

  function buildTokensCard() {
    var parts = makeCard("settings.tokens_title");
    var note = document.createElement("p");
    note.className = "card-subtitle";
    note.textContent = t("settings.tokens_note");
    var btn = makeBtn(t("settings.tokens_view_btn"), "btn", function () {
      openConsole({ replyId: "cmd_tokens", label: t("settings.tokens_view_btn") });
    });
    parts.card.appendChild(note);
    parts.card.appendChild(btn);
    return parts.card;
  }

  // ── Tema ──

  function currentTheme() {
    return localStorage.getItem(THEME_STORAGE_KEY) || document.documentElement.getAttribute("data-theme") || "dark";
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem(THEME_STORAGE_KEY, theme);
    renderThemeButtons(theme);
  }

  function renderThemeButtons(theme) {
    if (!els.themeDarkBtn || !els.themeLightBtn) return;
    els.themeDarkBtn.className = "btn" + (theme === "dark" ? " btn-primary" : "");
    els.themeLightBtn.className = "btn" + (theme === "light" ? " btn-primary" : "");
  }

  function buildThemeCard() {
    var parts = makeCard("settings.theme_title");
    var row = document.createElement("div");
    row.className = "projects-actions";

    var darkBtn = makeBtn(t("settings.theme_dark_btn"), "btn", function () { applyTheme("dark"); });
    var lightBtn = makeBtn(t("settings.theme_light_btn"), "btn", function () { applyTheme("light"); });
    row.appendChild(darkBtn);
    row.appendChild(lightBtn);
    parts.card.appendChild(row);

    els.themeDarkBtn = darkBtn;
    els.themeLightBtn = lightBtn;
    renderThemeButtons(currentTheme());
    return parts.card;
  }

  // ── Sesli Asistan ──

  function buildVoiceCard() {
    var parts = makeCard("settings.voice_title");
    var toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "btn btn-ghost chat-thinking-toggle";
    toggleBtn.textContent = t("settings.voice_enabled_label");
    toggleBtn.addEventListener("click", function () {
      var next = !toggleBtn.classList.contains("on");
      api("/remote/api/voice/enabled", { method: "POST", body: JSON.stringify({ on: next }) })
        .then(function (res) { return res.ok ? res.json() : null; })
        .then(function (data) {
          if (!mounted) return;
          toggleBtn.classList.toggle("on", data ? !!data.enabled : next);
        });
    });
    parts.card.appendChild(makeRow("settings.voice_enabled_label", toggleBtn));
    els.voiceToggleBtn = toggleBtn;
    return parts.card;
  }

  function loadVoiceSection() {
    return api("/remote/api/voice/enabled").then(function (res) {
      if (!res.ok || !mounted) return;
      return res.json().then(function (data) {
        if (!mounted || !els.voiceToggleBtn) return;
        els.voiceToggleBtn.classList.toggle("on", !!data.enabled);
      });
    }).catch(function () {});
  }

  // ── Sistem (Lock/Restart/Shutdown) — Action Console akışıyla ──

  function buildSystemCard() {
    var parts = makeCard("settings.system_title");
    var row = document.createElement("div");
    row.className = "projects-actions";

    row.appendChild(makeBtn(t("settings.lock_btn"), "btn", function () {
      openConsole({ text: "/lock", label: t("settings.lock_btn") });
    }));
    row.appendChild(makeBtn(t("settings.unlock_btn"), "btn", function () {
      openConsole({ text: "/unlock", label: t("settings.unlock_btn") });
    }));
    row.appendChild(makeBtn(t("settings.restart_btn"), "btn btn-danger", function () {
      if (!window.confirm(t("settings.restart_confirm"))) return;
      openConsole({ replyId: "cmd_restart", label: t("settings.restart_btn") });
    }));
    row.appendChild(makeBtn(t("settings.shutdown_btn"), "btn btn-danger", function () {
      if (!window.confirm(t("settings.shutdown_confirm"))) return;
      openConsole({ replyId: "cmd_shutdown", label: t("settings.shutdown_btn") });
    }));

    parts.card.appendChild(row);
    return parts.card;
  }

  // ── Genel API (router.registerView sözleşmesi) ──

  function render(container) {
    mounted = true;
    els = {};
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "projects-view projects-detail-content";

    var h1 = document.createElement("h1");
    h1.textContent = t("settings.title");
    root.appendChild(h1);

    root.appendChild(buildKillSwitchCard());
    root.appendChild(buildHealthCard());
    root.appendChild(buildModelCard());
    root.appendChild(buildLangCard());
    root.appendChild(buildTimezoneCard());
    root.appendChild(buildTokensCard());
    root.appendChild(buildThemeCard());
    root.appendChild(buildVoiceCard());
    root.appendChild(buildSystemCard());

    container.appendChild(root);

    loadHealth();
    loadModelSection();
    loadLangSection();
    loadVoiceSection();
  }

  function destroy() {
    mounted = false;
    els = {};
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/settings", { render: render, destroy: destroy });
})(window);
