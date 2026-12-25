//! Ringkeeper's desktop app: one window, a tray icon, and the backend it runs.
//!
//! The backend (`ringkeeper desktop`, Python) does the work and serves the web
//! app on 127.0.0.1; this shell starts it, restarts it if it crashes, opens
//! the window with a one-time code, and keeps running in the tray when the
//! window is closed. Quit (tray menu, or `ringkeeper --quit`) stops the
//! backend the same way Ctrl+C does.
//!
//! Arguments: `--hidden` starts in the tray only (used when starting at
//! sign-in); `--quit` asks the running app to quit (the installer uses it).
//! After an update the window opens anyway, saying what it was updated to: the
//! installer restarts the app with the arguments it had, `--hidden` included.
//!
//! Updates: checked at start and every 6 hours while no work runs (unless
//! "Check automatically" is off), and whenever the user asks (Settings > About,
//! or the tray's Check for updates); downloaded and checked against the release
//! signing key, then offered in the window. Each check is reported to the
//! backend, so the window can say how it went. The shell installs an update
//! only when the user asks and nothing runs.

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod backend;
mod logic;

use std::collections::HashSet;
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use tauri::image::Image;
use tauri::ipc::CapabilityBuilder;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::NewWindowResponse;
use tauri::{
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_autostart::ManagerExt as _;
use tauri_plugin_global_shortcut::{GlobalShortcutExt as _, ShortcutState};
use tauri_plugin_notification::NotificationExt as _;
use tauri_plugin_opener::OpenerExt as _;
use tauri_plugin_updater::{Update, UpdaterExt as _};

use backend::{Backend, Launcher, StartError};
use logic::{CheckReport, Crashes, Runtime, Status, UpdateFailure, UPDATE_EVERY, UPDATE_RETRY};

const WINDOW: &str = "main";
const QUICK: &str = "quick";
const TRAY: &str = "tray";
const HIDDEN_ARG: &str = "--hidden";
const QUIT_ARG: &str = "--quit";
const STATUS_EVERY: Duration = Duration::from_secs(3);
/// How often the updater looks at what it knows (in memory): whether the user asked
/// for a check, and whether a restarted backend needs telling about the last one.
const UPDATER_TICK: Duration = Duration::from_secs(1);
/// How long Quit waits for running work to stop before killing the backend.
const QUIT_GRACE: Duration = Duration::from_secs(60);
const TRAY_NOTICE: &str = "Ringkeeper is still running in the tray. Right-click the icon to quit.";

const TRAY_ICON: &[u8] = include_bytes!("../icons/tray.png");
const TRAY_WAITING_ICON: &[u8] = include_bytes!("../icons/tray-waiting.png");
#[cfg(windows)]
const OVERLAY_WAITING_ICON: &[u8] = include_bytes!("../icons/overlay-waiting.png");

enum Command {
    Retry,
    Quit,
}

/// An update, downloaded and its signature checked, waiting to be installed.
struct Downloaded {
    update: Update,
    bytes: Vec<u8>,
}

/// The shell's state, shared between the main thread and the supervisor.
struct Shell {
    data_dir: PathBuf,
    agent: ureq::Agent,
    /// The running backend's address and secret, once it answers.
    runtime: Mutex<Option<Runtime>>,
    /// The secret of the backend the window was last opened for: a restarted
    /// backend has a new one, and the window needs a new code.
    window_secret: Mutex<Option<String>>,
    status: Mutex<Option<Status>>,
    seen: Mutex<HashSet<String>>,
    starting: AtomicBool,
    quitting: AtomicBool,
    commands: Mutex<Sender<Command>>,
    pause_item: Mutex<Option<CheckMenuItem<tauri::Wry>>>,
    downloaded: Mutex<Option<Downloaded>>,
    /// The tray's Check for updates was clicked.
    check_now: AtomicBool,
    /// The last Open link from Slack or Discord the window was opened for.
    opened: Mutex<Option<String>>,
    /// The key the quick request box is on now.
    hotkey: Mutex<Option<String>>,
}

/// Small things the shell remembers between launches (data_dir/shell.json).
#[derive(Default, serde::Serialize, serde::Deserialize)]
struct Remembered {
    #[serde(default)]
    tray_notice_shown: bool,
    /// The last update check that ended, for Settings > About after a restart.
    #[serde(default)]
    last_check: Option<CheckReport>,
}

impl Shell {
    fn remembered(&self) -> Remembered {
        fs::read_to_string(self.data_dir.join("shell.json"))
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or_default()
    }

    fn remember(&self, remembered: &Remembered) {
        if let Ok(text) = serde_json::to_string(remembered) {
            let _ = fs::create_dir_all(&self.data_dir);
            let _ = fs::write(self.data_dir.join("shell.json"), text);
        }
    }

    fn send(&self, command: Command) {
        if let Ok(sender) = self.commands.lock() {
            let _ = sender.send(command);
        }
    }

    fn runtime(&self) -> Option<Runtime> {
        self.runtime.lock().ok().and_then(|r| r.clone())
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let hidden = args.iter().any(|a| a == HIDDEN_ARG);
    let (sender, receiver) = mpsc::channel();

    let app = tauri::Builder::default()
        // First: a second launch hands its arguments to this one and exits.
        .plugin(tauri_plugin_single_instance::init(|app, args, _cwd| {
            if args.iter().any(|a| a == QUIT_ARG) {
                quit(app);
            } else if !args.iter().any(|a| a == HIDDEN_ARG) {
                open_window(app, None);
            }
        }))
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .args([HIDDEN_ARG])
                .app_name("Ringkeeper")
                .build(),
        )
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _keys, event| {
                    if event.state() == ShortcutState::Pressed {
                        open_quick(app);
                    }
                })
                .build(),
        )
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![retry])
        .setup(move |app| {
            if args.iter().any(|a| a == QUIT_ARG) {
                // Nothing was running to ask (or this is it): just leave.
                app.handle().exit(0);
                return Ok(());
            }
            let data_dir = logic::data_dir();
            // Just updated: the window comes back, whatever the installer passed.
            let updated = logic::take_updated(&data_dir);
            let show_now = !hidden || updated.is_some();
            if let Some(version) = &updated {
                backend::log(
                    &data_dir,
                    &format!("updated to {version}: showing the window"),
                );
            }
            let shell = Shell {
                data_dir,
                agent: backend::agent(),
                runtime: Mutex::new(None),
                window_secret: Mutex::new(None),
                status: Mutex::new(None),
                seen: Mutex::new(HashSet::new()),
                starting: AtomicBool::new(true),
                quitting: AtomicBool::new(false),
                commands: Mutex::new(sender),
                pause_item: Mutex::new(None),
                downloaded: Mutex::new(None),
                check_now: AtomicBool::new(false),
                opened: Mutex::new(None),
                hotkey: Mutex::new(None),
            };
            app.manage(shell);
            remove_previous_version(app.handle());
            build_window(app.handle(), show_now)?;
            build_tray(app.handle())?;
            let handle = app.handle().clone();
            app.notification()
                .on_action(move |_| open_window(&handle, Some("/approvals".into())))?;
            let handle = app.handle().clone();
            thread::Builder::new()
                .name("supervisor".into())
                .spawn(move || {
                    let first_page = updated.as_deref().map(logic::updated_page);
                    supervise(&handle, &receiver, show_now, first_page);
                })?;
            if updates_enabled() {
                let handle = app.handle().clone();
                thread::Builder::new()
                    .name("updater".into())
                    .spawn(move || watch_for_updates(&handle))?;
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("couldn't start Ringkeeper's window");

    app.run(|app, event| {
        match event {
            // The window only hides, but keep running even if it's gone: the tray
            // is how to quit, and Quit exits with a code.
            RunEvent::ExitRequested {
                api, code: None, ..
            } => {
                if !app.state::<Shell>().quitting.load(Ordering::SeqCst) {
                    api.prevent_exit();
                }
            }
            RunEvent::Exit => stop_backend_on_exit(app),
            _ => {}
        }
    });
}

/// Cmd+Q on a Mac ends the app without going through Quit. The backend would stay
/// behind, so ask it to stop: it finishes on its own, the shell can't wait here.
fn stop_backend_on_exit(app: &AppHandle) {
    let shell = app.state::<Shell>();
    if shell.quitting.swap(true, Ordering::SeqCst) {
        return;
    }
    let runtime = shell.runtime.lock().ok().and_then(|found| found.clone());
    if let Some(runtime) = runtime {
        let asked = backend::shutdown(&shell.agent, &runtime);
        let said = format!("ended without Quit; asked the backend to stop: {asked}");
        backend::log(&shell.data_dir, &said);
    }
}

#[tauri::command]
fn retry(app: AppHandle) {
    app.state::<Shell>().send(Command::Retry);
}

// --- The window ---

fn build_window(app: &AppHandle, visible: bool) -> tauri::Result<()> {
    let handle = app.clone();
    let opener = app.clone();
    let window =
        WebviewWindowBuilder::new(app, WINDOW, WebviewUrl::App("index.html#starting".into()))
            .title("Ringkeeper")
            .inner_size(1200.0, 820.0)
            .min_inner_size(900.0, 600.0)
            .center()
            .visible(visible)
            // Files dropped on a request go to the page, not to Tauri.
            .disable_drag_drop_handler()
            // Ringkeeper's own pages stay in the window; links elsewhere open in the browser.
            .on_navigation(move |url| {
                let ours = is_ours(&handle, url);
                if !ours {
                    open_outside(&handle, url);
                }
                ours
            })
            .on_new_window(move |url, _features| {
                open_outside(&opener, &url);
                NewWindowResponse::Deny
            })
            .build()?;
    let handle = app.clone();
    window.on_window_event(move |event| {
        if let WindowEvent::CloseRequested { api, .. } = event {
            let shell = handle.state::<Shell>();
            if shell.quitting.load(Ordering::SeqCst) {
                return;
            }
            api.prevent_close();
            if let Some(window) = handle.get_webview_window(WINDOW) {
                let _ = window.hide();
            }
            let mut remembered = shell.remembered();
            if !remembered.tray_notice_shown {
                notify(&handle, "Ringkeeper", TRAY_NOTICE);
                remembered.tray_notice_shown = true;
                shell.remember(&remembered);
            }
        }
    });
    Ok(())
}

fn is_ours(app: &AppHandle, url: &Url) -> bool {
    let local = matches!(url.scheme(), "tauri") || url.host_str() == Some("tauri.localhost");
    let backend = app
        .state::<Shell>()
        .runtime()
        .and_then(|r| Url::parse(&r.url).ok())
        .is_some_and(|b| b.origin() == url.origin());
    local || backend || url.scheme() == "about"
}

fn open_outside(app: &AppHandle, url: &Url) {
    if matches!(url.scheme(), "http" | "https" | "mailto") {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

fn splash_url(state: &str) -> Url {
    let base = if cfg!(windows) {
        "http://tauri.localhost/index.html"
    } else {
        "tauri://localhost/index.html"
    };
    Url::parse(&format!("{base}#{state}")).expect("a valid splash address")
}

fn show(window: &WebviewWindow) {
    let _ = window.show();
    let _ = window.unminimize();
    let _ = window.set_focus();
}

/// Shows the window at Ringkeeper (or at `path` in it). Opens it with a fresh
/// one-time code when the backend is new to the window. Never blocks the caller.
fn open_window(app: &AppHandle, path: Option<String>) {
    let app = app.clone();
    thread::spawn(move || {
        let Some(window) = app.get_webview_window(WINDOW) else {
            return;
        };
        let shell = app.state::<Shell>();
        let Some(runtime) = shell.runtime() else {
            show(&window); // the splash says it's starting, or why it isn't
            return;
        };
        let known = shell.window_secret.lock().ok().and_then(|s| s.clone());
        let on_backend = window
            .url()
            .ok()
            .zip(Url::parse(&runtime.url).ok())
            .is_some_and(|(at, backend)| at.origin() == backend.origin());
        let target = if known.as_deref() == Some(&runtime.secret) && on_backend {
            path.as_ref().map(|p| format!("{}{p}", runtime.url))
        } else {
            match backend::new_code(&shell.agent, &runtime) {
                Ok(code) => {
                    if let Ok(mut secret) = shell.window_secret.lock() {
                        *secret = Some(runtime.secret.clone());
                    }
                    let next = path
                        .as_ref()
                        .map(|p| format!("&next={}", logic::encode(p)))
                        .unwrap_or_default();
                    Some(format!("{}/desktop/start?code={code}{next}", runtime.url))
                }
                Err(_) => None,
            }
        };
        if let Some(url) = target.and_then(|t| Url::parse(&t).ok()) {
            let _ = window.navigate(url);
        }
        show(&window);
    });
}

/// The quick request box: a small window over whatever you're doing, opened by the
/// hotkey. Pressed again, it comes to the front. It closes itself once it's sent.
fn open_quick(app: &AppHandle) {
    let app = app.clone();
    thread::spawn(move || {
        if let Some(window) = app.get_webview_window(QUICK) {
            show(&window);
            return;
        }
        let shell = app.state::<Shell>();
        let Some(runtime) = shell.runtime() else {
            return; // still starting: the key just does nothing yet
        };
        let Ok(code) = backend::new_code(&shell.agent, &runtime) else {
            return;
        };
        let address = format!(
            "{}/desktop/start?code={code}&next={}",
            runtime.url,
            logic::encode("/quick")
        );
        let Ok(url) = Url::parse(&address) else {
            return;
        };
        let handle = app.clone();
        let built = WebviewWindowBuilder::new(&app, QUICK, WebviewUrl::External(url))
            .title("Ringkeeper")
            .inner_size(640.0, 340.0)
            .resizable(false)
            .center()
            .always_on_top(true)
            .skip_taskbar(true)
            .disable_drag_drop_handler()
            .on_navigation(move |url| is_ours(&handle, url))
            .build();
        match built {
            Ok(window) => show(&window),
            Err(error) => backend::log(&shell.data_dir, &format!("no quick box: {error}")),
        }
    });
}

/// Keeps the hotkey as Settings says. A key another app holds is said once, not fatal.
fn sync_hotkey(app: &AppHandle, wanted: Option<&str>) {
    let shell = app.state::<Shell>();
    let Ok(mut current) = shell.hotkey.lock() else {
        return;
    };
    if current.as_deref() == wanted {
        return;
    }
    *current = wanted.map(str::to_string);
    let keys = app.global_shortcut();
    let _ = keys.unregister_all();
    if let Some(wanted) = wanted {
        if let Err(error) = keys.register(wanted) {
            backend::log(&shell.data_dir, &format!("hotkey {wanted}: {error}"));
            notify(app, "Ringkeeper", &logic::hotkey_taken(wanted));
        }
    }
}

/// The app's pages come from the backend, a remote origin to Tauri, so they get
/// no access to the shell by default. They may open the folder picker (the
/// project form's Browse button) and set the window's theme (Settings ›
/// Appearance), nothing else, and only from this backend's own address. The
/// quick box may close itself, nothing else.
fn allow_pages(app: &AppHandle, runtime: &Runtime) {
    let Ok(url) = Url::parse(&runtime.url) else {
        return;
    };
    let capability = CapabilityBuilder::new(format!("pages-{}", url.port().unwrap_or(0)))
        .remote(format!("{}/*", url.origin().ascii_serialization()))
        .local(false)
        .window(WINDOW)
        .permission("dialog:allow-open")
        .permission("core:window:allow-set-theme");
    let quick = CapabilityBuilder::new(format!("quick-{}", url.port().unwrap_or(0)))
        .remote(format!("{}/*", url.origin().ascii_serialization()))
        .local(false)
        .window(QUICK)
        .permission("core:window:allow-close");
    for capability in [capability, quick] {
        if let Err(error) = app.add_capability(capability) {
            let shell = app.state::<Shell>();
            backend::log(&shell.data_dir, &format!("pages get no access: {error}"));
        }
    }
}

fn show_splash(app: &AppHandle, state: &str) {
    if let Some(window) = app.get_webview_window(WINDOW) {
        let _ = window.navigate(splash_url(state));
    }
    if let Ok(mut secret) = app.state::<Shell>().window_secret.lock() {
        *secret = None;
    }
}

fn notify(app: &AppHandle, title: &str, body: &str) {
    let _ = app.notification().builder().title(title).body(body).show();
}

// --- The tray ---

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "Open Ringkeeper", true, None::<&str>)?;
    let pause = CheckMenuItem::with_id(
        app,
        "pause",
        "Pause all routines",
        false,
        false,
        None::<&str>,
    )?;
    let check = MenuItem::with_id(
        app,
        "check",
        "Check for updates…",
        updates_enabled(),
        None::<&str>,
    )?;
    let quit_item = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
    let menu = Menu::with_items(
        app,
        &[
            &open,
            &pause,
            &check,
            &PredefinedMenuItem::separator(app)?,
            &quit_item,
        ],
    )?;
    if let Ok(mut item) = app.state::<Shell>().pause_item.lock() {
        *item = Some(pause);
    }
    TrayIconBuilder::with_id(TRAY)
        .icon(Image::from_bytes(TRAY_ICON)?)
        .tooltip("Ringkeeper: starting…")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(|app, event| match event.id().as_ref() {
            "open" => open_window(app, None),
            "pause" => toggle_pause(app),
            "check" => check_for_updates(app),
            "quit" => quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                open_window(tray.app_handle(), None);
            }
        })
        .build(app)?;
    Ok(())
}

/// Checks now, and shows the result in Settings > About.
fn check_for_updates(app: &AppHandle) {
    app.state::<Shell>().check_now.store(true, Ordering::SeqCst);
    open_window(app, Some("/settings#about".into()));
}

fn toggle_pause(app: &AppHandle) {
    let app = app.clone();
    thread::spawn(move || {
        let shell = app.state::<Shell>();
        let wanted = shell
            .pause_item
            .lock()
            .ok()
            .and_then(|item| item.as_ref().and_then(|i| i.is_checked().ok()))
            .unwrap_or(false);
        if let Some(runtime) = shell.runtime() {
            if backend::set_routines_paused(&shell.agent, &runtime, wanted).is_err() {
                notify(
                    &app,
                    "Ringkeeper",
                    "Couldn't change that. Try again in a moment.",
                );
            }
            refresh_status(&app, &runtime);
        }
    });
}

fn quit(app: &AppHandle) {
    let shell = app.state::<Shell>();
    if shell.quitting.swap(true, Ordering::SeqCst) {
        return;
    }
    if let Some(tray) = app.tray_by_id(TRAY) {
        let _ = tray.set_tooltip(Some("Ringkeeper: stopping…"));
    }
    if let Some(window) = app.get_webview_window(WINDOW) {
        if window.is_visible().unwrap_or(false) {
            let _ = window.navigate(splash_url("stopping"));
        }
    }
    shell.send(Command::Quit);
}

/// Applies the backend's status to the tray, the taskbar and sign-in start.
fn apply_status(app: &AppHandle, status: &Status) {
    let shell = app.state::<Shell>();
    let waiting = !status.waiting.is_empty();
    if let Some(tray) = app.tray_by_id(TRAY) {
        let icon = if waiting {
            TRAY_WAITING_ICON
        } else {
            TRAY_ICON
        };
        if let Ok(image) = Image::from_bytes(icon) {
            let _ = tray.set_icon(Some(image));
        }
        let _ = tray.set_tooltip(Some(logic::tooltip(Some(status), false)));
    }
    // Something waiting for you: a mark on the taskbar button (Windows), or the
    // count on the Dock icon (macOS).
    #[cfg(windows)]
    if let Some(window) = app.get_webview_window(WINDOW) {
        let overlay = waiting
            .then(|| Image::from_bytes(OVERLAY_WAITING_ICON).ok())
            .flatten();
        let _ = window.set_overlay_icon(overlay);
    }
    #[cfg(target_os = "macos")]
    if let Some(window) = app.get_webview_window(WINDOW) {
        let _ = window.set_badge_label(waiting.then(|| status.waiting.len().to_string()));
    }
    if let Ok(item) = shell.pause_item.lock() {
        if let Some(item) = item.as_ref() {
            let _ = item.set_checked(status.routines_paused);
        }
    }
    let notices = shell
        .seen
        .lock()
        .map(|mut seen| logic::notices(&mut seen, &status.waiting))
        .unwrap_or_default();
    for notice in notices {
        notify(app, &notice.title, &notice.body);
    }
    sync_start_at_login(app, status.start_at_login);
    sync_hotkey(app, status.hotkey.as_deref());
    let handled = shell.opened.lock().ok().and_then(|o| o.clone());
    if let Some(path) = logic::asked_to_open(status, handled.as_deref()) {
        if let Ok(mut opened) = shell.opened.lock() {
            *opened = status.open.as_ref().map(|o| o.id.clone());
        }
        open_window(app, Some(path));
    }
}

fn sync_start_at_login(app: &AppHandle, wanted: bool) {
    // A dev build would register target/debug/ringkeeper.exe: only when asked.
    if cfg!(debug_assertions) && std::env::var_os("RINGKEEPER_SHELL_AUTOSTART").is_none() {
        return;
    }
    let autostart = app.autolaunch();
    if autostart.is_enabled().ok() != Some(wanted) {
        let _ = if wanted {
            autostart.enable()
        } else {
            autostart.disable()
        };
    }
}

fn refresh_status(app: &AppHandle, runtime: &Runtime) {
    let shell = app.state::<Shell>();
    if let Ok(status) = backend::status(&shell.agent, runtime) {
        apply_status(app, &status);
        if let Ok(mut current) = shell.status.lock() {
            *current = Some(status);
        }
    }
}

fn set_starting(app: &AppHandle, starting: bool) {
    app.state::<Shell>()
        .starting
        .store(starting, Ordering::SeqCst);
    if starting {
        if let Some(tray) = app.tray_by_id(TRAY) {
            let _ = tray.set_tooltip(Some(logic::tooltip(None, true)));
        }
    }
}

// --- The supervisor: keeps one backend running until Quit ---

fn supervise(
    app: &AppHandle,
    commands: &Receiver<Command>,
    show_when_ready: bool,
    first_page: Option<String>,
) {
    let shell = app.state::<Shell>();
    let launcher = match Launcher::find(app.path().resource_dir().ok().as_deref(), &shell.data_dir)
    {
        Ok(mut launcher) => {
            let version = app.package_info().version.to_string();
            launcher.env.push((backend::APP_VERSION.into(), version));
            launcher
        }
        Err(error) => {
            backend::log(&shell.data_dir, &error);
            show_splash(app, "failed");
            wait_for_quit(app, commands);
            return;
        }
    };
    let mut crashes = Crashes::default();
    let mut first = true;
    'running: loop {
        set_starting(app, true);
        let quitting = || shell.quitting.load(Ordering::SeqCst);
        let started = Backend::start(&launcher, &shell.agent, &quitting);
        let mut current = match started {
            Ok(current) => {
                let how = if current.child.is_some() {
                    "started"
                } else {
                    "found"
                };
                let pid = current.runtime.pid;
                backend::log(&shell.data_dir, &format!("{how} the backend (pid {pid})"));
                current
            }
            Err(_) if quitting() => break,
            Err(error) => {
                backend::log(
                    &shell.data_dir,
                    &format!("couldn't start the backend: {error}"),
                );
                // One that ran out of time isn't tried again by itself: it would be as slow.
                let (delay, gave_up) = match error {
                    StartError::Failed(_) => (crashes.failed_start(), "failed"),
                    StartError::TooSlow => (None, "slow"),
                };
                if !wait_to_restart(app, commands, &mut crashes, delay, gave_up) {
                    break;
                }
                continue;
            }
        };
        crashes.started();
        if let Ok(mut runtime) = shell.runtime.lock() {
            *runtime = Some(current.runtime.clone());
        }
        allow_pages(app, &current.runtime);
        set_starting(app, false);
        refresh_status(app, &current.runtime);
        let visible = app
            .get_webview_window(WINDOW)
            .is_some_and(|w| w.is_visible().unwrap_or(false));
        if (first && show_when_ready) || visible {
            open_window(app, if first { first_page.clone() } else { None });
        }
        first = false;

        // Watch it until it stops or the user quits.
        let mut last_status = Instant::now();
        let mut strikes = 0;
        loop {
            match commands.recv_timeout(Duration::from_secs(1)) {
                Ok(Command::Quit) => {
                    backend::log(&shell.data_dir, "quitting");
                    current.stop(&shell.agent, &shell.data_dir, QUIT_GRACE);
                    app.exit(0);
                    return;
                }
                Ok(Command::Retry) | Err(RecvTimeoutError::Timeout) if ready_to_install(app) => {
                    current.stop(&shell.agent, &shell.data_dir, QUIT_GRACE);
                    install_update(app);
                    // Still here: it didn't install. Start the backend again, as it was.
                    if let Ok(mut runtime) = shell.runtime.lock() {
                        *runtime = None;
                    }
                    continue 'running;
                }
                Ok(Command::Retry) | Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return,
            }
            strikes = if current.alive(&shell.agent) {
                0
            } else {
                strikes + 1
            };
            // An attached backend gets three tries to answer; our own child is
            // simply gone once it has exited.
            if strikes >= if current.child.is_some() { 1 } else { 3 } {
                break;
            }
            if last_status.elapsed() >= STATUS_EVERY {
                refresh_status(app, &current.runtime);
                last_status = Instant::now();
            }
        }

        // It stopped without being asked to.
        backend::log(&shell.data_dir, "the backend stopped unexpectedly");
        if let Ok(mut runtime) = shell.runtime.lock() {
            *runtime = None;
        }
        if app
            .get_webview_window(WINDOW)
            .is_some_and(|w| w.is_visible().unwrap_or(false))
        {
            show_splash(app, "restarting");
        }
        let delay = crashes.record(Instant::now());
        if !wait_to_restart(app, commands, &mut crashes, delay, "failed") {
            break;
        }
    }
    app.exit(0);
}

