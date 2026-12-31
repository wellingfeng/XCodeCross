mod device;
mod doctor;
mod errors;
mod ipa;
mod services;
mod symbolizer;

use clap::{Parser, Subcommand};
use errors::{AppError, CommandEnvelope, exit_code};
use serde_json::{Value, json};
use std::io::IsTerminal;
use std::path::PathBuf;

#[derive(Parser, Debug)]
#[command(
    name = "xcross-device",
    version,
    about = "XCodeCross Native Windows iOS USB Bridge & Debugger (Phase 2 - pure Rust idevice)"
)]
struct Cli {
    /// Target device UDID (auto-select if single USB device)
    #[arg(long, global = true)]
    udid: Option<String>,

    /// Emit structured JSON output
    #[arg(long, global = true)]
    json: bool,

    /// Automatically install/start Apple Mobile Device Support driver if usbmuxd is missing
    #[arg(long, global = true)]
    auto_setup: bool,

    #[command(subcommand)]
    cmd: Commands,
}

#[derive(Subcommand, Debug)]
enum Commands {
    /// Check host Apple driver/AMDS, USB, LLVM, rcodesign
    Doctor {
        /// Auto-install/start missing Apple USB driver & AMDS service
        #[arg(long)]
        fix: bool,
        /// Skip interactive confirmation when fixing
        #[arg(short = 'y', long)]
        yes: bool,
        /// Driver installer source: auto | amds | msi-direct | itunes | apple-devices
        #[arg(long, default_value = "auto")]
        source: String,
    },
    /// Detect and install/start Apple Mobile Device USB Driver & AMDS
    SetupDriver {
        /// Installer source: auto | amds | msi-direct | itunes | apple-devices
        #[arg(long, default_value = "auto")]
        source: String,
        /// Install without interactive confirmation
        #[arg(short = 'y', long)]
        yes: bool,
        /// Only detect what needs installation/start
        #[arg(long)]
        check_only: bool,
    },
    /// List connected iOS devices via usbmuxd
    Devices,
    /// Show detailed device info, DDI & battery state
    Info,
    /// Pair, enable developer mode, mount DDI, verify RSD tunnel
    Prepare {
        #[arg(long)]
        no_dev_mode: bool,
        #[arg(long)]
        no_tunnel_test: bool,
        #[arg(long)]
        ddi_dir: Option<PathBuf>,
    },
    /// Mount Developer Disk Image (Personalized DDI on iOS 17+)
    MountDdi {
        #[arg(long)]
        ddi_dir: Option<PathBuf>,
    },
    /// Static pre-flight check of .ipa/.app signing & provisioning
    VerifyIpa {
        ipa: PathBuf,
        #[arg(long)]
        target_udid: Option<String>,
    },
    /// Manage device provisioning profiles (misagent)
    Profile {
        #[command(subcommand)]
        action: ProfileAction,
    },
    /// List installed apps
    Apps {
        #[arg(long)]
        all: bool,
        #[arg(long)]
        filter: Option<String>,
    },
    /// Install/replace .ipa or .app on device
    Install {
        ipa: PathBuf,
        #[arg(long)]
        no_verify: bool,
        /// Uninstall the target and delete its sandbox before installation, even with --no-verify
        #[arg(long)]
        clean: bool,
    },
    /// Uninstall app by bundle ID
    Uninstall { bundle_id: String },
    /// List running processes (DVT)
    Ps {
        #[arg(long)]
        filter: Option<String>,
    },
    /// Kill running process by bundle ID or PID
    Kill {
        target: String,
        #[arg(long)]
        expect_bundle_id: Option<String>,
    },
    /// Launch installed app via DVT
    Launch {
        bundle_id: String,
        #[arg(long = "arg")]
        args: Vec<String>,
        #[arg(long = "env")]
        env: Vec<String>,
        #[arg(long)]
        no_kill_existing: bool,
        #[arg(long)]
        wait_for_debugger: bool,
        #[arg(long)]
        disable_memory_limit: bool,
    },
    /// Capture structured device logs (os_trace_relay)
    Syslog {
        #[arg(long)]
        process: Option<String>,
        #[arg(long = "match")]
        match_pat: Option<String>,
        #[arg(long)]
        exclude: Option<String>,
        #[arg(long, default_value_t = 10.0)]
        duration: f64,
        #[arg(long)]
        until_pattern: Option<String>,
        #[arg(long, default_value_t = 5000)]
        max_lines: usize,
        #[arg(long)]
        out: Option<PathBuf>,
        #[arg(long)]
        text: bool,
    },
    /// Capture device screen PNG (DVT / screenshotr)
    Screenshot {
        #[arg(long)]
        out: PathBuf,
        #[arg(long, default_value_t = 0)]
        max_dim: u32,
        #[arg(long)]
        thumb_out: Option<PathBuf>,
    },
    /// Inspect/pull/push app sandbox via house_arrest
    Sandbox {
        #[command(subcommand)]
        action: SandboxAction,
    },
    /// List, pull, clear, and symbolicate .ips crash reports
    Crash {
        #[command(subcommand)]
        action: CrashAction,
    },
    /// Sample CPU & physical memory footprint via DVT sysmontap
    Perf {
        #[arg(long)]
        process: Option<String>,
        #[arg(long)]
        pid: Option<u32>,
        #[arg(long, default_value_t = 5.0)]
        duration: f64,
        #[arg(long, default_value_t = 1000)]
        interval_ms: u32,
    },
    /// Device battery, diagnostics, and restart
    Diagnostics { action: String },
    /// Forward device debugserver (RSD) to local TCP port
    DebugProxy {
        #[arg(long, default_value_t = 0)]
        port: u16,
        #[arg(long, default_value = "127.0.0.1")]
        host: String,
        #[arg(long)]
        bundle_id: Option<String>,
        #[arg(long)]
        binary: Option<PathBuf>,
        /// Launch bundle suspended over the same RSD session after verifying debugproxy
        #[arg(long)]
        launch_suspended: bool,
        /// Locate running PID for bundle over the same RSD session without launching
        #[arg(long)]
        attach_running: bool,
        /// Disable jetsam memory limit when launching suspended
        #[arg(long)]
        disable_memory_limit: bool,
        /// Do not terminate existing instance when launching suspended
        #[arg(long)]
        no_kill_existing: bool,
    },
    /// Launch/attach via native Windows lldb.exe in batch mode
    LldbBatch {
        bundle_id: String,
        #[arg(long)]
        binary: Option<PathBuf>,
        #[arg(long = "break")]
        breakpoints: Vec<String>,
        #[arg(long = "command")]
        commands: Vec<String>,
        #[arg(long, default_value_t = 30.0)]
        timeout: f64,
        #[arg(long)]
        out: Option<PathBuf>,
    },
    /// One-shot AI loop: install -> launch -> syslog/perf/screenshot/sandbox/crash bundle
    Redeploy {
        #[arg(long)]
        ipa: Option<PathBuf>,
        #[arg(long)]
        bundle_id: Option<String>,
        #[arg(long)]
        out_dir: Option<PathBuf>,
        #[arg(long = "symbols")]
        symbols: Vec<PathBuf>,
        #[arg(long, default_value_t = 8.0)]
        duration: f64,
        #[arg(long, default_value_t = 3.0)]
        screenshot_delay: f64,
        #[arg(long, default_value_t = 1280)]
        max_dim: u32,
        /// Uninstall the target and delete its sandbox before installation, even with --no-verify
        #[arg(long)]
        clean: bool,
        #[arg(long)]
        skip_install: bool,
        #[arg(long)]
        no_verify: bool,
        #[arg(long, default_value = "/Documents")]
        sandbox_path: String,
        #[arg(long)]
        no_perf: bool,
        #[arg(long = "arg")]
        args: Vec<String>,
        #[arg(long = "env")]
        env: Vec<String>,
    },
}

