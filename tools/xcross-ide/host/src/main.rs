#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::ffi::c_void;
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use tao::{
    dpi::{LogicalPosition, LogicalSize},
    event::{Event, StartCause, WindowEvent},
    event_loop::{ControlFlow, EventLoopBuilder},
    platform::windows::WindowExtWindows,
    window::{Fullscreen, Icon, ResizeDirection, Window, WindowBuilder},
};
use wry::{http::Request, WebContext, WebViewBuilder};

#[cfg(windows)]
use windows::Win32::{
    Foundation::{HWND, LPARAM, LRESULT, RECT, WPARAM},
    Graphics::Dwm::{
        DwmExtendFrameIntoClientArea, DwmSetWindowAttribute, DWMWCP_DONOTROUND, DWMWCP_ROUND,
        DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_WINDOW_CORNER_PREFERENCE,
    },
    UI::{
        Controls::MARGINS,
        WindowsAndMessaging::{
            CallWindowProcW, GetClientRect, GetPropW, GetWindowLongPtrW, GetWindowRect, RemovePropW,
            SetPropW, SetWindowLongPtrW, DefWindowProcW, GWLP_WNDPROC, WM_NCDESTROY, WM_SIZING,
            WMSZ_BOTTOM, WMSZ_BOTTOMLEFT, WMSZ_BOTTOMRIGHT, WMSZ_LEFT, WMSZ_RIGHT, WMSZ_TOP,
            WMSZ_TOPLEFT, WMSZ_TOPRIGHT, WNDPROC,
        },
    },
};

#[derive(Debug)]
enum UserEvent {
    Minimize,
    Maximize,
    ToggleFullscreen,
    DragWindow,
    ResizeWindow(ResizeDirection),
    CloseWindow,
    SetTitle(String),
    SetTheme(bool),
    OpenDevTools,
    Reload,
    SetZoom(f64),
    SetAlwaysOnTop(bool),
    SetInnerSize(f64, f64),
    SetAspect(f64),
    FocusWindow,
}

struct LaunchConfig {
    url: String,
    title: String,
    data_dir: Option<PathBuf>,
    icon_path: Option<PathBuf>,
    state_file: Option<PathBuf>,
    width: f64,
    height: f64,
    min_width: f64,
    min_height: f64,
    always_on_top: bool,
    aspect_ratio: Option<f64>,
    chrome_height: f64,
    position: Option<(f64, f64)>,
}

