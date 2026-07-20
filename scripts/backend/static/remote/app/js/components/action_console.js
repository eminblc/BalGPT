/* RWEB-3: Action Console — ekranlardan tetiklenen çok-adımlı akışlar (TOTP, math,
 * buton/liste soruları) için mini-chat alt-sheet overlay'i.
 *
 * Mevcut chat WS protokolünü BİREBİR kullanır (bkz. routers/remote/_chat.py::chat_ws,
 * plan §4.D) — ayrı bir kanal/endpoint eklenmedi:
 *   istemci→sunucu: {"type":"text","text":"…"} veya {"type":"button_click","reply_id":"…"}
 *   sunucu→istemci: {"type":"text"|"buttons"|"list"|"typing"|"compact_prompt", …}
 *
 * Herhangi bir view, RemoteApp.actionConsole.open({replyId|text, label}) çağırarak
 * Telegram'daki karşılığı olan HER akışı (restart/shutdown, lock/unlock,
 * project-delete, wizard, scan, backlog, export/import…) burada başlatabilir —
 * komut başına özel ekran yazmaya gerek kalmaz (RWEB-PROJ-2, RWEB-PAGE-5 bu
 * bileşeni kullanacak).
 *
 * Kendi ayrı web chat oturumunu (session_id) kullanır — Sohbet sayfasının
 * (RWEB-CHAT-1, henüz eklenmedi) ana sohbet geçmişiyle karışmaması için;
 * sekme ömrü boyunca (sessionStorage) tek oturum yeniden kullanılır.
 *
 * "Akış bitince kapanır" (plan §4.D): protokolde açık bir "flow bitti" sinyali
 * yok — düz metin yanıtı geldikten sonra kısa bir sessizlik penceresinde yeni
 * buton/liste sorusu gelmezse otomatik kapanır (AUTO_CLOSE_MS); buton/liste
 * beklerken veya kullanıcı yazarken zamanlayıcı iptal edilir. Kullanıcı her an
 * ✕ ile elle de kapatabilir.
 */
