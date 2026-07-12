/* RWEB-VOICE-1: Sesli mesaj kaydı — MediaRecorder tabanlı ortak kayıt bileşeni.
 *
 * Telegram tarafında "voice" msg_type "audio"ya eşlenir ve `_dispatcher._handle_media`
 * ile işlenir (bkz. `routers/telegram_router.py::_classify_tg_message`). Web tarafında
 * aynı simetri zaten `routers/remote/_media.py::POST /remote/api/upload` üzerinden
 * kurulu (RWEB-MEDIA-3) — mime `audio/*` olan her yükleme otomatik olarak
 * `msg_type="audio"`ya sınıflandırılıp aynı dispatcher'a gider. Bu dosya yalnızca
 * tarayıcıda ses YAKALAMA kısmını (getUserMedia + MediaRecorder) sağlar; yükleme
 * `views/chat.js::uploadRecording()` içinde mevcut `/remote/api/upload` akışını
 * kullanır.
 *
 * Codec seçimi: webm/opus (Chrome/Firefox/Android) tercih edilir; iOS Safari
 * MediaRecorder'da webm desteklemediğinden mp4/aac'e düşer (bkz. CANDIDATE_MIME_TYPES).
 *
 * `createRecorder()` platformdan bağımsız start/stop/cancel sözleşmesi sunar —
 * RVOICE-1 (masaüstü sesli asistan) tamamlandıktan sonra web sesli asistan akışı
 * da bu bileşeni paylaşacak (bkz. BACKLOG.md notu).
 */
(function (global) {
  "use strict";

  var CANDIDATE_MIME_TYPES = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "audio/mp4;codecs=mp4a.40.2",
    "audio/mp4",
    "audio/aac",
  ];

  function isSupported() {
    return !!(
      global.MediaRecorder &&
      global.navigator &&
      global.navigator.mediaDevices &&
      global.navigator.mediaDevices.getUserMedia
    );
  }

  function pickMimeType() {
    if (!global.MediaRecorder) return null;
    for (var i = 0; i < CANDIDATE_MIME_TYPES.length; i++) {
      if (global.MediaRecorder.isTypeSupported && global.MediaRecorder.isTypeSupported(CANDIDATE_MIME_TYPES[i])) {
        return CANDIDATE_MIME_TYPES[i];
      }
    }
    return ""; // tarayıcı varsayılanı seçsin
  }

  /**
   * opts: { onStop(blob, mimeType), onError(err) }
   * döner: { start(): Promise, stop(), cancel(), isRecording() }
   */
  function createRecorder(opts) {
    opts = opts || {};
    var stream = null;
    var mediaRecorder = null;
    var chunks = [];
    var cancelled = false;
    var mimeType = "";

    function cleanupStream() {
      if (stream) {
        stream.getTracks().forEach(function (track) { track.stop(); });
        stream = null;
      }
    }

    function start() {
      if (!isSupported()) {
        return Promise.reject(new Error("MediaRecorder not supported"));
      }
      return global.navigator.mediaDevices.getUserMedia({ audio: true }).then(function (s) {
        stream = s;
        chunks = [];
        cancelled = false;
        mimeType = pickMimeType();
        var recorderOpts = mimeType ? { mimeType: mimeType } : undefined;
        try {
          mediaRecorder = new global.MediaRecorder(stream, recorderOpts);
        } catch (e) {
          cleanupStream();
          throw e;
        }

        mediaRecorder.addEventListener("dataavailable", function (ev) {
          if (ev.data && ev.data.size > 0) chunks.push(ev.data);
        });
        mediaRecorder.addEventListener("stop", function () {
          cleanupStream();
          if (cancelled) return;
          var blob = new Blob(chunks, { type: mimeType || "audio/webm" });
          if (opts.onStop) opts.onStop(blob, mimeType || "audio/webm");
        });
        mediaRecorder.addEventListener("error", function (ev) {
          cleanupStream();
          if (opts.onError) opts.onError(ev.error || ev);
        });

        mediaRecorder.start();
      });
    }

    function stop() {
      if (mediaRecorder && mediaRecorder.state !== "inactive") {
        mediaRecorder.stop();
      }
    }

    function cancel() {
      cancelled = true;
      stop();
    }

    function isRecording() {
      return !!mediaRecorder && mediaRecorder.state === "recording";
    }

    return { start: start, stop: stop, cancel: cancel, isRecording: isRecording };
  }

  global.RemoteApp = global.RemoteApp || {};
  global.RemoteApp.media = {
    isSupported: isSupported,
    pickMimeType: pickMimeType,
    createRecorder: createRecorder,
  };
})(window);