/// Waits before the next start. With no delay it has given up: the window says so (the splash's
/// `gave_up` state), and it waits until the user asks to try again. False when the user quit
/// meanwhile.
fn wait_to_restart(
    app: &AppHandle,
    commands: &Receiver<Command>,
    crashes: &mut Crashes,
    delay: Option<Duration>,
    gave_up: &str,
) -> bool {
    let shell = app.state::<Shell>();
    if shell.quitting.load(Ordering::SeqCst) {
        return false;
    }
    match delay {
        Some(delay) => match commands.recv_timeout(delay) {
            Ok(Command::Quit) | Err(RecvTimeoutError::Disconnected) => false,
            Ok(Command::Retry) | Err(RecvTimeoutError::Timeout) => true,
        },
        None => {
            show_splash(app, gave_up);
            if let Some(tray) = app.tray_by_id(TRAY) {
                let _ = tray.set_tooltip(Some("Ringkeeper: not running"));
            }
            notify(
                app,
                "Ringkeeper couldn't start",
                "Open Ringkeeper to try again.",
            );
            match commands.recv() {
                Ok(Command::Retry) => {
                    crashes.clear();
                    if let Some(window) = app.get_webview_window(WINDOW) {
                        let _ = window.navigate(splash_url("starting"));
                    }
                    true
                }
                Ok(Command::Quit) | Err(_) => false,
            }
        }
    }
}

