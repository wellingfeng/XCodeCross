use crate::errors::{AppError, exit_code};
use idevice::provider::{IdeviceProvider, UsbmuxdProvider};
use idevice::services::amfi::AmfiClient;
use idevice::services::core_device_proxy::CoreDeviceProxy;
use idevice::services::diagnostics_relay::DiagnosticsRelayClient;
use idevice::services::dvt::remote_server::RemoteServerClient;
use idevice::services::lockdown::LockdownClient;
use idevice::services::mobile_image_mounter::ImageMounter;
use idevice::services::rsd::RsdHandshake;
use idevice::tcp::handle::AdapterHandle;
use idevice::usbmuxd::{Connection, UsbmuxdAddr, UsbmuxdConnection, UsbmuxdDevice};
use idevice::{IdeviceService, ReadWrite, RsdService};
use plist::Value as PlistValue;
use serde::Serialize;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Serialize)]
pub struct DeviceSummary {
    pub udid: String,
    pub connection_type: String,
    pub device_id: u32,
    pub name: Option<String>,
    pub product_type: Option<String>,
    pub product_version: Option<String>,
    pub build_version: Option<String>,
    pub cpu_architecture: Option<String>,
    pub ecid: Option<u64>,
    pub paired: Option<bool>,
    pub developer_mode_enabled: Option<bool>,
    pub probe_warning: Option<String>,
}

pub struct ResolvedDevice {
    pub udid: String,
    pub provider: UsbmuxdProvider,
    pub product_version: String,
    pub build_version: Option<String>,
    pub ecid: Option<u64>,
    pub device_name: Option<String>,
    pub product_type: Option<String>,
}

pub struct RsdSession {
    pub adapter: AdapterHandle,
    pub handshake: RsdHandshake,
    pub udid: String,
    #[allow(dead_code)]
    pub product_version: String,
}

impl RsdSession {
    pub async fn connect_dvt(&mut self) -> Result<RemoteServerClient<Box<dyn ReadWrite>>, AppError> {
        let mut client = RemoteServerClient::connect_rsd(&mut self.adapter, &mut self.handshake)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        client
            .read_message(0)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        Ok(client)
    }
}

pub enum DvtTransport {
    Rsd(RsdSession),
    Legacy {
        provider: UsbmuxdProvider,
        udid: String,
        #[allow(dead_code)]
        product_version: String,
    },
}

impl DvtTransport {
    pub fn udid(&self) -> &str {
        match self {
            Self::Rsd(s) => &s.udid,
            Self::Legacy { udid, .. } => udid,
        }
    }

    pub fn transport_name(&self) -> &'static str {
        match self {
            Self::Rsd(_) => "rsd_userspace",
            Self::Legacy { .. } => "lockdown",
        }
    }

    pub async fn connect_dvt(&mut self) -> Result<RemoteServerClient<Box<dyn ReadWrite>>, AppError> {
        match self {
            Self::Rsd(s) => s.connect_dvt().await,
            Self::Legacy { provider, .. } => {
                let mut client = RemoteServerClient::connect(provider)
                    .await
                    .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
                client
                    .read_message(0)
                    .await
                    .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
                Ok(client)
            }
        }
    }
}

pub fn major_ios_version(ver: &str) -> u32 {
    ver.split('.')
        .next()
        .and_then(|s| s.parse::<u32>().ok())
        .unwrap_or(0)
}

pub fn plist_to_json(val: &PlistValue) -> Value {
    match val {
        PlistValue::Array(arr) => Value::Array(arr.iter().map(plist_to_json).collect()),
        PlistValue::Dictionary(dict) => {
            let mut map = serde_json::Map::new();
            for (k, v) in dict {
                map.insert(k.clone(), plist_to_json(v));
            }
            Value::Object(map)
        }
        PlistValue::Boolean(b) => Value::Bool(*b),
        PlistValue::Data(d) => Value::String(format!("<{} bytes>", d.len())),
        PlistValue::Date(d) => {
            let dt: chrono::DateTime<chrono::Utc> = std::time::SystemTime::from(*d).into();
            Value::String(dt.to_rfc3339())
        }
        PlistValue::Real(f) => serde_json::Number::from_f64(*f)
            .map(Value::Number)
            .unwrap_or(Value::Null),
        PlistValue::Integer(i) => {
            if let Some(u) = i.as_unsigned() {
                Value::Number(u.into())
            } else if let Some(s) = i.as_signed() {
                Value::Number(s.into())
            } else {
                Value::Null
            }
        }
        PlistValue::String(s) => Value::String(s.clone()),
        PlistValue::Uid(u) => Value::Number(u.get().into()),
        _ => Value::Null,
    }
}

