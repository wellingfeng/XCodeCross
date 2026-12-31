use crate::device::{get_device_info, major_ios_version, open_dvt_transport, open_rsd_session, plist_to_json, resolve_device};
use crate::doctor::{find_llvm_tool, repo_root};
use crate::errors::{AppError, exit_code};
use crate::ipa::{clean_install_identity, inspect_ipa_or_app, parse_mobileprovision_bytes};
use crate::symbolizer::symbolicate_ips;
use chrono::Local;
use idevice::services::afc::opcode::AfcFopenMode;
use idevice::services::crashreportcopymobile::CrashReportCopyMobileClient;
use idevice::services::debug_proxy::DebugProxyClient;
use idevice::services::diagnostics_relay::DiagnosticsRelayClient;
use idevice::services::dvt::device_info::DeviceInfoClient;
use idevice::services::dvt::process_control::ProcessControlClient;
use idevice::services::dvt::screenshot::ScreenshotClient;
use idevice::services::dvt::sysmontap::{SysmontapClient, SysmontapConfig};
use idevice::services::heartbeat::HeartbeatClient;
use idevice::services::house_arrest::HouseArrestClient;
use idevice::services::installation_proxy::InstallationProxyClient;
use idevice::services::misagent::MisagentClient;
use idevice::services::os_trace_relay::OsTraceRelayClient;
use idevice::services::screenshotr::ScreenshotService;
use idevice::{IdeviceService, RsdService};
use plist::{Dictionary, Value as PlistValue};
use regex::Regex;
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet, VecDeque};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::TcpListener;

fn app_record_from_plist(bid: &str, dict: &Dictionary) -> Value {
    let name = dict
        .get("CFBundleDisplayName")
        .or_else(|| dict.get("CFBundleName"))
        .and_then(|v| v.as_string())
        .unwrap_or("");
    let entitlements = dict.get("Entitlements").and_then(|v| v.as_dictionary());
    let get_task_allow = entitlements
        .and_then(|e| e.get("get-task-allow"))
        .and_then(|v| v.as_boolean());
    let application_identifier = entitlements
        .and_then(|e| e.get("application-identifier"))
        .and_then(|v| v.as_string());
    let executable = dict
        .get("CFBundleExecutable")
        .and_then(|v| v.as_string());
    let profile_validated = dict
        .get("ProfileValidated")
        .and_then(|v| v.as_boolean());
    let is_placeholder = dict
        .get("IsPlaceholder")
        .and_then(|v| v.as_boolean());
    json!({
        "bundle_id": bid,
        "name": name,
        "version": dict.get("CFBundleShortVersionString").and_then(|v| v.as_string()),
        "build": dict.get("CFBundleVersion").and_then(|v| v.as_string()),
        "type": dict.get("ApplicationType").and_then(|v| v.as_string()),
        "path": dict.get("Path").and_then(|v| v.as_string()),
        "container": dict.get("Container").and_then(|v| v.as_string()),
        "executable": executable,
        "get_task_allow": get_task_allow,
        "profile_validated": profile_validated,
        "is_placeholder": is_placeholder,
        "application_identifier": application_identifier,
    })
}

pub async fn list_apps(
    udid: Option<&str>,
    user_only: bool,
    filter_text: Option<&str>,
) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut client = InstallationProxyClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let app_type = if user_only { Some("User") } else { Some("Any") };
    let apps = client
        .get_apps(app_type, None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;

    let fl = filter_text.unwrap_or("").to_lowercase();
    let mut keys: Vec<String> = apps.keys().cloned().collect();
    keys.sort();
    let mut out = Vec::new();
    for bid in keys {
        let Some(dict) = apps.get(&bid).and_then(|v| v.as_dictionary()) else {
            continue;
        };
        let name = dict
            .get("CFBundleDisplayName")
            .or_else(|| dict.get("CFBundleName"))
            .and_then(|v| v.as_string())
            .unwrap_or("");
        if !fl.is_empty() && !bid.to_lowercase().contains(&fl) && !name.to_lowercase().contains(&fl) {
            continue;
        }
        out.push(app_record_from_plist(&bid, dict));
    }
    Ok(Value::Array(out))
}

fn checked_clean_target(ipa: &Path, expected: Option<&str>) -> Result<(String, String), AppError> {
    let (id, executable) = clean_install_identity(ipa)
        .map_err(|e| AppError::new(exit_code::SIGNING_ERROR, e))?;
    if expected.is_some_and(|target| target != id) {
        return Err(AppError::new(
            exit_code::SIGNING_ERROR,
            format!("清装目标与安装包的 Bundle ID（{id}）不一致，已取消安装"),
        ));
    }
    Ok((id, executable))
}

fn install_metadata(
    ipa_path: &Path,
    udid: &str,
    verify: bool,
    clean: bool,
    expected: Option<&str>,
) -> Result<(Option<String>, Value), AppError> {
    let mut inspection_json = Value::Null;
    let mut bundle_id = if clean {
        Some(checked_clean_target(ipa_path, expected)?.0)
    } else {
        None
    };

    if verify {
        let insp = inspect_ipa_or_app(ipa_path, Some(udid))
            .map_err(|e| AppError::new(exit_code::SIGNING_ERROR, e))?;
        if bundle_id.as_ref().is_some_and(|bid| bid != &insp.bundle_id) {
            return Err(AppError::new(exit_code::SIGNING_ERROR, "清装目标和预检的 Bundle ID 不一致"));
        }
        bundle_id = Some(insp.bundle_id.clone());
        inspection_json = serde_json::to_value(&insp).unwrap_or(Value::Null);
        if !insp.installable {
            return Err(AppError::new(
                exit_code::SIGNING_ERROR,
                format!("IPA 预检未通过: {}", insp.issues.join("; ")),
            )
            .with_details(inspection_json));
        }
    }

    Ok((bundle_id, inspection_json))
}

async fn remove_existing_app(
    inst: &mut InstallationProxyClient,
    bid: &str,
) -> Result<bool, idevice::IdeviceError> {
    let apps = inst.get_apps(Some("User"), Some(vec![bid.to_owned()])).await?;
    if !apps.contains_key(bid) {
        return Ok(false);
    }
    inst.uninstall(bid, None).await?;
    Ok(true)
}

pub async fn install_app(
    ipa_path: &Path,
    udid: Option<&str>,
    verify: bool,
    clean: bool,
) -> Result<Value, AppError> {
    install_for_target(ipa_path, udid, verify, clean, None).await
}

async fn install_for_target(
    ipa_path: &Path,
    udid: Option<&str>,
    verify: bool,
    clean: bool,
    expected: Option<&str>,
) -> Result<Value, AppError> {
    if !ipa_path.exists() {
        return Err(AppError::new(
            exit_code::GENERAL_ERROR,
            format!("安装包不存在: {}", ipa_path.display()),
        ));
    }
    let dev = resolve_device(udid).await?;
    let (bundle_id, inspection_json) = install_metadata(ipa_path, &dev.udid, verify, clean, expected)?;

    let clean_reinstall = if let Some(bid) = bundle_id.as_deref().filter(|_| clean) {
        let mut inst = InstallationProxyClient::connect(&dev.provider)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        remove_existing_app(&mut inst, bid)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?
    } else {
        false
    };

    idevice::utils::installation::install_package(&dev.provider, ipa_path, None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::SIGNING_ERROR))?;

    Ok(json!({
        "udid": dev.udid,
        "ipa": ipa_path.display().to_string(),
        "bundle_id": bundle_id,
        "clean_reinstall": clean_reinstall,
        "inspection": inspection_json,
        "installed": true,
    }))
}

pub async fn uninstall_app(bundle_id: &str, udid: Option<&str>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut inst = InstallationProxyClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    inst.uninstall(bundle_id.to_string(), None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    Ok(json!({ "udid": dev.udid, "bundle_id": bundle_id, "uninstalled": true }))
}

pub async fn list_profiles(udid: Option<&str>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut client = MisagentClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let profiles = client
        .copy_all()
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let mut out = Vec::new();
    for raw in profiles {
        if let Ok(pd) = parse_mobileprovision_bytes(&raw) {
            let exp = pd.get("ExpirationDate").and_then(|v| v.as_date()).map(|d| {
                let dt: chrono::DateTime<chrono::Utc> = std::time::SystemTime::from(d).into();
                dt.to_rfc3339()
            });
            out.push(json!({
                "uuid": pd.get("UUID").and_then(|v| v.as_string()),
                "name": pd.get("Name").and_then(|v| v.as_string()),
                "team_name": pd.get("TeamName").and_then(|v| v.as_string()),
                "application_identifier": pd.get("Entitlements").and_then(|v| v.as_dictionary()).and_then(|e| e.get("application-identifier")).and_then(|v| v.as_string()),
                "expiration_date": exp,
                "provisioned_device_count": pd.get("ProvisionedDevices").and_then(|v| v.as_array()).map(|a| a.len()).unwrap_or(0),
            }));
        }
    }
    Ok(Value::Array(out))
}

pub async fn install_profile(path: &Path, udid: Option<&str>) -> Result<Value, AppError> {
    let raw = fs::read(path)
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("读取描述文件失败: {e}")))?;
    let pd = parse_mobileprovision_bytes(&raw)
        .map_err(|e| AppError::new(exit_code::SIGNING_ERROR, e))?;
    let dev = resolve_device(udid).await?;
    let mut client = MisagentClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::SIGNING_ERROR))?;
    client
        .install(raw)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::SIGNING_ERROR))?;
    Ok(json!({
        "udid": dev.udid,
        "uuid": pd.get("UUID").and_then(|v| v.as_string()),
        "name": pd.get("Name").and_then(|v| v.as_string()),
        "installed": true
    }))
}

pub async fn remove_profile(uuid: &str, udid: Option<&str>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut client = MisagentClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    client
        .remove(uuid)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    Ok(json!({ "udid": dev.udid, "uuid": uuid, "removed": true }))
}

