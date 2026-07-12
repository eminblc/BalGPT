//! Loads the small local config file (`config.json`) that tells the wrapper
//! which BalGPT server to point the WebView at. There is no fixed production
//! domain for this project (ngrok / Cloudflare tunnel / a fixed domain are all
//! valid setups — see `scripts/backend/.env.example`), so the URL cannot be
//! baked into `tauri.conf.json`. Instead it is read from a small JSON file in
//! the app's config directory and can be edited via the tray menu
//! ("Edit Settings...").

use serde::{Deserialize, Serialize};
use std::fs;
use std::path::PathBuf;
use tauri::{AppHandle, Manager, Runtime};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppConfig {
    /// Full URL of the `/remote/voice` page on the BalGPT server, e.g.
    /// "https://your-tunnel-domain.example.com/remote/voice".
    /// Empty string means "not configured yet".
    #[serde(default)]
    pub server_url: String,

    /// Global shortcut used to show/hide the window. Uses the syntax from
    /// `tauri-plugin-global-shortcut` (e.g. "CommandOrControl+Shift+V").
    #[serde(default = "default_shortcut")]
    pub toggle_shortcut: String,
}

fn default_shortcut() -> String {
    "CommandOrControl+Shift+V".to_string()
}

impl Default for AppConfig {
    fn default() -> Self {
        Self {
            server_url: String::new(),
            toggle_shortcut: default_shortcut(),
        }
    }
}

pub fn config_path<R: Runtime>(app: &AppHandle<R>) -> tauri::Result<PathBuf> {
    let dir = app.path().app_config_dir()?;
    Ok(dir.join("config.json"))
}

/// Reads `config.json`, creating it with commented-out defaults on first run.
/// Never fails hard: a missing/unparsable file just falls back to
/// `AppConfig::default()` (empty `server_url`), which makes the app show the
/// local "not configured" placeholder page instead of crashing.
pub fn load_or_init<R: Runtime>(app: &AppHandle<R>) -> AppConfig {
    let path = match config_path(app) {
        Ok(p) => p,
        Err(_) => return AppConfig::default(),
    };

    if let Ok(raw) = fs::read_to_string(&path) {
        if let Ok(cfg) = serde_json::from_str::<AppConfig>(&raw) {
            return cfg;
        }
        // Malformed file: fall through and leave it untouched for the user
        // to fix (do not overwrite something they were mid-edit on).
        return AppConfig::default();
    }

    let default_cfg = AppConfig::default();
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if let Ok(json) = serde_json::to_string_pretty(&default_cfg) {
        let _ = fs::write(&path, json);
    }
    default_cfg
}
