"""CPU Hardware PMC/PMI (`tk=1`/`tk=2`) configuration and device capability probe.

Device-agnostic across Apple Silicon iPhones and iPads (A12–A19+, M1–M4):
- `DeviceInfoService.kpepDatabase` returns a binary plist containing the connected
  SoC's PMU event database (aliases, fixed/configurable masks, event selectors).
- `DeviceInfoService.allAnalysisModes` returns the connected SoC's Recount
  specification array (`bottleneck`, `characteristics`, `metrics` + platform formulas).
- `CoreProfileSessionTap` supports both timer-sampled hardware PMCs (`tk=1`, `ta=[[0],[2],[4,...]]`)
  and hardware-cycle PMI callstack/PMC sampling (`tk=2`, `pmiem`, `pmiet`).
"""

from __future__ import annotations

import json
import plistlib
import uuid
from typing import Any, Optional

from . import cpu_counters, gpu_catalog, gpu_counters, target

DEFAULT_PMI_EVENT = "CORE_ACTIVE_CYCLE"
DEFAULT_PMI_THRESHOLD = 1_000_000
PMI_TRIGGER_KIND = 2
KDEBUG_TRIGGER_KIND = 3

# Literal Apple key spelling observed in DVTInstrumentsFoundation DTKTraceTapConfig.
RECOUNT_ANALYSIS_MODE_KEY = "recount-configuation-analysis-mode"

KEY_DTX_SERVICES: dict[str, str] = {
    "activityTraceTap": "com.apple.instruments.server.services.activitytracetap",
    "coreProfileSessionTap": "com.apple.instruments.server.services.coreprofilesessiontap",
    "coreProfilePmc": "com.apple.instruments.server.services.coreprofilesessiontap.pmc",
    "coreProfilePmi": "com.apple.instruments.server.services.coreprofilesessiontap.pmi",
    "gpu": "com.apple.instruments.server.services.gpu",
    "gpuCounters": "com.apple.instruments.server.services.gpu.counters",
    "gpuAps": "com.apple.instruments.server.services.gpu.counters.aps",
    "gpuMultiSource": "com.apple.instruments.server.services.gpu.counters.multisources",
    "gpuPerfState": "com.apple.instruments.server.services.gpu.performancestate",
    "gpuShaderProfiler": "com.apple.instruments.server.services.gpu.shaderprofiler",
    "hitchesRecording": "com.apple.instruments.server.services.hitches.recording",
    "processorTrace": "com.apple.instruments.server.services.processortrace",
    "sysmontap": "com.apple.instruments.server.services.sysmontap",
    "graphics": "com.apple.instruments.server.services.graphics.opengl",
    "networking": "com.apple.instruments.server.services.networking",
    "energyMonitor": "com.apple.xcode.debug-gauge-data-providers.Energy",
    "vmTracking": "com.apple.instruments.server.services.vmtracking",
    "leaks": "com.apple.instruments.server.services.remoteleaks",
    "allocations": "com.apple.instruments.server.services.objectalloc",
}


def parse_kpep_database(raw: Any, *, include_all_events: bool = False) -> dict[str, Any]:
    """Decode `DeviceInfoService.kpepDatabase` binary plist into a concise PMU summary."""
    parsed = plistlib.loads(raw) if isinstance(raw, (bytes, bytearray)) else raw
    if not isinstance(parsed, dict):
        return {}
    sys_part = parsed.get("system") if isinstance(parsed.get("system"), dict) else {}
    cpu = sys_part.get("cpu") if isinstance(sys_part.get("cpu"), dict) else sys_part
    events_map = cpu.get("events") if isinstance(cpu.get("events"), dict) else {}
    aliases_map = cpu.get("aliases") if isinstance(cpu.get("aliases"), dict) else {}
    event_names = sorted(str(k) for k in events_map.keys())
    kpep_norm = cpu_counters.parse_kpep_raw(parsed)
    out: dict[str, Any] = {
        "name": str(parsed.get("name") or ""),
        "version": parsed.get("version"),
        "architecture": str(cpu.get("architecture") or ""),
        "marketingName": str(cpu.get("marketing_name") or ""),
        "fixedCounters": cpu.get("fixed_counters"),
        "configCounters": cpu.get("config_counters"),
        "fixedCounterCount": kpep_norm["fixedCount"],
        "configCounterCount": kpep_norm["configCount"],
        "eventCount": len(event_names),
        "aliases": sorted(str(k) for k in aliases_map.keys()),
        "aliasMap": kpep_norm["aliases"],
        "defaultCycleEvent": cpu_counters.resolve_default_cycle_event(kpep_norm),
        "sampleEvents": event_names[:20],
    }
    if include_all_events:
        out["events"] = event_names
        out["eventDetails"] = {
            name: {
                k: v
                for k, v in (
                    ("number", info.get("number")),
                    ("description", info.get("description")),
                    ("fixedCounter", info.get("fixedCounter")),
                )
                if v not in (None, "")
            }
            for name, info in sorted(kpep_norm["events"].items())
        }
    return out