pub async fn list_processes(udid: Option<&str>, filter_text: Option<&str>) -> Result<Value, AppError> {
    let mut transport = open_dvt_transport(udid).await?;
    let mut dvt = transport.connect_dvt().await?;
    let mut di = DeviceInfoClient::new(&mut dvt)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    let procs = di
        .running_processes()
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    let fl = filter_text.unwrap_or("").to_lowercase();
    let out: Vec<Value> = procs
        .into_iter()
        .filter(|p| {
            fl.is_empty()
                || p.name.to_lowercase().contains(&fl)
                || p.real_app_name.to_lowercase().contains(&fl)
        })
        .map(|p| {
            json!({
                "pid": p.pid,
                "name": p.name,
                "is_application": p.is_application,
                "real_app_name": p.real_app_name,
            })
        })
        .collect();
    Ok(Value::Array(out))
}

fn normalize_ios_device_path(path: &str) -> String {
    let mut s = path.trim_end_matches('/').replace('\\', "/");
    if let Some(rest) = s.strip_prefix("/private/var/") {
        s = format!("/var/{rest}");
    }
    s
}

fn match_app_process<'a, T>(
    procs: &'a [T],
    app_path: Option<&str>,
    executable: Option<&str>,
    get_fields: impl Fn(&'a T) -> (u32, &'a str, bool, &'a str),
) -> Result<Option<u32>, AppError> {
    let norm_path = app_path.map(normalize_ios_device_path).filter(|p| !p.is_empty());
    let exe_trimmed = executable.map(|e| e.trim()).filter(|e| !e.is_empty());

    // Tier 1: exact <app_path>/<executable> match across all processes.
    if let (Some(base), Some(exe)) = (&norm_path, exe_trimmed) {
        let exact = format!("{base}/{exe}");
        let matches: Vec<u32> = procs
            .iter()
            .filter_map(|p| {
                let (pid, _, _, real) = get_fields(p);
                let real_norm = normalize_ios_device_path(real);
                if real_norm == exact { Some(pid) } else { None }
            })
            .collect();
        if matches.len() == 1 {
            return Ok(Some(matches[0]));
        }
        if matches.len() > 1 {
            return Err(AppError::new(
                exit_code::GENERAL_ERROR,
                format!("检测到多个匹配的进程 PID ({matches:?})，无法唯一确定目标进程"),
            ));
        }
    }

    // Tier 2: inside <app_path>/ excluding .appex/ extensions or PlugIns.
    if let Some(base) = &norm_path {
        let prefix = format!("{base}/");
        let matches: Vec<u32> = procs
            .iter()
            .filter_map(|p| {
                let (pid, _, _, real) = get_fields(p);
                let real_norm = normalize_ios_device_path(real);
                let lower = real_norm.to_lowercase();
                if real_norm.starts_with(&prefix)
                    && !lower.contains(".appex/")
                    && !lower.contains("/plugins/")
                {
                    Some(pid)
                } else {
                    None
                }
            })
            .collect();
        if matches.len() == 1 {
            return Ok(Some(matches[0]));
        }
        if matches.len() > 1 {
            return Err(AppError::new(
                exit_code::GENERAL_ERROR,
                format!("目标应用目录 {base} 下存在多个主进程候选 ({matches:?})"),
            ));
        }
    }

    // Tier 3: unique is_application process with exact executable name.
    // Never fall back to executable-name matching for a process whose real_app_name is known
    // and clearly belongs to a different bundle path than norm_path!
    if let Some(exe) = exe_trimmed {
        let matches: Vec<u32> = procs
            .iter()
            .filter_map(|p| {
                let (pid, name, is_app, real) = get_fields(p);
                let real_norm = normalize_ios_device_path(real);
                let lower_real = real_norm.to_lowercase();
                if let Some(base) = &norm_path {
                    if !real_norm.is_empty() && !real_norm.starts_with(&format!("{base}/")) {
                        return None;
                    }
                }
                if is_app
                    && name.eq_ignore_ascii_case(exe)
                    && !lower_real.contains(".appex/")
                {
                    Some(pid)
                } else {
                    None
                }
            })
            .collect();
        if matches.len() == 1 {
            return Ok(Some(matches[0]));
        }
        if matches.len() > 1 {
            return Err(AppError::new(
                exit_code::GENERAL_ERROR,
                format!("存在多个同名应用进程 '{exe}' ({matches:?})，已拒绝模糊匹配"),
            ));
        }
    }

    Ok(None)
}

pub fn verify_pid_belongs_to_app<T, F>(
    procs: &[T],
    pid: u64,
    app_path: Option<&str>,
    app_exe: Option<&str>,
    extract: F,
) -> Result<bool, AppError>
where
    F: Fn(&T) -> (u32, &str, bool, &str),
{
    let Some(target_proc) = procs.iter().find(|p| extract(p).0 as u64 == pid) else {
        return Ok(false);
    };
    let (_, name, _, real_path) = extract(target_proc);
    let matched = match_app_process(procs, app_path, app_exe, &extract)?;
    if matched == Some(pid as u32) {
        Ok(true)
    } else {
        Err(AppError::new(
            exit_code::GENERAL_ERROR,
            format!(
                "拒绝结束 PID {pid}：当前运行进程（name={name}, path={real_path}）与预期应用不符"
            ),
        ))
    }
}

pub async fn kill_process(
    target: &str,
    expect_bundle_id: Option<&str>,
    udid: Option<&str>,
) -> Result<Value, AppError> {
    let mut transport = open_dvt_transport(udid).await?;
    let actual_udid = transport.udid().to_string();
    let mut dvt = transport.connect_dvt().await?;
    let mut di = DeviceInfoClient::new(&mut dvt)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;

    let pid: u64 = if let Ok(p) = target.parse::<u64>() {
        let procs = di
            .running_processes()
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        let exists = procs.iter().any(|proc| proc.pid as u64 == p);
        if !exists {
            return Ok(json!({
                "udid": actual_udid,
                "target": target,
                "pid": p,
                "was_running": false,
                "signal_sent": false,
                "killed": false,
                "verified_exited": true,
                "note": "进程未在运行"
            }));
        }
        if let Some(bid) = expect_bundle_id.map(str::trim).filter(|s| !s.is_empty()) {
            let apps_val = list_apps(Some(&actual_udid), false, Some(bid)).await?;
            let app_obj = apps_val
                .as_array()
                .and_then(|arr| {
                    arr.iter()
                        .find(|a| a.get("bundle_id").and_then(|b| b.as_str()) == Some(bid))
                })
                .ok_or_else(|| {
                    AppError::new(
                        exit_code::GENERAL_ERROR,
                        format!("拒绝结束 PID {p}：设备上未找到预期应用 {bid}"),
                    )
                })?;
            let app_path = app_obj.get("path").and_then(|v| v.as_str());
            let app_exe = app_obj.get("executable").and_then(|v| v.as_str());
            verify_pid_belongs_to_app(&procs, p, app_path, app_exe, |proc| {
                (
                    proc.pid,
                    proc.name.as_str(),
                    proc.is_application,
                    proc.real_app_name.as_str(),
                )
            })?;
        }
        p
    } else {
        // Resolve bundle ID via installation_proxy -> exact app path & executable.
        let apps_val = list_apps(Some(&actual_udid), false, Some(target)).await?;
        let app_obj = apps_val
            .as_array()
            .and_then(|arr| {
                arr.iter()
                    .find(|a| a.get("bundle_id").and_then(|b| b.as_str()) == Some(target))
            })
            .ok_or_else(|| {
                AppError::new(
                    exit_code::GENERAL_ERROR,
                    format!("设备上未找到已安装应用 {target}"),
                )
            })?;
        let app_path = app_obj.get("path").and_then(|p| p.as_str());
        let app_exe = app_obj.get("executable").and_then(|e| e.as_str());

        let procs = di
            .running_processes()
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        let found = match_app_process(&procs, app_path, app_exe, |p| {
            (p.pid, p.name.as_str(), p.is_application, p.real_app_name.as_str())
        })?;
        match found {
            Some(p) => p as u64,
            None => {
                return Ok(json!({
                    "udid": actual_udid,
                    "target": target,
                    "pid": 0,
                    "was_running": false,
                    "signal_sent": false,
                    "killed": false,
                    "verified_exited": true,
                    "note": "进程未在运行"
                }));
            }
        }
    };

    drop(di);
    // idevice::ProcessControlClient::kill_app sends AuxValue::U32 with expect_reply=false,
    // which iOS 17+/26 DVT processcontrol silently ignores. Send the real archived NSNumber
    // arguments for `killPid:` and (if still alive) `sendSignal:toPid:` (SIGKILL=9).
    let mut pc_chan = dvt
        .make_channel("com.apple.instruments.server.services.processcontrol")
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    let archived_pid = idevice::dvt::message::AuxValue::archived_value(plist::Value::Integer(pid.into()));
    let _ = pc_chan
        .call_method(Some("killPid:"), Some(vec![archived_pid.clone()]), true)
        .await;
    let _ = tokio::time::timeout(Duration::from_millis(800), pc_chan.read_message()).await;
    // Also send SIGKILL (9) via sendSignal:toPid: for suspended-for-debugger processes.
    let archived_sigkill = idevice::dvt::message::AuxValue::archived_value(plist::Value::Integer(9u64.into()));
    let _ = pc_chan
        .call_method(
            Some("sendSignal:toPid:"),
            Some(vec![archived_sigkill, archived_pid]),
            true,
        )
        .await;
    let _ = tokio::time::timeout(Duration::from_millis(800), pc_chan.read_message()).await;
    drop(pc_chan);

    // Re-query running_processes up to 3s to confirm the process actually exited.
    let mut verified_exited = false;
    if let Ok(mut di_check) = DeviceInfoClient::new(&mut dvt).await {
        for _ in 0..15 {
            tokio::time::sleep(Duration::from_millis(200)).await;
            if let Ok(procs) = di_check.running_processes().await {
                if !procs.iter().any(|p| p.pid as u64 == pid) {
                    verified_exited = true;
                    break;
                }
            }
        }
    }

    if !verified_exited {
        return Err(AppError::new(
            exit_code::GENERAL_ERROR,
            format!("已向进程 PID={pid} 发送结束信号，但等待 3 秒后仍未能确认退出"),
        ));
    }

    Ok(json!({
        "udid": actual_udid,
        "target": target,
        "pid": pid,
        "was_running": true,
        "signal_sent": true,
        "killed": true,
        "verified_exited": true
    }))
}

