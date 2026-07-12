/* RVOICE-6: Gemini Live tarzı sesli asistan SPA.
 *
 * Bağımsız uygulama — RWEB-1 app kabuğuna (router.js/main.js/#app-shell)
 * bağımlı DEĞİL; yalnızca RWEB-2'nin genel yardımcılarını (api.js, i18n.js)
 * script tag ile paylaşır (bkz. index.html).
 *
 * WS protokolü RVOICE-3 ile birebir (`routers/remote/_voice.py::voice_ws`):
 *   İstemci → sunucu: binary frame = ses segmenti (bu istemcide WAV, 16kHz/16bit/mono);
 *     {"type":"utterance_end"}, {"type":"mute","on":bool}, {"type":"passive","on":bool},
 *     {"type":"barge_in"} / {"type":"cancel_tts"} (sunucu tarafında no-op — gerçek TTS
 *     durdurma burada, istemci tarafında yapılır).
 *   Sunucu → istemci: {"type":"state",...}, {"type":"transcript","text":...},
 *     {"type":"reply","text":...,"tts":[token,...]}, {"type":"error","message":...}.
 *
 * Konuşma sınırı tespiti (VAD) tarayıcıda silero-vad WASM ile yapılır
 * (@ricky0123/vad-web, CDN — bkz. index.html); AEC, `getUserMedia`'nın
 * varsayılan `echoCancellation:true` kısıtıyla sağlanır (kütüphanenin
 * `getStream` varsayılanı) — bu sayede dupleks modda TTS çalarken mikrofon
 * açık kalabilir.
 *
 * "Sormadan paralel başlat" (RVOICE-5 §5.6): `GET`/`POST /remote/api/voice/
 * auto_parallel` ile kalıcı sunucu tercihi (`duplex`/`passive` gibi WS
 * kontrol mesajı DEĞİL — `voice_enabled`/model seçimiyle aynı REST deseni).
 * Açıkken sunucu iş sürerken gelen yeni görev sözlerinde teyit istemeden
 * paralel başlatır; kapalıyken (varsayılan) önce sesli teyit ister.
 */
