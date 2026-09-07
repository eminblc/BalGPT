//! BalGPT Voice — macOS menu bar wrapper around the `/remote/voice` web SPA
//! (RVOICE-MAC-1). This crate is *only* the native shell: menu bar icon,
//! global shortcut, autostart-at-login and a background-hidden WebView. All
//! actual voice logic (STT/TTS/WS) lives in the existing FastAPI backend and
//! is served as a normal web page — see `docs/guides/voice-assistant.md`.
//!
//! Built as a Linux-side skeleton per RVOICE-MAC-1: this file has **not**
//! been compiled here (no macOS/Tauri toolchain available on the executor).
//! First real build/signing happens on a Mac — see
//! `docs/guides/voice-menubar.md` (also tracked as RVOICE-MAC-USER-1).

mod config;
mod tray;
mod window;

use tauri::RunEvent;
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_global_shortcut::ShortcutState;

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .macos_launcher(tauri_plugin_autostart::MacosLauncher::LaunchAgent)
                .build(),
        )
        .setup(|app| {
            let cfg = config::load_or_init(app.handle());

            window::create_main_window(app.handle(), &cfg)?;
            tray::create_tray(app.handle())?;

            // Menu-bar-only app: no Dock icon, no Cmd+Tab entry.
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);

            // Global shortcut to show/hide the window without touching the tray.
            // Falls back silently if the configured shortcut string is invalid
            // or already taken by another app — the tray icon always still works.
            let handle = app.handle().clone();
            let shortcut_str = cfg.toggle_shortcut.clone();
            app.handle().plugin(
                tauri_plugin_global_shortcut::Builder::new()
                    .with_shortcuts([shortcut_str.as_str()])
                    .unwrap_or_else(|_| {
                        tauri_plugin_global_shortcut::Builder::new()
                            .with_shortcuts(["CommandOrControl+Shift+V"])
                            .expect("default fallback shortcut must be valid")
                    })
                    .with_handler(move |_app, _shortcut, event| {
                        // Only one global shortcut is ever registered (the
                        // configured toggle_shortcut), so any Pressed event
                        // here unambiguously means "toggle the window".
                        if event.state == ShortcutState::Pressed {
                            let _ = window::toggle_main_window(&handle);
                        }
                    })
                    .build(),
            )?;

            // Launch at login by default (RVOICE-MAC-1: "otomatik başlatma").
            // Best-effort: ignore errors (e.g. sandboxed/unsigned dev builds
            // where the OS refuses to register a login item).
            let _ = app.autolaunch().enable();

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building the BalGPT Voice menu bar app")
        .run(|_app_handle, event| {
            // Keep running in the background when all windows are hidden/closed
            // instead of exiting — quitting only happens via the tray menu.
            //
            // RVOICE-AUDIT-009: `ExitRequested` is ALSO emitted for an explicit
            // `app.exit(0)` (tray "Quit"), with `code: Some(_)`. The previous
            // unconditional `prevent_exit()` swallowed that too, so the tray
            // Quit item could never terminate the app. Only veto the implicit
            // "last window closed" exit (`code: None`).
            if let RunEvent::ExitRequested { api, code, .. } = event {
                if code.is_none() {
                    api.prevent_exit();
                }
            }
        });
}
