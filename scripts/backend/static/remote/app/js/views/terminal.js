/* RWEB-TERM-3: Terminal view — sekmeli, kalıcı çoklu PTY tabanlı xterm.js
 * arayüzü. Eski bağımsız `terminal.html` (REMOTE-6, tek-komutluk WS) ve tek
 * xterm.js kanalı yerini alır; artık `RWEB-TERM-2` (`features/pty_sessions.py`
 * ::PtySessionManager`, `/remote/api/terminals*` REST + `/remote/terminal/ws/{term_id}`
 * WS) üzerine kurulu, süreçleri kalıcı (WS kopsa da PTY yaşamaya devam eder)
 * çoklu terminal oturumlarına bağlanır.
 *
 * `RemoteApp.router.registerView("#/terminal", {render, destroy})` sözleşmesine
 * uyar (bkz. router.js/chat.js — aynı desen).
 *
 * Tasarım: tek bir xterm.js `Terminal` + `FitAddon` örneği sekmeler arasında
 * yeniden kullanılır — sekme değişince (veya WS koptuğunda) o term_id'ye
 * yeniden `attach` edilir, sunucu scrollback'i (`{"type":"scrollback",...}`)
 * gönderir, `term.reset()` + yeniden yazma ile terminal içeriği tazelenir.
 * Bu, N adet xterm örneğini bellekte canlı tutmak yerine tek bir instance
 * üzerinden "reattach'ta scrollback" davranışını doğal olarak sağlar.
 *
 * Bağlantı kopması: WS "close" event'inde (server kapatma, ağ sorunu vb.)
 * o term_id sekmesi hâlâ "exited" değilse üstel geri çekilmeli (1.5s→15s)
 * otomatik reconnect denenir. Sekme değişimi/kapatma gibi KASITLI
 * teardown'larda `wsGeneration` sayaç deseniyle eski soketin gecikmiş
 * event'leri (open/message/close) yok sayılır — böylece stale bir WS'in
 * callback'i aktif sekmeyi/terminali etkilemez.
 */
