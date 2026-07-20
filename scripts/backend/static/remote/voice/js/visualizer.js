/* RVOICE-11: Gemini tarzı canlı ses dalgası görselleştirme.
 *
 * voice.js'e bağımlı DEĞİL — `global.VoiceVisualizer` olarak dışa açılır;
 * voice.js orb durum geçişlerinde (setOrbState) ve TTS audio element
 * oluşturulduğunda bu modülün metotlarını çağırır.
 *
 * Modlar:
 *   - "listening": mikrofon girişi — kendi bağımsız getUserMedia akışı
 *     (MicVAD'ın kendi akışından ayrı; tarayıcı izni zaten verilmiş olur)
 *     → AnalyserNode ile gerçek zamanlı seviye okunur, dairesel çubuklar
 *     olarak çizilir.
 *   - "speaking": TTS audio element'i varsa (playNextTtsToken tarafından
 *     attachTtsAudio ile bağlanır) → MediaElementSource → Analyser ile
 *     gerçek TTS seviyesi çizilir. speechSynthesis fallback'inde analyser
 *     bağlanamaz → notifySpeechBoundary() ile tetiklenen sentetik darbe
 *     (decay) çizilir.
 *   - "thinking": nabız — zamana dayalı sentetik sinüs animasyonu.
 *   - diğerleri (idle/muted/off/error): düz/minimal çizim.
 */