fn format_conn_type(c: &Connection) -> String {
    match c {
        Connection::Usb => "USB".into(),
        Connection::Network(ip) => format!("Network({ip})"),
        Connection::Unknown(s) => s.clone(),
    }
}

async fn connect_usbmux() -> Result<(UsbmuxdAddr, UsbmuxdConnection), AppError> {
    let addr = UsbmuxdAddr::from_env_var().unwrap_or_default();
    let conn = addr
        .connect(1)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DRIVER_AMDS_ERROR))?;
    Ok((addr, conn))
}

pub async fn list_devices() -> Result<Vec<DeviceSummary>, AppError> {
    let (addr, mut mux) = connect_usbmux().await?;
    let devs = mux
        .get_devices()
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DRIVER_AMDS_ERROR))?;

    let mut out = Vec::new();
    for d in devs {
        let provider = d.to_provider(addr.clone(), "xcross-device");
        let mut summary = DeviceSummary {
            udid: d.udid.clone(),
            connection_type: format_conn_type(&d.connection_type),
            device_id: d.device_id,
            name: None,
            product_type: None,
            product_version: None,
            build_version: None,
            cpu_architecture: None,
            ecid: None,
            paired: None,
            developer_mode_enabled: None,
            probe_warning: None,
        };
        match LockdownClient::connect(&provider).await {
            Ok(mut lc) => {
                match provider.get_pairing_file().await {
                    Ok(pf) => match lc.start_session(&pf).await {
                        Ok(_) => {
                            summary.paired = Some(true);
                        }
                        Err(e) => {
                            summary.paired = Some(false);
                            summary.probe_warning = Some(format!("配对会话未建立（请解锁设备并点击信任此电脑）: {e}"));
                        }
                    },
                    Err(e) => {
                        summary.paired = Some(false);
                        summary.probe_warning = Some(format!("未找到设备配对记录（请解锁设备并信任此电脑）: {e}"));
                    }
                }
                if let Ok(PlistValue::Dictionary(vals)) = lc.get_value(None, None).await {
                    summary.name = vals.get("DeviceName").and_then(|v| v.as_string()).map(Into::into);
                    summary.product_type = vals.get("ProductType").and_then(|v| v.as_string()).map(Into::into);
                    summary.product_version = vals.get("ProductVersion").and_then(|v| v.as_string()).map(Into::into);
                    summary.build_version = vals.get("BuildVersion").and_then(|v| v.as_string()).map(Into::into);
                    summary.cpu_architecture = vals.get("CPUArchitecture").and_then(|v| v.as_string()).map(Into::into);
                    summary.ecid = vals
                        .get("UniqueChipID")
                        .and_then(|v| v.as_unsigned_integer());
                }
                if summary.paired == Some(true) {
                    if let Ok(mut amfi) = AmfiClient::connect(&provider).await {
                        if let Ok(status) = amfi.get_developer_mode_status().await {
                            summary.developer_mode_enabled = Some(status);
                        }
                    }
                }
            }
            Err(e) => {
                summary.paired = Some(false);
                summary.probe_warning = Some(e.to_string());
            }
        }
        out.push(summary);
    }
    Ok(out)
}