fn wait_for_quit(app: &AppHandle, commands: &Receiver<Command>) {
    while let Ok(command) = commands.recv() {
        if matches!(command, Command::Quit) {
            break;
        }
    }
    app.exit(0);
}

// --- Updates ---

/// After an update the installer leaves the old version's files in
/// `previous-version` (so a failed install could have put them back). Removing
/// them takes a while, so the new version does it in the background.
fn remove_previous_version(app: &AppHandle) {
    let Ok(previous) = app
        .path()
        .resource_dir()
        .map(|d| d.join("previous-version"))
    else {
        return;
    };
    if previous.is_dir() {
        let data_dir = app.state::<Shell>().data_dir.clone();
        thread::spawn(move || {
            if let Err(error) = fs::remove_dir_all(&previous) {
                backend::log(
                    &data_dir,
                    &format!("couldn't remove the previous version: {error}"),
                );
            }
        });
    }
}

/// The installed app updates itself; a development build only when asked.
fn updates_enabled() -> bool {
    !cfg!(debug_assertions) || std::env::var_os("RINGKEEPER_SHELL_UPDATES").is_some()
}

/// Checks at start and every 6 hours while nothing runs (unless the user turned
/// that off), and when the user asks; downloads what it finds, and tells the
/// backend (again, after a restart) so the window offers it and says how the
/// last check went.
fn watch_for_updates(app: &AppHandle) {
    let shell = app.state::<Shell>();
    let mut next_check = Instant::now();
    let mut told: Option<String> = None; // the backend (by its secret) that knows the download
    let mut told_check: Option<String> = None; // ... and the last check
    let mut handled: Option<String> = None; // the window's last request
    while !shell.quitting.load(Ordering::SeqCst) {
        if let Some(runtime) = shell.runtime() {
            let status = shell.status.lock().ok().and_then(|s| s.clone());
            let request = logic::asked_in_window(status.as_ref(), handled.as_deref());
            let from_tray = shell.check_now.swap(false, Ordering::SeqCst);
            let asked = request.is_some() || from_tray;
            if logic::check_for_update_now(status.as_ref(), asked, Instant::now(), next_check) {
                if request.is_some() {
                    handled.clone_from(&request);
                }
                let report = check(app, &runtime, request);
                let wait = if report.state == "failed" {
                    UPDATE_RETRY
                } else {
                    UPDATE_EVERY
                };
                next_check = Instant::now() + wait;
                let mut remembered = shell.remembered();
                remembered.last_check = Some(report);
                shell.remember(&remembered);
                told_check = Some(runtime.secret.clone());
            }
            if told_check.as_deref() != Some(runtime.secret.as_str()) {
                let last = shell.remembered().last_check;
                if last.is_none_or(|l| backend::report_check(&shell.agent, &runtime, &l).is_ok()) {
                    told_check = Some(runtime.secret.clone());
                }
            }
            let offer = shell.downloaded.lock().ok().and_then(|d| {
                d.as_ref()
                    .map(|d| (d.update.version.clone(), d.update.body.clone()))
            });
            if let Some((version, notes)) = offer {
                if told.as_deref() != Some(runtime.secret.as_str()) {
                    let notes = notes.unwrap_or_default();
                    if backend::offer_update(&shell.agent, &runtime, &version, &notes).is_ok() {
                        told = Some(runtime.secret.clone());
                    }
                }
            }
        }
        thread::sleep(UPDATER_TICK);
    }
}

