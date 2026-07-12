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

  // ── speechSynthesis fallback — sentetik darbe ──

  function notifySpeechBoundary() {
    boundaryPulseAt = Date.now();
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

  function tick() {
    rafId = global.requestAnimationFrame(tick);
    if (!canvas || !ctx) return;

    if (mode === "listening") {
      var micLevel = readLevel(micAnalyser, micData);
      if (micLevel === null) {
        clear();
      } else {
        drawCircularBars(micLevel, micData);
      }
      return;
    }

    if (mode === "speaking") {
      var ttsLevel = readLevel(ttsAnalyser, ttsData);
      if (ttsLevel === null) {
        drawBoundaryPulse();
      } else {
        drawCircularBars(ttsLevel, ttsData);
      }
      return;
    }

    if (mode === "thinking") {
      drawThinkingPulse();
      return;
    }

    clear();
  }

  function init(canvasEl) {
    if (!canvasEl) return;
    canvas = canvasEl;
    ctx = canvas.getContext("2d");
    resizeCanvas();
    global.addEventListener("resize", resizeCanvas);
    if (rafId === null) tick();
  }

  global.VoiceVisualizer = {
    init: init,
    setState: setState,
    attachTtsAudio: attachTtsAudio,
    detachTtsAudio: detachTtsAudio,
    notifySpeechBoundary: notifySpeechBoundary,
  };
})(window);