pub async fn resolve_device(udid: Option<&str>) -> Result<ResolvedDevice, AppError> {
    let (addr, mut mux) = connect_usbmux().await?;
    let dev: UsbmuxdDevice = if let Some(u) = udid {
        mux.get_device(u)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::NO_DEVICE))?
    } else {
        let mut devs = mux
            .get_devices()
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DRIVER_AMDS_ERROR))?;
        // Prefer USB over network
        devs.sort_by_key(|d| if d.connection_type == Connection::Usb { 0 } else { 1 });
        devs.into_iter().next().ok_or_else(|| {
            AppError::new(exit_code::NO_DEVICE, "未检测到已连接的 iOS 设备")
                .with_hint("请使用 USB 线连接 iPad/iPhone 并解锁屏幕。")
        })?
    };

    let provider = dev.to_provider(addr, "xcross-device");
    let mut lc = LockdownClient::connect(&provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR))?;
    let pf = provider
        .get_pairing_file()
        .await
        .map_err(|e| {
            AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR)
                .with_hint("请解锁 iPhone/iPad 并在屏幕上点击“信任此电脑”完成配对。")
        })?;
    lc.start_session(&pf)
        .await
        .map_err(|e| {
            AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR)
                .with_hint("无法建立设备配对会话，请确认设备已解锁并已信任当前电脑。")
        })?;
    let vals = lc
        .get_value(None, None)
        .await
        .map_err(|e| {
            AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR)
                .with_hint("无法读取设备基础信息（ProductVersion），请解锁设备后重试。")
        })?
        .into_dictionary()
        .ok_or_else(|| {
            AppError::new(
                exit_code::PAIR_OR_DEVMODE_ERROR,
                "设备 Lockdown 返回了非字典结构，无法确认 iOS 版本",
            )
        })?;

    let product_version = vals
        .get("ProductVersion")
        .and_then(|v| v.as_string())
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| {
            AppError::new(
                exit_code::PAIR_OR_DEVMODE_ERROR,
                "未能读取设备 ProductVersion（设备可能处于锁屏或未配对状态）",
            )
            .with_hint("请解锁设备并确认已信任此电脑后重试。")
        })?
        .to_string();
    let build_version = vals
        .get("BuildVersion")
        .and_then(|v| v.as_string())
        .map(|s| s.to_string());
    let ecid = vals
        .get("UniqueChipID")
        .and_then(|v| v.as_unsigned_integer());
    let device_name = vals
        .get("DeviceName")
        .and_then(|v| v.as_string())
        .map(|s| s.to_string());
    let product_type = vals
        .get("ProductType")
        .and_then(|v| v.as_string())
        .map(|s| s.to_string());

    Ok(ResolvedDevice {
        udid: dev.udid,
        provider,
        product_version,
        build_version,
        ecid,
        device_name,
        product_type,
    })
}

pub async fn open_rsd_session(dev: &ResolvedDevice) -> Result<RsdSession, AppError> {
    let proxy = CoreDeviceProxy::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    let rsd_port = proxy.tunnel_info().server_rsd_port;
    let adapter = proxy
        .create_software_tunnel()
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    let mut handle = AdapterHandle::new(adapter);
    let stream = handle
        .connect(rsd_port)
        .await
        .map_err(|e| AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, format!("连接 RSD 端口失败: {e}")))?;
    let handshake = RsdHandshake::new(stream)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    Ok(RsdSession {
        adapter: handle,
        handshake,
        udid: dev.udid.clone(),
        product_version: dev.product_version.clone(),
    })
}

pub async fn open_dvt_transport(udid: Option<&str>) -> Result<DvtTransport, AppError> {
    let dev = resolve_device(udid).await?;
    if major_ios_version(&dev.product_version) >= 17 {
        let session = open_rsd_session(&dev).await?;
        Ok(DvtTransport::Rsd(session))
    } else {
        Ok(DvtTransport::Legacy {
            provider: dev.provider,
            udid: dev.udid,
            product_version: dev.product_version,
        })
    }
}

pub async fn get_device_info(udid: Option<&str>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut lc = LockdownClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR))?;
    let pf = dev
        .provider
        .get_pairing_file()
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR))?;
    lc.start_session(&pf)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::PAIR_OR_DEVMODE_ERROR))?;

    let vals = lc
        .get_value(None, None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?
        .into_dictionary()
        .unwrap_or_default();

    let dev_mode = match AmfiClient::connect(&dev.provider).await {
        Ok(mut amfi) => amfi.get_developer_mode_status().await.ok(),
        Err(_) => None,
    };

    let ddi_mounted = match ImageMounter::connect(&dev.provider).await {
        Ok(mut m) => {
            let p = m.lookup_image("Personalized").await.map(|v| !v.is_empty()).unwrap_or(false);
            let d = m.lookup_image("Developer").await.map(|v| !v.is_empty()).unwrap_or(false);
            Some(p || d)
        }
        Err(_) => None,
    };

    let battery = match DiagnosticsRelayClient::connect(&dev.provider).await {
        Ok(mut diag) => diag
            .gasguage()
            .await
            .ok()
            .flatten()
            .map(|d| plist_to_json(&PlistValue::Dictionary(d))),
        Err(_) => None,
    };

    let get_s = |k: &str| vals.get(k).and_then(|v| v.as_string()).map(|s| s.to_string());

    Ok(json!({
        "udid": dev.udid,
        "name": get_s("DeviceName"),
        "device_class": get_s("DeviceClass"),
        "product_type": get_s("ProductType"),
        "product_version": get_s("ProductVersion"),
        "build_version": get_s("BuildVersion"),
        "cpu_architecture": get_s("CPUArchitecture"),
        "hardware_model": get_s("HardwareModel"),
        "ecid": vals.get("UniqueChipID").and_then(|v| v.as_unsigned_integer()),
        "serial_number": get_s("SerialNumber"),
        "wifi_address": get_s("WiFiAddress"),
        "paired": true,
        "password_protected": vals.get("PasswordProtected").and_then(|v| v.as_boolean()),
        "developer_mode_enabled": dev_mode,
        "ddi_mounted": ddi_mounted,
        "battery": battery,
    }))
}