/// One check: tells the backend it started (and that it's downloading, if it
/// found something), then how it ended. Returns the ending, to remember.
fn check(app: &AppHandle, runtime: &Runtime, request: Option<String>) -> CheckReport {
    let shell = app.state::<Shell>();
    let say = |report: &CheckReport| {
        let _ = backend::report_check(&shell.agent, runtime, report);
    };
    say(&CheckReport {
        request,
        ..CheckReport::new("checking")
    });
    let found = check_and_download(app, |version| {
        say(&CheckReport {
            version: Some(version.into()),
            ..CheckReport::new("downloading")
        });
    });
    let mut ended = match found {
        Ok(Some((version, notes))) => {
            // Offered before "ready" is said, so the window has the notes to show.
            let _ = backend::offer_update(&shell.agent, runtime, &version, &notes);
            CheckReport {
                version: Some(version),
                ..CheckReport::new("ready")
            }
        }
        Ok(None) => CheckReport::new("current"),
        Err(failure) => {
            backend::log(
                &shell.data_dir,
                &format!("update check failed: {failure:?}"),
            );
            CheckReport {
                error: Some(logic::failure_words(&failure)),
                ..CheckReport::new("failed")
            }
        }
    };
    ended.at = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .map(|d| d.as_secs_f64());
    say(&ended);
    ended
}