fn parse_args() -> LaunchConfig {
    let mut cfg = LaunchConfig {
        url: "http://127.0.0.1:18765".to_string(),
        title: "XCodeCross IDE".to_string(),
        data_dir: None,
        icon_path: None,
        state_file: None,
        width: 1560.0,
        height: 950.0,
        min_width: 960.0,
        min_height: 620.0,
        always_on_top: false,
        aspect_ratio: None,
        chrome_height: 0.0,
        position: None,
    };

    let mut it = std::env::args().skip(1);
    while let Some(arg) = it.next() {
        match arg.as_str() {
            "--url" => {
                if let Some(v) = it.next() {
                    cfg.url = v;
                }
            }
            "--title" => {
                if let Some(v) = it.next() {
                    cfg.title = v;
                }
            }
            "--data-dir" => {
                if let Some(v) = it.next() {
                    cfg.data_dir = Some(PathBuf::from(v));
                }
            }
            "--icon" => {
                if let Some(v) = it.next() {
                    cfg.icon_path = Some(PathBuf::from(v));
                }
            }
            "--state-file" => {
                if let Some(v) = it.next() {
                    cfg.state_file = Some(PathBuf::from(v));
                }
            }
            "--min-width" => {
                if let Some(v) = it.next().and_then(|s| s.parse::<f64>().ok()) {
                    cfg.min_width = v.clamp(180.0, 3840.0);
                }
            }
            "--min-height" => {
                if let Some(v) = it.next().and_then(|s| s.parse::<f64>().ok()) {
                    cfg.min_height = v.clamp(240.0, 2160.0);
                }
            }
            "--always-on-top" => {
                cfg.always_on_top = true;
            }
            "--aspect" => {
                if let Some(v) = it.next().and_then(|s| s.parse::<f64>().ok()) {
                    if v > 0.1 && v < 10.0 {
                        cfg.aspect_ratio = Some(v);
                    }
                }
            }
            "--chrome-height" => {
                if let Some(v) = it.next().and_then(|s| s.parse::<f64>().ok()) {
                    cfg.chrome_height = v.clamp(0.0, 200.0);
                }
            }
            "--position" => {
                if let Some(v) = it.next() {
                    let parts: Vec<&str> = v.split(',').collect();
                    if parts.len() == 2 {
                        if let (Ok(x), Ok(y)) = (parts[0].trim().parse::<f64>(), parts[1].trim().parse::<f64>()) {
                            cfg.position = Some((x, y));
                        }
                    }
                }
            }
            "--width" => {
                if let Some(v) = it.next().and_then(|s| s.parse::<f64>().ok()) {
                    cfg.width = v.clamp(180.0, 3840.0);
                }
            }
            "--height" => {
                if let Some(v) = it.next().and_then(|s| s.parse::<f64>().ok()) {
                    cfg.height = v.clamp(240.0, 2160.0);
                }
            }
            _ => {}
        }
    }

    cfg.width = cfg.width.max(cfg.min_width);
    cfg.height = cfg.height.max(cfg.min_height);

    if cfg.icon_path.is_none() {
        if let Ok(exe) = std::env::current_exe() {
            for rel in [
                "../assets/xcross-ide.ico",
                "../../assets/xcross-ide.ico",
                "../../../assets/xcross-ide.ico",
                "assets/xcross-ide.ico",
            ] {
                if let Some(parent) = exe.parent() {
                    let cand = parent.join(rel);
                    if cand.exists() {
                        cfg.icon_path = Some(cand);
                        break;
                    }
                }
            }
        }
    }

    cfg
}

fn load_ico(path: &Path) -> Option<Icon> {
    let file = File::open(path).ok()?;
    let dir = ico::IconDir::read(file).ok()?;
    let entry = dir
        .entries()
        .iter()
        .max_by_key(|e| (e.width() as u32) * (e.height() as u32))?;
    let img = entry.decode().ok()?;
    let rgba = img.rgba_data().to_vec();
    Icon::from_rgba(rgba, img.width(), img.height()).ok()
}

#[cfg(windows)]
fn apply_dwm_chrome(window: &Window, dark: bool, rounded: bool) {
    let hwnd = HWND(window.hwnd() as *mut c_void);
    unsafe {
        let dark_val: i32 = if dark { 1 } else { 0 };
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            (&dark_val as *const i32).cast(),
            std::mem::size_of::<i32>() as u32,
        );

        let pref = if rounded {
            DWMWCP_ROUND.0
        } else {
            DWMWCP_DONOTROUND.0
        };
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_WINDOW_CORNER_PREFERENCE,
            (&pref as *const i32).cast(),
            std::mem::size_of::<i32>() as u32,
        );

        // Extend 1px DWM frame margin so the frameless window retains authentic Windows 11 drop shadow
        let margins = MARGINS {
            cxLeftWidth: 1,
            cxRightWidth: 1,
            cyTopHeight: 1,
            cyBottomHeight: 1,
        };
        let _ = DwmExtendFrameIntoClientArea(hwnd, &margins);
    }
}

fn center_on_primary_monitor(window: &Window, width: f64, height: f64) {
    if let Some(mon) = window.primary_monitor().or_else(|| window.current_monitor()) {
        let scale = mon.scale_factor();
        let mon_size = mon.size().to_logical::<f64>(scale);
        let mon_pos = mon.position().to_logical::<f64>(scale);
        let x = mon_pos.x + ((mon_size.width - width) * 0.5).max(0.0);
        let y = mon_pos.y + ((mon_size.height - height) * 0.5).max(0.0);
        window.set_outer_position(LogicalPosition::new(x, y));
    }
}

fn write_host_state(path: &Path, hwnd: isize) {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let body = format!("{{\"pid\":{},\"hwnd\":{}}}", std::process::id(), hwnd);
    let _ = fs::write(path, body);
}