(function (global) {
  "use strict";

  var SESSION_KEY = "balgpt_action_console_session";
  var AUTO_CLOSE_MS = 5000;
  var TOTP_QUESTION_RE = /totp/i;
  var CODE_QUESTION_RE = /=\s*\?/; // math challenge: "{a} + {b} = ?"

  var els = {};
  var ws = null;
  var sessionId = null;
  var typingEl = null;
  var autoCloseTimer = null;
  var maskedActive = false;

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  // ── DOM ──

  function ensureDom() {
    if (els.overlay) return;

    var overlay = document.createElement("div");
    overlay.id = "action-console-overlay";
    overlay.className = "action-console-overlay";
    overlay.hidden = true;

    var sheet = document.createElement("div");
    sheet.className = "action-console-sheet";

    var header = document.createElement("div");
    header.className = "action-console-header";

    var title = document.createElement("span");
    title.className = "action-console-title";
    title.textContent = t("action_console.title");

    var status = document.createElement("span");
    status.className = "action-console-status";

    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "btn btn-ghost action-console-close";
    closeBtn.textContent = "\u2715";
    closeBtn.setAttribute("aria-label", t("action_console.close"));
    closeBtn.addEventListener("click", close);

    header.appendChild(title);
    header.appendChild(status);
    header.appendChild(closeBtn);

    var messages = document.createElement("div");
    messages.className = "action-console-messages";

    var inputBar = document.createElement("form");
    inputBar.className = "action-console-input-bar";

    var input = document.createElement("input");
    input.type = "text";
    input.className = "action-console-input";
    input.placeholder = t("action_console.input_placeholder");
    input.autocomplete = "off";

    var revealBtn = document.createElement("button");
    revealBtn.type = "button";
    revealBtn.className = "btn btn-ghost action-console-reveal";
    revealBtn.textContent = t("action_console.reveal");
    revealBtn.hidden = true;
    revealBtn.addEventListener("click", toggleReveal);

    var sendBtn = document.createElement("button");
    sendBtn.type = "submit";
    sendBtn.className = "btn btn-primary";
    sendBtn.textContent = t("action_console.send");

    inputBar.appendChild(input);
    inputBar.appendChild(revealBtn);
    inputBar.appendChild(sendBtn);
    inputBar.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var value = input.value;
      if (!value.trim()) return;
      submitText(value);
      input.value = "";
      resetInputMode();
    });

    sheet.appendChild(header);
    sheet.appendChild(messages);
    sheet.appendChild(inputBar);
    overlay.appendChild(sheet);
    document.body.appendChild(overlay);

    els = {
      overlay: overlay, messages: messages, status: status,
      input: input, revealBtn: revealBtn, sendBtn: sendBtn,
    };
  }

  function setStatus(state) {
    if (!els.status) return;
    els.status.className = "action-console-status is-" + state;
    els.status.textContent = t("action_console.status_" + state);
  }

  function scrollToBottom() {
    els.messages.scrollTop = els.messages.scrollHeight;
  }

  function addMsg(role, text) {
    var div = document.createElement("div");
    div.className = "ac-msg ac-msg-" + role;
    div.textContent = text;
    els.messages.appendChild(div);
    scrollToBottom();
    return div;
  }

  function addButtons(text, buttons) {
    if (text) addMsg("assistant", text);
    var row = document.createElement("div");
    row.className = "ac-btn-row";
    buttons.forEach(function (b) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn";
      btn.textContent = b.title;
      btn.addEventListener("click", function () {
        row.remove();
        addMsg("user", b.title);
        sendButtonClick(b.id);
      });
      row.appendChild(btn);
    });
    els.messages.appendChild(row);
    scrollToBottom();
  }

  function addList(text, sections) {
    if (text) addMsg("assistant", text);
    var block = document.createElement("div");
    block.className = "ac-list-block list";
    sections.forEach(function (section) {
      if (section.title) {
        var st = document.createElement("div");
        st.className = "ac-list-title";
        st.textContent = section.title;
        block.appendChild(st);
      }
      (section.rows || []).forEach(function (row) {
        var item = document.createElement("div");
        item.className = "list-item";
        var itemTitle = document.createElement("span");
        itemTitle.className = "list-item-title";
        itemTitle.textContent = row.title + (row.description ? " \u2014 " + row.description : "");
        item.appendChild(itemTitle);
        item.addEventListener("click", function () {
          block.remove();
          addMsg("user", row.title);
          sendButtonClick(row.id);
        });
        block.appendChild(item);
      });
    });
    els.messages.appendChild(block);
    scrollToBottom();
  }

  function showTyping() {
    if (typingEl) return;
    typingEl = document.createElement("div");
    typingEl.className = "ac-msg ac-msg-assistant";
    typingEl.innerHTML = '<span class="ac-typing-dots"><span></span><span></span><span></span></span>';
    els.messages.appendChild(typingEl);
    scrollToBottom();
  }

  function hideTyping() {
    if (typingEl) { typingEl.remove(); typingEl = null; }
  }

  // ── Maskeli/numerik input kısayolu (TOTP / math sorusu tespiti) ──

  function resetInputMode() {
    maskedActive = false;
    els.input.type = "text";
    els.input.removeAttribute("inputmode");
    els.input.removeAttribute("maxlength");
    els.revealBtn.hidden = true;
    els.revealBtn.textContent = t("action_console.reveal");
  }

  function toggleReveal() {
    maskedActive = !maskedActive;
    els.input.type = maskedActive ? "password" : "text";
    els.revealBtn.textContent = t(maskedActive ? "action_console.reveal" : "action_console.hide");
  }

  function applyInputHeuristic(text) {
    if (!els.input) return;
    if (TOTP_QUESTION_RE.test(text)) {
      maskedActive = true;
      els.input.type = "password";
      els.input.setAttribute("inputmode", "numeric");
      els.input.setAttribute("maxlength", "6");
      els.revealBtn.hidden = false;
      els.revealBtn.textContent = t("action_console.reveal");
    } else if (CODE_QUESTION_RE.test(text)) {
      resetInputMode();
      els.input.setAttribute("inputmode", "numeric");
    } else {
      resetInputMode();
    }
    els.input.focus();
  }

  // ── Oturum + WS ──

  function ensureSession() {
    if (sessionId) return Promise.resolve(sessionId);
    var stored = sessionStorage.getItem(SESSION_KEY);
    if (stored) { sessionId = stored; return Promise.resolve(sessionId); }
    return api("/remote/api/sessions", { method: "POST" })
      .then(function (res) { return res.json(); })
      .then(function (data) {
        sessionId = data.session_id;
        sessionStorage.setItem(SESSION_KEY, sessionId);
        return sessionId;
      });
  }

  function connectWs(onOpen) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      if (onOpen) onOpen();
      return;
    }
    if (ws) { try { ws.close(); } catch (e) {} }
    hideTyping();
    setStatus("connecting");
    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(proto + "//" + location.host + "/remote/ws?session_id=" + encodeURIComponent(sessionId));

    ws.addEventListener("open", function () {
      setStatus("connected");
      if (onOpen) onOpen();
    });
    ws.addEventListener("close", function () {
      setStatus("disconnected");
      hideTyping();
    });
    ws.addEventListener("error", function () {
      setStatus("disconnected");
      hideTyping();
    });
    ws.addEventListener("message", handleWsMessage);
  }

  function handleWsMessage(ev) {
    var msg;
    try { msg = JSON.parse(ev.data); } catch (e) { return; }
    if (msg.type === "text") {
      hideTyping();
      addMsg("assistant", msg.text || "");
      applyInputHeuristic(msg.text || "");
      scheduleAutoClose();
    } else if (msg.type === "buttons") {
      hideTyping();
      cancelAutoClose();
      addButtons(msg.text, msg.buttons || []);
    } else if (msg.type === "list") {
      hideTyping();
      cancelAutoClose();
      addList(msg.text, msg.sections || []);
    } else if (msg.type === "compact_prompt") {
      hideTyping();
      cancelAutoClose();
      addMsg("system", t("action_console.compact_hint"));
    } else if (msg.type === "typing") {
      cancelAutoClose();
      showTyping();
    }
  }

  function sendButtonClick(replyId) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "button_click", reply_id: replyId }));
    }
  }

  function sendRaw(text) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "text", text: text }));
    }
  }

  function submitText(value) {
    cancelAutoClose();
    addMsg("user", value);
    sendRaw(value);
  }

  // ── Otomatik kapanma ──

  function scheduleAutoClose() {
    cancelAutoClose();
    autoCloseTimer = setTimeout(close, AUTO_CLOSE_MS);
  }

  function cancelAutoClose() {
    if (autoCloseTimer) { clearTimeout(autoCloseTimer); autoCloseTimer = null; }
  }

  // ── Genel API ──

  function open(trigger) {
    ensureDom();
    cancelAutoClose();
    els.messages.innerHTML = "";
    typingEl = null;
    els.overlay.hidden = false;
    requestAnimationFrame(function () { els.overlay.classList.add("open"); });

    ensureSession().then(function () {
      connectWs(function () {
        if (trigger && trigger.replyId) {
          addMsg("user", trigger.label || trigger.replyId);
          sendButtonClick(trigger.replyId);
        } else if (trigger && trigger.text) {
          addMsg("user", trigger.label || trigger.text);
          sendRaw(trigger.text);
        }
        els.input.focus();
      });
    });
  }

  function close() {
    cancelAutoClose();
    if (ws) {
      try { ws.close(); } catch (e) {}
      ws = null;
    }
    hideTyping();
    if (!els.overlay) return;
    els.overlay.classList.remove("open");
    els.overlay.hidden = true;
  }

  function isOpen() {
    return !!(els.overlay && !els.overlay.hidden);
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.actionConsole = { open: open, close: close, isOpen: isOpen };
})(window);