pub async fn launch_app(
    bundle_id: &str,
    udid: Option<&str>,
    arguments: &[String],
    env_pairs: &[String],
    kill_existing: bool,
    wait_for_debugger: bool,
    disable_memory_limit: bool,
) -> Result<Value, AppError> {
    let mut transport = open_dvt_transport(udid).await?;
    let actual_udid = transport.udid().to_string();
    let t_name = transport.transport_name().to_string();
    let mut dvt = transport.connect_dvt().await?;
    let mut pc = ProcessControlClient::new(&mut dvt)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;

    let env_dict = if env_pairs.is_empty() {
        None
    } else {
        let mut d = Dictionary::new();
        for kv in env_pairs {
            if let Some((k, v)) = kv.split_once('=') {
                d.insert(k.to_string(), PlistValue::String(v.to_string()));
            }
        }
        Some(d)
    };

    let arg_dict = if arguments.is_empty() {
        None
    } else {
        let mut d = Dictionary::new();
        for (i, a) in arguments.iter().enumerate() {
            d.insert(i.to_string(), PlistValue::String(a.clone()));
        }
        Some(d)
    };

    let pid = pc
        .launch_app(
            bundle_id.to_string(),
            env_dict,
            arg_dict,
            wait_for_debugger,
            kill_existing,
        )
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;

    let mut mem_waived = false;
    if disable_memory_limit && pc.disable_memory_limit(pid).await.is_ok() {
        mem_waived = true;
    }

    Ok(json!({
        "udid": actual_udid,
        "transport": t_name,
        "bundle_id": bundle_id,
        "pid": pid,
        "wait_for_debugger": wait_for_debugger,
        "memory_limit_disabled": mem_waived,
    }))
}

pub async fn capture_screenshot(
    out_path: &Path,
    udid: Option<&str>,
    max_dim: u32,
    thumb_path: Option<&Path>,
) -> Result<Value, AppError> {
    let mut method = "dvt";
    let (actual_udid, png_bytes) = match open_dvt_transport(udid).await {
        Ok(mut transport) => {
            let u = transport.udid().to_string();
            let mut dvt = transport.connect_dvt().await?;
            let mut sc = ScreenshotClient::new(&mut dvt)
                .await
                .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
            let data = sc
                .take_screenshot()
                .await
                .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
            (u, data)
        }
        Err(_) => {
            method = "screenshotr";
            let dev = resolve_device(udid).await?;
            let mut sc = ScreenshotService::connect(&dev.provider)
                .await
                .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
            let data = sc
                .take_screenshot()
                .await
                .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
            (dev.udid, data)
        }
    };

    if png_bytes.is_empty() {
        return Err(AppError::new(exit_code::DDI_OR_TUNNEL_ERROR, "截图返回空数据"));
    }
    if let Some(parent) = out_path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    fs::write(out_path, &png_bytes)
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("写入截图失败: {e}")))?;

    let mut width: Option<u32> = None;
    let mut height: Option<u32> = None;
    let mut saved_thumb: Option<String> = None;

    if let Ok(img) = image::load_from_memory(&png_bytes) {
        width = Some(img.width());
        height = Some(img.height());
        if max_dim > 0 && img.width().max(img.height()) > max_dim {
            let t_out = thumb_path.map(|p| p.to_path_buf()).unwrap_or_else(|| {
                let stem = out_path
                    .file_stem()
                    .and_then(|s| s.to_str())
                    .unwrap_or("screenshot");
                out_path.with_file_name(format!("{stem}_thumb.png"))
            });
            let resized = img.thumbnail(max_dim, max_dim);
            if resized.save(&t_out).is_ok() {
                saved_thumb = Some(t_out.display().to_string());
            }
        }
    }

    Ok(json!({
        "udid": actual_udid,
        "method": method,
        "path": out_path.display().to_string(),
        "bytes": png_bytes.len(),
        "width": width,
        "height": height,
        "thumbnail": saved_thumb,
    }))
}

#[allow(clippy::too_many_arguments)]
pub async fn collect_syslog(
    udid: Option<&str>,
    process: Option<&str>,
    match_pat: Option<&str>,
    exclude_pat: Option<&str>,
    duration_sec: f64,
    until_pat: Option<&str>,
    max_lines: usize,
    out_path: Option<&Path>,
    as_jsonl: bool,
    echo: bool,
) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let client = OsTraceRelayClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let mut rx = client
        .start_trace(None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;

    let proc_l = process.unwrap_or("").to_lowercase();
    let match_re = match_pat
        .map(|p| Regex::new(&format!("(?i){p}")))
        .transpose()
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("match 正则无效: {e}")))?;
    let excl_re = exclude_pat
        .map(|p| Regex::new(&format!("(?i){p}")))
        .transpose()
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("exclude 正则无效: {e}")))?;
    let until_re = until_pat
        .map(|p| Regex::new(&format!("(?i){p}")))
        .transpose()
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("until 正则无效: {e}")))?;

    let mut out_file = if let Some(p) = out_path {
        if let Some(parent) = p.parent() {
            let _ = fs::create_dir_all(parent);
        }
        Some(
            fs::File::create(p)
                .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("创建日志文件失败: {e}")))?,
        )
    } else {
        None
    };

    const SAMPLE_TAIL_CAP: usize = 200;
    let start = Instant::now();
    let mut sample_tail: VecDeque<Value> = VecDeque::with_capacity(SAMPLE_TAIL_CAP);
    let mut total_count: usize = 0;
    let mut matched_until = false;
    let mut stream_error: Option<String> = None;

    loop {
        if duration_sec > 0.0 && start.elapsed().as_secs_f64() >= duration_sec {
            break;
        }
        let step_timeout = if duration_sec > 0.0 {
            Duration::from_secs_f64((duration_sec - start.elapsed().as_secs_f64()).max(0.05))
        } else {
            Duration::from_secs(3600)
        };
        let entry = match tokio::time::timeout(step_timeout, rx.next()).await {
            Ok(Ok(e)) => e,
            Ok(Err(e)) => {
                stream_error = Some(e.to_string());
                break;
            }
            Err(_) => {
                if duration_sec > 0.0 {
                    break;
                }
                continue;
            }
        };

        let proc_name = Path::new(&entry.filename)
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or(&entry.image_name)
            .to_string();
        let subsystem = entry
            .label
            .as_ref()
            .map(|l| l.subsystem.as_str())
            .unwrap_or("");
        let category = entry
            .label
            .as_ref()
            .map(|l| l.category.as_str())
            .unwrap_or("");

        if !proc_l.is_empty()
            && !proc_name.to_lowercase().contains(&proc_l)
            && !entry.filename.to_lowercase().contains(&proc_l)
        {
            continue;
        }
        if let Some(re) = &match_re {
            if !re.is_match(&entry.message) && !re.is_match(subsystem) {
                continue;
            }
        }
        if let Some(re) = &excl_re {
            if re.is_match(&entry.message) {
                continue;
            }
        }

        let rec = json!({
            "timestamp": entry.timestamp.to_string(),
            "pid": entry.pid,
            "process": proc_name,
            "level": format!("{:?}", entry.level),
            "subsystem": subsystem,
            "category": category,
            "message": entry.message,
        });

        if let Some(f) = &mut out_file {
            if as_jsonl {
                let _ = writeln!(f, "{rec}");
            } else {
                let _ = writeln!(
                    f,
                    "[{}] [{}({})] [{:?}] {}",
                    entry.timestamp, proc_name, entry.pid, entry.level, entry.message
                );
            }
        }
        if echo {
            println!("[{}({})] [{:?}] {}", proc_name, entry.pid, entry.level, entry.message);
            let _ = std::io::stdout().flush();
        }

        let hit_until = until_re
            .as_ref()
            .map(|re| re.is_match(&entry.message))
            .unwrap_or(false);
        total_count += 1;
        if sample_tail.len() >= SAMPLE_TAIL_CAP {
            sample_tail.pop_front();
        }
        sample_tail.push_back(rec);
        if hit_until {
            matched_until = true;
            break;
        }
        if max_lines > 0 && total_count >= max_lines {
            break;
        }
    }

    if let Some(err_msg) = stream_error {
        return Err(AppError::new(
            exit_code::GENERAL_ERROR,
            format!("iOS syslog 流异常中断: {err_msg}"),
        ));
    }

    let tail_slice: Vec<Value> = sample_tail.into_iter().rev().take(20).collect::<Vec<_>>().into_iter().rev().collect();
    Ok(json!({
        "udid": dev.udid,
        "count": total_count,
        "elapsed_sec": (start.elapsed().as_secs_f64() * 100.0).round() / 100.0,
        "matched_until": matched_until,
        "out_path": out_path.map(|p| p.display().to_string()),
        "sample_tail": tail_slice,
    }))
}

pub async fn sandbox_ls(
    bundle_id: &str,
    remote_path: &str,
    udid: Option<&str>,
    documents_only: bool,
) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let ha = HouseArrestClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let mut afc = if documents_only {
        ha.vend_documents(bundle_id).await
    } else {
        ha.vend_container(bundle_id).await
    }
    .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;

    let mut entries = afc
        .list_dir(remote_path)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    entries.sort();

    let mut out = Vec::new();
    for name in entries {
        if name == "." || name == ".." {
            continue;
        }
        let full = if remote_path == "/" {
            format!("/{name}")
        } else {
            format!("{}/{}", remote_path.trim_end_matches('/'), name)
        };
        let info = afc.get_file_info(&full).await.ok();
        let is_dir = info
            .as_ref()
            .map(|i| i.st_ifmt.contains("DIR"))
            .unwrap_or(false);
        let size = info.as_ref().map(|i| i.size);
        out.push(json!({
            "name": name,
            "path": full,
            "is_dir": is_dir,
            "size": size,
        }));
    }
    Ok(json!({
        "udid": dev.udid,
        "bundle_id": bundle_id,
        "path": remote_path,
        "entries": out,
    }))
}