#[cfg(windows)]
struct AspectState {
    old_proc: WNDPROC,
    chrome_h_px: f64,
    aspect: f64,
}

#[cfg(windows)]
fn aspect_prop_name() -> Vec<u16> {
    "XcSimAspectState\0".encode_utf16().collect()
}

#[cfg(windows)]
unsafe extern "system" fn aspect_wnd_proc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let name = aspect_prop_name();
    let hprop = GetPropW(hwnd, windows::core::PCWSTR(name.as_ptr()));
    if msg == WM_NCDESTROY {
        if !hprop.0.is_null() {
            let boxed = Box::from_raw(hprop.0 as *mut AspectState);
            let old = boxed.old_proc;
            let addr = old.map(|f| f as *const () as usize as isize).unwrap_or(0);
            let _ = SetWindowLongPtrW(hwnd, GWLP_WNDPROC, addr);
            let _ = RemovePropW(hwnd, windows::core::PCWSTR(name.as_ptr()));
            drop(boxed);
            return CallWindowProcW(old, hwnd, msg, wparam, lparam);
        }
        return DefWindowProcW(hwnd, msg, wparam, lparam);
    }

    if msg == WM_SIZING && !hprop.0.is_null() {
        let st = &*(hprop.0 as *const AspectState);
        if st.aspect > 0.01 {
            let rect = &mut *(lparam.0 as *mut RECT);
            let mut wr = RECT::default();
            let mut cr = RECT::default();
            let _ = GetWindowRect(hwnd, &mut wr);
            let _ = GetClientRect(hwnd, &mut cr);
            let nc_w = ((wr.right - wr.left) - (cr.right - cr.left)) as f64;
            let nc_h = ((wr.bottom - wr.top) - (cr.bottom - cr.top)) as f64;
            let orig_cw = (rect.right - rect.left) as f64 - nc_w;
            let orig_ch = (rect.bottom - rect.top) as f64 - nc_h;
            let chrome = st.chrome_h_px;
            let min_cw = 180.0_f64.max(st.aspect * 140.0);
            let w_cand_cw = orig_cw.max(min_cw);
            let w_cand_ch = chrome + w_cand_cw / st.aspect;
            let h_cand_ch = orig_ch.max(chrome + min_cw / st.aspect);
            let h_cand_cw = ((h_cand_ch - chrome) * st.aspect).max(min_cw);
            let h_cand_ch_adj = chrome + h_cand_cw / st.aspect;

            let dir = wparam.0 as u32;
            let (new_cw, new_ch) = match dir {
                WMSZ_LEFT | WMSZ_RIGHT => (w_cand_cw, w_cand_ch),
                WMSZ_TOP | WMSZ_BOTTOM => (h_cand_cw, h_cand_ch_adj),
                WMSZ_TOPLEFT | WMSZ_TOPRIGHT | WMSZ_BOTTOMLEFT | WMSZ_BOTTOMRIGHT => {
                    let rel_w = (w_cand_cw - orig_cw).abs() / orig_cw.max(1.0);
                    let rel_h = (h_cand_ch - orig_ch).abs() / orig_ch.max(1.0);
                    if rel_h > rel_w {
                        (h_cand_cw, h_cand_ch_adj)
                    } else {
                        (w_cand_cw, w_cand_ch)
                    }
                }
                _ => (orig_cw, orig_ch),
            };

            let outer_w = (new_cw + nc_w).round() as i32;
            let outer_h = (new_ch + nc_h).round() as i32;
            match dir {
                WMSZ_LEFT | WMSZ_TOPLEFT | WMSZ_BOTTOMLEFT => {
                    rect.left = rect.right - outer_w;
                }
                WMSZ_TOP | WMSZ_BOTTOM => {
                    let cx = (rect.left + rect.right) / 2;
                    rect.left = cx - outer_w / 2;
                    rect.right = rect.left + outer_w;
                }
                _ => {
                    rect.right = rect.left + outer_w;
                }
            }
            match dir {
                WMSZ_TOP | WMSZ_TOPLEFT | WMSZ_TOPRIGHT => {
                    rect.top = rect.bottom - outer_h;
                }
                WMSZ_LEFT | WMSZ_RIGHT => {
                    let cy = (rect.top + rect.bottom) / 2;
                    rect.top = cy - outer_h / 2;
                    rect.bottom = rect.top + outer_h;
                }
                _ => {
                    rect.bottom = rect.top + outer_h;
                }
            }
            return LRESULT(1);
        }
    }

    if !hprop.0.is_null() {
        let old = (*(hprop.0 as *const AspectState)).old_proc;
        return CallWindowProcW(old, hwnd, msg, wparam, lparam);
    }
    DefWindowProcW(hwnd, msg, wparam, lparam)
}

