//! Menu bar (tray) icon: left-click toggles the voice window, the dropdown
//! menu gives access to settings/reload/quit. This is the only UI most users
//! will ever interact with — the wrapper is meant to sit quietly in the menu
//! bar and keep the `/remote/voice` WebView listening in the background.

use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, Runtime,
};
use tauri_plugin_opener::OpenerExt;

use crate::config;
use crate::window::{apply_server_url, toggle_main_window};

pub fn create_tray<R: Runtime>(app: &AppHandle<R>) -> tauri::Result<()> {
    let toggle_i = MenuItem::with_id(app, "toggle", "Show/Hide Voice", true, None::<&str>)?;
    let reload_i = MenuItem::with_id(app, "reload", "Reload", true, None::<&str>)?;
    let edit_config_i =
        MenuItem::with_id(app, "edit-config", "Edit Settings...", true, None::<&str>)?;
    let quit_i = MenuItem::with_id(app, "quit", "Quit BalGPT Voice", true, None::<&str>)?;

    let menu = Menu::with_items(
        app,
        &[
            &toggle_i,
            &reload_i,
            &edit_config_i,
            &PredefinedMenuItem::separator(app)?,
            &quit_i,
        ],
    )?;

    let icon = app
        .default_window_icon()
        .cloned()
        .expect("bundled tray icon (icons/icon.png) is missing");

    TrayIconBuilder::with_id("main-tray")
        .tooltip("BalGPT Voice")
        .icon(icon)
        .icon_as_template(true)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id.as_ref() {
            "toggle" => {
                let _ = toggle_main_window(app);
            }
            "reload" => {
                let cfg = config::load_or_init(app);
                let _ = apply_server_url(app, &cfg.server_url);
            }
            "edit-config" => {
                if let Ok(path) = config::config_path(app) {
                    let _ = app.opener().reveal_item_in_dir(path);
                }
            }
            "quit" => {
                app.exit(0);
            }
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                let app = tray.app_handle();
                let _ = toggle_main_window(app);
            }
        })
        .build(app)?;

    Ok(())
}