/// The newer version and its notes, if there is one: downloaded now (its
/// signature checked by the updater), or before.
fn check_and_download(
    app: &AppHandle,
    downloading: impl Fn(&str),
) -> Result<Option<(String, String)>, UpdateFailure> {
    let shell = app.state::<Shell>();
    let updater = app.updater().map_err(|e| failure(&e))?;
    let found = tauri::async_runtime::block_on(updater.check()).map_err(|e| failure(&e))?;
    let Some(update) = found else {
        return Ok(None);
    };
    let notes = update.body.clone().unwrap_or_default();
    let have = shell
        .downloaded
        .lock()
        .ok()
        .and_then(|d| d.as_ref().map(|d| d.update.version.clone()));
    if have.as_deref() == Some(update.version.as_str()) {
        return Ok(Some((update.version, notes)));
    }
    backend::log(
        &shell.data_dir,
        &format!("downloading the update to {}", update.version),
    );
    downloading(&update.version);
    let bytes = tauri::async_runtime::block_on(update.download(|_, _| {}, || {}))
        .map_err(|e| failure(&e))?;
    backend::log(&shell.data_dir, "update downloaded");
    let version = update.version.clone();
    if let Ok(mut downloaded) = shell.downloaded.lock() {
        *downloaded = Some(Downloaded { update, bytes });
    }
    Ok(Some((version, notes)))
}