(function (global) {
  "use strict";

  var STORAGE_PREFIX = "balgpt_voice_";
  var VAD_ASSET_BASE = "https://cdn.jsdelivr.net/npm/@ricky0123/vad-web@0.0.30/dist/";
  var VAD_ORT_BASE = "https://cdn.jsdelivr.net/npm/onnxruntime-web@1.22.0/dist/";
  var RECONNECT_BASE_MS = 1500;
  var RECONNECT_MAX_MS = 15000;
  var TRANSCRIPT_MAX_LINES = 60;

  var els = {};
  var ws = null;
  var micVad = null;
  var vadLoadFailed = false;
  var reconnectTimer = null;
  var reconnectAttempts = 0;
  var intentionalClose = false;

  var voiceEnabled = false;
  var muted = false;
  var duplex = true;
  var passive = false;

  var ttsQueue = [];
  var ttsPlaying = false;
  var currentAudioEl = null;
  var currentUtterance = null;

  var settingsSpeed = 1;
  var settingsVolume = 1;

  function t(key) {
    return global.RemoteApp.i18n.t("voice." + key);
  }

  function api(path, opts) {
    return global.RemoteApp.api(path, opts);
  }

  // ── local ayarlar (hız/ses/dupleks) ──

  function loadLocalSettings() {
    try {
      var speed = parseFloat(localStorage.getItem(STORAGE_PREFIX + "speed"));
      var volume = parseFloat(localStorage.getItem(STORAGE_PREFIX + "volume"));
      var duplexStored = localStorage.getItem(STORAGE_PREFIX + "duplex");
      if (!isNaN(speed)) settingsSpeed = speed;
      if (!isNaN(volume)) settingsVolume = volume;
      if (duplexStored !== null) duplex = duplexStored === "1";
    } catch (e) { /* localStorage devre dışı olabilir — sessiz düş */ }
  }

  function saveLocalSetting(key, value) {
    try { localStorage.setItem(STORAGE_PREFIX + key, String(value)); } catch (e) {}
  }

  // ── UI yardımcıları ──

  function setOrbState(name, statusKey) {
    els.orb.className = "voice-orb state-" + name;
    els.statusText.textContent = statusKey ? t(statusKey) : "";
    // RVOICE-11: orb durumu değiştikçe canlı ses dalgası görselleştirmesini
    // de aynı duruma geçir (mikrofon/TTS seviyesi ya da nabız animasyonu).
    if (global.VoiceVisualizer) global.VoiceVisualizer.setState(name);
  }

  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.hidden = false;
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(function () { els.toast.hidden = true; }, 4000);
  }

  function appendTranscript(role, text) {
    if (!text) return;
    var line = document.createElement("div");
    line.className = "voice-transcript-line role-" + role;
    line.textContent = text;
    els.transcript.appendChild(line);
    while (els.transcript.children.length > TRANSCRIPT_MAX_LINES) {
      els.transcript.removeChild(els.transcript.firstChild);
    }
    els.transcript.scrollTop = els.transcript.scrollHeight;
  }

  // ── VAD ──

  function ensureVad() {
    if (micVad || vadLoadFailed) return Promise.resolve(micVad);
    if (typeof global.vad === "undefined") {
      vadLoadFailed = true;
      showToast(t("error_vad_load"));
      setOrbState("error", "state_error");
      return Promise.resolve(null);
    }
    return global.vad.MicVAD.new({
      baseAssetPath: VAD_ASSET_BASE,
      onnxWASMBasePath: VAD_ORT_BASE,
      startOnLoad: false,
      onSpeechStart: onVadSpeechStart,
      onSpeechEnd: onVadSpeechEnd,
      onVADMisfire: function () { /* çok kısa/gürültü — sunucuya bir şey gönderilmez */ },
    }).then(function (instance) {
      micVad = instance;
      return micVad;
    }).catch(function (err) {
      vadLoadFailed = true;
      showToast(t("error_mic_permission"));
      setOrbState("error", "state_error");
      // eslint-disable-next-line no-console
      console.error("VAD init hatası:", err);
      return null;
    });
  }

  function startListening() {
    if (!voiceEnabled || muted || !micVad) return;
    if (ttsPlaying && !duplex) return;
    micVad.start();
    if (!ttsPlaying) setOrbState("listening", "state_listening");
  }

  function pauseListening() {
    if (micVad) micVad.pause();
  }

  function onVadSpeechStart() {
    if (ttsPlaying) {
      if (duplex) {
        // Kullanıcı asistanın sözünü kesti — TTS'i yerel olarak durdur (RVOICE-3 §5.4:
        // sunucudaki cancel_tts/barge_in no-op'tur, gerçek durdurma istemci sorumluluğu).
        stopTtsPlayback();
        wsSend({ type: "cancel_tts" });
      }
      return;
    }
    setOrbState("listening", "state_listening");
  }

  function onVadSpeechEnd(audio) {
    if (!voiceEnabled || muted) return;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    var wavBuffer = global.vad.utils.encodeWAV(audio, 1, 16000, 1, 16);
    try {
      ws.send(wavBuffer);
      ws.send(JSON.stringify({ type: "utterance_end" }));
      setOrbState("thinking", "state_thinking");
    } catch (e) {
      showToast(t("error_generic"));
    }
  }

  // ── TTS oynatma ──

  function stopTtsPlayback() {
    ttsQueue = [];
    ttsPlaying = false;
    if (currentAudioEl) {
      try { currentAudioEl.pause(); } catch (e) {}
      currentAudioEl = null;
    }
    if (currentUtterance && global.speechSynthesis) {
      global.speechSynthesis.cancel();
      currentUtterance = null;
    }
    afterTtsQueueDrained();
  }

  function afterTtsQueueDrained() {
    ttsPlaying = false;
    if (!duplex) startListening();
    else if (voiceEnabled && !muted) setOrbState("listening", "state_listening");
    else if (muted) setOrbState("muted", "state_muted");
  }

  function playNextTtsToken() {
    if (ttsQueue.length === 0) {
      afterTtsQueueDrained();
      return;
    }
    var token = ttsQueue.shift();
    fetch("/remote/api/voice/tts/" + encodeURIComponent(token))
      .then(function (res) {
        if (!res.ok) throw new Error("tts fetch failed");
        return res.blob();
      })
      .then(function (blob) {
        var url = URL.createObjectURL(blob);
        var audioEl = new Audio(url);
        currentAudioEl = audioEl;
        audioEl.playbackRate = settingsSpeed;
        audioEl.volume = settingsVolume;
        // RVOICE-11: TTS sesi → MediaElementSource → Analyser ile gerçek
        // seviyeye tepki veren dalga çizimi.
        if (global.VoiceVisualizer) global.VoiceVisualizer.attachTtsAudio(audioEl);
        audioEl.addEventListener("ended", function () {
          URL.revokeObjectURL(url);
          if (currentAudioEl === audioEl) currentAudioEl = null;
          if (global.VoiceVisualizer) global.VoiceVisualizer.detachTtsAudio(audioEl);
          playNextTtsToken();
        });
        audioEl.addEventListener("error", function () {
          URL.revokeObjectURL(url);
          if (currentAudioEl === audioEl) currentAudioEl = null;
          if (global.VoiceVisualizer) global.VoiceVisualizer.detachTtsAudio(audioEl);
          playNextTtsToken();
        });
        return audioEl.play();
      })
      .catch(function () {
        playNextTtsToken();
      });
  }

  function speakFallback(text) {
    if (!global.speechSynthesis || !text) {
      afterTtsQueueDrained();
      return;
    }
    var utter = new SpeechSynthesisUtterance(text);
    utter.rate = settingsSpeed;
    utter.volume = settingsVolume;
    currentUtterance = utter;
    utter.addEventListener("end", function () {
      currentUtterance = null;
      afterTtsQueueDrained();
    });
    utter.addEventListener("error", function () {
      currentUtterance = null;
      afterTtsQueueDrained();
    });
    // RVOICE-11: speechSynthesis'e AnalyserNode bağlanamaz — boundary
    // event'lerinde sentetik (decay) dalga darbesi tetiklenir.
    utter.addEventListener("boundary", function () {
      if (global.VoiceVisualizer) global.VoiceVisualizer.notifySpeechBoundary();
    });
    global.speechSynthesis.speak(utter);
  }

  function playReply(text, tokens) {
    ttsPlaying = true;
    setOrbState("speaking", "state_speaking");
    if (!duplex) pauseListening();
    if (tokens && tokens.length) {
      ttsQueue = tokens.slice();
      playNextTtsToken();
    } else {
      speakFallback(text);
    }
  }

  // ── WS ──

  function wsSend(obj) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj));
    }
  }

  function scheduleReconnect() {
    if (!voiceEnabled || reconnectTimer) return;
    var delay = Math.min(RECONNECT_BASE_MS * Math.pow(1.6, reconnectAttempts), RECONNECT_MAX_MS);
    reconnectAttempts += 1;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      if (voiceEnabled) connectWs();
    }, delay);
  }

  function connectWs() {
    if (ws) { try { ws.close(); } catch (e) {} }
    intentionalClose = false;
    setOrbState("thinking", "state_connecting");

    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(proto + "//" + location.host + "/remote/voice/ws");

    ws.addEventListener("open", function () {
      reconnectAttempts = 0;
      wsSend({ type: "mute", on: muted });
      wsSend({ type: "passive", on: passive });
      ensureVad().then(function () {
        if (!muted) startListening();
        else setOrbState("muted", "state_muted");
      });
    });

    ws.addEventListener("message", function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      handleServerMessage(msg);
    });

    ws.addEventListener("close", function (ev) {
      pauseListening();
      if (ev.code === 4401) {
        window.location.href = "/remote";
        return;
      }
      if (ev.code === 4404) {
        voiceEnabled = false;
        els.powerSwitch.checked = false;
        setOrbState("off", "state_disabled");
        return;
      }
      if (intentionalClose) return;
      setOrbState("off", "state_disconnected");
      scheduleReconnect();
    });

    ws.addEventListener("error", function () { /* close event de tetiklenir */ });
  }

  function disconnectWs() {
    intentionalClose = true;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (ws) { try { ws.close(); } catch (e) {} ws = null; }
    pauseListening();
    stopTtsPlayback();
  }

  function handleServerMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "state") {
      if (ttsPlaying) return; // konuşma sırasında yerel "speaking" durumu önceliklidir
      if (msg.thinking) setOrbState("thinking", "state_thinking");
      else if (muted) setOrbState("muted", "state_muted");
      else if (msg.listening) setOrbState("listening", "state_listening");
      return;
    }
    if (msg.type === "transcript") {
      appendTranscript("user", msg.text || "");
      return;
    }
    if (msg.type === "reply") {
      appendTranscript("assistant", msg.text || "");
      playReply(msg.text || "", msg.tts || []);
      return;
    }
    if (msg.type === "error") {
      showToast(msg.message || t("error_generic"));
      appendTranscript("system", msg.message || "");
    }
  }

  // ── Aç/kapa (kalıcı switch, RVOICE-3 §5.9) ──

  function applyVoiceEnabled(enabled) {
    voiceEnabled = enabled;
    els.powerSwitch.checked = enabled;
    if (enabled) {
      connectWs();
    } else {
      disconnectWs();
      setOrbState("off", "state_disabled");
    }
  }

  function loadVoiceEnabledState() {
    return api("/remote/api/voice/enabled").then(function (res) {
      return res.json();
    }).then(function (data) {
      applyVoiceEnabled(!!(data && data.enabled));
    }).catch(function () {
      setOrbState("error", "state_error");
    });
  }

  function onPowerSwitchChange() {
    var wantsOn = els.powerSwitch.checked;
    els.powerSwitch.disabled = true;
    api("/remote/api/voice/enabled", {
      method: "POST",
      body: JSON.stringify({ on: wantsOn }),
    }).then(function (res) { return res.json(); })
      .then(function (data) {
        applyVoiceEnabled(!!(data && data.enabled));
      })
      .catch(function () {
        els.powerSwitch.checked = !wantsOn;
      })
      .then(function () {
        els.powerSwitch.disabled = false;
      });
  }

  // ── Mute / dupleks / pasif ──

  function onMuteClick() {
    muted = !muted;
    els.muteBtn.setAttribute("aria-pressed", String(muted));
    els.muteBtn.classList.toggle("is-muted", muted);
    wsSend({ type: "mute", on: muted });
    if (muted) {
      pauseListening();
      if (!ttsPlaying) setOrbState("muted", "state_muted");
    } else if (!ttsPlaying) {
      startListening();
    }
  }

  function onDuplexChange() {
    duplex = els.duplexToggle.checked;
    saveLocalSetting("duplex", duplex ? "1" : "0");
    if (ttsPlaying && !duplex) pauseListening();
  }

  function onPassiveChange() {
    passive = els.passiveToggle.checked;
    wsSend({ type: "passive", on: passive });
  }

  // ── Ayarlar paneli ──

  function openSettings() {
    els.settingsPanel.hidden = false;
    loadModelPicker();
  }

  function closeSettings() {
    els.settingsPanel.hidden = true;
  }

  function onSpeedInput() {
    settingsSpeed = parseFloat(els.speedRange.value);
    els.speedValue.textContent = settingsSpeed.toFixed(2) + "x";
    saveLocalSetting("speed", settingsSpeed);
    if (currentAudioEl) currentAudioEl.playbackRate = settingsSpeed;
  }

  function onVolumeInput() {
    settingsVolume = parseFloat(els.volumeRange.value);
    els.volumeValue.textContent = Math.round(settingsVolume * 100) + "%";
    saveLocalSetting("volume", settingsVolume);
    if (currentAudioEl) currentAudioEl.volume = settingsVolume;
  }

  function loadModelPicker() {
    return Promise.all([api("/remote/api/models"), api("/remote/api/status")])
      .then(function (results) {
        if (!results[0].ok || !results[1].ok) return;
        return Promise.all([results[0].json(), results[1].json()]).then(function (data) {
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
        });
      }).catch(function () {});
  }

  function onModelChange() {
    api("/remote/api/model", {
      method: "POST",
      body: JSON.stringify({ alias: els.modelSelect.value }),
    }).catch(function () {});
  }

  // ── "Sormadan paralel başlat" (RVOICE-5 §5.6, kalıcı sunucu tercihi) ──

  function loadAutoParallelState() {
    return api("/remote/api/voice/auto_parallel").then(function (res) {
      return res.json();
    }).then(function (data) {
      els.autoParallelToggle.checked = !!(data && data.enabled);
    }).catch(function () {});
  }

  function onAutoParallelChange() {
    var wantsOn = els.autoParallelToggle.checked;
    els.autoParallelToggle.disabled = true;
    api("/remote/api/voice/auto_parallel", {
      method: "POST",
      body: JSON.stringify({ on: wantsOn }),
    }).then(function (res) { return res.json(); })
      .then(function (data) {
        els.autoParallelToggle.checked = !!(data && data.enabled);
      })
      .catch(function () {
        els.autoParallelToggle.checked = !wantsOn;
      })
      .then(function () {
        els.autoParallelToggle.disabled = false;
      });
  }

  // ── Statik metin uygulama ──

  function applyStaticText() {
    els.title.textContent = t("title");
    els.duplexLabel.textContent = t("duplex");
    els.passiveLabel.textContent = t("passive");
    els.settingsTitle.textContent = t("settings_title");
    els.speedLabel.textContent = t("speed_label");
    els.volumeLabel.textContent = t("volume_label");
    els.modelLabel.textContent = t("model_label");
    els.autoParallelLabel.textContent = t("auto_parallel_label");
    document.title = t("title");
  }

  // ── Başlangıç ──

  function collectEls() {
    els = {
      title: document.getElementById("voice-title"),
      powerSwitch: document.getElementById("power-switch"),
      settingsBtn: document.getElementById("btn-settings"),
      orb: document.getElementById("orb"),
      orbCanvas: document.getElementById("voice-orb-canvas"),
      statusText: document.getElementById("voice-status-text"),
      transcript: document.getElementById("transcript"),
      duplexToggle: document.getElementById("duplex-toggle"),
      duplexLabel: document.getElementById("duplex-label"),
      passiveToggle: document.getElementById("passive-toggle"),
      passiveLabel: document.getElementById("passive-label"),
      muteBtn: document.getElementById("mute-btn"),
      settingsPanel: document.getElementById("settings-panel"),
      settingsTitle: document.getElementById("settings-title"),
      settingsClose: document.getElementById("settings-close"),
      speedRange: document.getElementById("speed-range"),
      speedValue: document.getElementById("speed-value"),
      speedLabel: document.getElementById("speed-label"),
      volumeRange: document.getElementById("volume-range"),
      volumeValue: document.getElementById("volume-value"),
      volumeLabel: document.getElementById("volume-label"),
      modelSelect: document.getElementById("model-select"),
      modelLabel: document.getElementById("model-label"),
      autoParallelToggle: document.getElementById("auto-parallel-toggle"),
      autoParallelLabel: document.getElementById("auto-parallel-label"),
      toast: document.getElementById("voice-toast"),
    };
  }

  function bindEvents() {
    els.powerSwitch.addEventListener("change", onPowerSwitchChange);
    els.settingsBtn.addEventListener("click", openSettings);
    els.settingsClose.addEventListener("click", closeSettings);
    els.settingsPanel.addEventListener("click", function (ev) {
      if (ev.target === els.settingsPanel) closeSettings();
    });
    els.muteBtn.addEventListener("click", onMuteClick);
    els.duplexToggle.addEventListener("change", onDuplexChange);
    els.passiveToggle.addEventListener("change", onPassiveChange);
    els.speedRange.addEventListener("input", onSpeedInput);
    els.volumeRange.addEventListener("input", onVolumeInput);
    els.modelSelect.addEventListener("change", onModelChange);
    els.autoParallelToggle.addEventListener("change", onAutoParallelChange);
    window.addEventListener("beforeunload", disconnectWs);
  }

  function init() {
    collectEls();
    bindEvents();
    if (global.VoiceVisualizer) global.VoiceVisualizer.init(els.orbCanvas);
    loadLocalSettings();
    els.duplexToggle.checked = duplex;
    els.speedRange.value = String(settingsSpeed);
    els.volumeRange.value = String(settingsVolume);
    onSpeedInput();
    onVolumeInput();
    loadAutoParallelState();

    global.RemoteApp.i18n.load().then(applyStaticText).then(loadVoiceEnabledState);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})(window);
