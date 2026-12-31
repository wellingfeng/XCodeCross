use chrono::{DateTime, Utc};
use plist::Value as PlistValue;
use serde::Serialize;
use std::fs;
use std::io::Read;
use std::path::Path;
use uuid::Uuid;
use zip::ZipArchive;

const MH_MAGIC_64: u32 = 0xFEED_FACF;
const FAT_MAGIC: u32 = 0xCAFE_BABE;
const FAT_MAGIC_64: u32 = 0xCAFE_BABF;
const LC_SEGMENT_64: u32 = 0x19;
const LC_UUID: u32 = 0x1B;
const LC_BUILD_VERSION: u32 = 0x32;

#[derive(Debug, Clone, Serialize)]
pub struct MachoSliceInfo {
    pub arch: String,
    pub filetype: u32,
    pub uuid: Option<String>,
    pub text_vmaddr: u64,
    pub platform: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ProfileSummary {
    pub name: Option<String>,
    pub uuid: Option<String>,
    pub team_name: Option<String>,
    pub team_identifier: Vec<String>,
    pub application_identifier: String,
    pub get_task_allow: bool,
    pub provisions_all_devices: bool,
    pub provisioned_device_count: usize,
    pub provisioned_devices: Vec<String>,
    pub expiration_date: Option<String>,
    pub expired: bool,
    pub target_udid_matched: Option<bool>,
}

#[derive(Debug, Clone, Serialize)]
pub struct IpaInspection {
    pub path: String,
    pub app_name: String,
    pub bundle_id: String,
    pub executable: String,
    pub version: String,
    pub build: String,
    pub minimum_os_version: String,
    pub supported_platforms: Vec<String>,
    pub has_code_signature: bool,
    pub macho: Vec<MachoSliceInfo>,
    pub profile: Option<ProfileSummary>,
    pub profile_get_task_allow: Option<bool>,
    pub debuggable: bool,
    pub installable: bool,
    pub issues: Vec<String>,
    pub warnings: Vec<String>,
}

pub fn parse_mobileprovision_bytes(raw: &[u8]) -> Result<plist::Dictionary, String> {
    let start = find_subslice(raw, b"<?xml")
        .or_else(|| find_subslice(raw, b"<plist"))
        .ok_or_else(|| "无法在 mobileprovision 中找到嵌入的 XML plist".to_string())?;
    let end_rel = find_subslice(&raw[start..], b"</plist>")
        .ok_or_else(|| "无法在 mobileprovision 中找到 </plist> 结束标签".to_string())?;
    let xml = &raw[start..start + end_rel + b"</plist>".len()];
    let val: PlistValue = plist::from_bytes(xml).map_err(|e| format!("plist 解析失败: {e}"))?;
    val.into_dictionary()
        .ok_or_else(|| "mobileprovision 根节点不是 Dictionary".to_string())
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

fn read_u32_le(data: &[u8], off: usize) -> Option<u32> {
    let b: [u8; 4] = data.get(off..off + 4)?.try_into().ok()?;
    Some(u32::from_le_bytes(b))
}

fn read_u32_be(data: &[u8], off: usize) -> Option<u32> {
    let b: [u8; 4] = data.get(off..off + 4)?.try_into().ok()?;
    Some(u32::from_be_bytes(b))
}

fn read_u64_le(data: &[u8], off: usize) -> Option<u64> {
    let b: [u8; 8] = data.get(off..off + 8)?.try_into().ok()?;
    Some(u64::from_le_bytes(b))
}

fn read_u64_be(data: &[u8], off: usize) -> Option<u64> {
    let b: [u8; 8] = data.get(off..off + 8)?.try_into().ok()?;
    Some(u64::from_be_bytes(b))
}

fn parse_macho64_slice(data: &[u8], offset: usize) -> Option<MachoSliceInfo> {
    if offset + 32 > data.len() {
        return None;
    }
    if read_u32_le(data, offset)? != MH_MAGIC_64 {
        return None;
    }
    let cputype = read_u32_le(data, offset + 4)?;
    let filetype = read_u32_le(data, offset + 12)?;
    let ncmds = read_u32_le(data, offset + 16)?;

    let arch = if cputype == 0x0100_000C {
        "arm64".to_string()
    } else {
        format!("0x{cputype:x}")
    };

    let mut info = MachoSliceInfo {
        arch,
        filetype,
        uuid: None,
        text_vmaddr: 0,
        platform: None,
    };

    let mut pos = offset + 32;
    for _ in 0..ncmds {
        if pos + 8 > data.len() {
            break;
        }
        let cmd = read_u32_le(data, pos)?;
        let cmdsize = read_u32_le(data, pos + 4)? as usize;
        if cmdsize < 8 || pos + cmdsize > data.len() {
            break;
        }
        if cmd == LC_UUID && cmdsize >= 24 {
            let bytes: [u8; 16] = data[pos + 8..pos + 24].try_into().ok()?;
            info.uuid = Some(Uuid::from_bytes(bytes).to_string().to_uppercase());
        } else if cmd == LC_SEGMENT_64 && cmdsize >= 56 {
            let raw_seg = &data[pos + 8..pos + 24];
            let segname = raw_seg
                .split(|&b| b == 0)
                .next()
                .and_then(|s| std::str::from_utf8(s).ok())
                .unwrap_or("");
            if segname == "__TEXT" {
                info.text_vmaddr = read_u64_le(data, pos + 24).unwrap_or(0);
            }
        } else if cmd == LC_BUILD_VERSION && cmdsize >= 16 {
            let plat = read_u32_le(data, pos + 8).unwrap_or(0);
            info.platform = Some(match plat {
                1 => "macos".into(),
                2 => "iphoneos".into(),
                7 => "iphonesimulator".into(),
                other => other.to_string(),
            });
        }
        pos += cmdsize;
    }
    Some(info)
}

pub fn inspect_macho_bytes(data: &[u8]) -> Vec<MachoSliceInfo> {
    if data.len() < 8 {
        return Vec::new();
    }
    let magic_be = read_u32_be(data, 0).unwrap_or(0);
    if magic_be == FAT_MAGIC {
        let nfat = read_u32_be(data, 4).unwrap_or(0) as usize;
        let mut out = Vec::new();
        let mut pos = 8;
        for _ in 0..nfat {
            if pos + 20 > data.len() {
                break;
            }
            let off = read_u32_be(data, pos + 8).unwrap_or(0) as usize;
            if let Some(sl) = parse_macho64_slice(data, off) {
                out.push(sl);
            }
            pos += 20;
        }
        return out;
    }
    if magic_be == FAT_MAGIC_64 {
        let nfat = read_u32_be(data, 4).unwrap_or(0) as usize;
        let mut out = Vec::new();
        let mut pos = 8;
        for _ in 0..nfat {
            if pos + 32 > data.len() {
                break;
            }
            let off = read_u64_be(data, pos + 8).unwrap_or(0) as usize;
            if let Some(sl) = parse_macho64_slice(data, off) {
                out.push(sl);
            }
            pos += 32;
        }
        return out;
    }
    parse_macho64_slice(data, 0).into_iter().collect()
}

pub fn inspect_macho_file(path: &Path) -> Vec<MachoSliceInfo> {
    match fs::read(path) {
        Ok(bytes) => inspect_macho_bytes(&bytes),
        Err(_) => Vec::new(),
    }
}

/// Resolve the uninstall target without reading the executable or signing data.
/// An ambiguous or incomplete package must never select an app to remove.
pub fn clean_install_identity(target: &Path) -> Result<(String, String), String> {
    fn read_info(reader: impl Read) -> Result<plist::Dictionary, String> {
        let mut bytes = Vec::new();
        const MAX_INFO: u64 = 16 * 1024 * 1024;
        reader.take(MAX_INFO + 1).read_to_end(&mut bytes).map_err(|e| e.to_string())?;
        if bytes.len() as u64 > MAX_INFO {
            return Err("Info.plist 过大，无法确定清装目标".into());
        }
        plist::from_bytes(&bytes).map_err(|e| e.to_string())
    }

    fn identity(reader: impl Read) -> Result<(String, String), String> {
        let info = read_info(reader)?;
        let id = info.get("CFBundleIdentifier").and_then(PlistValue::as_string).unwrap_or("");
        if id.split('.').any(|part| {
            part.is_empty() || !part.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        }) {
            return Err("无法从 Info.plist 确定有效的 Bundle ID".into());
        }
        let exe = info.get("CFBundleExecutable").and_then(PlistValue::as_string).unwrap_or("");
        if matches!(exe, "" | "." | "..") || exe.contains(['/', '\\', ':', '\0']) {
            return Err("Info.plist 中的 CFBundleExecutable 无效".into());
        }
        Ok((id.to_owned(), exe.to_owned()))
    }

    // idevice uploads the supplied directory verbatim as a Developer package.
    let extension = target.extension().and_then(|ext| ext.to_str()).unwrap_or("");
    if target.is_dir() && extension.eq_ignore_ascii_case("app") {
        let info = fs::File::open(target.join("Info.plist")).map_err(|e| e.to_string())?;
        let (id, exe) = identity(info)?;
        if !target.join(&exe).is_file() {
            return Err("清装目录缺少主程序".into());
        }
        return Ok((id, exe));
    }
    if !target.is_file() || !extension.eq_ignore_ascii_case("ipa") {
        return Err("清装需要 .ipa 文件或直接指定 .app 目录".into());
    }

    let file = fs::File::open(target).map_err(|e| e.to_string())?;
    let mut archive = ZipArchive::new(file).map_err(|e| e.to_string())?;
    let prefix = {
        let mut apps = archive.file_names().filter_map(|name| {
            let (app, _) = name.strip_prefix("Payload/")?.split_once('/')?;
            (app.ends_with(".app") || app.ends_with(".bundle")).then_some(app)
        });
        let app = apps.next().ok_or("IPA 中缺少 Payload/*.app")?;
        if !app.ends_with(".app") || apps.any(|other| other != app) {
            return Err("IPA 中必须只有一个主 App 且不能混入运营商包".into());
        }
        format!("Payload/{app}/")
    };
    // idevice 0.1.69 reads the first three-component *Info.plist that supplies
    // an ID. Do not remove an app if its choice could differ from ours.
    let info = format!("{prefix}Info.plist");
    let candidates: Vec<_> = archive.file_names()
        .take_while(|name| *name != info)
        .filter(|name| name.ends_with("Info.plist") && name.split('/').count() == 3)
        .map(str::to_owned)
        .collect();
    for name in candidates {
        let other = read_info(archive.by_name(&name).map_err(|e| e.to_string())?)?;
        if other.contains_key("CFBundleIdentifier") {
            return Err("IPA 中存在多个可能的 Bundle ID".into());
        }
    }
    let (id, exe) = identity(archive.by_name(&info).map_err(|e| e.to_string())?)?;
    if !archive.by_name(&format!("{prefix}{exe}")).is_ok_and(|f| f.is_file()) {
        return Err("IPA 缺少主程序".into());
    }
    Ok((id, exe))
}

pub fn inspect_ipa_or_app(target: &Path, target_udid: Option<&str>) -> Result<IpaInspection, String> {
    if !target.exists() {
        return Err(format!("安装包不存在: {}", target.display()));
    }

    let mut info_dict = plist::Dictionary::new();
    let mut profile_dict: Option<plist::Dictionary> = None;
    let has_code_signature: bool;
    let mut macho_slices = Vec::new();
    let app_name: String;

    if target.is_dir() {
        let app_dir = if target.extension().and_then(|s| s.to_str()) == Some("app") {
            target.to_path_buf()
        } else {
            find_first_app_dir(&target.join("Payload"))
                .or_else(|| find_first_app_dir(target))
                .ok_or_else(|| format!("目录中未找到 .app: {}", target.display()))?
        };
        app_name = app_dir
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_string();
        if let Ok(bytes) = fs::read(app_dir.join("Info.plist")) {
            if let Ok(PlistValue::Dictionary(d)) = plist::from_bytes(&bytes) {
                info_dict = d;
            }
        }
        if let Ok(bytes) = fs::read(app_dir.join("embedded.mobileprovision")) {
            profile_dict = parse_mobileprovision_bytes(&bytes).ok();
        }
        has_code_signature = app_dir.join("_CodeSignature").join("CodeResources").exists();
        if let Some(exe) = info_dict.get("CFBundleExecutable").and_then(|v| v.as_string()) {
            let exe_path = app_dir.join(exe);
            if exe_path.exists() {
                macho_slices = inspect_macho_file(&exe_path);
            }
        }
    } else {
        let file = fs::File::open(target).map_err(|e| format!("打开 IPA 失败: {e}"))?;
        let mut archive = ZipArchive::new(file).map_err(|e| format!("ZIP 解析失败: {e}"))?;

        let mut found_app: Option<String> = None;
        for i in 0..archive.len() {
            if let Ok(f) = archive.by_index(i) {
                let name = f.name();
                if let Some(rest) = name.strip_prefix("Payload/") {
                    if let Some(idx) = rest.find(".app/") {
                        found_app = Some(rest[..idx + 4].to_string());
                        break;
                    }
                }
            }
        }
        app_name = found_app.ok_or_else(|| format!("非法 IPA（缺少 Payload/*.app/）: {}", target.display()))?;
        let prefix = format!("Payload/{app_name}/");

        if let Ok(bytes) = read_zip_entry(&mut archive, &format!("{prefix}Info.plist")) {
            if let Ok(PlistValue::Dictionary(d)) = plist::from_bytes(&bytes) {
                info_dict = d;
            }
        }
        if let Ok(bytes) = read_zip_entry(&mut archive, &format!("{prefix}embedded.mobileprovision")) {
            profile_dict = parse_mobileprovision_bytes(&bytes).ok();
        }
        has_code_signature = archive
            .by_name(&format!("{prefix}_CodeSignature/CodeResources"))
            .is_ok();
        if let Some(exe) = info_dict.get("CFBundleExecutable").and_then(|v| v.as_string()) {
            if let Ok(bytes) = read_zip_entry(&mut archive, &format!("{prefix}{exe}")) {
                macho_slices = inspect_macho_bytes(&bytes);
            }
        }
    }

    let get_str = |k: &str| {
        info_dict
            .get(k)
            .and_then(|v| v.as_string())
            .unwrap_or("")
            .to_string()
    };
    let bundle_id = get_str("CFBundleIdentifier");
    let executable = get_str("CFBundleExecutable");
    let version = get_str("CFBundleShortVersionString");
    let build = get_str("CFBundleVersion");
    let minimum_os_version = get_str("MinimumOSVersion");
    let supported_platforms: Vec<String> = info_dict
        .get("CFBundleSupportedPlatforms")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_string().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default();

    let mut issues = Vec::new();
    let mut warnings = Vec::new();

    if bundle_id.is_empty() {
        issues.push("Info.plist 缺少 CFBundleIdentifier".into());
    }
    if executable.is_empty() {
        issues.push("Info.plist 缺少 CFBundleExecutable".into());
    }
    if !has_code_signature {
        issues.push("缺少 _CodeSignature/CodeResources（未签名包无法安装到真机）".into());
    }
    if !macho_slices.is_empty() {
        let has_sim = macho_slices
            .iter()
            .any(|s| s.platform.as_deref() == Some("iphonesimulator"));
        let has_ios = macho_slices
            .iter()
            .any(|s| s.platform.as_deref() == Some("iphoneos"));
        if has_sim && !has_ios {
            issues.push("主二进制为 iphonesimulator 切片，无法安装到 iOS 真机".into());
        }
    }

    let profile = match profile_dict {
        None => {
            issues.push("缺少 embedded.mobileprovision（Ad-Hoc 签名包无法安装到未越狱真机）".into());
            None
        }
        Some(pd) => {
            let exp_dt: Option<DateTime<Utc>> = pd
                .get("ExpirationDate")
                .and_then(|v| v.as_date())
                .map(|d| DateTime::<Utc>::from(std::time::SystemTime::from(d)));
            let expired = exp_dt.map(|d| d < Utc::now()).unwrap_or(false);
            if expired {
                issues.push(format!(
                    "描述文件已过期: {}",
                    exp_dt.map(|d| d.to_rfc3339()).unwrap_or_default()
                ));
            }
            let ents = pd.get("Entitlements").and_then(|v| v.as_dictionary());
            let get_task_allow = ents
                .and_then(|e| e.get("get-task-allow"))
                .and_then(|v| v.as_boolean())
                .unwrap_or(false);
            if !get_task_allow {
                warnings.push("get-task-allow=false：允许安装但无法用 debugserver/LLDB 附加调试".into());
            }
            let app_id_pattern = ents
                .and_then(|e| e.get("application-identifier"))
                .and_then(|v| v.as_string())
                .unwrap_or("")
                .to_string();
            let provisions_all_devices = pd
                .get("ProvisionsAllDevices")
                .and_then(|v| v.as_boolean())
                .unwrap_or(false);
            let provisioned_devices: Vec<String> = pd
                .get("ProvisionedDevices")
                .and_then(|v| v.as_array())
                .map(|a| {
                    a.iter()
                        .filter_map(|x| x.as_string().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();

            let target_udid_matched = target_udid.map(|u| {
                let matched = provisions_all_devices || provisioned_devices.iter().any(|d| d == u);
                if !matched {
                    issues.push(format!("目标设备 UDID ({u}) 不在描述文件 ProvisionedDevices 白名单内"));
                }
                matched
            });

            if !app_id_pattern.is_empty() && !bundle_id.is_empty() {
                if let Some(dot_idx) = app_id_pattern.find('.') {
                    let suffix = &app_id_pattern[dot_idx + 1..];
                    let ok = suffix == "*"
                        || suffix == bundle_id
                        || (suffix.ends_with(".*") && bundle_id.starts_with(&suffix[..suffix.len() - 1]));
                    if !ok {
                        issues.push(format!(
                            "Bundle ID ({bundle_id}) 与描述文件 application-identifier ({app_id_pattern}) 不匹配"
                        ));
                    }
                }
            }

            let team_identifier = pd
                .get("TeamIdentifier")
                .and_then(|v| v.as_array())
                .map(|a| {
                    a.iter()
                        .filter_map(|x| x.as_string().map(|s| s.to_string()))
                        .collect()
                })
                .unwrap_or_default();

            Some(ProfileSummary {
                name: pd.get("Name").and_then(|v| v.as_string()).map(|s| s.to_string()),
                uuid: pd.get("UUID").and_then(|v| v.as_string()).map(|s| s.to_string()),
                team_name: pd
                    .get("TeamName")
                    .and_then(|v| v.as_string())
                    .map(|s| s.to_string()),
                team_identifier,
                application_identifier: app_id_pattern,
                get_task_allow,
                provisions_all_devices,
                provisioned_device_count: provisioned_devices.len(),
                provisioned_devices,
                expiration_date: exp_dt.map(|d| d.to_rfc3339()),
                expired,
                target_udid_matched,
            })
        }
    };

    let profile_get_task_allow = profile.as_ref().map(|p| p.get_task_allow);
    let debuggable = has_code_signature && profile_get_task_allow.unwrap_or(false);

    Ok(IpaInspection {
        path: target.display().to_string(),
        app_name,
        bundle_id,
        executable,
        version,
        build,
        minimum_os_version,
        supported_platforms,
        has_code_signature,
        macho: macho_slices,
        profile,
        profile_get_task_allow,
        debuggable,
        installable: issues.is_empty(),
        issues,
        warnings,
    })
}

fn find_first_app_dir(dir: &Path) -> Option<std::path::PathBuf> {
    let entries = fs::read_dir(dir).ok()?;
    for entry in entries.flatten() {
        let p = entry.path();
        if p.is_dir() && p.extension().and_then(|s| s.to_str()) == Some("app") {
            return Some(p);
        }
    }
    None
}

fn read_zip_entry(archive: &mut ZipArchive<fs::File>, name: &str) -> Result<Vec<u8>, String> {
    let mut f = archive.by_name(name).map_err(|e| e.to_string())?;
    let mut buf = Vec::new();
    f.read_to_end(&mut buf).map_err(|e| e.to_string())?;
    Ok(buf)
}