(function (global) {
  "use strict";

  var RECONNECT_DELAY_MS = 1500;
  var RECONNECT_MAX_DELAY_MS = 15000;

  var tabBarEl = null;
  var tabListEl = null;
  var statusEl = null;
  var termHostEl = null;
  var newTabBtnEl = null;
  var creatingTab = false; // BUG-UI-007: createTab() yeniden-giriş koruması

  var term = null;
  var fitAddon = null;
  var resizeObserver = null;

  var tabs = []; // [{term_id, title, exited}]
  var activeTermId = null;
  var ws = null;
  var wsGeneration = 0;
  var reconnectTimer = null;
  var reconnectDelay = RECONNECT_DELAY_MS;
  var mounted = false;

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  function findTab(termId) {
    for (var i = 0; i < tabs.length; i++) {
      if (tabs[i].term_id === termId) return tabs[i];
    }
    return null;
  }

  // ── DOM kurulumu ──

  function buildDom(container) {
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "terminal-view";

    tabBarEl = document.createElement("div");
    tabBarEl.className = "terminal-tabbar";

    tabListEl = document.createElement("div");
    tabListEl.className = "terminal-tab-list";

    var newTabBtn = document.createElement("button");
    newTabBtn.type = "button";
    newTabBtn.className = "btn btn-ghost terminal-new-tab";
    newTabBtn.textContent = "+";
    newTabBtn.title = t("terminal.new_tab");
    newTabBtn.disabled = creatingTab;
    newTabBtn.addEventListener("click", function () { createTab(); });
    newTabBtnEl = newTabBtn;

    statusEl = document.createElement("span");
    statusEl.className = "terminal-conn-status is-disconnected";
    statusEl.textContent = t("terminal.disconnected");

    tabBarEl.appendChild(tabListEl);
    tabBarEl.appendChild(newTabBtn);
    tabBarEl.appendChild(statusEl);

    termHostEl = document.createElement("div");
    termHostEl.className = "terminal-host";

    root.appendChild(tabBarEl);
    root.appendChild(termHostEl);
    container.appendChild(root);
  }

  function renderTabs() {
    if (!tabListEl) return;
    tabListEl.innerHTML = "";
    tabs.forEach(function (tab) {
      var item = document.createElement("div");
      item.className = "terminal-tab" +
        (tab.term_id === activeTermId ? " active" : "") +
        (tab.exited ? " exited" : "");

      var titleEl = document.createElement("span");
      titleEl.className = "terminal-tab-title";
      titleEl.textContent = tab.title;
      titleEl.title = t("terminal.rename_hint");
      titleEl.addEventListener("dblclick", function (ev) {
        ev.stopPropagation();
        renameTab(tab);
      });

      var closeEl = document.createElement("span");
      closeEl.className = "terminal-tab-close";
      closeEl.textContent = "\u00D7";
      closeEl.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeTab(tab);
      });

      item.appendChild(titleEl);
      item.appendChild(closeEl);
      item.addEventListener("click", function () {
        if (tab.term_id !== activeTermId) switchTab(tab.term_id);
      });
      tabListEl.appendChild(item);
    });
  }

  // ── xterm.js kurulumu ──

  function initTerm() {
    term = new Terminal({
      cursorBlink: true,
      convertEol: false,
      scrollback: 5000,
      theme: { background: "#0f1115", foreground: "#e6e6e6" },
    });
    fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(termHostEl);
    fitAddon.fit();

    term.onData(function (data) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "stdin", data: data }));
      }
    });

    term.onResize(function (dims) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "resize", cols: dims.cols, rows: dims.rows }));
      }
    });

    resizeObserver = new ResizeObserver(function () {
      if (!fitAddon) return;
      try { fitAddon.fit(); } catch (e) { /* view henüz layout almamış olabilir */ }
    });
    resizeObserver.observe(termHostEl);
  }

  // ── WS bağlantı yönetimi ──

  function setStatus(text, cls) {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.className = "terminal-conn-status " + cls;
  }

  function teardownWs() {
    wsGeneration++; // eski soketin gecikmiş event'lerini geçersiz kılar
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (ws) {
      try { ws.close(); } catch (e) {}
      ws = null;
    }
    reconnectDelay = RECONNECT_DELAY_MS;
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      if (!mounted || !activeTermId) return;
      openWs();
    }, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, RECONNECT_MAX_DELAY_MS);
  }

  function handleExit(termId, code) {
    var tab = findTab(termId);
    if (tab) tab.exited = true;
    renderTabs();
    if (termId === activeTermId && term) {
      term.write("\r\n\x1b[90m[" + t("terminal.exited").replace("{code}", String(code)) + "]\x1b[0m\r\n");
    }
  }

  function openWs() {
    var termId = activeTermId;
    if (!termId || !term) return;
    var myGen = ++wsGeneration;
    setStatus(t("terminal.connecting"), "is-connecting");

    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    var socket = new WebSocket(proto + "//" + location.host + "/remote/terminal/ws/" + encodeURIComponent(termId));

    socket.addEventListener("open", function () {
      if (myGen !== wsGeneration || !mounted) return;
      setStatus(t("terminal.connected"), "is-connected");
      reconnectDelay = RECONNECT_DELAY_MS;
      try { fitAddon.fit(); } catch (e) {}
      socket.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
    });

    socket.addEventListener("message", function (ev) {
      if (myGen !== wsGeneration || !mounted) return;
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === "scrollback") {
        term.reset();
        if (msg.data) term.write(msg.data);
      } else if (msg.type === "output") {
        term.write(msg.data || "");
      } else if (msg.type === "exit") {
        handleExit(termId, msg.code);
      }
    });

    socket.addEventListener("close", function (ev) {
      if (myGen !== wsGeneration || !mounted) return;
      setStatus(t("terminal.disconnected"), "is-disconnected");
      // RWEB-TERM-SEC-1: 4401 (oturum geçersiz) ve 4403 (bu oturumda PTY TOTP'si
      // geçilmemiş) yetki reddidir — yeniden bağlanmak aynı sonucu verir ve
      // istek seli `remote_rate_limit_guard_ws` üzerinden kendi IP'mizi banlar.
      if (ev && (ev.code === 4401 || ev.code === 4403)) return;
      var tab = findTab(termId);
      if (tab && tab.exited) return; // süreç zaten sonlandı — yeniden bağlanma anlamsız
      scheduleReconnect();
    });

    socket.addEventListener("error", function () {
      if (myGen !== wsGeneration || !mounted) return;
      setStatus(t("terminal.connection_error"), "is-disconnected");
    });

    ws = socket;
  }

  function switchTab(termId) {
    activeTermId = termId;
    renderTabs();
    teardownWs();
    if (term) term.reset();
    if (!activeTermId) return;
    openWs();
  }

  // ── Sekme CRUD ──

  function refreshTabsList() {
    return api("/remote/api/terminals").then(function (res) {
      if (!res.ok || !mounted) return;
      return res.json().then(function (data) {
        if (!mounted) return;
        tabs = (data.terminals || []).map(function (s) {
          return { term_id: s.term_id, title: s.title, exited: !s.alive };
        });
        renderTabs();
      });
    }).catch(function () {});
  }

  // BUG-UI-007: `totp` yalnızca TOTP-retry rekürsiyonunda dolu gelir — asıl
  // giriş noktası (buton tıklaması / ilk render) her zaman `totp` olmadan
  // çağrılır. Bu yüzden yeniden-giriş kilidi sadece o durumda uygulanır;
  // rekürsif çağrı zaten kilitliyken devam eder ve zincirin sonunda (hangi
  // dal tetiklenirse tetiklensin) tam olarak bir kez kilit açılır.
  function createTab(totp) {
    var isEntry = !totp;
    if (isEntry) {
      if (creatingTab) return Promise.resolve();
      creatingTab = true;
      if (newTabBtnEl) newTabBtnEl.disabled = true;
    }
    var body = {};
    if (totp) body.totp = totp;
    // `RemoteApp.api()` her 401'de login sayfasına yönlendirir — bu endpoint
    // ise YANLIŞ TOTP durumunda da 401 döner (oturum kaybı değil, iş kuralı),
    // bu yüzden düz `fetch()` kullanılıp 401 gövdesi (`totp_required`) ile
    // ayırt edilir (bkz. `features/pty_sessions.py` yorum notu ve chat.js'in
    // aynı sebeple upload için düz fetch kullanması).
    return fetch("/remote/api/terminals", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(function (res) {
      if (!mounted) { finishCreateTab(); return; }
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!mounted) { finishCreateTab(); return; }
        if (res.status === 401 && !data.totp_required) {
          window.location.href = "/remote";
          finishCreateTab();
          return;
        }
        if (res.status === 428 || (res.status === 401 && data.totp_required)) {
          var code = window.prompt(t("terminal.totp_prompt"));
          if (code) return createTab(code);
          finishCreateTab();
          return;
        }
        if (res.status === 429) {
          window.alert((data && data.error) || t("terminal.max_sessions"));
          finishCreateTab();
          return;
        }
        if (!res.ok) {
          window.alert(t("terminal.create_error"));
          finishCreateTab();
          return;
        }
        var newTermId = data.term_id;
        return refreshTabsList().then(function () {
          finishCreateTab();
          if (mounted && newTermId) switchTab(newTermId);
        });
      });
    }).catch(function () {
      if (mounted) window.alert(t("terminal.create_error"));
      finishCreateTab();
    });
  }

  function finishCreateTab() {
    creatingTab = false;
    if (newTabBtnEl) newTabBtnEl.disabled = false;
  }

  function renameTab(tab) {
    var title = window.prompt(t("terminal.rename_prompt"), tab.title);
    if (!title || title === tab.title) return;
    api("/remote/api/terminals/" + encodeURIComponent(tab.term_id), {
      method: "PATCH",
      body: JSON.stringify({ title: title }),
    }).then(function (res) {
      if (!mounted || !res.ok) return;
      return refreshTabsList();
    }).catch(function () {});
  }

  function closeTab(tab) {
    if (!window.confirm(t("terminal.close_confirm").replace("{title}", tab.title))) return;
    var wasActive = activeTermId === tab.term_id;
    api("/remote/api/terminals/" + encodeURIComponent(tab.term_id), { method: "DELETE" })
      .then(function (res) {
        if (!mounted || !res.ok) return;
        return refreshTabsList().then(function () {
          if (!mounted) return;
          if (wasActive) {
            activeTermId = null;
            teardownWs();
            if (tabs.length > 0) {
              switchTab(tabs[0].term_id);
            } else {
              renderTabs();
              if (term) term.reset();
              setStatus(t("terminal.disconnected"), "is-disconnected");
            }
          }
        });
      }).catch(function () {});
  }

  // ── Genel API (router.registerView sözleşmesi) ──

  function render(container) {
    mounted = true;
    document.getElementById("app-shell").classList.add("terminal-active");
    buildDom(container);
    initTerm();

    refreshTabsList().then(function () {
      if (!mounted) return;
      if (tabs.length === 0) return createTab();
      switchTab(tabs[0].term_id);
    });
  }

  function destroy() {
    mounted = false;
    teardownWs();
    if (resizeObserver) { resizeObserver.disconnect(); resizeObserver = null; }
    if (term) { term.dispose(); term = null; }
    fitAddon = null;
    activeTermId = null;
    tabs = [];
    creatingTab = false;
    newTabBtnEl = null;
    var shell = document.getElementById("app-shell");
    if (shell) shell.classList.remove("terminal-active");
    tabBarEl = null; tabListEl = null; statusEl = null; termHostEl = null;
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/terminal", { render: render, destroy: destroy });
})(window);