async fn afc_pull_recursive(
    afc: &mut idevice::services::afc::AfcClient,
    remote: &str,
    local_dir: &Path,
    pulled: &mut Vec<String>,
) -> Result<(), AppError> {
    let info = afc
        .get_file_info(remote)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    if info.st_ifmt.contains("DIR") {
        let _ = fs::create_dir_all(local_dir);
        let entries = afc
            .list_dir(remote)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        for name in entries {
            if name == "." || name == ".." {
                continue;
            }
            let child_remote = if remote == "/" {
                format!("/{name}")
            } else {
                format!("{}/{}", remote.trim_end_matches('/'), name)
            };
            let child_local = local_dir.join(&name);
            let _ = Box::pin(afc_pull_recursive(afc, &child_remote, &child_local, pulled)).await;
        }
    } else {
        if let Some(p) = local_dir.parent() {
            let _ = fs::create_dir_all(p);
        }
        let mut fd = afc
            .open(remote, AfcFopenMode::RdOnly)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        let data = fd
            .read_entire()
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        let _ = fd.close().await;
        let dst = if local_dir.is_dir() {
            let fname = Path::new(remote)
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or("file");
            local_dir.join(fname)
        } else {
            local_dir.to_path_buf()
        };
        fs::write(&dst, &data)
            .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("写入沙盒拉取文件失败: {e}")))?;
        pulled.push(dst.display().to_string());
    }
    Ok(())
}

pub async fn sandbox_pull(
    bundle_id: &str,
    remote_path: &str,
    local_dir: &Path,
    udid: Option<&str>,
    documents_only: bool,
) -> Result<Value, AppError> {
    fs::create_dir_all(local_dir)
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("创建目录失败: {e}")))?;
    let dev = resolve_device(udid).await?;
    let ha = HouseArrestClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let mut afc = if documents_only {
        ha.vend_documents(bundle_id).await
    } else {
        ha.vend_container(bundle_id).await
    }
    .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;

    let mut pulled = Vec::new();
    afc_pull_recursive(&mut afc, remote_path, local_dir, &mut pulled).await?;
    Ok(json!({
        "udid": dev.udid,
        "bundle_id": bundle_id,
        "remote_path": remote_path,
        "local_dir": local_dir.display().to_string(),
        "file_count": pulled.len(),
        "files": pulled.into_iter().take(100).collect::<Vec<_>>(),
    }))
}

async fn afc_push_recursive(
    afc: &mut idevice::services::afc::AfcClient,
    local_path: &Path,
    remote_path: &str,
) -> Result<(), AppError> {
    if local_path.is_dir() {
        let _ = afc.mk_dir(remote_path).await;
        let entries = fs::read_dir(local_path)
            .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("读取本地目录失败: {e}")))?;
        for entry in entries.flatten() {
            let p = entry.path();
            let name = p.file_name().and_then(|s| s.to_str()).unwrap_or("");
            if name.is_empty() {
                continue;
            }
            let child_remote = format!("{}/{}", remote_path.trim_end_matches('/'), name);
            Box::pin(afc_push_recursive(afc, &p, &child_remote)).await?;
        }
    } else {
        let data = fs::read(local_path)
            .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("读取本地文件失败: {e}")))?;
        let mut fd = afc
            .open(remote_path, AfcFopenMode::WrOnly)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        fd.write_entire(&data)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        let _ = fd.close().await;
    }
    Ok(())
}

pub async fn sandbox_push(
    bundle_id: &str,
    local_path: &Path,
    remote_path: &str,
    udid: Option<&str>,
    documents_only: bool,
) -> Result<Value, AppError> {
    if !local_path.exists() {
        return Err(AppError::new(
            exit_code::GENERAL_ERROR,
            format!("本地路径不存在: {}", local_path.display()),
        ));
    }
    let dev = resolve_device(udid).await?;
    let ha = HouseArrestClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let mut afc = if documents_only {
        ha.vend_documents(bundle_id).await
    } else {
        ha.vend_container(bundle_id).await
    }
    .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;

    afc_push_recursive(&mut afc, local_path, remote_path).await?;
    Ok(json!({
        "udid": dev.udid,
        "bundle_id": bundle_id,
        "local_path": local_path.display().to_string(),
        "remote_path": remote_path,
        "pushed": true,
    }))
}

pub async fn crash_list(udid: Option<&str>, filter_text: Option<&str>) -> Result<Vec<String>, AppError> {
    let dev = resolve_device(udid).await?;
    let mut client = CrashReportCopyMobileClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let mut files = client
        .ls(None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    files.sort();
    let fl = filter_text.unwrap_or("").to_lowercase();
    Ok(files
        .into_iter()
        .filter(|f| f != "." && f != ".." && (fl.is_empty() || f.to_lowercase().contains(&fl)))
        .collect())
}

pub async fn crash_pull(
    out_dir: &Path,
    udid: Option<&str>,
    match_text: Option<&str>,
    entry: Option<&str>,
    erase: bool,
) -> Result<Value, AppError> {
    fs::create_dir_all(out_dir)
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("创建目录失败: {e}")))?;
    let dev = resolve_device(udid).await?;
    let mut client = CrashReportCopyMobileClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;

    let targets: Vec<String> = if let Some(e) = entry.filter(|s| *s != "/") {
        vec![e.trim_start_matches('/').to_string()]
    } else {
        let all = client
            .ls(None)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
        let ml = match_text.unwrap_or("").to_lowercase();
        all.into_iter()
            .filter(|f| {
                f != "."
                    && f != ".."
                    && (ml.is_empty() || f.to_lowercase().contains(&ml))
                    && (f.ends_with(".ips") || f.ends_with(".crash") || f.ends_with(".synced"))
            })
            .collect()
    };

    let mut pulled = Vec::new();
    for name in targets {
        if let Ok(bytes) = client.pull(&name).await {
            let safe_name = Path::new(&name)
                .file_name()
                .and_then(|s| s.to_str())
                .unwrap_or(&name);
            let dst = out_dir.join(safe_name);
            if fs::write(&dst, &bytes).is_ok() {
                pulled.push(dst.display().to_string());
                if erase {
                    let _ = client.remove(&name).await;
                }
            }
        }
    }
    Ok(json!({
        "udid": dev.udid,
        "out_dir": out_dir.display().to_string(),
        "count": pulled.len(),
        "files": pulled,
    }))
}

pub async fn crash_clear(udid: Option<&str>, match_text: Option<&str>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut client = CrashReportCopyMobileClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let all = client
        .ls(None)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    let ml = match_text.unwrap_or("").to_lowercase();
    let mut removed = 0usize;
    for f in all {
        if f == "." || f == ".." {
            continue;
        }
        if !ml.is_empty() && !f.to_lowercase().contains(&ml) {
            continue;
        }
        if client.remove(&f).await.is_ok() {
            removed += 1;
        }
    }
    Ok(json!({ "udid": dev.udid, "cleared": true, "removed_count": removed, "match": match_text }))
}

pub async fn sample_perf(
    udid: Option<&str>,
    process: Option<&str>,
    pid_filter: Option<u32>,
    duration_sec: f64,
    interval_ms: u32,
) -> Result<Value, AppError> {
    let mut transport = open_dvt_transport(udid).await?;
    let actual_udid = transport.udid().to_string();
    let mut dvt = transport.connect_dvt().await?;

    let (proc_attrs, sys_attrs) = {
        let mut di = DeviceInfoClient::new(&mut dvt)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        let pa = di.sysmon_process_attributes().await.unwrap_or_default();
        let sa = di.sysmon_system_attributes().await.unwrap_or_default();
        (pa, sa)
    };

    let idx_map: HashMap<String, usize> = proc_attrs
        .iter()
        .enumerate()
        .map(|(i, k)| (k.clone(), i))
        .collect();

    let mut tap = SysmontapClient::new(&mut dvt)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    tap.set_config(&SysmontapConfig {
        interval_ms,
        process_attributes: proc_attrs,
        system_attributes: sys_attrs,
    })
    .await
    .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    tap.start()
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;

    let proc_l = process.unwrap_or("").to_lowercase();
    let start = Instant::now();
    let mut samples = Vec::new();
    let mut peak_mem = 0.0_f64;
    let mut peak_cpu = 0.0_f64;

    while start.elapsed().as_secs_f64() < duration_sec.max(1.0) {
        let rem = Duration::from_secs_f64((duration_sec - start.elapsed().as_secs_f64()).max(0.5) + 1.0);
        let Ok(Ok(sample)) = tokio::time::timeout(rem, tap.next_sample()).await else {
            break;
        };
        let Some(procs_dict) = sample.processes else {
            continue;
        };
        let mut matched = Vec::new();
        for (_k, v) in procs_dict {
            let Some(arr) = v.as_array() else { continue };
            let get_val = |attr: &str| idx_map.get(attr).and_then(|&i| arr.get(i));
            let p_pid = get_val("pid")
                .and_then(|v| v.as_unsigned_integer())
                .unwrap_or(0) as u32;
            let p_name = get_val("name")
                .and_then(|v| v.as_string())
                .unwrap_or("")
                .to_string();
            if let Some(pf) = pid_filter {
                if p_pid != pf {
                    continue;
                }
            }
            if !proc_l.is_empty() && !p_name.to_lowercase().contains(&proc_l) {
                continue;
            }
            let cpu = get_val("cpuUsage").and_then(|v| v.as_real()).unwrap_or(0.0);
            let phys = get_val("physFootprint")
                .and_then(|v| v.as_unsigned_integer())
                .unwrap_or(0) as f64
                / (1024.0 * 1024.0);
            let res = get_val("memResidentSize")
                .and_then(|v| v.as_unsigned_integer())
                .unwrap_or(0) as f64
                / (1024.0 * 1024.0);
            let threads = get_val("threadCount").and_then(|v| v.as_unsigned_integer());
            peak_mem = peak_mem.max(phys);
            peak_cpu = peak_cpu.max(cpu);
            matched.push(json!({
                "pid": p_pid,
                "name": p_name,
                "cpu_usage": (cpu * 100.0).round() / 100.0,
                "phys_footprint_mb": (phys * 100.0).round() / 100.0,
                "mem_resident_mb": (res * 100.0).round() / 100.0,
                "threads": threads,
            }));
        }
        if proc_l.is_empty() && pid_filter.is_none() {
            matched.sort_by(|a, b| {
                let fa = a.get("phys_footprint_mb").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let fb = b.get("phys_footprint_mb").and_then(|v| v.as_f64()).unwrap_or(0.0);
                fb.partial_cmp(&fa).unwrap_or(std::cmp::Ordering::Equal)
            });
            matched.truncate(15);
        }
        samples.push(json!({
            "t_sec": (start.elapsed().as_secs_f64() * 100.0).round() / 100.0,
            "processes": matched,
        }));
    }
    let _ = tap.stop().await;

    Ok(json!({
        "udid": actual_udid,
        "sample_count": samples.len(),
        "peak_phys_footprint_mb": (peak_mem * 100.0).round() / 100.0,
        "peak_cpu_usage": (peak_cpu * 100.0).round() / 100.0,
        "samples": samples,
    }))
}

