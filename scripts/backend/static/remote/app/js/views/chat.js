/* RWEB-CHAT-1: Chat view — eski bağımsız `chat.html` (Part C) sayfasının tüm
 * işlevini (oturum listesi, model/thinking seçimi, buton/liste render,
 * compact prompt) app kabuğu altındaki `#/chat` route'una taşır.
 * `RemoteApp.router.registerView("#/chat", {render, destroy})` sözleşmesine
 * uyar (bkz. router.js) — WS protokolü ve REST endpoint'ler chat.html ile
 * birebir aynı: `/remote/ws`, `/remote/api/sessions*`, `/remote/api/models`,
 * `/remote/api/status`, `/remote/api/model`, `/remote/api/thinking`.
 *
 * Effort seçici bu item ile eklendi — `POST /remote/api/effort`
 * (`guards/commands/effort_cmd.py::apply_effort_change`, model/thinking ile
 * aynı Extract Method / DRY deseni).
 *
 * `#app-shell`'e render() sırasında `chat-active` class'ı eklenir (layout.css)
 * — bu view tam yükseklik + iç kaydırmalı bir düzen kullanır (chat.html'in
 * orijinal `height:100vh; overflow:hidden` davranışı); destroy() bunu geri alır.
 *
 * RWEB-UX-1: WS kopma banner'ı + otomatik reconnect — terminal.js/notifications.js
 * ile aynı desen (üstel geri çekilme 1.5s→15s, `wsGeneration` sayacıyla stale
 * soket event'leri yok sayılır). Önceden bu view'da WS koptuğunda yalnızca
 * küçük durum metni değişiyordu, kullanıcı manuel oturum değiştirmeden
 * yeniden bağlanmıyordu.
 *
 * RWEB-UI-3: aktif olmayan sekmeye (tarayıcı sekmesi arka planda/pencere
 * odakta değilken) chat yanıtı gelince okunmamış sayaç `RemoteApp.tabBadge`
 * (bell rozetiyle paylaşımlı) üzerinden sekme başlığına yansır + izin
 * verilmişse tarayıcı Notification API ile bildirim gösterilir. Sekme tekrar
 * aktif olunca (`visibilitychange`/`focus`) sayaç otomatik sıfırlanır — bell
 * rozetinin aksine burada panel açmak gerekmez, mail-client tab-badge deseni.
 */