def parse_analysis_modes(raw: Any) -> dict[str, Any]:
    """Decode `DeviceInfoService.allAnalysisModes` JSON array into silicon + modes summary."""
    modes = cpu_counters.parse_analysis_modes_raw(raw)
    if not modes:
        return {"silicon": {}, "modes": []}
    silicon: dict[str, Any] = {}
    parsed_modes: list[dict[str, Any]] = []
    for entry in modes:
        if not silicon and isinstance(entry.get("silicon"), dict):
            sil = entry["silicon"]
            silicon = {
                "platform": str(sil.get("platform") or ""),
                "marketingName": str(sil.get("marketingName") or ""),
                "cpmu": sil.get("cpmu") if isinstance(sil.get("cpmu"), dict) else {},
            }
        spec = entry.get("specification") if isinstance(entry.get("specification"), dict) else {}
        ev = entry.get("eventDictionary") if isinstance(entry.get("eventDictionary"), dict) else {}
        names_to_events = ev.get("namesToEvents") if isinstance(ev.get("namesToEvents"), dict) else {}
        submodes = [
            str(m.get("name"))
            for m in (spec.get("modes") or [])
            if isinstance(m, dict) and m.get("name")
        ]
        parsed_modes.append(
            {
                "name": str(spec.get("name") or ""),
                "displayName": str(spec.get("displayName") or ""),
                "eventCount": len(names_to_events),
                "submodes": submodes,
            }
        )
    return {"silicon": silicon, "modes": parsed_modes}


def summarize_capabilities(supported_identifiers: dict[str, Any]) -> dict[str, Any]:
    """Map raw DTX `supported_identifiers` onto clean capability flags."""
    caps: dict[str, Any] = {}
    for label, ident in KEY_DTX_SERVICES.items():
        val = supported_identifiers.get(ident)
        caps[label] = int(val) if isinstance(val, int) else (bool(val) if val is not None else False)
    return caps


def build_pmi_trigger(
    event_mnemonic: str = DEFAULT_PMI_EVENT,
    threshold: int = DEFAULT_PMI_THRESHOLD,
    *,
    callstack_depth: int = 128,
    recount_mode: Optional[str] = None,
    pmc_events: Optional[list[str]] = None,
    callstacks: bool = True,
    uuid_str: Optional[str] = None,
) -> dict[str, Any]:
    """Build a verified `CoreProfileSessionTap` hardware PMI trigger (`tk=2`)."""
    mnemonic = str(event_mnemonic or "").strip()
    if not mnemonic:
        raise ValueError("PMI 事件名不能为空")
    thresh = int(threshold)
    if thresh < 10_000:
        raise ValueError("PMI 周期阈值过小（最小 10000），避免设备中断风暴")
    actions: list[list[Any]] = []
    if pmc_events:
        actions.extend([[0], [2]])
    if callstacks:
        actions.append([1, 1, 0])
    if pmc_events:
        for ev in pmc_events:
            if str(ev).strip():
                actions.append([4, str(ev).strip(), "", 0])
    if not actions:
        actions = [[1, 1, 0]]
    trigger: dict[str, Any] = {
        "tk": PMI_TRIGGER_KIND,
        "pmiem": mnemonic,
        "pmiet": thresh,
        "ta": actions,
        "csd": int(callstack_depth),
        "uuid": uuid_str or str(uuid.uuid4()),
    }
    if recount_mode:
        trigger[RECOUNT_ANALYSIS_MODE_KEY] = str(recount_mode)
    return trigger