pub async fn diagnostics_action(action: &str, udid: Option<&str>) -> Result<Value, AppError> {
    let dev = resolve_device(udid).await?;
    let mut diag = DiagnosticsRelayClient::connect(&dev.provider)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
    match action {
        "battery" => {
            let bat = diag
                .gasguage()
                .await
                .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?
                .map(|d| plist_to_json(&PlistValue::Dictionary(d)));
            Ok(json!({ "udid": dev.udid, "battery": bat }))
        }
        "info" => {
            let bat = diag
                .gasguage()
                .await
                .ok()
                .flatten()
                .map(|d| plist_to_json(&PlistValue::Dictionary(d)));
            let all = diag
                .all()
                .await
                .ok()
                .flatten()
                .map(|d| plist_to_json(&PlistValue::Dictionary(d)));
            Ok(json!({ "udid": dev.udid, "battery": bat, "info": all }))
        }
        "restart" => {
            diag.restart()
                .await
                .map_err(|e| AppError::from_idevice(e, exit_code::GENERAL_ERROR))?;
            Ok(json!({ "udid": dev.udid, "restarted": true }))
        }
        other => Err(AppError::new(
            exit_code::GENERAL_ERROR,
            format!("不支持的 diagnostics 动作: {other}"),
        )),
    }
}

fn build_lldb_cmds(
    host: &str,
    port: u16,
    local_binary: Option<&Path>,
    remote_app_path: Option<&str>,
    breakpoints: &[String],
    launch: bool,
) -> Vec<String> {
    let mut cmds = vec!["platform select remote-ios".to_string()];
    if let Some(bin) = local_binary {
        let p = bin.display().to_string().replace('\\', "/");
        cmds.push(format!("target create \"{p}\""));
        if let Some(rp) = remote_app_path {
            cmds.push(format!(
                "script lldb.target.module[0].SetPlatformFileSpec(lldb.SBFileSpec(\"{rp}\"))"
            ));
        }
    }
    cmds.push(format!("process connect connect://{host}:{port}"));
    for bp in breakpoints {
        if let Some((f, l)) = bp.rsplit_once(':') {
            if !bp.starts_with("0x") {
                cmds.push(format!("breakpoint set --file {f} --line {l}"));
                continue;
            }
        }
        cmds.push(format!("breakpoint set --name {bp}"));
    }
    if launch {
        cmds.push("process launch".to_string());
    }
    cmds
}

#[allow(clippy::too_many_arguments)]
pub async fn run_debug_proxy(
    udid: Option<&str>,
    host: &str,
    port: u16,
    bundle_id: Option<&str>,
    local_binary: Option<&Path>,
    launch_suspended: bool,
    attach_running: bool,
    disable_memory_limit: bool,
    no_kill_existing: bool,
    as_json: bool,
) -> Result<Value, AppError> {
    if launch_suspended && attach_running {
        return Err(AppError::new(
            exit_code::GENERAL_ERROR,
            "--launch-suspended 与 --attach-running 不能同时指定",
        ));
    }
    let dev = resolve_device(udid).await?;
    if major_ios_version(&dev.product_version) < 17 {
        return Err(AppError::new(
            exit_code::DDI_OR_TUNNEL_ERROR,
            "Rust debug-proxy 当前面向 iOS 17+ RSD 隧道；iOS <=16 请使用阶段 1 xcross-deploy debug-proxy",
        ));
    }

    let mut remote_app_path: Option<String> = None;
    let mut app_executable: Option<String> = None;
    let mut app_get_task_allow: Option<bool> = None;
    if let Some(bid) = bundle_id {
        let apps = list_apps(Some(&dev.udid), false, Some(bid)).await?;
        let matched = apps
            .as_array()
            .and_then(|arr| {
                arr.iter()
                    .find(|a| a.get("bundle_id").and_then(|b| b.as_str()) == Some(bid))
            });
        if let Some(app) = matched {
            remote_app_path = app.get("path").and_then(|p| p.as_str()).map(|s| s.to_string());
            app_executable = app.get("executable").and_then(|e| e.as_str()).map(|s| s.to_string());
            app_get_task_allow = app.get("get_task_allow").and_then(|v| v.as_bool());
        } else if launch_suspended || attach_running {
            return Err(AppError::new(
                exit_code::GENERAL_ERROR,
                format!("设备上未找到已安装应用 {bid}"),
            ));
        }
        if (launch_suspended || attach_running) && app_get_task_allow == Some(false) {
            return Err(AppError::new(
                exit_code::SIGNING_ERROR,
                format!("应用 {bid} 签名未开启 get-task-allow，禁止启动挂起调试会话"),
            ));
        }
    } else if launch_suspended || attach_running {
        return Err(AppError::new(
            exit_code::GENERAL_ERROR,
            "使用 --launch-suspended 或 --attach-running 时必须指定 --bundle-id",
        ));
    }

    let remote_executable = match (&remote_app_path, &app_executable) {
        (Some(p), Some(e)) if !p.is_empty() && !e.is_empty() => {
            Some(format!("{}/{}", p.trim_end_matches('/'), e))
        }
        _ => None,
    };

    // Single RSD session: verify debugproxy service is genuinely reachable BEFORE touching the app.
    let mut rsd = open_rsd_session(&dev).await?;
    let dbg_client = DebugProxyClient::connect_rsd(&mut rsd.adapter, &mut rsd.handshake)
        .await
        .map_err(|e| {
            AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR)
                .with_hint("设备 debugproxy 服务不可用，请确认已解锁设备并已挂载 Developer Disk Image (prepare)。")
        })?;
    let remote_stream = dbg_client.into_inner();

    // Keep iOS service connections & the underlying CoreDeviceProxy/usbmuxd tunnel alive
    // while paused at breakpoints (iOS closes idle service connections without a heartbeat client).
    let heartbeat_client = match tokio::time::timeout(
        Duration::from_secs(3),
        HeartbeatClient::connect_rsd(&mut rsd.adapter, &mut rsd.handshake),
    )
    .await
    {
        Ok(Ok(hb)) => Some(hb),
        _ => match tokio::time::timeout(Duration::from_secs(3), HeartbeatClient::connect(&dev.provider)).await {
            Ok(Ok(hb)) => Some(hb),
            _ => None,
        },
    };
    let heartbeat_task = heartbeat_client.map(|mut hb| {
        tokio::spawn(async move {
            let mut interval = 15u64;
            loop {
                match hb.get_marco(interval.saturating_add(15)).await {
                    Ok(next) => {
                        interval = next.clamp(5, 60);
                        if hb.send_polo().await.is_err() {
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
        })
    });

    let mut target_pid: Option<u32> = None;
    let mut memory_limit_disabled = false;

    if launch_suspended {
        let bid = bundle_id.unwrap();
        let mut dvt = rsd.connect_dvt().await?;
        let mut pc = ProcessControlClient::new(&mut dvt)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        let pid = pc
            .launch_app(
                bid.to_string(),
                None,
                None,
                true,
                !no_kill_existing,
            )
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        target_pid = Some(pid as u32);
        if as_json {
            let launched_evt = json!({
                "status": "launched",
                "udid": dev.udid,
                "bundle_id": bid,
                "pid": pid,
                "wait_for_debugger": true,
            });
            println!("{launched_evt}");
            let _ = std::io::stdout().flush();
        }
        if disable_memory_limit && pc.disable_memory_limit(pid).await.is_ok() {
            memory_limit_disabled = true;
        }
    } else if attach_running {
        let bid = bundle_id.unwrap();
        let mut dvt = rsd.connect_dvt().await?;
        let mut di = DeviceInfoClient::new(&mut dvt)
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        let procs = di
            .running_processes()
            .await
            .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
        let found = match_app_process(
            &procs,
            remote_app_path.as_deref(),
            app_executable.as_deref(),
            |p| (p.pid, p.name.as_str(), p.is_application, p.real_app_name.as_str()),
        )?;
        match found {
            Some(pid) => target_pid = Some(pid),
            None => {
                return Err(AppError::new(
                    exit_code::GENERAL_ERROR,
                    format!("未在 iOS 设备上找到运行中的 {bid} 进程；请先启动应用或使用「启动并调试应用」。"),
                ));
            }
        }
    }

    let listener = TcpListener::bind(format!("{host}:{port}"))
        .await
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("绑定本地端口失败: {e}")))?;
    let bound_port = listener.local_addr().map(|a| a.port()).unwrap_or(port);

    let cmds = build_lldb_cmds(
        host,
        bound_port,
        local_binary,
        remote_app_path.as_deref(),
        &[],
        remote_app_path.is_some(),
    );

    let info = json!({
        "udid": dev.udid,
        "transport": "rsd_userspace",
        "service": "com.apple.internal.dt.remote.debugproxy",
        "listen": format!("{host}:{bound_port}"),
        "lldb_exe": find_llvm_tool("lldb.exe").map(|p| p.display().to_string()),
        "lldb_dap_exe": find_llvm_tool("lldb-dap.exe").map(|p| p.display().to_string()),
        "bundle_id": bundle_id,
        "pid": target_pid,
        "remote_app_path": remote_app_path,
        "remote_executable": remote_executable,
        "executable": app_executable,
        "build_version": dev.build_version,
        "product_version": dev.product_version,
        "device_service_ready": true,
        "memory_limit_disabled": memory_limit_disabled,
        "lldb_commands": cmds,
        "status": "listening",
    });

    if as_json {
        println!("{info}");
        let _ = std::io::stdout().flush();
    } else {
        println!("[debug-proxy] Listening on {host}:{bound_port} -> debugproxy ({})", dev.udid);
        for c in &cmds {
            println!("  (lldb) {c}");
        }
        println!("[debug-proxy] Waiting for LLDB client (Ctrl+C to stop)...");
    }

    let (tcp_stream, _peer) = listener
        .accept()
        .await
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("accept 失败: {e}")))?;
    let _ = tcp_stream.set_nodelay(true);
    let forward_result = forward_debug_proxy(tcp_stream, remote_stream).await;
    if let Some(task) = heartbeat_task {
        task.abort();
    }
    forward_result?;

    Ok(info)
}

