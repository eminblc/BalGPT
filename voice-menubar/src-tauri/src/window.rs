//! Creation and show/hide handling for the single "main" WebView window that
//! hosts the `/remote/voice` SPA. The window starts hidden (RVOICE-MAC-1:
//! "arka planda dinleme" — background listening) and is toggled from the
//! tray icon or the global shortcut; closing it (red button) hides it instead
//! of quitting the app, same as any other macOS menu bar utility.

use tauri::{AppHandle, Manager, Runtime, Url, WebviewUrl, WebviewWindowBuilder, WindowEvent};

use crate::config::AppConfig;

pub const MAIN_WINDOW_LABEL: &str = "main";

pub fn create_main_window<R: Runtime>(
    app: &AppHandle<R>,
    cfg: &AppConfig,
) -> tauri::Result<()> {
    // Always start from the bundled local placeholder (`ui/index.html`); if a
    // valid server_url is configured we navigate to it right after creation.
    // This avoids having to special-case the `tauri://` / `https://tauri.localhost`
    // asset scheme difference between platforms when falling back to "no URL
    // configured yet".
    let window = WebviewWindowBuilder::new(app, MAIN_WINDOW_LABEL, WebviewUrl::App("index.html".into()))
        .title("BalGPT Voice")
        .inner_size(420.0, 640.0)
        .visible(false)
        .skip_taskbar(true)
        .build()?;

    // Hide instead of quitting the whole app when the window's close button
    // is clicked. `on_window_event` is a post-build instance method (not a
    // builder step), so it's registered right after `.build()`.
    let window_for_close = window.clone();
    window.on_window_event(move |event| {
        if let WindowEvent::CloseRequested { api, .. } = event {
            api.prevent_close();
            let _ = window_for_close.hide();
        }
    });

    if let Some(url) = parse_server_url(&cfg.server_url) {
        window.navigate(url)?;
    }

    Ok(())
}

/// Re-reads the (possibly just-edited) `server_url` and navigates the main
/// window to it. Used by the tray "Reload" action and can be called again
/// any time the user updates `config.json` without needing to restart the app.
pub fn apply_server_url<R: Runtime>(app: &AppHandle<R>, server_url: &str) -> tauri::Result<()> {
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        if let Some(url) = parse_server_url(server_url) {
            window.navigate(url)?;
        }
    }
    Ok(())
}

pub fn toggle_main_window<R: Runtime>(app: &AppHandle<R>) -> tauri::Result<()> {
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        if window.is_visible().unwrap_or(false) {
            window.hide()?;
        } else {
            window.show()?;
            window.set_focus()?;
        }
    }
    Ok(())
}

fn parse_server_url(server_url: &str) -> Option<Url> {
    let trimmed = server_url.trim();
    if trimmed.is_empty() {
        return None;
    }
    Url::parse(trimmed).ok()
}
