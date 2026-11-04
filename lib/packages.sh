#!/usr/bin/env bash
# lib/packages.sh — Capability → requirements file resolution.
#
# Sourced by install.sh; do not execute directly.
# shellcheck shell=bash

_PKG_CAP_KEYS=(   "scheduler" "pdf_import" "calendar" "screenshot" "media" "desktop"        "browser"        "voice"          )

_PKG_ENV_VARS=(   "RESTRICT_SCHEDULER" "RESTRICT_PDF_IMPORT" "RESTRICT_CALENDAR" "RESTRICT_SCREENSHOT" "RESTRICT_MEDIA" "DESKTOP_ENABLED" "BROWSER_ENABLED" "VOICE_ENABLED" )

_PKG_ACTIVE_VAL=( "false"     "false"      "false"    "false"      "false"  "true"           "true"           "true"           )


# AUDIT-023 — GPU'ya özgü voice paketleri (nvidia-cublas-cu12 +
# nvidia-cudnn-cu12, kurulu hâlde ~1 GB) requirements/voice_gpu.txt'te
# ayrı tutulur ve yalnızca makinede gerçekten bir NVIDIA GPU varsa kurulur.
# GPU yoksa faster-whisper zaten CPU int8'e düşer
# (features/voice/stt_service.py), yani paketlerin yokluğu çalışma zamanında
# hata değildir — sadece boşa giden ~1 GB indirmeyi önlemiş oluruz.
_has_nvidia_gpu() {
  # 1) Çalışan sürücü — en güçlü sinyal.
  if command -v nvidia-smi &>/dev/null && nvidia-smi -L &>/dev/null; then
    return 0
  fi
  [[ -e /proc/driver/nvidia/version ]] && return 0
  # 2) Sürücü yüklü değil ama donanım var mı? (ör. nvidia-smi "couldn't
  #    communicate with the NVIDIA driver" derken lspci kartı görüyor.)
  #    Bu durumda paketleri yine kuruyoruz: sürücü sonradan düzeltildiğinde
  #    STT'nin sessizce CPU'da kalmaması için. Asıl tasarruf hedefimiz
  #    NVIDIA donanımı HİÇ olmayan makineler (VPS, Raspberry Pi, çoğu Docker
  #    host'u) — orada bu üç kontrol de başarısız olur.
  if command -v lspci &>/dev/null \
     && lspci 2>/dev/null | grep -Eiq '(VGA|3D|Display).*controller.*NVIDIA'; then
    return 0
  fi
  return 1
}

# voice_gpu.txt kurulmalı mı? GPU var VE VOICE_STT_DEVICE ile GPU açıkça
# kapatılmamış olmalı (VOICE_STT_DEVICE=cpu → CUDA hiç denenmez).
_want_voice_gpu() {
  local env_file="$1"
  _has_nvidia_gpu || return 1
  local _dev
  _dev="$(_read_env_var "VOICE_STT_DEVICE" "$env_file")"
  [[ "$(_lower "$_dev")" == "cpu" ]] && return 1
  return 0
}


_resolve_requirements() {
  local env_file="$BACKEND_DIR/.env"
  local req_dir="$BACKEND_DIR/requirements"

  # core + dev her zaman yüklenir
  printf '%s\n' "$req_dir/core.txt"
  printf '%s\n' "$req_dir/dev.txt"

  # Capability flag'leri mevcut değilse: tümünü yükle
  if ! grep -qE "^(RESTRICT_|DESKTOP_ENABLED|BROWSER_ENABLED|VOICE_ENABLED)" "$env_file" 2>/dev/null; then
    log "$_S_STEP_PKG_ALL" >&2
    for f in "$req_dir"/*.txt; do
      [[ "$(basename "$f")" == "core.txt" ]] && continue
      [[ "$(basename "$f")" == "dev.txt"  ]] && continue
      # RVOICE-XTTS-7: voice_xtts.txt ana venv'in pip-compile/pip-sync
      # akışına hiç girmez — kendi izole venv'ine step_xtts_venv() tarafından
      # doğrudan pip install ile kurulur (bkz. requirements/voice_xtts.txt).
      [[ "$(basename "$f")" == "voice_xtts.txt" ]] && continue
      # AUDIT-023: GPU paketleri yalnızca NVIDIA GPU olan makinelerde.
      # log/stderr: bu fonksiyonun stdout'u mapfile ile yakalanıyor.
      if [[ "$(basename "$f")" == "voice_gpu.txt" ]] && ! _want_voice_gpu "$env_file"; then
        log "$_S_STEP_PKG_GPU_SKIP" >&2
        continue
      fi
      printf '%s\n' "$f"
    done
    return
  fi

  # Seçili yeteneklere göre dosya ekle
  local i
  for (( i=0; i<${#_PKG_CAP_KEYS[@]}; i++ )); do
    local val
    val="$(_read_env_var "${_PKG_ENV_VARS[$i]}" "$env_file")"
    val="$(_lower "$val")"  # küçük harfe çevir
    # Eksik değer için runtime default uygula:
    #   RESTRICT_* → default "false" (kısıtlama yok = etkin)
    #   *_ENABLED  → default "false" (etkinleştirilmedi)
    if [[ -z "$val" ]]; then val="false"; fi
    if [[ "$val" == "${_PKG_ACTIVE_VAL[$i]}" ]]; then
      printf '%s\n' "$req_dir/${_PKG_CAP_KEYS[$i]}.txt"
      # AUDIT-023: voice etkinse GPU eklentisini ayrıca değerlendir.
      if [[ "${_PKG_CAP_KEYS[$i]}" == "voice" ]]; then
        if _want_voice_gpu "$env_file"; then
          printf '%s\n' "$req_dir/voice_gpu.txt"
        else
          log "$_S_STEP_PKG_GPU_SKIP" >&2
        fi
      fi
    fi
  done
}