async fn forward_debug_proxy<L, R>(local: L, remote: R) -> Result<(), AppError>
where
    L: AsyncRead + AsyncWrite + Unpin,
    R: AsyncRead + AsyncWrite + Unpin,
{
    let (mut local_read, mut local_write) = tokio::io::split(local);
    let (mut remote_read, mut remote_write) = tokio::io::split(remote);

    let lldb_to_ios = async {
        let mut buf = [0u8; 16 * 1024];
        loop {
            let n = local_read.read(&mut buf).await.map_err(|e| {
                AppError::new(
                    exit_code::DDI_OR_TUNNEL_ERROR,
                    format!("debug-proxy 转发中断 [lldb->ios 读取失败]: {e}"),
                )
            })?;
            if n == 0 {
                let _ = remote_write.shutdown().await;
                return Ok::<(), AppError>(());
            }
            remote_write.write_all(&buf[..n]).await.map_err(|e| {
                AppError::new(
                    exit_code::DDI_OR_TUNNEL_ERROR,
                    format!("debug-proxy 转发中断 [lldb->ios 写入 iOS 隧道失败]: {e}"),
                )
            })?;
            remote_write.flush().await.map_err(|e| {
                AppError::new(
                    exit_code::DDI_OR_TUNNEL_ERROR,
                    format!("debug-proxy 转发中断 [lldb->ios 刷新 iOS 隧道失败]: {e}"),
                )
            })?;
        }
    };

    let ios_to_lldb = async {
        let mut buf = [0u8; 16 * 1024];
        loop {
            let n = remote_read.read(&mut buf).await.map_err(|e| {
                AppError::new(
                    exit_code::DDI_OR_TUNNEL_ERROR,
                    format!("debug-proxy 转发中断 [ios->lldb 读取 iOS 隧道失败]: {e}"),
                )
            })?;
            if n == 0 {
                let _ = local_write.shutdown().await;
                return Ok::<(), AppError>(());
            }
            local_write.write_all(&buf[..n]).await.map_err(|e| {
                AppError::new(
                    exit_code::DDI_OR_TUNNEL_ERROR,
                    format!("debug-proxy 转发中断 [ios->lldb 写入 LLDB 失败]: {e}"),
                )
            })?;
            local_write.flush().await.map_err(|e| {
                AppError::new(
                    exit_code::DDI_OR_TUNNEL_ERROR,
                    format!("debug-proxy 转发中断 [ios->lldb 刷新 LLDB 失败]: {e}"),
                )
            })?;
        }
    };

    tokio::select! {
        res = lldb_to_ios => res,
        res = ios_to_lldb => res,
    }
}

pub async fn run_lldb_batch(
    bundle_id: &str,
    udid: Option<&str>,
    local_binary: Option<&Path>,
    breakpoints: &[String],
    extra_commands: &[String],
    timeout_sec: f64,
    out_path: Option<&Path>,
) -> Result<Value, AppError> {
    let lldb_exe = find_llvm_tool("lldb.exe").ok_or_else(|| {
        AppError::new(exit_code::GENERAL_ERROR, "未找到本地 lldb.exe (toolchain/llvm/bin/lldb.exe)")
    })?;
    let dev = resolve_device(udid).await?;
    let remote_app_path = list_apps(Some(&dev.udid), false, Some(bundle_id))
        .await?
        .as_array()
        .and_then(|arr| {
            arr.iter()
                .find(|a| a.get("bundle_id").and_then(|b| b.as_str()) == Some(bundle_id))
        })
        .and_then(|a| a.get("path").and_then(|p| p.as_str()).map(|s| s.to_string()))
        .ok_or_else(|| {
            AppError::new(
                exit_code::GENERAL_ERROR,
                format!("设备上未找到已安装应用 {bundle_id}"),
            )
        })?;

    let mut rsd = open_rsd_session(&dev).await?;
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, format!("绑定本地端口失败: {e}")))?;
    let port = listener.local_addr().unwrap().port();

    let dbg_client = DebugProxyClient::connect_rsd(&mut rsd.adapter, &mut rsd.handshake)
        .await
        .map_err(|e| AppError::from_idevice(e, exit_code::DDI_OR_TUNNEL_ERROR))?;
    let mut remote_stream = dbg_client.into_inner();

    let proxy_handle = tokio::spawn(async move {
        if let Ok((mut tcp_stream, _)) = listener.accept().await {
            let _ = tokio::io::copy_bidirectional(&mut tcp_stream, &mut remote_stream).await;
        }
    });

    let mut cmds = build_lldb_cmds(
        "127.0.0.1",
        port,
        local_binary,
        Some(&remote_app_path),
        breakpoints,
        true,
    );
    cmds.extend([
        "thread list".into(),
        "bt all".into(),
        "register read".into(),
        "frame variable".into(),
        "image list".into(),
    ]);
    cmds.extend(extra_commands.iter().cloned());
    cmds.push("process kill".into());
    cmds.push("quit".into());

    let lldb_path = lldb_exe.clone();
    let lldb_res = tokio::time::timeout(
        Duration::from_secs_f64(timeout_sec.max(5.0)),
        tokio::task::spawn_blocking(move || {
            let mut cmd = Command::new(&lldb_path);
            cmd.args(["--batch", "--no-lldbinit"]);
            for c in &cmds {
                cmd.args(["-o", c]);
            }
            cmd.output()
        }),
    )
    .await;

    proxy_handle.abort();

    let (rc, stdout, stderr) = match lldb_res {
        Ok(Ok(Ok(o))) => (
            o.status.code().unwrap_or(1),
            String::from_utf8_lossy(&o.stdout).to_string(),
            String::from_utf8_lossy(&o.stderr).to_string(),
        ),
        Ok(Ok(Err(e))) => (1, String::new(), format!("启动 lldb 失败: {e}")),
        Ok(Err(e)) => (1, String::new(), format!("任务失败: {e}")),
        Err(_) => (124, String::new(), "[TIMEOUT]".into()),
    };

    if let Some(p) = out_path {
        if let Some(parent) = p.parent() {
            let _ = fs::create_dir_all(parent);
        }
        let _ = fs::write(p, format!("=== STDOUT ===\n{stdout}\n=== STDERR ===\n{stderr}\n"));
    }

    let stdout_tail = stdout
        .chars()
        .rev()
        .take(4000)
        .collect::<String>()
        .chars()
        .rev()
        .collect::<String>();
    let stderr_tail = stderr
        .chars()
        .rev()
        .take(1500)
        .collect::<String>()
        .chars()
        .rev()
        .collect::<String>();

    Ok(json!({
        "udid": dev.udid,
        "bundle_id": bundle_id,
        "remote_app_path": remote_app_path,
        "lldb_exe": lldb_exe.display().to_string(),
        "returncode": rc,
        "dump_path": out_path.map(|p| p.display().to_string()),
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
    }))
}

fn redeploy_target(
    ipa_path: Option<&Path>,
    bundle_id_opt: Option<&str>,
    clean: bool,
    skip_install: bool,
) -> Result<(String, Option<String>), AppError> {
    if let Some(ipa) = ipa_path.filter(|_| clean && !skip_install) {
        let (id, exe) = checked_clean_target(ipa, bundle_id_opt)?;
        return Ok((id, Some(exe)));
    }
    let mut bundle_id = bundle_id_opt.map(|s| s.to_string());
    let mut exe_name: Option<String> = None;
    if let Some(ipa) = ipa_path {
        let insp = inspect_ipa_or_app(ipa, None)
            .map_err(|e| AppError::new(exit_code::SIGNING_ERROR, e))?;
        if bundle_id.is_none() && !insp.bundle_id.is_empty() {
            bundle_id = Some(insp.bundle_id);
        }
        if !insp.executable.is_empty() {
            exe_name = Some(insp.executable);
        }
    }
    let bundle_id = bundle_id.ok_or_else(|| {
        AppError::new(exit_code::GENERAL_ERROR, "必须提供 --bundle-id 或包含合法 Info.plist 的 --ipa")
    })?;
    Ok((bundle_id, exe_name))
}