fn find_cached_personalized_ddi(explicit_dir: Option<&Path>) -> Option<(PathBuf, PathBuf, PathBuf)> {
    let mut search_roots = Vec::new();
    if let Some(d) = explicit_dir {
        search_roots.push(d.to_path_buf());
    }
    if let Ok(home) = std::env::var("USERPROFILE") {
        let h = PathBuf::from(home);
        search_roots.push(h.join(".pymobiledevice3"));
        search_roots.push(h.join("AppData").join("Local").join("pymobiledevice3"));
        search_roots.push(h.join("AppData").join("Roaming").join("pymobiledevice3"));
    }
    search_roots.push(crate::doctor::repo_root().join("sdks").join("ddi"));

    for root in search_roots {
        if let Some(found) = scan_ddi_dir(&root, 5) {
            return Some(found);
        }
    }
    None
}

fn scan_ddi_dir(dir: &Path, depth: usize) -> Option<(PathBuf, PathBuf, PathBuf)> {
    if depth == 0 || !dir.exists() {
        return None;
    }
    let dmg = dir.join("Image.dmg");
    let manifest = dir.join("BuildManifest.plist");
    let tc_dir = dir.join("Image.dmg.trustcache");
    if dmg.is_file() && manifest.is_file() && tc_dir.is_file() {
        return Some((dmg, manifest, tc_dir));
    }
    // Also check Restore/ subfolder layout
    let r_dmg = dir.join("Restore").join("044-00000-000.dmg");
    let _ = r_dmg;
    if let Ok(entries) = std::fs::read_dir(dir) {
        let mut dmg_file = None;
        let mut manifest_file = None;
        let mut tc_file = None;
        let mut subdirs = Vec::new();
        for e in entries.flatten() {
            let p = e.path();
            if p.is_dir() {
                subdirs.push(p);
            } else if let Some(fname) = p.file_name().and_then(|s| s.to_str()) {
                if fname.ends_with(".dmg") {
                    dmg_file = Some(p);
                } else if fname.eq_ignore_ascii_case("BuildManifest.plist") {
                    manifest_file = Some(p);
                } else if fname.ends_with(".trustcache") {
                    tc_file = Some(p);
                }
            }
        }
        if let (Some(d), Some(m), Some(t)) = (dmg_file, manifest_file, tc_file) {
            return Some((d, m, t));
        }
        for sd in subdirs {
            if let Some(found) = scan_ddi_dir(&sd, depth - 1) {
                return Some(found);
            }
        }
    }
    None
}