#[cfg(windows)]
fn update_aspect_lock(window: &Window, aspect: f64) -> Option<f64> {
    if aspect <= 0.1 || aspect >= 10.0 {
        return None;
    }
    unsafe {
        let hwnd = HWND(window.hwnd() as *mut c_void);
        let name = aspect_prop_name();
        let hprop = GetPropW(hwnd, windows::core::PCWSTR(name.as_ptr()));
        if hprop.0.is_null() {
            return None;
        }
        let st = &mut *(hprop.0 as *mut AspectState);
        st.aspect = aspect;
        Some(st.chrome_h_px / window.scale_factor())
    }
}

#[cfg(windows)]
fn install_aspect_lock(window: &Window, aspect: f64, chrome_h_logical: f64) {
    unsafe {
        let hwnd = HWND(window.hwnd() as *mut c_void);
        let old_addr = GetWindowLongPtrW(hwnd, GWLP_WNDPROC);
        let old_proc: WNDPROC = std::mem::transmute(old_addr);
        let st = Box::new(AspectState {
            old_proc,
            chrome_h_px: chrome_h_logical * window.scale_factor(),
            aspect,
        });
        let ptr = Box::into_raw(st);
        let name = aspect_prop_name();
        if SetPropW(
            hwnd,
            windows::core::PCWSTR(name.as_ptr()),
            Some(windows::Win32::Foundation::HANDLE(ptr as *mut c_void)),
        )
        .is_err()
        {
            drop(Box::from_raw(ptr));
            return;
        }
        SetWindowLongPtrW(hwnd, GWLP_WNDPROC, aspect_wnd_proc as *const () as usize as isize);
    }
}

fn parse_resize_dir(s: &str) -> Option<ResizeDirection> {
    match s {
        "n" => Some(ResizeDirection::North),
        "s" => Some(ResizeDirection::South),
        "e" => Some(ResizeDirection::East),
        "w" => Some(ResizeDirection::West),
        "nw" => Some(ResizeDirection::NorthWest),
        "ne" => Some(ResizeDirection::NorthEast),
        "sw" => Some(ResizeDirection::SouthWest),
        "se" => Some(ResizeDirection::SouthEast),
        _ => None,
    }
}

const INIT_SCRIPT: &str = r#"
(function () {
  window.__XCROSS_FRAMELESS__ = true;
  const mark = () => {
    if (document.documentElement) {
      document.documentElement.classList.add('xc-frameless');
    }
  };
  mark();
  document.addEventListener('DOMContentLoaded', mark);
})();
"#;