#[allow(clippy::too_many_arguments)]
pub async fn run_redeploy_bundle(
    ipa_path: Option<&Path>,
    bundle_id_opt: Option<&str>,
    udid: Option<&str>,
    out_dir: Option<&Path>,
    symbol_paths: &[PathBuf],
    duration: f64,
    screenshot_delay: f64,
    max_dim: u32,
    clean: bool,
    skip_install: bool,
    verify: bool,
    sandbox_path: Option<&str>,
    collect_perf: bool,
    arguments: &[String],
    env_pairs: &[String],
) -> Result<Value, AppError> {
    let t0 = Instant::now();

    let (bundle_id, exe_name) = redeploy_target(ipa_path, bundle_id_opt, clean, skip_install)?;

    let run_dir = out_dir.map(|p| p.to_path_buf()).unwrap_or_else(|| {
        let ts = Local::now().format("%Y%m%d_%H%M%S");
        let safe_bid = bundle_id.replace(['/', ':'], "_");
        repo_root()
            .join(".ultragamestudio")
            .join("temp")
            .join("device_runs")
            .join(format!("run_{ts}_{safe_bid}"))
    });
    let shots_dir = run_dir.join("screenshots");
    let crashes_raw_dir = run_dir.join("crashes_raw");
    let crashes_sym_dir = run_dir.join("crashes_symbolicated");
    let app_logs_dir = run_dir.join("app_logs");
    for d in [&run_dir, &shots_dir, &crashes_raw_dir, &crashes_sym_dir, &app_logs_dir] {
        let _ = fs::create_dir_all(d);
    }

    // 1. Device profile
    let dev_info = get_device_info(udid).await?;
    let actual_udid = dev_info
        .get("udid")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let _ = fs::write(
        run_dir.join("device_info.json"),
        serde_json::to_string_pretty(&dev_info).unwrap_or_default(),
    );

    // 2. Kill existing
    let kill_res = kill_process(&bundle_id, None, Some(&actual_udid)).await.ok();

    // 3. Install
    let install_res = if let (Some(ipa), false) = (ipa_path, skip_install) {
        // Revalidate against the pre-kill selection in case the IPA was replaced.
        Some(install_for_target(ipa, Some(&actual_udid), verify, clean, Some(&bundle_id)).await?)
    } else {
        None
    };

    // 4. Crash baseline
    let crashes_before: HashSet<String> = crash_list(Some(&actual_udid), None)
        .await
        .unwrap_or_default()
        .into_iter()
        .collect();

    // 5. Background syslog
    let proc_filter = exe_name
        .clone()
        .unwrap_or_else(|| bundle_id.rsplit('.').next().unwrap_or(&bundle_id).to_string());
    let syslog_path = run_dir.join("syslog.jsonl");
    let u_clone = actual_udid.clone();
    let pf_clone = proc_filter.clone();
    let sl_clone = syslog_path.clone();
    let syslog_task = tokio::spawn(async move {
        collect_syslog(
            Some(&u_clone),
            Some(&pf_clone),
            None,
            None,
            duration + 2.0,
            None,
            5000,
            Some(&sl_clone),
            true,
            false,
        )
        .await
    });

    // 6. Launch
    let launch_res = launch_app(
        &bundle_id,
        Some(&actual_udid),
        arguments,
        env_pairs,
        true,
        false,
        false,
    )
    .await?;
    let pid = launch_res.get("pid").and_then(|v| v.as_u64()).map(|p| p as u32);

    // 7. Screenshots & perf
    let mut screenshots = Vec::new();
    if screenshot_delay > 0.0 {
        tokio::time::sleep(Duration::from_secs_f64(screenshot_delay.min(duration))).await;
    }
    if let Ok(s1) = capture_screenshot(
        &shots_dir.join("01_after_launch.png"),
        Some(&actual_udid),
        max_dim,
        None,
    )
    .await
    {
        screenshots.push(s1);
    }

    let remaining = (duration - screenshot_delay).max(0.0);
    let perf_res = if collect_perf && remaining >= 1.0 {
        sample_perf(Some(&actual_udid), Some(&proc_filter), pid, remaining, 1000)
            .await
            .ok()
    } else {
        if remaining > 0.0 {
            tokio::time::sleep(Duration::from_secs_f64(remaining)).await;
        }
        None
    };

    if let Ok(s2) = capture_screenshot(
        &shots_dir.join("02_before_finish.png"),
        Some(&actual_udid),
        max_dim,
        None,
    )
    .await
    {
        screenshots.push(s2);
    }

    let syslog_res = syslog_task.await.ok().and_then(|r| r.ok());

    // 8. Sandbox logs
    let sandbox_res = if let Some(sp) = sandbox_path.filter(|s| !s.is_empty()) {
        let docs_only = sp.trim_matches('/') == "Documents";
        sandbox_pull(&bundle_id, sp, &app_logs_dir, Some(&actual_udid), docs_only)
            .await
            .ok()
    } else {
        None
    };

    // 9. Crash diff + symbolication
    let crashes_after: HashSet<String> = crash_list(Some(&actual_udid), None)
        .await
        .unwrap_or_default()
        .into_iter()
        .collect();
    let mut new_crashes: Vec<String> = crashes_after.difference(&crashes_before).cloned().collect();
    new_crashes.sort();

    let pf_low = proc_filter.to_lowercase();
    let bid_low = bundle_id.to_lowercase();
    let relevant_new: Vec<String> = new_crashes
        .iter()
        .filter(|c| {
            let cl = c.to_lowercase();
            cl.contains(&pf_low) || cl.contains(&bid_low) || cl.contains("jetsam")
        })
        .cloned()
        .collect();

    let mut symbolicated_reports = Vec::new();
    for rel in &relevant_new {
        let _ = crash_pull(&crashes_raw_dir, Some(&actual_udid), None, Some(rel), false).await;
    }
    if let Ok(entries) = fs::read_dir(&crashes_raw_dir) {
        for e in entries.flatten() {
            let p = e.path();
            if p.extension().and_then(|s| s.to_str()) == Some("ips") {
                if let Ok(sym) = symbolicate_ips(&p, symbol_paths, false) {
                    let stem = p.file_stem().and_then(|s| s.to_str()).unwrap_or("crash");
                    let txt_p = crashes_sym_dir.join(format!("{stem}.symbolicated.txt"));
                    let json_p = crashes_sym_dir.join(format!("{stem}.symbolicated.json"));
                    let _ = fs::write(&txt_p, &sym.text_summary);
                    let _ = fs::write(&json_p, serde_json::to_string_pretty(&sym).unwrap_or_default());
                    symbolicated_reports.push(json!({
                        "raw": p.display().to_string(),
                        "text": txt_p.display().to_string(),
                        "json": json_p.display().to_string(),
                        "is_jetsam": sym.is_jetsam,
                        "exception": sym.exception,
                    }));
                }
            }
        }
    }

    let crashed = !relevant_new.is_empty();
    let code = if crashed { exit_code::APP_CRASHED } else { exit_code::OK };
    let result = json!({
        "status": if crashed { "crashed" } else { "ok" },
        "exit_code": code,
        "elapsed_sec": (t0.elapsed().as_secs_f64() * 100.0).round() / 100.0,
        "run_dir": run_dir.display().to_string(),
        "udid": actual_udid,
        "bundle_id": bundle_id,
        "pid": pid,
        "kill": kill_res,
        "install": install_res,
        "launch": launch_res,
        "syslog": {
            "path": syslog_path.display().to_string(),
            "count": syslog_res.as_ref().and_then(|v| v.get("count")).and_then(|c| c.as_u64()).unwrap_or(0),
        },
        "perf": perf_res,
        "screenshots": screenshots,
        "sandbox_logs": sandbox_res,
        "new_crashes_all": new_crashes,
        "new_crashes_relevant": relevant_new,
        "crashes_symbolicated": symbolicated_reports,
    });

    let _ = fs::write(
        run_dir.join("result.json"),
        serde_json::to_string_pretty(&result).unwrap_or_default(),
    );
    Ok(result)
}