def apply_pmi_trigger(
    tap: Any,
    *,
    event_mnemonic: str = DEFAULT_PMI_EVENT,
    threshold: int = DEFAULT_PMI_THRESHOLD,
    callstack_depth: int = 128,
    recount_mode: Optional[str] = None,
    pmc_events: Optional[list[str]] = None,
    callstacks: bool = True,
) -> dict[str, Any]:
    """Configure a `CoreProfileSessionTap` instance to use hardware PMI (`tk=2`) instead of timer (`tk=1`)."""
    trigger = build_pmi_trigger(
        event_mnemonic=event_mnemonic,
        threshold=threshold,
        callstack_depth=callstack_depth,
        recount_mode=recount_mode,
        pmc_events=pmc_events,
        callstacks=callstacks,
    )
    triggers = [t for t in tap._config.get("tc", []) if t.get("tk") != 1]
    triggers.insert(0, trigger)
    tap._config["tc"] = triggers
    return trigger


def apply_pmc_trigger(
    tap: Any,
    events: list[str],
    *,
    interval_ns: int = 5_000_000,
    callstacks: bool = False,
    callstack_depth: int = 128,
    recount_mode: Optional[str] = None,
) -> dict[str, Any]:
    """Configure a `CoreProfileSessionTap` timer trigger (`tk=1`) with hardware PMC events (`ta=[4,...]`)."""
    trigger = cpu_counters.build_pmc_trigger(
        events,
        mode="timer",
        interval_ns=interval_ns,
        callstacks=callstacks,
        callstack_depth=callstack_depth,
        recount_mode=recount_mode,
    )
    triggers = [t for t in tap._config.get("tc", []) if t.get("tk") != 1]
    triggers.insert(0, trigger)
    tap._config["tc"] = triggers
    return trigger


def _make_device_info_ext_cls():
    from pymobiledevice3.dtx import DTXService, dtx_method

    class DeviceInfoExt(DTXService):
        IDENTIFIER = "com.apple.instruments.server.services.deviceinfo"

        @dtx_method("allAnalysisModes")
        async def all_analysis_modes(self): ...

        @dtx_method("kpepDatabase")
        async def kpep_database(self): ...

        @dtx_method("hardwareInformation")
        async def hardware_information(self): ...

        @dtx_method("systemInformation")
        async def system_information(self): ...

    return DeviceInfoExt