#[derive(Subcommand, Debug)]
enum ProfileAction {
    List,
    Install { path: PathBuf },
    Remove { uuid: String },
}

#[derive(Subcommand, Debug)]
enum SandboxAction {
    Ls {
        bundle_id: String,
        #[arg(default_value = "/")]
        remote_path: String,
        #[arg(long)]
        documents: bool,
    },
    Pull {
        bundle_id: String,
        remote_path: String,
        local_dir: PathBuf,
        #[arg(long)]
        documents: bool,
    },
    Push {
        bundle_id: String,
        local_path: PathBuf,
        remote_path: String,
        #[arg(long)]
        documents: bool,
    },
}

#[derive(Subcommand, Debug)]
enum CrashAction {
    List {
        #[arg(long)]
        filter: Option<String>,
    },
    Pull {
        #[arg(long)]
        out: PathBuf,
        #[arg(long = "match")]
        match_text: Option<String>,
        #[arg(long, default_value = "/")]
        entry: String,
        #[arg(long)]
        erase: bool,
    },
    Clear {
        #[arg(long = "match")]
        match_text: Option<String>,
    },
    Symbolicate {
        ips: PathBuf,
        #[arg(long = "symbols")]
        symbols: Vec<PathBuf>,
        #[arg(long)]
        all_threads: bool,
        #[arg(long)]
        out: Option<PathBuf>,
    },
}