pub async fn mount_ddi(udid: Option<&str>, ddi_dir: Option<&Path>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut mounter = ImageMounter::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;

    let is_ios17_plus = major_ios_version(&dev.product_version) >= 17;
    let img_type = if is_ios17_plus { "Personalized" } else { "Developer" };

    if let Ok(sigs) = mounter.lookup_image(img_type).await {
        if !sigs.is_empty() {
            return Ok(json!({
                "udid": dev.udid,
                "image_type": img_type,
                "status": "already_mounted"
            }));
        }
    }

    if is_ios17_plus {
        let Some((dmg_path, manifest_path, tc_path)) = find_cached_personalized_ddi(ddi_dir) else {
            return Err(AppError::new(
                exit_code::DDI_OR_TUNNEL_ERROR,
                "本地未找到 Personalized DDI 文件 (Image.dmg / BuildManifest.plist / *.trustcache)",
            )
            .with_hint(
                "可先执行阶段 1 `tools\\xcross-deploy\\xcross-deploy.cmd mount-ddi` 自动下载并缓存 Personalized DDI，或通过 --ddi-dir 指定包含 DDI 三件套的目录。",
            ));
        };
        let ecid = dev.ecid.ok_or_else(|| {
            AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, "无法读取设备 UniqueChipID (ECID)")
        })?;
        let image = std::fs::read(&dmg_path)
            .map_err(|e| AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, format!("读取 DDI dmg 失败: {e}")))?;
        let manifest = std::fs::read(&manifest_path)
            .map_err(|e| AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, format!("读取 BuildManifest 失败: {e}")))?;
        let trust_cache = std::fs::read(&tc_path)
            .map_err(|e| AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, format!("读取 trustcache 失败: {e}")))?;

        mounter
            .mount_personalized(&dev.provider, image, trust_cache, &manifest, None, ecid)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;

        Ok(json!({
            "udid": dev.udid,
            "image_type": "Personalized",
            "status": "mounted",
            "source_dmg": dmg_path.display().to_string(),
        }))
    } else {
        let Some(dir) = ddi_dir else {
            return Err(AppError::new(
                exit_code::DDI_OR_TUNNEL_ERROR,
                "iOS <=16 需要通过 --ddi-dir 指定包含 DeveloperDiskImage.dmg 与 DeveloperDiskImage.dmg.signature 的目录",
            ));
        };
        let dmg = std::fs::read(dir.join("DeveloperDiskImage.dmg"))
            .map_err(|e| AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, format!("读取 DeveloperDiskImage.dmg 失败: {e}")))?;
        let sig = std::fs::read(dir.join("DeveloperDiskImage.dmg.signature"))
            .map_err(|e| AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, format!("读取 signature 失败: {e}")))?;
        mounter
            .mount_developer(&dmg, sig)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        Ok(json!({
            "udid": dev.udid,
            "image_type": "Developer",
            "status": "mounted"
        }))
    }
}

pub async fn prepare_device(
    udid: Option<&str>,
    enable_dev_mode: bool,
    test_tunnel: bool,
    ddi_dir: Option<&Path>,
) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut dev_mode = false;
    let mut dev_mode_action = "unchanged".to_string();

    if let Ok(mut amfi) = AmfiClient::connect(&dev.provider).await {
        dev_mode = amfi.get_developer_mode_status().await.unwrap_or(false);
        if !dev_mode && enable_dev_mode {
            let _ = amfi.reveal_developer_mode_option_in_ui().await;
            match amfi.enable_developer_mode().await {
                Ok(_) => {
                    dev_mode = true;
                    dev_mode_action = "enabled".into();
                }
                Err(e) => {
                    dev_mode_action = format!("manual_required: {e}");
                }
            }
        }
    }

    let ddi_res = match mount_ddi(Some(&dev.udid), ddi_dir).await {
        Ok(v) => v,
        Err(e) => json!({ "status": "failed", "error": e.message, "hint": e.hint }),
    };

    let tunnel_res = if test_tunnel {
        match open_dvt_transport(Some(&dev.udid)).await {
            Ok(mut t) => {
                let transport_name = t.transport_name().to_string();
                let target_udid = t.udid().to_string();
                match t.connect_dvt().await {
                    Ok(_) => json!({ "ok": true, "dvt_verified": true, "transport": transport_name, "udid": target_udid }),
                    Err(e) => json!({ "ok": false, "dvt_verified": false, "transport": transport_name, "error": e.message, "hint": e.hint }),
                }
            }
            Err(e) => json!({ "ok": false, "dvt_verified": false, "error": e.message, "hint": e.hint }),
        }
    } else {
        json!({ "ok": true, "skipped": true })
    };

    let ddi_ok = matches!(
        ddi_res.get("status").and_then(|v| v.as_str()),
        Some("mounted") | Some("already_mounted")
    );
    let tunnel_ok = tunnel_res.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
    let ready = dev_mode && ddi_ok && tunnel_ok;

    Ok(json!({
        "device": {
            "udid": dev.udid,
            "name": dev.device_name,
            "product_type": dev.product_type,
            "product_version": dev.product_version,
        },
        "paired": true,
        "developer_mode_enabled": dev_mode,
        "developer_mode_action": dev_mode_action,
        "ddi": ddi_res,
        "tunnel": tunnel_res,
        "ready": ready,
    }))
}