async def query_raw_pmu_databases(dvt: Any) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch raw parsed `kpepDatabase` and `allAnalysisModes` from the connected device."""
    di_cls = _make_device_info_ext_cls()
    di = await dvt.dtx.open_channel(di_cls)
    kpep_norm: Optional[dict[str, Any]] = None
    modes_raw: list[dict[str, Any]] = []
    try:
        try:
            kpep_norm = cpu_counters.parse_kpep_raw(await di.kpep_database())
        except Exception:
            kpep_norm = None
        try:
            modes_raw = cpu_counters.parse_analysis_modes_raw(await di.all_analysis_modes())
        except Exception:
            modes_raw = []
    finally:
        await dvt.dtx.cancel_channel(di._channel)
    return kpep_norm, modes_raw


async def query_pmu_catalog(dvt: Any, *, include_all_events: bool = False) -> dict[str, Any]:
    """Query `kpepDatabase`, `allAnalysisModes`, and DTX capabilities from a live `DvtProvider`."""
    supported = dict(getattr(dvt.dtx, "supported_identifiers", None) or {})
    di_cls = _make_device_info_ext_cls()
    di = await dvt.dtx.open_channel(di_cls)
    try:
        kpep_data: dict[str, Any] = {}
        modes_data: dict[str, Any] = {"silicon": {}, "modes": []}
        submodes_list: list[dict[str, Any]] = []
        hardware: dict[str, Any] = {}
        try:
            kpep_data = parse_kpep_database(
                await di.kpep_database(), include_all_events=include_all_events
            )
        except Exception as exc:
            kpep_data = {"error": f"{type(exc).__name__}: {exc}"}
        try:
            raw_modes = await di.all_analysis_modes()
            modes_data = parse_analysis_modes(raw_modes)
            submodes_list = cpu_counters.list_recount_submodes(raw_modes)
        except Exception as exc:
            modes_data = {"silicon": {}, "modes": [], "error": f"{type(exc).__name__}: {exc}"}
        try:
            hw = await di.hardware_information()
            if isinstance(hw, dict):
                hardware = {
                    k: hw[k]
                    for k in (
                        "numberOfPhysicalCpus",
                        "numberOfCpus",
                        "hwCPUtype",
                        "hwCPUsubtype",
                        "hwCPU64BitCapable",
                    )
                    if k in hw
                }
                pt = hw.get("ProcessorTraceState")
                if isinstance(pt, dict):
                    hardware["processorTrace"] = {
                        k: pt[k]
                        for k in ("HWSupported", "Streaming", "ProdTraceSupported", "DevTraceSupported")
                        if k in pt
                    }
        except Exception:
            pass
    finally:
        await dvt.dtx.cancel_channel(di._channel)

    return {
        "capabilities": summarize_capabilities(supported),
        "supportedIdentifierCount": len(supported),
        "hardware": hardware,
        "silicon": modes_data.get("silicon") or {},
        "analysisModes": modes_data.get("modes") or [],
        "recountSubmodes": submodes_list,
        "kpep": kpep_data,
    }


async def probe_device(
    udid: Optional[str] = None,
    *,
    wireless: bool = False,
    remote_address: Optional[tuple[str, int]] = None,
) -> dict[str, Any]:
    """Read-only hardware & Instruments capability probe (no app config required)."""
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider

    use_wireless = bool(wireless or remote_address is not None)
    if use_wireless:
        selected_udid = udid
        osversion = ""
        osbuild = ""
        product_type = ""
    else:
        meta = await target.usb_device_meta(udid)
        selected_udid = meta["udid"]
        osversion = meta["ios"]
        osbuild = meta["osbuild"]
        product_type = meta["productType"]

    async with target.connect_rsd(
        selected_udid, wireless=use_wireless, remote_address=remote_address
    ) as (rsd, transport):
        if use_wireless:
            rmeta = target.rsd_device_meta(rsd)
            osversion = rmeta["ios"]
            osbuild = rmeta["osbuild"]
            product_type = rmeta["productType"]
        async with DvtProvider(rsd) as dvt:
            catalog = await query_pmu_catalog(dvt, include_all_events=True)
            gpu_info: list[dict[str, Any]] = []
            if catalog["capabilities"].get("gpu"):
                try:
                    gpu_info = await gpu_counters.query_gpu_info(dvt)
                except Exception as exc:
                    gpu_info = [{"error": f"{type(exc).__name__}: {exc}"}]

    caps = catalog["capabilities"]
    gpu_gen = gpu_var = gpu_rev = None
    if gpu_info and isinstance(gpu_info[0], dict) and isinstance(gpu_info[0].get("gpuConfig"), dict):
        from . import aps_profiles

        gpu_gen, gpu_var, gpu_rev = aps_profiles.resolve_gpu_gen_var_rev(gpu_info[0]["gpuConfig"])
    gpu_cat = gpu_catalog.catalog_summary(gpu_gen=gpu_gen, gpu_var=gpu_var, gpu_rev=gpu_rev)

    tiers = {
        "tier1a_powerProfiler": bool(caps.get("activityTraceTap")),
        "tier1b_thermalKdebug": bool(caps.get("coreProfileSessionTap")),
        "tier1c_animationHitches": bool(caps.get("coreProfileSessionTap")),
        "tier2a_metalSystemTrace": bool(caps.get("coreProfileSessionTap")),
        "tier2b_framePacingAndRawKtrace": bool(caps.get("activityTraceTap") and caps.get("coreProfileSessionTap")),
        "tier3a_gpuInfo": bool(caps.get("gpu")),
        "tier3a_gpuLegacyRdeCounters": any(g.get("supportsLegacyRde") for g in gpu_info if isinstance(g, dict)),
        "tier3a_gpuApsCounters": any(g.get("supportsAps") for g in gpu_info if isinstance(g, dict)),
        "tier3b_cpuHardwarePmi": bool(caps.get("coreProfilePmi")),
        "tier3b_cpuHardwarePmc": bool(caps.get("coreProfilePmc") or caps.get("coreProfileSessionTap")),
    }
    return {
        "device": {
            "productType": product_type,
            "ios": osversion,
            "osbuild": osbuild,
            "transport": transport,
        },
        "tiers": tiers,
        **catalog,
        "gpuInfo": gpu_info,
        "gpuCatalog": gpu_cat,
    }