async fn dispatch(cli: &Cli) -> Result<(String, Value, i32), AppError> {
    let udid = cli.udid.as_deref();

    // Auto-detect missing Apple USB driver / AMDS before any device-touching command
    let needs_device = !matches!(
        &cli.cmd,
        Commands::Doctor { .. }
            | Commands::SetupDriver { .. }
            | Commands::VerifyIpa { .. }
            | Commands::Crash {
                action: CrashAction::Symbolicate { .. }
            }
    );
    if needs_device && cfg!(windows) {
        let tcp = doctor::check_usbmuxd();
        if !tcp.ok {
            let env_auto = std::env::var("XCROSS_AUTO_SETUP_DRIVER")
                .map(|v| matches!(v.trim().to_lowercase().as_str(), "1" | "true" | "yes"))
                .unwrap_or(false);
            if cli.auto_setup || env_auto {
                let res = doctor::ensure_driver_ready("auto", true, false, false);
                if !res.ok {
                    return Err(AppError::new(
                        exit_code::DRIVER_AMDS_ERROR,
                        format!("自动安装/启动 Apple Mobile Device Support 失败: {}", res.detail),
                    )
                    .with_hint("请运行 setup-driver --yes 检查安装日志，或确认已放行 UAC 权限弹窗。"));
                }
            } else if !cli.json && std::io::stdin().is_terminal() {
                let res = doctor::ensure_driver_ready("auto", false, true, false);
                if !res.ok {
                    return Err(AppError::new(
                        exit_code::DRIVER_AMDS_ERROR,
                        format!("Apple USB 驱动 / AMDS 未就绪: {}", res.detail),
                    )
                    .with_hint("请运行 setup-driver --yes 或追加 --auto-setup 自动安装驱动。"));
                }
            }
        }
    }

    match &cli.cmd {
        Commands::Doctor { fix, yes, source } => {
            if *fix {
                let res = doctor::ensure_driver_ready(
                    source,
                    *yes || cli.auto_setup,
                    !cli.json,
                    false,
                );
                let ready = res.doctor.ready_for_usb;
                let mut val = serde_json::to_value(&res.doctor).unwrap();
                if let Some(obj) = val.as_object_mut() {
                    obj.insert(
                        "fix_result".into(),
                        json!({
                            "ok": res.ok,
                            "action": res.action,
                            "method": res.method,
                            "detail": res.detail,
                            "install_rc": res.install_rc,
                            "install_output": res.install_output,
                        }),
                    );
                }
                let code = if ready {
                    exit_code::OK
                } else {
                    exit_code::DRIVER_AMDS_ERROR
                };
                Ok(("doctor".into(), val, code))
            } else {
                let rep = doctor::run_doctor();
                let code = if rep.ready_for_usb {
                    exit_code::OK
                } else {
                    exit_code::DRIVER_AMDS_ERROR
                };
                Ok(("doctor".into(), serde_json::to_value(rep).unwrap(), code))
            }
        }
        Commands::SetupDriver {
            source,
            yes,
            check_only,
        } => {
            let res = doctor::ensure_driver_ready(
                source,
                *yes || cli.auto_setup,
                !cli.json,
                *check_only,
            );
            let code = if res.ok {
                exit_code::OK
            } else {
                exit_code::DRIVER_AMDS_ERROR
            };
            Ok(("setup-driver".into(), serde_json::to_value(res).unwrap(), code))
        }
        Commands::Devices => {
            let devs = device::list_devices().await?;
            Ok(("devices".into(), serde_json::to_value(devs).unwrap(), exit_code::OK))
        }
        Commands::Info => {
            let info = device::get_device_info(udid).await?;
            Ok(("info".into(), info, exit_code::OK))
        }
        Commands::Prepare {
            no_dev_mode,
            no_tunnel_test,
            ddi_dir,
        } => {
            let res = device::prepare_device(
                udid,
                !*no_dev_mode,
                !*no_tunnel_test,
                ddi_dir.as_deref(),
            )
            .await?;
            let ready = res.get("ready").and_then(|v| v.as_bool()).unwrap_or(false);
            let code = if ready {
                exit_code::OK
            } else {
                exit_code::DDI_OR_TUNNEL_ERROR
            };
            Ok(("prepare".into(), res, code))
        }
        Commands::MountDdi { ddi_dir } => {
            let res = device::mount_ddi(udid, ddi_dir.as_deref()).await?;
            Ok(("mount-ddi".into(), res, exit_code::OK))
        }
        Commands::VerifyIpa { ipa: ipa_path, target_udid } => {
            let insp = ipa::inspect_ipa_or_app(ipa_path, target_udid.as_deref().or(udid))
                .map_err(|e| AppError::new(exit_code::SIGNING_ERROR, e))?;
            let code = if insp.installable {
                exit_code::OK
            } else {
                exit_code::SIGNING_ERROR
            };
            Ok(("verify-ipa".into(), serde_json::to_value(insp).unwrap(), code))
        }
        Commands::Profile { action } => {
            let val = match action {
                ProfileAction::List => services::list_profiles(udid).await?,
                ProfileAction::Install { path } => services::install_profile(path, udid).await?,
                ProfileAction::Remove { uuid } => services::remove_profile(uuid, udid).await?,
            };
            Ok(("profile".into(), val, exit_code::OK))
        }
        Commands::Apps { all, filter } => {
            let val = services::list_apps(udid, !*all, filter.as_deref()).await?;
            Ok(("apps".into(), val, exit_code::OK))
        }
        Commands::Install {
            ipa,
            no_verify,
            clean,
        } => {
            let val = services::install_app(ipa, udid, !*no_verify, *clean).await?;
            Ok(("install".into(), val, exit_code::OK))
        }
        Commands::Uninstall { bundle_id } => {
            let val = services::uninstall_app(bundle_id, udid).await?;
            Ok(("uninstall".into(), val, exit_code::OK))
        }
        Commands::Ps { filter } => {
            let val = services::list_processes(udid, filter.as_deref()).await?;
            Ok(("ps".into(), val, exit_code::OK))
        }
        Commands::Kill {
            target,
            expect_bundle_id,
        } => {
            let val = services::kill_process(target, expect_bundle_id.as_deref(), udid).await?;
            Ok(("kill".into(), val, exit_code::OK))
        }
        Commands::Launch {
            bundle_id,
            args,
            env,
            no_kill_existing,
            wait_for_debugger,
            disable_memory_limit,
        } => {
            let val = services::launch_app(
                bundle_id,
                udid,
                args,
                env,
                !*no_kill_existing,
                *wait_for_debugger,
                *disable_memory_limit,
            )
            .await?;
            Ok(("launch".into(), val, exit_code::OK))
        }
        Commands::Syslog {
            process,
            match_pat,
            exclude,
            duration,
            until_pattern,
            max_lines,
            out,
            text,
        } => {
            let val = services::collect_syslog(
                udid,
                process.as_deref(),
                match_pat.as_deref(),
                exclude.as_deref(),
                *duration,
                until_pattern.as_deref(),
                *max_lines,
                out.as_deref(),
                !*text,
                !cli.json && out.is_none(),
            )
            .await?;
            Ok(("syslog".into(), val, exit_code::OK))
        }
        Commands::Screenshot {
            out,
            max_dim,
            thumb_out,
        } => {
            let val = services::capture_screenshot(out, udid, *max_dim, thumb_out.as_deref()).await?;
            Ok(("screenshot".into(), val, exit_code::OK))
        }
        Commands::Sandbox { action } => {
            let val = match action {
                SandboxAction::Ls {
                    bundle_id,
                    remote_path,
                    documents,
                } => services::sandbox_ls(bundle_id, remote_path, udid, *documents).await?,
                SandboxAction::Pull {
                    bundle_id,
                    remote_path,
                    local_dir,
                    documents,
                } => services::sandbox_pull(bundle_id, remote_path, local_dir, udid, *documents).await?,
                SandboxAction::Push {
                    bundle_id,
                    local_path,
                    remote_path,
                    documents,
                } => services::sandbox_push(bundle_id, local_path, remote_path, udid, *documents).await?,
            };
            Ok(("sandbox".into(), val, exit_code::OK))
        }
        Commands::Crash { action } => {
            let val = match action {
                CrashAction::List { filter } => {
                    json!(services::crash_list(udid, filter.as_deref()).await?)
                }
                CrashAction::Pull {
                    out,
                    match_text,
                    entry,
                    erase,
                } => services::crash_pull(out, udid, match_text.as_deref(), Some(entry.as_str()), *erase).await?,
                CrashAction::Clear { match_text } => {
                    services::crash_clear(udid, match_text.as_deref()).await?
                }
                CrashAction::Symbolicate {
                    ips,
                    symbols,
                    all_threads,
                    out,
                } => {
                    let sym = symbolizer::symbolicate_ips(ips, symbols, *all_threads)
                        .map_err(|e| AppError::new(exit_code::GENERAL_ERROR, e))?;
                    if let Some(o) = out {
                        if let Some(p) = o.parent() {
                            let _ = std::fs::create_dir_all(p);
                        }
                        let _ = std::fs::write(o, &sym.text_summary);
                    }
                    serde_json::to_value(sym).unwrap()
                }
            };
            Ok(("crash".into(), val, exit_code::OK))
        }
        Commands::Perf {
            process,
            pid,
            duration,
            interval_ms,
        } => {
            let val = services::sample_perf(udid, process.as_deref(), *pid, *duration, *interval_ms).await?;
            Ok(("perf".into(), val, exit_code::OK))
        }
        Commands::Diagnostics { action } => {
            let val = services::diagnostics_action(action, udid).await?;
            Ok(("diagnostics".into(), val, exit_code::OK))
        }
        Commands::DebugProxy {
            port,
            host,
            bundle_id,
            binary,
            launch_suspended,
            attach_running,
            disable_memory_limit,
            no_kill_existing,
        } => {
            let val = services::run_debug_proxy(
                udid,
                host,
                *port,
                bundle_id.as_deref(),
                binary.as_deref(),
                *launch_suspended,
                *attach_running,
                *disable_memory_limit,
                *no_kill_existing,
                cli.json,
            )
            .await?;
            Ok(("debug-proxy".into(), val, exit_code::OK))
        }
        Commands::LldbBatch {
            bundle_id,
            binary,
            breakpoints,
            commands,
            timeout,
            out,
        } => {
            let val = services::run_lldb_batch(
                bundle_id,
                udid,
                binary.as_deref(),
                breakpoints,
                commands,
                *timeout,
                out.as_deref(),
            )
            .await?;
            let rc = val.get("returncode").and_then(|v| v.as_i64()).unwrap_or(1);
            Ok((
                "lldb-batch".into(),
                val,
                if rc == 0 {
                    exit_code::OK
                } else {
                    exit_code::GENERAL_ERROR
                },
            ))
        }
        Commands::Redeploy {
            ipa,
            bundle_id,
            out_dir,
            symbols,
            duration,
            screenshot_delay,
            max_dim,
            clean,
            skip_install,
            no_verify,
            sandbox_path,
            no_perf,
            args,
            env,
        } => {
            let val = services::run_redeploy_bundle(
                ipa.as_deref(),
                bundle_id.as_deref(),
                udid,
                out_dir.as_deref(),
                symbols,
                *duration,
                *screenshot_delay,
                *max_dim,
                *clean,
                *skip_install,
                !*no_verify,
                if sandbox_path.is_empty() {
                    None
                } else {
                    Some(sandbox_path.as_str())
                },
                !*no_perf,
                args,
                env,
            )
            .await?;
            let code = val
                .get("exit_code")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as i32;
            Ok(("redeploy".into(), val, code))
        }
    }
}

#[tokio::main]
async fn main() {
    let cli = Cli::parse();
    let code = match dispatch(&cli).await {
        Ok((cmd, data, code)) => {
            if cli.json {
                let env = CommandEnvelope {
                    ok: code == exit_code::OK,
                    command: cmd,
                    exit_code: code,
                    data,
                };
                println!("{}", serde_json::to_string_pretty(&env).unwrap());
            } else if cmd == "crash" && data.get("text_summary").is_some() {
                println!(
                    "{}",
                    data.get("text_summary").and_then(|v| v.as_str()).unwrap_or("")
                );
            } else {
                println!("{}", serde_json::to_string_pretty(&data).unwrap());
            }
            code
        }
        Err(err) => {
            if cli.json {
                println!("{}", serde_json::to_string_pretty(&err.to_json_value()).unwrap());
            } else {
                eprintln!("[FAIL][code={}] {}", err.code, err.message);
                if let Some(h) = &err.hint {
                    eprintln!("[HINT] {h}");
                }
            }
            err.code
        }
    };
    std::process::exit(code);
}