/// The updater's error, sorted by what the user can do about it.
fn failure(error: &tauri_plugin_updater::Error) -> UpdateFailure {
    use tauri_plugin_updater::Error as E;
    match error {
        E::Reqwest(_) | E::Network(_) => UpdateFailure::Offline,
        E::Minisign(_) | E::Base64(_) | E::SignatureUtf8(_) | E::SignedVersionMismatch { .. } => {
            UpdateFailure::Signature
        }
        E::ReleaseNotFound | E::Serialization(_) | E::TargetNotFound(_) | E::TargetsNotFound(_) => {
            UpdateFailure::Unreadable
        }
        other => UpdateFailure::Other(other.to_string()),
    }
}

fn ready_to_install(app: &AppHandle) -> bool {
    let shell = app.state::<Shell>();
    let downloaded = shell.downloaded.lock().is_ok_and(|d| d.is_some());
    let status = shell.status.lock().ok().and_then(|s| s.clone());
    status.is_some_and(|s| logic::install_update_now(&s, downloaded))
}

/// Runs the downloaded installer (the backend is already stopped). On Windows
/// it closes the app and starts the new version when done; returns only if it
/// couldn't start, leaving this version as it was.
fn install_update(app: &AppHandle) {
    let shell = app.state::<Shell>();
    if let Some(window) = app.get_webview_window(WINDOW) {
        if window.is_visible().unwrap_or(false) {
            let _ = window.navigate(splash_url("updating"));
        }
    }
    let result = match shell.downloaded.lock() {
        Ok(downloaded) => match downloaded.as_ref() {
            Some(d) => {
                backend::log(&shell.data_dir, &format!("installing {}", d.update.version));
                // The next start reads it: show the window, and say what's new.
                let note = shell.data_dir.join(logic::UPDATED_NOTE);
                let _ = fs::write(&note, d.update.version.as_bytes());
                d.update.install(&d.bytes).map_err(|e| {
                    let _ = fs::remove_file(&note);
                    e.to_string()
                })
            }
            None => Err("nothing downloaded".into()),
        },
        Err(_) => Err("busy".into()),
    };
    match result {
        Ok(()) => app.restart(), // macOS; Windows has already exited
        Err(error) => {
            backend::log(
                &shell.data_dir,
                &format!("couldn't install the update: {error}"),
            );
            notify(
                app,
                "Ringkeeper couldn't update",
                "It keeps running this version. It will offer the update again.",
            );
        }
    }
}