fn main() -> wry::Result<()> {
    let cfg = parse_args();

    let event_loop = EventLoopBuilder::<UserEvent>::with_user_event().build();
    let init_w = cfg.width;
    let mut init_h = cfg.height;
    if let Some(ratio) = cfg.aspect_ratio {
        init_h = cfg.chrome_height + init_w / ratio;
    }

    let mut wb = WindowBuilder::new()
        .with_title(&cfg.title)
        .with_decorations(false)
        .with_resizable(true)
        .with_always_on_top(cfg.always_on_top)
        .with_inner_size(LogicalSize::new(init_w, init_h))
        .with_min_inner_size(LogicalSize::new(cfg.min_width, cfg.min_height))
        .with_visible(false);

    if let Some(ref icon_path) = cfg.icon_path {
        if let Some(icon) = load_ico(icon_path) {
            wb = wb.with_window_icon(Some(icon));
        }
    }

    let window = wb.build(&event_loop).expect("failed to create native window");
    if let Some((px, py)) = cfg.position {
        window.set_outer_position(LogicalPosition::new(px, py));
    } else {
        center_on_primary_monitor(&window, init_w, init_h);
    }

    if let Some(ratio) = cfg.aspect_ratio {
        #[cfg(windows)]
        install_aspect_lock(&window, ratio, cfg.chrome_height);
    }

    #[cfg(windows)]
    apply_dwm_chrome(&window, true, true);

    if let Some(ref sf) = cfg.state_file {
        write_host_state(sf, window.hwnd());
    }

    let proxy = event_loop.create_proxy();
    let ipc_handler = move |req: Request<String>| {
        let body = req.body().trim();
        if let Some(rest) = body.strip_prefix("title:") {
            let _ = proxy.send_event(UserEvent::SetTitle(rest.to_string()));
            return;
        }
        if let Some(rest) = body.strip_prefix("theme:") {
            let _ = proxy.send_event(UserEvent::SetTheme(rest != "light"));
            return;
        }
        if let Some(rest) = body.strip_prefix("resize:") {
            if let Some(dir) = parse_resize_dir(rest) {
                let _ = proxy.send_event(UserEvent::ResizeWindow(dir));
            }
            return;
        }
        if let Some(rest) = body.strip_prefix("zoom:") {
            if let Ok(z) = rest.parse::<f64>() {
                let _ = proxy.send_event(UserEvent::SetZoom(z.clamp(0.75, 1.5)));
            }
            return;
        }
        if let Some(rest) = body.strip_prefix("always_on_top:") {
            let v = matches!(rest.trim(), "1" | "true" | "TRUE" | "True");
            let _ = proxy.send_event(UserEvent::SetAlwaysOnTop(v));
            return;
        }
        if let Some(rest) = body.strip_prefix("set_aspect:") {
            if let Ok(a) = rest.parse::<f64>() {
                let _ = proxy.send_event(UserEvent::SetAspect(a));
            }
            return;
        }
        if let Some(rest) = body.strip_prefix("size:") {
            let parts: Vec<&str> = rest.split('x').collect();
            if parts.len() == 2 {
                if let (Ok(w), Ok(h)) = (parts[0].trim().parse::<f64>(), parts[1].trim().parse::<f64>()) {
                    let _ = proxy.send_event(UserEvent::SetInnerSize(w.clamp(180.0, 3840.0), h.clamp(240.0, 2160.0)));
                }
            }
            return;
        }
        match body {
            "minimize" => {
                let _ = proxy.send_event(UserEvent::Minimize);
            }
            "focus" => {
                let _ = proxy.send_event(UserEvent::FocusWindow);
            }
            "maximize" => {
                let _ = proxy.send_event(UserEvent::Maximize);
            }
            "fullscreen" => {
                let _ = proxy.send_event(UserEvent::ToggleFullscreen);
            }
            "drag_window" => {
                let _ = proxy.send_event(UserEvent::DragWindow);
            }
            "close" => {
                let _ = proxy.send_event(UserEvent::CloseWindow);
            }
            "devtools" => {
                let _ = proxy.send_event(UserEvent::OpenDevTools);
            }
            "reload" => {
                let _ = proxy.send_event(UserEvent::Reload);
            }
            _ => {}
        }
    };

    let mut web_context = WebContext::new(cfg.data_dir.clone());
    let webview = WebViewBuilder::new_with_web_context(&mut web_context)
        .with_url(&cfg.url)
        .with_background_color((17, 19, 25, 255))
        .with_initialization_script(INIT_SCRIPT)
        .with_ipc_handler(ipc_handler)
        .with_devtools(true)
        .with_accept_first_mouse(true)
        .build(&window)?;

    window.set_visible(true);
    let _ = window.set_focus();

    let state_file_cleanup = cfg.state_file.clone();
    let mut is_dark = true;
    let mut webview_opt = Some(webview);

    event_loop.run(move |event, _, control_flow| {
        *control_flow = ControlFlow::Wait;

        match event {
            Event::NewEvents(StartCause::Init) => {}
            Event::WindowEvent {
                event: WindowEvent::CloseRequested,
                ..
            }
            | Event::UserEvent(UserEvent::CloseWindow) => {
                if let Some(ref sf) = state_file_cleanup {
                    let _ = fs::remove_file(sf);
                }
                let _ = webview_opt.take();
                *control_flow = ControlFlow::Exit;
            }
            Event::WindowEvent {
                event: WindowEvent::Focused(focused),
                ..
            } => {
                if let Some(ref wv) = webview_opt {
                    let js = format!(
                        "window.__xcSyncWindowState && window.__xcSyncWindowState({{focused:{},maximized:{}}});",
                        focused,
                        window.is_maximized()
                    );
                    let _ = wv.evaluate_script(&js);
                }
            }
            Event::WindowEvent {
                event: WindowEvent::Resized(_),
                ..
            } => {
                let maxed = window.is_maximized();
                #[cfg(windows)]
                apply_dwm_chrome(&window, is_dark, !maxed);
                if let Some(ref wv) = webview_opt {
                    let js = format!(
                        "window.__xcSyncWindowState && window.__xcSyncWindowState({{maximized:{}}});",
                        maxed
                    );
                    let _ = wv.evaluate_script(&js);
                }
            }
            Event::UserEvent(ue) => match ue {
                UserEvent::Minimize => {
                    window.set_minimized(true);
                }
                UserEvent::Maximize => {
                    if window.fullscreen().is_some() {
                        window.set_fullscreen(None);
                    } else {
                        let next = !window.is_maximized();
                        window.set_maximized(next);
                        #[cfg(windows)]
                        apply_dwm_chrome(&window, is_dark, !next);
                    }
                }
                UserEvent::ToggleFullscreen => {
                    if window.fullscreen().is_some() {
                        window.set_fullscreen(None);
                    } else {
                        window.set_fullscreen(Some(Fullscreen::Borderless(None)));
                    }
                }
                UserEvent::DragWindow => {
                    let _ = window.drag_window();
                }
                UserEvent::ResizeWindow(dir) => {
                    if !window.is_maximized() {
                        let _ = window.drag_resize_window(dir);
                    }
                }
                UserEvent::SetTitle(t) => {
                    window.set_title(&t);
                }
                UserEvent::SetTheme(dark) => {
                    is_dark = dark;
                    #[cfg(windows)]
                    apply_dwm_chrome(&window, is_dark, !window.is_maximized());
                }
                UserEvent::OpenDevTools => {
                    if let Some(ref wv) = webview_opt {
                        wv.open_devtools();
                    }
                }
                UserEvent::Reload => {
                    if let Some(ref wv) = webview_opt {
                        let _ = wv.evaluate_script("location.reload();");
                    }
                }
                UserEvent::SetZoom(z) => {
                    if let Some(ref wv) = webview_opt {
                        let _ = wv.zoom(z);
                    }
                }
                UserEvent::SetAlwaysOnTop(v) => {
                    window.set_always_on_top(v);
                    if let Some(ref wv) = webview_opt {
                        let js = format!(
                            "window.__xcSimHostEvent && window.__xcSimHostEvent({{alwaysOnTop:{}}});",
                            if v { "true" } else { "false" }
                        );
                        let _ = wv.evaluate_script(&js);
                    }
                }
                UserEvent::SetInnerSize(w, h) => {
                    window.set_inner_size(LogicalSize::new(w, h));
                }
                #[cfg(windows)]
                UserEvent::SetAspect(a) => {
                    if let Some(chrome_h) = update_aspect_lock(&window, a) {
                        let size = window.inner_size().to_logical::<f64>(window.scale_factor());
                        let screen_h = (size.height - chrome_h).max(140.0);
                        let new_w = (screen_h * a).max(180.0);
                        window.set_inner_size(LogicalSize::new(new_w, chrome_h + screen_h));
                    }
                }
                #[cfg(not(windows))]
                UserEvent::SetAspect(_) => {}
                UserEvent::FocusWindow => {
                    if window.is_minimized() {
                        window.set_minimized(false);
                    }
                    let _ = window.set_focus();
                }
                UserEvent::CloseWindow => {}
            },
            _ => {}
        }
    });
}