(function (global) {
  "use strict";

  var SESSION_STORAGE_KEY = "balgpt_remote_chat_session";
  var SESSION_ID_RE = /^web_[a-f0-9]{32}$/;
  var EFFORT_LEVELS = ["low", "medium", "high", "max"];
  // BUG-UX-002: sınırsız DOM büyümesini önlemek için görüntülenen mesaj
  // düğümü üst sınırı — aşılınca en eski düğümler evict edilir (trimMessages).
  var MAX_CHAT_NODES = 300;
  var GATE_LEAD_MS = 5 * 60 * 1000;
  var RECONNECT_DELAY_MS = 1500;
  var RECONNECT_MAX_DELAY_MS = 15000;

  var els = {};
  var ws = null;
  var wsGeneration = 0;
  var reconnectTimer = null;
  var reconnectDelay = RECONNECT_DELAY_MS;
  var sessionId = null;
  var typingEl = null;
  var mounted = false;
  var mountGen = 0;
  var gateTimer = null;
  var gateCountdownInterval = null;
  var gateExpiryTs = 0;
  var recorder = null;
  var recTimerInterval = null;
  var recStartTs = 0;
  var unreadReplyCount = 0;
  var TAB_BADGE_SOURCE = "chat";
  var busySessions = {}; // RWEB-UI-4: session_id -> true iken meşgul (query_status olayıyla güncellenir)

  function t(key) {
    return global.RemoteApp.i18n.t(key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  // RWEB-PAR-9: Action Console tetikleyicisi — settings.js::buildKillSwitchCard
  // ile aynı desen (bkz. o dosyadaki yorum): metni `/remote/ws`'e chat mesajı
  // gibi gönderir, TOTP promptunu action_console.js otomatik algılar.
  function openConsole(trigger) {
    global.RemoteApp.actionConsole.open(trigger);
  }

  // ── DOM kurulumu ──

  function buildDom(container) {
    container.innerHTML = "";

    var root = document.createElement("div");
    root.className = "chat-view";

    var sidebar = document.createElement("div");
    sidebar.className = "chat-sidebar";

    var newBtn = document.createElement("button");
    newBtn.type = "button";
    newBtn.className = "btn btn-primary chat-new-btn";
    newBtn.textContent = t("chat.new_session");
    newBtn.addEventListener("click", createNewSession);

    var sessionList = document.createElement("div");
    sessionList.className = "chat-session-list";

    sidebar.appendChild(newBtn);
    sidebar.appendChild(sessionList);

    var main = document.createElement("div");
    main.className = "chat-main";

    var topbar = document.createElement("div");
    topbar.className = "chat-topbar";

    var modelSelect = document.createElement("select");

    var thinkingBtn = document.createElement("button");
    thinkingBtn.type = "button";
    thinkingBtn.className = "btn btn-ghost chat-thinking-toggle";
    thinkingBtn.textContent = t("chat.thinking");

    var effortSelect = document.createElement("select");
    var effortDefaultOpt = document.createElement("option");
    effortDefaultOpt.value = "";
    effortDefaultOpt.textContent = t("chat.effort_default");
    effortSelect.appendChild(effortDefaultOpt);
    EFFORT_LEVELS.forEach(function (level) {
      var opt = document.createElement("option");
      opt.value = level;
      opt.textContent = t("chat.effort_" + level);
      effortSelect.appendChild(opt);
    });

    var spacer = document.createElement("div");
    spacer.className = "chat-topbar-spacer";

    var connStatus = document.createElement("span");
    connStatus.className = "chat-conn-status is-disconnected";
    connStatus.textContent = t("chat.connecting");

    topbar.appendChild(modelSelect);
    topbar.appendChild(thinkingBtn);
    topbar.appendChild(effortSelect);
    topbar.appendChild(spacer);
    topbar.appendChild(connStatus);

    // RWEB-PAR-9: nötr statik metin yerine gerçek kalan süre (countdown) +
    // uzatma butonu — uzatma yine `/public-extend` (Perm.OWNER_TOTP) üzerinden,
    // Action Console'un TOTP otomatik algılama akışıyla (bkz. openConsole).
    var gateBanner = document.createElement("div");
    gateBanner.className = "chat-gate-banner";
    gateBanner.hidden = true;

    var gateBannerText = document.createElement("span");
    gateBannerText.className = "chat-gate-banner-text";

    var gateExtendBtn = document.createElement("button");
    gateExtendBtn.type = "button";
    gateExtendBtn.className = "btn btn-ghost chat-gate-extend-btn";
    gateExtendBtn.textContent = t("chat.gate_extend_btn");
    gateExtendBtn.addEventListener("click", function () {
      openConsole({ text: "/public-extend", label: t("chat.gate_extend_btn") });
    });

    gateBanner.appendChild(gateBannerText);
    gateBanner.appendChild(gateExtendBtn);

    var wsBanner = document.createElement("div");
    wsBanner.className = "chat-ws-banner";
    wsBanner.hidden = true;
    wsBanner.textContent = t("chat.reconnect_banner");

    var messages = document.createElement("div");
    messages.className = "chat-messages";

    var compactPrompt = document.createElement("div");
    compactPrompt.className = "chat-compact-prompt";
    compactPrompt.hidden = true;

    var compactText = document.createElement("span");
    compactText.textContent = t("chat.compact_question");
    var compactYes = document.createElement("button");
    compactYes.type = "button";
    compactYes.className = "btn btn-primary";
    compactYes.textContent = t("chat.compact_yes");
    var compactNo = document.createElement("button");
    compactNo.type = "button";
    compactNo.className = "btn btn-ghost";
    compactNo.textContent = t("chat.compact_no");

    compactPrompt.appendChild(compactText);
    compactPrompt.appendChild(compactYes);
    compactPrompt.appendChild(compactNo);

    var inputBar = document.createElement("form");
    inputBar.className = "chat-input-bar";

    // RWEB-MEDIA-3: ataç butonu — gizli file input'u tetikler; asıl yükleme
    // POST /remote/api/upload üzerinden yapılır (bkz. uploadFile()).
    var fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.hidden = true;
    fileInput.addEventListener("change", function () {
      if (fileInput.files && fileInput.files[0]) uploadFile(fileInput.files[0]);
      fileInput.value = "";
    });

    var attachBtn = document.createElement("button");
    attachBtn.type = "button";
    attachBtn.className = "btn btn-ghost chat-attach-btn";
    attachBtn.title = t("chat.attach_title");
    attachBtn.textContent = "\uD83D\uDCCE"; // 📎
    attachBtn.addEventListener("click", function () { fileInput.click(); });

    // RWEB-VOICE-1: mikrofon butonu — MediaRecorder ile ses kaydı, Telegram
    // voice mesajıyla simetrik şekilde /remote/api/upload'a gönderilir.
    var micBtn = document.createElement("button");
    micBtn.type = "button";
    micBtn.className = "btn btn-ghost chat-mic-btn";
    micBtn.title = t("chat.record_title");
    micBtn.textContent = "\uD83C\uDF99\uFE0F"; // 🎙️
    micBtn.addEventListener("click", toggleRecording);

    var recTimerEl = document.createElement("span");
    recTimerEl.className = "chat-rec-timer";
    recTimerEl.hidden = true;

    var textInput = document.createElement("textarea");
    textInput.rows = 1;
    textInput.className = "chat-text-input";
    textInput.placeholder = t("chat.input_placeholder");

    var sendBtn = document.createElement("button");
    sendBtn.type = "submit";
    sendBtn.className = "btn btn-primary";
    sendBtn.textContent = t("chat.send");

    inputBar.appendChild(fileInput);
    inputBar.appendChild(attachBtn);
    inputBar.appendChild(micBtn);
    inputBar.appendChild(recTimerEl);
    inputBar.appendChild(textInput);
    inputBar.appendChild(sendBtn);

    main.appendChild(topbar);
    main.appendChild(gateBanner);
    main.appendChild(wsBanner);
    main.appendChild(messages);
    main.appendChild(compactPrompt);
    main.appendChild(inputBar);

    root.appendChild(sidebar);
    root.appendChild(main);
    container.appendChild(root);

    els = {
      sessionList: sessionList, modelSelect: modelSelect, thinkingBtn: thinkingBtn,
      effortSelect: effortSelect, connStatus: connStatus, gateBanner: gateBanner,
      gateBannerText: gateBannerText, gateExtendBtn: gateExtendBtn, wsBanner: wsBanner,
      messages: messages, compactPrompt: compactPrompt, compactYes: compactYes,
      compactNo: compactNo, inputBar: inputBar, textInput: textInput, sendBtn: sendBtn,
      fileInput: fileInput, attachBtn: attachBtn, micBtn: micBtn, recTimerEl: recTimerEl,
    };

    // RWEB-MEDIA-3: sürükle-bırak — mesaj alanının herhangi bir yerine dosya bırakılabilir.
    messages.addEventListener("dragover", function (ev) {
      ev.preventDefault();
      messages.classList.add("is-dragover");
    });
    messages.addEventListener("dragleave", function () {
      messages.classList.remove("is-dragover");
    });
    messages.addEventListener("drop", function (ev) {
      ev.preventDefault();
      messages.classList.remove("is-dragover");
      var dropped = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
      if (dropped) uploadFile(dropped);
    });

    modelSelect.addEventListener("change", function () {
      api("/remote/api/model", { method: "POST", body: JSON.stringify({ alias: modelSelect.value }) });
    });

    thinkingBtn.addEventListener("click", function () {
      var enabled = !thinkingBtn.classList.contains("on");
      api("/remote/api/thinking", { method: "POST", body: JSON.stringify({ enabled: enabled }) })
        .then(function () { thinkingBtn.classList.toggle("on", enabled); });
    });

    effortSelect.addEventListener("change", function () {
      if (!effortSelect.value) return;
      api("/remote/api/effort", { method: "POST", body: JSON.stringify({ level: effortSelect.value }) })
        .catch(function () {});
    });

    inputBar.addEventListener("submit", function (ev) {
      ev.preventDefault();
      sendText(textInput.value);
      textInput.value = "";
      textInput.style.height = "auto";
    });
    textInput.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && !ev.shiftKey) {
        ev.preventDefault();
        sendBtn.click();
      }
    });
    textInput.addEventListener("input", function () {
      textInput.style.height = "auto";
      textInput.style.height = Math.min(textInput.scrollHeight, 128) + "px";
    });

    compactYes.addEventListener("click", function () {
      compactPrompt.hidden = true;
      api("/remote/api/sessions/" + encodeURIComponent(sessionId) + "/compact", { method: "POST" });
    });
    compactNo.addEventListener("click", function () {
      compactPrompt.hidden = true;
      addMsg("system", t("chat.compact_declined_hint"));
    });
  }

  // ── Mesaj render ──

  function showTyping() {
    if (typingEl) return;
    typingEl = document.createElement("div");
    typingEl.className = "chat-msg chat-msg-assistant";
    typingEl.innerHTML = '<span class="chat-typing-dots"><span></span><span></span><span></span></span>';
    els.messages.appendChild(typingEl);
    els.messages.scrollTop = els.messages.scrollHeight;
  }

  function hideTyping() {
    if (typingEl) { typingEl.remove(); typingEl = null; }
  }

  // BUG-UX-002: chat-messages konteynerini MAX_CHAT_NODES ile sınırlar —
  // en eski çocuk düğümlerden başlayarak fazlasını evict eder. addMsg/
  // addButtons/addList/addMedia her append sonrası bunu çağırır.
  function trimMessages() {
    var container = els.messages;
    if (!container) return;
    while (container.children.length > MAX_CHAT_NODES) {
      container.removeChild(container.firstChild);
    }
  }

  function addMsg(role, text) {
    var div = document.createElement("div");
    div.className = "chat-msg chat-msg-" + role;
    div.textContent = text;
    els.messages.appendChild(div);
    trimMessages();
    els.messages.scrollTop = els.messages.scrollHeight;
    return div;
  }

  function addButtons(text, buttons) {
    if (text) addMsg("assistant", text);
    var row = document.createElement("div");
    row.className = "chat-btn-row";
    buttons.forEach(function (b) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn";
      btn.textContent = b.title;
      btn.addEventListener("click", function () {
        row.remove();
        if (sendButtonClick(b.id)) {
          addMsg("user", b.title);
        } else {
          addMsg("system", t("chat.not_connected"));
        }
      });
      row.appendChild(btn);
    });
    els.messages.appendChild(row);
    trimMessages();
    els.messages.scrollTop = els.messages.scrollHeight;
  }

  function addList(text, sections) {
    if (text) addMsg("assistant", text);
    var block = document.createElement("div");
    block.className = "chat-list-block list";
    sections.forEach(function (section) {
      if (section.title) {
        var st = document.createElement("div");
        st.className = "chat-list-title";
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
          if (sendButtonClick(row.id)) {
            addMsg("user", row.title);
          } else {
            addMsg("system", t("chat.not_connected"));
          }
        });
        block.appendChild(item);
      });
    });
    els.messages.appendChild(block);
    trimMessages();
    els.messages.scrollTop = els.messages.scrollHeight;
  }

  function addMedia(kind, url, filename, caption) {
    var wrap = document.createElement("div");
    wrap.className = "chat-msg chat-msg-assistant chat-msg-media";

    if (kind === "image") {
      var img = document.createElement("img");
      img.src = url;
      img.alt = filename || "";
      img.className = "chat-media-image";
      wrap.appendChild(img);
    } else if (kind === "video") {
      var video = document.createElement("video");
      video.src = url;
      video.controls = true;
      video.className = "chat-media-video";
      wrap.appendChild(video);
    } else {
      var link = document.createElement("a");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener";
      link.className = "chat-media-doc";
      link.textContent = "\uD83D\uDCC1 " + (filename || t("chat.download"));
      wrap.appendChild(link);
    }

    if (caption) {
      var cap = document.createElement("div");
      cap.className = "chat-media-caption";
      cap.textContent = caption;
      wrap.appendChild(cap);
    }

    els.messages.appendChild(wrap);
    trimMessages();
    els.messages.scrollTop = els.messages.scrollHeight;
    return wrap;
  }

  function renderHistory(turns) {
    els.messages.innerHTML = "";
    typingEl = null;
    turns.forEach(function (turn) {
      addMsg(turn.role === "user" ? "user" : "assistant", turn.content || "");
    });
  }

  // ── WS ──

  function teardownWs() {
    wsGeneration++; // eski soketin gecikmiş event'lerini geçersiz kılar
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (ws) { try { ws.close(); } catch (e) {} ws = null; }
    reconnectDelay = RECONNECT_DELAY_MS;
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      if (!mounted || !sessionId) return;
      connectWs();
    }, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, RECONNECT_MAX_DELAY_MS);
  }

  // ── RWEB-UI-3: okunmamış yanıt rozeti (aktif olmayan sekme) ──

  function isTabActive() {
    return !document.hidden && document.hasFocus();
  }

  function setUnreadReplyCount(n) {
    unreadReplyCount = n;
    global.RemoteApp.tabBadge.setCount(TAB_BADGE_SOURCE, unreadReplyCount);
  }

  function handleTabActivated() {
    if (unreadReplyCount > 0) setUnreadReplyCount(0);
  }

  function requestNotificationPermission() {
    if (!global.Notification || Notification.permission !== "default") return;
    try { Notification.requestPermission(); } catch (e) {}
  }

  function showBrowserNotification(body) {
    if (!global.Notification || Notification.permission !== "granted" || !body) return;
    try {
      var notif = new Notification(t("chat.notif_new_reply"), { body: body });
      notif.onclick = function () {
        global.focus();
        notif.close();
      };
    } catch (e) {}
  }

  function onReplyReceived(previewText) {
    if (isTabActive()) return;
    setUnreadReplyCount(unreadReplyCount + 1);
    showBrowserNotification(previewText || "");
  }

  // RWEB-UI-4: sohbet başına "çalışıyor" göstergesi — paralel açık sekmelerde/
  // sidebar'da hangi sohbetin Bridge sorgusu çalıştırdığını gösterir.
  function setSessionBusy(id, running) {
    if (!id) return;
    if (running) busySessions[id] = true;
    else delete busySessions[id];
    if (!els.sessionList) return;
    var item = els.sessionList.querySelector('[data-session-id="' + id + '"]');
    if (item) item.classList.toggle("busy", running);
  }

  function connectWs() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
    if (ws) { try { ws.close(); } catch (e) {} }
    hideTyping();
    var myGen = ++wsGeneration;
    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    var socket = new WebSocket(proto + "//" + location.host + "/remote/ws?session_id=" + encodeURIComponent(sessionId));

    socket.addEventListener("open", function () {
      if (myGen !== wsGeneration || !mounted) return;
      reconnectDelay = RECONNECT_DELAY_MS;
      els.connStatus.textContent = t("chat.connected");
      els.connStatus.className = "chat-conn-status is-connected";
      els.wsBanner.hidden = true;
    });
    socket.addEventListener("close", function () {
      if (myGen !== wsGeneration || !mounted) return;
      els.connStatus.textContent = t("chat.disconnected");
      els.connStatus.className = "chat-conn-status is-disconnected";
      els.wsBanner.hidden = false;
      hideTyping();
      scheduleReconnect();
    });
    socket.addEventListener("error", function () {
      if (myGen !== wsGeneration || !mounted) return;
      els.connStatus.textContent = t("chat.connection_error");
      els.connStatus.className = "chat-conn-status is-disconnected";
      hideTyping();
    });
    socket.addEventListener("message", function (ev) {
      if (myGen !== wsGeneration || !mounted) return;
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      // RWEB-UI-4: query_status TÜM sekmelere broadcast edilir (WebMessenger.
      // send_query_status) — session filtresinden ÖNCE işlenmeli, çünkü başka
      // bir session'ın meşgul olduğunu bu sekmenin sidebar'ında göstermek asıl amaç.
      if (msg.type === "query_status") {
        setSessionBusy(msg.session_id, !!msg.running);
        return;
      }
      // RWEB-UI-1: sunucu artık her yanıta hangi sekmeye/session'a ait olduğunu
      // ekliyor (WebMessenger._deliver). Kuyruktan flush edilen gecikmiş bir
      // mesaj başka bir session'a ait olabilir (ör. reconnect sırasında session
      // değiştiyse) — böyle bir uyuşmazlık varsa mesaj bu sekmede işlenmez.
      // session_id alanı yoksa (bilinmeyen/contextvar-dışı kaynak) eski
      // davranış korunur.
      if (msg.session_id && msg.session_id !== sessionId) return;
      if (msg.type === "text") {
        hideTyping();
        addMsg("assistant", msg.text || "");
        onReplyReceived(msg.text || "");
      } else if (msg.type === "buttons") {
        hideTyping();
        addButtons(msg.text, msg.buttons || []);
        onReplyReceived(msg.text || "");
      } else if (msg.type === "list") {
        hideTyping();
        addList(msg.text, msg.sections || []);
        onReplyReceived(msg.text || "");
      } else if (msg.type === "compact_prompt") {
        hideTyping();
        els.compactPrompt.hidden = false;
      } else if (msg.type === "media") {
        hideTyping();
        addMedia(msg.kind, msg.url, msg.filename, msg.caption);
        onReplyReceived(msg.caption || "");
      } else if (msg.type === "typing") {
        showTyping();
      }
    });
    ws = socket;
  }

  function sendButtonClick(replyId) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "button_click", reply_id: replyId }));
      return true;
    }
    return false;
  }

  function sendText(text) {
    if (!text.trim()) return;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      addMsg("system", t("chat.not_connected"));
      return;
    }
    addMsg("user", text);
    ws.send(JSON.stringify({ type: "text", text: text }));
  }

  // RWEB-MEDIA-3: ataç/sürükle-bırak ile seçilen dosyayı POST /remote/api/upload'a
  // gönderir. `api()` (api.js) kullanılmaz çünkü o her istekte
  // "Content-Type: application/json" zorlar — multipart/form-data boundary'sini bozar.
  // Bridge yanıtı (typing/text/media) normal WS akışıyla geri döner.
  function sendUpload(blob, filename, disableBtn) {
    if (!sessionId || !blob) return;
    if (disableBtn) disableBtn.disabled = true;

    var form = new FormData();
    form.append("file", blob, filename);
    form.append("session_id", sessionId);

    fetch("/remote/api/upload", { method: "POST", body: form })
      .then(function (res) {
        if (res.status === 401) {
          window.location.href = "/remote";
          return;
        }
        if (res.status === 413) {
          addMsg("system", t("chat.upload_too_large"));
          return;
        }
        if (!res.ok) {
          addMsg("system", t("chat.upload_error"));
        }
      })
      .catch(function () {
        addMsg("system", t("chat.upload_error"));
      })
      .then(function () {
        if (mounted && disableBtn) disableBtn.disabled = false;
      });
  }

  function uploadFile(file) {
    addMsg("user", "\uD83D\uDCCE " + file.name);
    sendUpload(file, file.name, els.attachBtn);
  }

  // RWEB-VOICE-1: kaydedilen ses Blob'unu Telegram voice mesajıyla simetrik
  // şekilde /remote/api/upload'a gönderir — sunucu tarafı zaten mime `audio/*`
  // için `msg_type="audio"` sınıflandırması yapıyor (bkz. routers/remote/_media.py).
  function uploadRecording(blob, filename) {
    addMsg("user", "\uD83C\uDF99\uFE0F " + filename);
    sendUpload(blob, filename, els.micBtn);
  }

  function formatRecTime(ms) {
    var totalSec = Math.floor(ms / 1000);
    var mm = Math.floor(totalSec / 60);
    var ss = totalSec % 60;
    return (mm < 10 ? "0" : "") + mm + ":" + (ss < 10 ? "0" : "") + ss;
  }

  function startRecTimer() {
    recStartTs = Date.now();
    els.recTimerEl.hidden = false;
    els.recTimerEl.textContent = "00:00";
    recTimerInterval = setInterval(function () {
      els.recTimerEl.textContent = formatRecTime(Date.now() - recStartTs);
    }, 500);
  }

  function stopRecTimer() {
    if (recTimerInterval) { clearInterval(recTimerInterval); recTimerInterval = null; }
    if (els.recTimerEl) els.recTimerEl.hidden = true;
  }

  function toggleRecording() {
    if (recorder && recorder.isRecording()) {
      recorder.stop();
      return;
    }
    if (!global.RemoteApp.media || !global.RemoteApp.media.isSupported()) {
      addMsg("system", t("chat.record_unsupported"));
      return;
    }
    recorder = global.RemoteApp.media.createRecorder({
      onStop: function (blob, mimeType) {
        stopRecTimer();
        els.micBtn.classList.remove("is-recording");
        var ext = mimeType.indexOf("mp4") !== -1 || mimeType.indexOf("aac") !== -1 ? "m4a" : "webm";
        uploadRecording(blob, "voice_" + Date.now() + "." + ext);
      },
      onError: function () {
        stopRecTimer();
        els.micBtn.classList.remove("is-recording");
        addMsg("system", t("chat.record_error"));
      },
    });
    recorder.start().then(function () {
      if (!mounted) { recorder.cancel(); return; }
      els.micBtn.classList.add("is-recording");
      startRecTimer();
    }).catch(function () {
      addMsg("system", t("chat.record_error"));
    });
  }

  // ── Oturum yönetimi ──

  function updateHashForSession(id) {
    // hashchange TETİKLEMEZ (router.renderRoute'un view'ı yeniden mount edip
    // WS'i gereksiz koparmaması için) — chat.html'deki `history.replaceState`
    // deseniyle aynı (bkz. eski chat.html::switchSession).
    history.replaceState(null, "", "#/chat/" + encodeURIComponent(id));
  }

  function loadSessionList() {
    return api("/remote/api/sessions").then(function (res) {
      if (!res.ok || !mounted) return;
      return res.json().then(function (data) {
        if (!mounted) return;
        els.sessionList.innerHTML = "";
        (data.sessions || []).forEach(function (s) {
          var item = document.createElement("div");
          item.className = "chat-session-item"
            + (s.session_id === sessionId ? " active" : "")
            + (busySessions[s.session_id] ? " busy" : "");
          item.dataset.sessionId = s.session_id;
          item.textContent = s.title;
          item.addEventListener("click", function () { switchSession(s.session_id); });
          els.sessionList.appendChild(item);
        });
      });
    }).catch(function () {});
  }

  function switchSession(id) {
    sessionId = id;
    localStorage.setItem(SESSION_STORAGE_KEY, sessionId);
    updateHashForSession(sessionId);
    els.compactPrompt.hidden = true;

    return api("/remote/api/sessions/" + encodeURIComponent(sessionId)).then(function (res) {
      if (!mounted) return;
      if (res.ok) {
        return res.json().then(function (data) {
          if (!mounted) return;
          renderHistory(data.turns || []);
        });
      }
      els.messages.innerHTML = "";
      typingEl = null;
    }).catch(function () {}).then(function () {
      if (!mounted) return;
      connectWs();
      loadSessionList();
    });
  }

  function createNewSession() {
    return api("/remote/api/sessions", { method: "POST" }).then(function (res) {
      if (!res.ok || !mounted) return;
      return res.json().then(function (data) {
        if (!mounted) return;
        return switchSession(data.session_id);
      });
    }).catch(function () {});
  }

  function loadModelPicker() {
    return Promise.all([api("/remote/api/models"), api("/remote/api/status")])
      .then(function (results) {
        var modelsRes = results[0], statusRes = results[1];
        if (!modelsRes.ok || !statusRes.ok || !mounted) return;
        return Promise.all([modelsRes.json(), statusRes.json()]).then(function (data) {
          if (!mounted) return;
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

  // RWEB-PAR-9: mm:ss kalan süre metni — chat-rec-timer'daki formatRecTime ile
  // aynı biçim, ayrı fonksiyon (farklı taban: kayıt süresi vs. kalan süre).
  function formatGateRemaining(ms) {
    var totalSec = Math.max(0, Math.round(ms / 1000));
    var mm = Math.floor(totalSec / 60);
    var ss = totalSec % 60;
    return (mm < 10 ? "0" : "") + mm + ":" + (ss < 10 ? "0" : "") + ss;
  }

  function updateGateBannerText() {
    if (!els.gateBannerText) return;
    els.gateBannerText.textContent = t("chat.gate_banner") + " (" + formatGateRemaining(gateExpiryTs - Date.now()) + ")";
  }

  function revealGateBanner() {
    if (!mounted) return;
    els.gateBanner.hidden = false;
    updateGateBannerText();
    if (gateCountdownInterval) clearInterval(gateCountdownInterval);
    gateCountdownInterval = setInterval(updateGateBannerText, 1000);
  }

  function loadGateStatus() {
    var myMountGen = mountGen;
    fetch("/remote/status").then(function (r) { return r.ok ? r.json() : null; }).then(function (data) {
      if (!mounted || myMountGen !== mountGen || !data || typeof data.remaining_seconds !== "number") return;
      gateExpiryTs = Date.now() + data.remaining_seconds * 1000;
      var showInMs = data.remaining_seconds * 1000 - GATE_LEAD_MS;
      if (showInMs <= 0) {
        revealGateBanner();
      } else {
        gateTimer = setTimeout(revealGateBanner, showInMs);
      }
    }).catch(function () {});
  }

  function initialSessionIdFromHash() {
    var parts = (window.location.hash || "").split("/");
    var candidate = parts.length > 2 ? decodeURIComponent(parts[2]) : "";
    return SESSION_ID_RE.test(candidate) ? candidate : null;
  }

  // ── Genel API (router.registerView sözleşmesi) ──

  function render(container) {
    mounted = true;
    mountGen++;
    document.getElementById("app-shell").classList.add("chat-active");
    buildDom(container);
    loadGateStatus();
    requestNotificationPermission();
    document.addEventListener("visibilitychange", handleTabActivated);
    global.addEventListener("focus", handleTabActivated);

    loadModelPicker().then(function () {
      if (!mounted) return;
      var fromHash = initialSessionIdFromHash();
      var fromStorage = localStorage.getItem(SESSION_STORAGE_KEY);
      var initial = fromHash || (fromStorage && SESSION_ID_RE.test(fromStorage) ? fromStorage : null);
      if (initial) {
        return switchSession(initial);
      }
      return createNewSession();
    });
  }

  function destroy() {
    mounted = false;
    teardownWs();
    if (gateTimer) { clearTimeout(gateTimer); gateTimer = null; }
    if (gateCountdownInterval) { clearInterval(gateCountdownInterval); gateCountdownInterval = null; }
    if (recorder) { try { recorder.cancel(); } catch (e) {} recorder = null; }
    stopRecTimer();
    typingEl = null;
    document.removeEventListener("visibilitychange", handleTabActivated);
    global.removeEventListener("focus", handleTabActivated);
    setUnreadReplyCount(0);
    busySessions = {}; // BUG-UI-004: session değişiminde/logout'ta bayat busy göstergesini sıfırla
    var shell = document.getElementById("app-shell");
    if (shell) shell.classList.remove("chat-active");
    els = {};
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.router.registerView("#/chat", { render: render, destroy: destroy });
})(window);