#[cfg(test)]
mod install_tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt, DuplexStream};
    use zip::write::SimpleFileOptions;

    const BID: &str = "org.example.app";

    fn write_ipa(path: &Path, id: &str, count: usize, executable: bool, extra: Option<&str>) {
        let mut archive = zip::ZipWriter::new(fs::File::create(path).unwrap());
        let mut info = Dictionary::new();
        info.insert("CFBundleIdentifier".into(), id.into());
        info.insert("CFBundleExecutable".into(), "Example".into());
        if let Some(name) = extra {
            archive.start_file(name, SimpleFileOptions::default()).unwrap();
            let mut extra_info = info.clone();
            if name.ends_with("Service-Info.plist") {
                extra_info.remove("CFBundleIdentifier");
            }
            plist::to_writer_binary(&mut archive, &extra_info).unwrap();
        }
        for index in 0..count {
            let prefix = format!("Payload/App{index}.app");
            archive.start_file(format!("{prefix}/Info.plist"), SimpleFileOptions::default()).unwrap();
            plist::to_writer_binary(&mut archive, &info).unwrap();
            if executable {
                archive.start_file(format!("{prefix}/Example"), SimpleFileOptions::default()).unwrap();
                archive.write_all(b"sample").unwrap();
            }
        }
        drop(archive.finish().unwrap());
    }

    fn metadata(
        id: &str, count: usize, executable: bool, clean: bool, extra: Option<&str>,
    ) -> Result<(Option<String>, Value), AppError> {
        let path = std::env::temp_dir().join(format!("{}.ipa", uuid::Uuid::new_v4()));
        write_ipa(&path, id, count, executable, extra);
        let result = install_metadata(&path, "test", false, clean, None);
        fs::remove_file(path).unwrap();
        result
    }

    #[test]
    fn clean_redeploy_binds_the_package_before_work_and_checks_it_again_at_install() {
        let path = std::env::temp_dir().join(format!("{}.ipa", uuid::Uuid::new_v4()));
        let other = "org.example.other";
        write_ipa(&path, BID, 1, true, None);
        let mismatch = redeploy_target(Some(&path), Some(other), true, false);
        let selected = redeploy_target(Some(&path), None, true, false).unwrap();
        let skipped = redeploy_target(Some(&path), Some(other), true, true);
        let normal = redeploy_target(Some(&path), Some(other), false, false);
        write_ipa(&path, other, 1, true, None);
        let replaced = install_metadata(&path, "test", false, true, Some(&selected.0));
        fs::remove_file(path).unwrap();
        assert!(mismatch.is_err());
        assert_eq!(selected, (BID.to_owned(), Some("Example".to_owned())));
        assert!(replaced.is_err());
        assert_eq!(skipped.unwrap().0, other);
        assert_eq!(normal.unwrap().0, other);
        assert_eq!(redeploy_target(None, Some(BID), true, false).unwrap().0, BID);
    }

    #[test]
    fn no_verify_still_identifies_the_clean_install_target() {
        assert_eq!(metadata(BID, 1, true, true, None).unwrap(), (Some(BID.to_string()), Value::Null));
        let other = Some("Payload/App0.app/Service-Info.plist");
        assert_eq!(metadata(BID, 1, true, true, other).unwrap().0.as_deref(), Some(BID));
        assert_eq!(metadata(BID, 1, true, false, None).unwrap(), (None, Value::Null));
    }

    #[test]
    fn ambiguous_or_incomplete_packages_cannot_trigger_removal() {
        assert!(metadata(BID, 2, true, true, None).is_err());
        assert!(metadata(BID, 1, false, true, None).is_err());
        assert!(metadata("org..bad", 1, true, true, None).is_err());
        assert!(metadata("", 1, true, true, None).is_err());
        for path in ["Payload/Carrier.bundle/Info.plist", "other/Example/Info.plist"] {
            assert!(metadata(BID, 1, true, true, Some(path)).is_err());
        }
    }

    #[test]
    fn developer_install_requires_the_actual_app_directory() {
        let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        let app = root.join("Example.app");
        fs::create_dir_all(&app).unwrap();
        let mut info = Dictionary::new();
        info.insert("CFBundleIdentifier".into(), BID.into());
        info.insert("CFBundleExecutable".into(), "Example".into());
        plist::to_file_xml(app.join("Info.plist"), &info).unwrap();
        fs::write(app.join("Example"), b"sample").unwrap();
        let parent = clean_install_identity(&root);
        let direct = clean_install_identity(&app);
        fs::remove_file(app.join("Info.plist")).unwrap();
        fs::remove_file(app.join("Example")).unwrap();
        fs::remove_dir(&app).unwrap();
        fs::remove_dir(&root).unwrap();
        assert!(parent.is_err());
        assert_eq!(direct.unwrap().0, BID);
    }

    async fn reply(stream: &mut DuplexStream, value: Value) {
        let mut buf = Vec::new();
        plist::to_writer_xml(&mut buf, &value).unwrap();
        stream.write_u32(buf.len() as u32).await.unwrap();
        stream.write_all(&buf).await.unwrap();
    }

    async fn request(stream: &mut DuplexStream) -> Value {
        let mut buf = vec![0; stream.read_u32().await.unwrap() as usize];
        stream.read_exact(&mut buf).await.unwrap();
        plist::from_bytes(&buf).unwrap()
    }

    #[tokio::test]
    async fn clean_install_only_uninstalls_the_matching_user_app() {
        let found = json!({"LookupResult": {BID: {}}});
        let complete = json!({"Status": "Complete"});
        let failure = json!({"ErrorDescription": "denied"});
        for (lookup, uninstall, expected) in [
            (json!({"LookupResult": {"org.example.other": {}}}), None, Some(false)),
            (failure.clone(), None, None),
            (found.clone(), Some(failure), None),
            (found, Some(complete), Some(true)),
        ] {
            // Exercise idevice's real InstallationProxy protocol over a pair of memory streams.
            let (client, mut peer) = tokio::io::duplex(8192);
            let mut inst = InstallationProxyClient::new(idevice::Idevice::new(Box::new(client), ""));
            reply(&mut peer, lookup).await;
            if let Some(result) = &uninstall {
                reply(&mut peer, result.clone()).await;
            }
            peer.shutdown().await.unwrap();
            assert_eq!(remove_existing_app(&mut inst, BID).await.ok(), expected);
            drop(inst);
            let query = request(&mut peer).await;
            assert_eq!(query["Command"], "Lookup");
            assert_eq!(query["ClientOptions"]["ApplicationType"], "User");
            assert_eq!(query["ClientOptions"]["BundleIDs"], json!([BID]));
            if uninstall.is_some() {
                let command = request(&mut peer).await;
                assert_eq!(command["Command"], "Uninstall");
                assert_eq!(command["ApplicationIdentifier"], BID);
            }
            assert_eq!(peer.read(&mut [0; 1]).await.unwrap(), 0);
        }
    }

    #[test]
    fn app_record_preserves_three_state_debug_fields() {
        let mut ents_true = Dictionary::new();
        ents_true.insert("get-task-allow".into(), PlistValue::Boolean(true));
        ents_true.insert("application-identifier".into(), "TEAM.dev.example.debug".into());
        let mut debug_dict = Dictionary::new();
        debug_dict.insert("CFBundleDisplayName".into(), "鸣潮".into());
        debug_dict.insert("CFBundleExecutable".into(), "Client".into());
        debug_dict.insert("CFBundleVersion".into(), "188690036".into());
        debug_dict.insert("Path".into(), "/var/containers/Bundle/Application/AAA/Client.app".into());
        debug_dict.insert("ProfileValidated".into(), PlistValue::Boolean(true));
        debug_dict.insert("IsPlaceholder".into(), PlistValue::Boolean(false));
        debug_dict.insert("Entitlements".into(), PlistValue::Dictionary(ents_true));
        let rec = app_record_from_plist("dev.example.debug", &debug_dict);
        assert_eq!(rec["executable"], "Client");
        assert_eq!(rec["get_task_allow"], true);
        assert_eq!(rec["profile_validated"], true);
        assert_eq!(rec["is_placeholder"], false);
        assert_eq!(rec["application_identifier"], "TEAM.dev.example.debug");

        let mut ents_false = Dictionary::new();
        ents_false.insert("get-task-allow".into(), PlistValue::Boolean(false));
        let mut release_dict = Dictionary::new();
        release_dict.insert("Entitlements".into(), PlistValue::Dictionary(ents_false));
        let rec_false = app_record_from_plist("com.example.rel", &release_dict);
        assert_eq!(rec_false["get_task_allow"], false);

        let minimal_dict = Dictionary::new();
        let rec_null = app_record_from_plist("com.example.unknown", &minimal_dict);
        assert!(rec_null["get_task_allow"].is_null());
        assert!(rec_null["executable"].is_null());
        assert!(rec_null["profile_validated"].is_null());
        assert!(rec_null["is_placeholder"].is_null());
    }

    #[test]
    fn match_app_process_disambiguates_multiple_clients_and_excludes_extensions() {
        let procs = vec![
            (101u32, "Client", true, "/var/containers/Bundle/Application/OTHER/Client.app/Client"),
            (102u32, "ClientExtension", true, "/var/containers/Bundle/Application/TARGET/Client.app/PlugIns/Widget.appex/ClientExtension"),
            (103u32, "Client", true, "/var/containers/Bundle/Application/TARGET/Client.app/Client"),
        ];
        let matched = match_app_process(
            &procs,
            Some("/private/var/containers/Bundle/Application/TARGET/Client.app"),
            Some("Client"),
            |p| *p,
        )
        .unwrap();
        assert_eq!(matched, Some(103));

        // Without path, two Client apps must be rejected as ambiguous instead of picking the first.
        let ambiguous = match_app_process(&procs, None, Some("Client"), |p| *p);
        assert!(ambiguous.is_err());

        // Extension alone must not match main app bundle prefix.
        let ext_only = vec![procs[1]];
        let none = match_app_process(
            &ext_only,
            Some("/private/var/containers/Bundle/Application/TARGET/Client.app"),
            Some("Client"),
            |p| *p,
        )
        .unwrap();
        assert_eq!(none, None);
    }

    #[test]
    fn verify_pid_belongs_to_app_rejects_pid_reuse_by_other_app() {
        let procs = vec![
            (500u32, "Client", true, "/var/containers/Bundle/Application/TARGET/Client.app/Client"),
            (501u32, "OtherApp", true, "/var/containers/Bundle/Application/OTHER/Other.app/OtherApp"),
        ];
        // Matching PID passes.
        assert_eq!(
            verify_pid_belongs_to_app(
                &procs,
                500,
                Some("/private/var/containers/Bundle/Application/TARGET/Client.app"),
                Some("Client"),
                |p| *p,
            )
            .unwrap(),
            true
        );
        // Missing PID returns Ok(false) (already exited).
        assert_eq!(
            verify_pid_belongs_to_app(
                &procs,
                999,
                Some("/private/var/containers/Bundle/Application/TARGET/Client.app"),
                Some("Client"),
                |p| *p,
            )
            .unwrap(),
            false
        );
        // Reused PID belonging to a different app is rejected.
        assert!(verify_pid_belongs_to_app(
            &procs,
            501,
            Some("/private/var/containers/Bundle/Application/TARGET/Client.app"),
            Some("Client"),
            |p| *p,
        )
        .is_err());

        // Same executable name ('Client') at a DIFFERENT bundle path MUST be rejected (never fall back to exe-only).
        let same_name_other_bundle = vec![
            (600u32, "Client", true, "/var/containers/Bundle/Application/OTHER_BUNDLE/Client.app/Client"),
        ];
        assert!(verify_pid_belongs_to_app(
            &same_name_other_bundle,
            600,
            Some("/private/var/containers/Bundle/Application/TARGET/Client.app"),
            Some("Client"),
            |p| *p,
        )
        .is_err());
    }

    #[tokio::test]
    async fn forward_debug_proxy_relays_both_directions_and_closes_cleanly_on_eof() {
        let (mut lldb_peer, local_stream) = tokio::io::duplex(4096);
        let (remote_stream, mut ios_peer) = tokio::io::duplex(4096);

        let proxy = tokio::spawn(forward_debug_proxy(local_stream, remote_stream));

        lldb_peer.write_all(b"$z0,1000,4#00").await.unwrap();
        let mut got_ios = [0u8; 13];
        ios_peer.read_exact(&mut got_ios).await.unwrap();
        assert_eq!(&got_ios, b"$z0,1000,4#00");

        ios_peer.write_all(b"$OK#9a").await.unwrap();
        let mut got_lldb = [0u8; 6];
        lldb_peer.read_exact(&mut got_lldb).await.unwrap();
        assert_eq!(&got_lldb, b"$OK#9a");

        drop(lldb_peer);
        let res = proxy.await.unwrap();
        assert!(res.is_ok(), "clean EOF from LLDB should close cleanly: {res:?}");
    }

    #[tokio::test]
    async fn forward_debug_proxy_tags_direction_on_io_error() {
        struct FailingRemote;
        impl AsyncRead for FailingRemote {
            fn poll_read(
                self: std::pin::Pin<&mut Self>,
                _cx: &mut std::task::Context<'_>,
                _buf: &mut tokio::io::ReadBuf<'_>,
            ) -> std::task::Poll<std::io::Result<()>> {
                std::task::Poll::Pending
            }
        }
        impl AsyncWrite for FailingRemote {
            fn poll_write(
                self: std::pin::Pin<&mut Self>,
                _cx: &mut std::task::Context<'_>,
                _buf: &[u8],
            ) -> std::task::Poll<std::io::Result<usize>> {
                std::task::Poll::Ready(Err(std::io::Error::new(
                    std::io::ErrorKind::ConnectionReset,
                    "simulated tunnel reset",
                )))
            }
            fn poll_flush(
                self: std::pin::Pin<&mut Self>,
                _cx: &mut std::task::Context<'_>,
            ) -> std::task::Poll<std::io::Result<()>> {
                std::task::Poll::Ready(Ok(()))
            }
            fn poll_shutdown(
                self: std::pin::Pin<&mut Self>,
                _cx: &mut std::task::Context<'_>,
            ) -> std::task::Poll<std::io::Result<()>> {
                std::task::Poll::Ready(Ok(()))
            }
        }

        let (mut lldb_peer, local_stream) = tokio::io::duplex(1024);
        let proxy = tokio::spawn(forward_debug_proxy(local_stream, FailingRemote));
        lldb_peer.write_all(b"$z0,1000,4#00").await.unwrap();
        let err = proxy.await.unwrap().unwrap_err();
        assert!(
            err.message.contains("lldb->ios 写入 iOS 隧道失败"),
            "unexpected error message: {}",
            err.message
        );
    }
}