(function (global) {
  "use strict";

  var BAR_COUNT = 40;
  var FFT_SIZE = 128;
  var BOUNDARY_DECAY_MS = 220;

  var canvas = null;
  var ctx = null;
  var dpr = 1;
  var rafId = null;
  var mode = "idle";

  var audioCtx = null;

  var micStream = null;
  var micAnalyser = null;
  var micData = null;
  var micRequestInFlight = false;

  var ttsSourceNode = null;
  var ttsAnalyser = null;
  var ttsData = null;
  var currentTtsEl = null;

  var boundaryPulseAt = 0;
  var thinkingStartedAt = 0;

  // BUG-UI-001: rAF döngüsü yalnızca aktif modlarda (mikrofon/TTS/thinking
  // seviyesi çizilirken) çalışır; statik modlarda (idle/muted/off/error) ve
  // sekme arka plandayken (document.hidden) parklanır.
  var ACTIVE_MODES = { listening: 1, speaking: 1, thinking: 1 };

  function ensureAudioCtx() {
    if (audioCtx) return audioCtx;
    var Ctor = global.AudioContext || global.webkitAudioContext;
    if (!Ctor) return null;
    audioCtx = new Ctor();
    return audioCtx;
  }

  // ── Mikrofon seviyesi (kendi bağımsız akışı) ──

  function ensureMicStream() {
    if (micStream || micRequestInFlight) return;
    if (!global.navigator || !global.navigator.mediaDevices) return;
    var ac = ensureAudioCtx();
    if (!ac) return;
    micRequestInFlight = true;
    global.navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
      micRequestInFlight = false;
      micStream = stream;
      var src = ac.createMediaStreamSource(stream);
      micAnalyser = ac.createAnalyser();
      micAnalyser.fftSize = FFT_SIZE;
      micData = new Uint8Array(micAnalyser.frequencyBinCount);
      src.connect(micAnalyser);
      // Not: mic analyser bilerek ctx.destination'a bağlanmaz — sadece
      // seviye okumak için, hoparlörden geri yankılanmasın.
    }).catch(function () {
      micRequestInFlight = false;
    });
  }

  function releaseMicStream() {
    if (micStream) {
      try {
        micStream.getTracks().forEach(function (tr) { tr.stop(); });
      } catch (e) { /* yoksay */ }
    }
    micStream = null;
    micAnalyser = null;
    micData = null;
  }

  // ── TTS ses elementi (audio element → MediaElementSource → Analyser) ──

  function attachTtsAudio(audioEl) {
    if (!audioEl) return;
    var ac = ensureAudioCtx();
    if (!ac) return;
    try {
      var src = ac.createMediaElementSource(audioEl);
      var analyser = ac.createAnalyser();
      analyser.fftSize = FFT_SIZE;
      src.connect(analyser);
      analyser.connect(ac.destination);
      ttsSourceNode = src;
      ttsAnalyser = analyser;
      ttsData = new Uint8Array(analyser.frequencyBinCount);
      currentTtsEl = audioEl;
      if (ac.state === "suspended") ac.resume().catch(function () {});
      if (mode === "speaking") wake();
    } catch (e) {
      // Aynı elementte ikinci kez source oluşturma denemesi ya da
      // AudioContext hatası — sentetik çizime düşülür (analyser boş kalır).
      ttsAnalyser = null;
      ttsData = null;
    }
  }

  function detachTtsAudio(audioEl) {
    if (currentTtsEl !== audioEl) return;
    ttsAnalyser = null;
    ttsData = null;
    currentTtsEl = null;
  }

  // BUG-UI-010: `attachTtsAudio` yalnızca element ilk bağlanırken (bir kez)
  // suspended AudioContext'i resume eder — daha sonra tarayıcı/OS
  // AudioContext'i tekrar suspend ederse (ör. sekme uzun süre arka planda
  // kaldıktan sonra), `audioEl.play()` promise'i başarıyla resolve olsa
  // bile ses çıkmaz (MediaElementSource → suspended context → destination
  // sessiz kalır) ve bunu tespit/kurtarma yolu yoktu. voice.js her
  // playback öncesi bu metodu defansif olarak çağırır.
  function resumeAudio() {
    if (!audioCtx) return Promise.resolve();
    if (audioCtx.state === "suspended") {
      return audioCtx.resume().catch(function () {});
    }
    return Promise.resolve();
  }

  // ── speechSynthesis fallback — sentetik darbe ──

  function notifySpeechBoundary() {
    boundaryPulseAt = Date.now();
    if (mode === "speaking") wake();
  }

  // ── Durum yönetimi ──

  function setState(nextMode) {
    if (mode === nextMode) return;
    mode = nextMode || "idle";
    if (mode === "listening") {
      ensureMicStream();
    } else if (mode === "off" || mode === "error") {
      releaseMicStream();
    }
    if (mode === "thinking") thinkingStartedAt = Date.now();
    if (ACTIVE_MODES[mode]) wake();
  }

  // ── Çizim ──

  function readLevel(analyser, data) {
    if (!analyser || !data) return null;
    analyser.getByteFrequencyData(data);
    var sum = 0;
    for (var i = 0; i < data.length; i++) sum += data[i];
    return sum / data.length / 255; // 0..1 ortalama seviye
  }

  function accentColor() {
    try {
      return getComputedStyle(document.documentElement).getPropertyValue("--accent").trim() || "#4f8cff";
    } catch (e) {
      return "#4f8cff";
    }
  }

  function resizeCanvas() {
    if (!canvas) return;
    dpr = global.devicePixelRatio || 1;
    var rect = canvas.getBoundingClientRect();
    canvas.width = Math.max(1, Math.round(rect.width * dpr));
    canvas.height = Math.max(1, Math.round(rect.height * dpr));
  }

  function drawCircularBars(level, freqData) {
    var w = canvas.width;
    var h = canvas.height;
    var cx = w / 2;
    var cy = h / 2;
    var baseRadius = Math.min(w, h) * 0.30;
    var maxExtra = Math.min(w, h) * 0.16;
    var color = accentColor();

    ctx.clearRect(0, 0, w, h);
    ctx.lineWidth = Math.max(2, Math.min(w, h) * 0.012);
    ctx.strokeStyle = color;
    ctx.globalAlpha = 0.45 + level * 0.5;

    for (var i = 0; i < BAR_COUNT; i++) {
      var angle = (i / BAR_COUNT) * Math.PI * 2;
      var bin = freqData ? freqData[Math.floor((i / BAR_COUNT) * freqData.length)] / 255 : level;
      var extra = maxExtra * (0.15 + bin * 0.85);
      var x1 = cx + Math.cos(angle) * baseRadius;
      var y1 = cy + Math.sin(angle) * baseRadius;
      var x2 = cx + Math.cos(angle) * (baseRadius + extra);
      var y2 = cy + Math.sin(angle) * (baseRadius + extra);
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  function drawThinkingPulse() {
    var t = (Date.now() - thinkingStartedAt) / 1000;
    var level = 0.35 + 0.25 * (0.5 + 0.5 * Math.sin(t * 4.2));
    drawCircularBars(level, null);
  }

  function drawBoundaryPulse() {
    var elapsed = Date.now() - boundaryPulseAt;
    var level = elapsed < BOUNDARY_DECAY_MS ? 1 - elapsed / BOUNDARY_DECAY_MS : 0;
    drawCircularBars(0.25 + level * 0.6, null);
  }

  function clear() {
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  }

  function isBoundaryPulseActive() {
    return Date.now() - boundaryPulseAt < BOUNDARY_DECAY_MS;
  }

  function stopLoop() {
    if (rafId !== null) {
      global.cancelAnimationFrame(rafId);
      rafId = null;
    }
  }

  // Parklanmış döngüyü yeniden başlatır (aktif mod veya devam eden boundary
  // pulse varken); sekme arka plandaysa (document.hidden) başlatmaz —
  // visibilitychange geri gelince kendini uyandırır.
  function wake() {
    if (rafId === null && canvas && ctx && !document.hidden) {
      rafId = global.requestAnimationFrame(tick);
    }
  }

  function onVisibilityChange() {
    if (document.hidden) {
      stopLoop();
    } else if (ACTIVE_MODES[mode] || isBoundaryPulseActive()) {
      wake();
    }
  }

  function tick() {
    if (!canvas || !ctx) {
      rafId = null;
      return;
    }

    if (mode === "listening") {
      var micLevel = readLevel(micAnalyser, micData);
      if (micLevel === null) {
        clear();
      } else {
        drawCircularBars(micLevel, micData);
      }
      rafId = global.requestAnimationFrame(tick);
      return;
    }

    if (mode === "speaking") {
      var ttsLevel = readLevel(ttsAnalyser, ttsData);
      if (ttsLevel === null) {
        if (isBoundaryPulseActive()) {
          drawBoundaryPulse();
          rafId = global.requestAnimationFrame(tick);
        } else {
          clear();
          rafId = null; // parkla — notifySpeechBoundary/attachTtsAudio uyandırır
        }
      } else {
        drawCircularBars(ttsLevel, ttsData);
        rafId = global.requestAnimationFrame(tick);
      }
      return;
    }

    if (mode === "thinking") {
      drawThinkingPulse();
      rafId = global.requestAnimationFrame(tick);
      return;
    }

    // idle/muted/off/error — statik: bir kez temizle ve döngüyü parkla
    clear();
    rafId = null;
  }

  // BUG-UI-001: rAF döngüsü + mikrofon akışı + AudioContext'i tamamen
  // kapatır. `disconnectWs()`/`beforeunload`'dan çağrılır.
  function teardown() {
    stopLoop();
    releaseMicStream();
    detachTtsAudio(currentTtsEl);
    ttsSourceNode = null;
    if (audioCtx) {
      try { audioCtx.close(); } catch (e) { /* yoksay */ }
      audioCtx = null;
    }
    boundaryPulseAt = 0;
    mode = "idle";
    clear();
  }

  function init(canvasEl) {
    if (!canvasEl) return;
    canvas = canvasEl;
    ctx = canvas.getContext("2d");
    resizeCanvas();
    global.addEventListener("resize", resizeCanvas);
    if (global.document) global.document.addEventListener("visibilitychange", onVisibilityChange);
    if (rafId === null) tick();
  }

  global.VoiceVisualizer = {
    init: init,
    setState: setState,
    attachTtsAudio: attachTtsAudio,
    detachTtsAudio: detachTtsAudio,
    notifySpeechBoundary: notifySpeechBoundary,
    resumeAudio: resumeAudio,
    teardown: teardown,
  };
})(window);
