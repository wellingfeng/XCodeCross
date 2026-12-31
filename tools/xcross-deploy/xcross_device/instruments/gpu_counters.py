"""DTGPUService (`com.apple.instruments.server.services.gpu`) client and counter unpacker.

Exact Objective-C RPC signatures verified from Xcode 27.2 `DVTInstrumentsFoundation`
and tested live on iOS 26.0.1 (iPhone 16 Plus / A18 / G17A):
- `requestDeviceGPUInfo`
- `enableMultiSourceCounters`
- `enableShaderProfiler`
- `configureAPS:` (`DTGPUAPSConfig`)
- `setAPSCounterConfig:` (`{"Profile": 13|14, "RawCounterGRCs": [...]}`)
- `configureCounters:counterProfile:interval:windowLimit:tracingPID:` (`Q, Q, Q, Q, i`)
- `startCollectingCounters` / `stopCollectingCounters` / `flushRemainingData`
- `enableConsistentGPUPerformanceState:acceleratorID:` / `disableConsistentGPUPerformanceState:`

Supports device-agnostic Apple Silicon GPU profiling across G13..G20+ and legacy RDE GPUs:
- Profile selection (`auto`, `one-pass` P13, `ray-tracing` P14-RT, `shader-timeline` P14-TL,
  `legacy-rde`, `shader-profiler`) with `--aps-config` override preserved.
- Unpacks raw hardware counters from BOTH `src=0` RDE uint64 columns and `src=1` APS USC
  bitstream packets (`tok=10` on G15–G17; `tok=10` + `tok=18` on G18–G19).
- Evaluates verified Xcode 27.2 `GPUPlugin` derived counter ASTs dynamically parameterized by
  the connected device's live `GPUConfigurationVariables` and organizes results into
  Xcode Instruments' 13 GPU functional categories (`gpu_catalog`).
"""

from __future__ import annotations

import asyncio
import json
import plistlib
import struct
from pathlib import Path
from typing import Any, Optional

from . import aps_profiles, gpu_catalog

try:
    from pymobiledevice3.dtx import PInt32, PInt64
except ImportError:  # pragma: no cover - allows offline import without pymobiledevice3
    PInt32 = int  # type: ignore[assignment,misc]
    PInt64 = int  # type: ignore[assignment,misc]

APS_PROFILE_IDS = frozenset({13, 14})
APS_DEFAULT_INTERVAL_NS = 50_000
APS_DEFAULT_WINDOW_LIMIT_NS = 0
LEGACY_DEFAULT_INTERVAL_NS = 1_000_000
LEGACY_DEFAULT_WINDOW_LIMIT_NS = 10_000_000
APS_CONFIG_KEYS = frozenset(
    {
        "Duration",
        "RingBufferSizeInKB",
        "SystemTimePeriod",
        "NumRingBuffers",
        "ProfileControl",
        "KickAndStateTracing",
    }
)
GPU_PROFILE_MODES: tuple[str, ...] = (
    "auto",
    "one-pass",
    "ray-tracing",
    "shader-timeline",
    "legacy-rde",
    "shader-profiler",
)
_NON_SUMMED_RDE_COLS = frozenset(
    {
        "GRC_TIMESTAMP",
        "GRC_ENCODER_ID",
        "GRC_KICK_TRACE_ID",
        "GRC_SAMPLE_TYPE",
        "ms",
    }
)
MAX_GPU_SAMPLES = 20_000


def split_aps_config(
    aps_config: dict[str, Any], selected_profile: int
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    """Split user-supplied APS config into `configureAPS:` (`DTGPUAPSConfig`) and `setAPSCounterConfig:` payloads."""
    aps_runtime: Optional[dict[str, Any]] = None
    if isinstance(aps_config.get("APSConfig"), dict):
        aps_runtime = dict(aps_config["APSConfig"])
    else:
        extracted = {k: aps_config[k] for k in APS_CONFIG_KEYS if k in aps_config}
        if extracted:
            aps_runtime = extracted

    if isinstance(aps_config.get("CounterConfig"), dict):
        counter_cfg = dict(aps_config["CounterConfig"])
    else:
        counter_cfg = {
            k: v
            for k, v in aps_config.items()
            if k not in ("APSConfig", "CounterConfig") and k not in APS_CONFIG_KEYS
        }
    counter_cfg.setdefault("Profile", int(selected_profile))
    return aps_runtime, counter_cfg


def _find_gpu_config_vars(obj: Any, depth: int = 0) -> dict[str, Any]:
    """Locate `GPUConfigurationVariables` inside flat dicts or nested `NSMutableArray` lists."""
    if depth > 4:
        return {}
    if isinstance(obj, dict):
        if isinstance(obj.get("GPUConfigurationVariables"), dict):
            return dict(obj["GPUConfigurationVariables"])
        for val in obj.values():
            found = _find_gpu_config_vars(val, depth + 1)
            if found:
                return found
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found = _find_gpu_config_vars(item, depth + 1)
            if found:
                return found
    return {}


def summarize_gpu_info(raw_info: Any) -> list[dict[str, Any]]:
    """Extract clean, JSON-safe GPU hardware/display/profile metadata from `requestDeviceGPUInfo`."""
    if not isinstance(raw_info, list):
        return []
    devices: list[dict[str, Any]] = []
    for item in raw_info:
        if not isinstance(item, dict):
            continue
        profiles = [int(p) for p in (item.get("supported-counter-profiles") or []) if isinstance(p, int)]
        gpu_vars = _find_gpu_config_vars(item.get("counter-profile-configs"))
        perf = item.get("perf-state") if isinstance(item.get("perf-state"), dict) else {}
        displays_out = []
        for disp in item.get("displays") or []:
            if isinstance(disp, dict):
                entry: dict[str, Any] = {
                    k: disp[k]
                    for k in (
                        "display-id",
                        "width",
                        "height",
                        "pixel-width",
                        "pixel-height",
                        "is-main-display",
                        "max-refresh-rate",
                        "min-refresh-rate",
                    )
                    if k in disp and isinstance(disp[k], (int, float, str, bool))
                }
                if "width" not in entry and "pixel-width" in entry:
                    entry["width"] = entry["pixel-width"]
                if "height" not in entry and "pixel-height" in entry:
                    entry["height"] = entry["pixel-height"]
                displays_out.append(entry)
        wm_bytes = item.get("recommended-max-working-set-size")
        devices.append(
            {
                "deviceName": str(item.get("device-name") or ""),
                "acceleratorId": int(item.get("accelerator-id") or 0),
                "agxTracecodeVersion": str(item.get("agx-tracecode-version") or ""),
                "supportedCounterProfiles": profiles,
                "supportsAps": any(p in APS_PROFILE_IDS for p in profiles),
                "supportsLegacyRde": any(p not in APS_PROFILE_IDS for p in profiles),
                "recommendedMaxWorkingSetMiB": round(wm_bytes / (1024**2), 1)
                if isinstance(wm_bytes, (int, float))
                else None,
                "perfState": {
                    k: perf[k]
                    for k in ("available", "enabled", "level", "min-level", "max-level")
                    if k in perf and isinstance(perf[k], (int, float, str, bool))
                },
                "displays": displays_out,
                "gpuConfig": {
                    k: gpu_vars[k]
                    for k in (
                        "gpu_type",
                        "gpu_gen",
                        "gpu_var",
                        "gpu_rev",
                        "num_cores",
                        "num_frags",
                        "num_gps",
                        "num_mgpus",
                        "num_agcs",
                        "num_l2_banks",
                        "is_sksm",
                        "usc_gen",
                        "core_mask_list",
                        "num_cores_per_ringbuffer",
                    )
                    if k in gpu_vars
                },
            }
        )
    return devices


def load_aps_config(path: Path) -> dict[str, Any]:
    """Load a user-supplied APS counter config dictionary from JSON or plist."""
    raw = path.read_bytes()
    if path.suffix.lower() in (".plist", ".bplist"):
        obj = plistlib.loads(raw)
    else:
        obj = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("APS 配置文件顶层必须是对象/字典")
    return obj


def unpack_raw_counter_buffer(
    blob: bytes,
    *,
    counter_names: Optional[list[str]] = None,
    sample_count: Optional[int] = None,
    start_ticks: int = 0,
    ms_per_tick: float = 125.0 / 3.0 / 1e6,
) -> list[dict[str, Any]]:
    """Unpack packed uint64 GPU counter samples (`GRC_TIMESTAMP`, `GRC_GPU_CYCLES`, ...).

    Only decodes samples when buffer byte length divides cleanly into `uint64` columns.
    """
    if not blob or len(blob) % 8 != 0:
        return []
    total_u64 = len(blob) // 8
    if counter_names:
        cols = len(counter_names)
        if cols <= 0 or total_u64 % cols != 0:
            return []
        rows_count = total_u64 // cols
    elif sample_count and sample_count > 0 and total_u64 % sample_count == 0:
        rows_count = sample_count
        cols = total_u64 // sample_count
        counter_names = [f"counter_{i}" for i in range(cols)]
    else:
        return []

    values = struct.unpack(f"<{total_u64}Q", blob)
    samples: list[dict[str, Any]] = []
    for r in range(min(rows_count, MAX_GPU_SAMPLES)):
        base = r * cols
        entry: dict[str, Any] = {}
        for c, name in enumerate(counter_names):
            entry[name] = values[base + c]
        ts = entry.get("GRC_TIMESTAMP")
        if isinstance(ts, int) and ts >= start_ticks and ms_per_tick > 0:
            entry["ms"] = round((ts - start_ticks) * ms_per_tick, 3)
        samples.append(entry)
    return samples


def compute_derived_ratios(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute deterministic derived counter rates ONLY from present hardware columns."""
    prev_ts: Optional[int] = None
    out: list[dict[str, Any]] = []
    for row in samples:
        derived: dict[str, Any] = dict(row)
        ts = row.get("GRC_TIMESTAMP")
        cycles = row.get("GRC_GPU_CYCLES")
        if isinstance(ts, int) and prev_ts is not None and ts > prev_ts and isinstance(cycles, int):
            dt_ns = ts - prev_ts
            if dt_ns > 0:
                derived["gpuCyclesPerMs"] = round(cycles * 1e6 / dt_ns, 2)
        if isinstance(ts, int):
            prev_ts = ts
        out.append(derived)
    return out


class GPUCounterCollector:
    """Decode `DTGPUService` async notifications (RDE uint64 rows and APS USC bitstreams)."""

    def __init__(
        self,
        *,
        start_ticks: int = 0,
        ms_per_tick: float = 125.0 / 3.0 / 1e6,
        counter_names: Optional[list[str]] = None,
        gpu_gen: Optional[int] = None,
        gpu_var: Optional[int] = None,
        gpu_rev: Optional[int] = None,
        gpu_config: Optional[dict[str, Any]] = None,
    ):
        self.start_ticks = start_ticks
        self.ms_per_tick = ms_per_tick
        self.counter_names = list(counter_names) if counter_names else []
        self.rde_sources: list[list[str]] = []
        self.gpu_config: dict[str, Any] = dict(gpu_config) if isinstance(gpu_config, dict) else {}
        self.gpu_gen = gpu_gen
        self.gpu_var = gpu_var
        self.gpu_rev = gpu_rev
        if self.gpu_config and (self.gpu_gen is None or self.gpu_var is None or self.gpu_rev is None):
            gen, var, rev = aps_profiles.resolve_gpu_gen_var_rev(self.gpu_config)
            if self.gpu_gen is None:
                self.gpu_gen = gen
            if self.gpu_var is None:
                self.gpu_var = var
            if self.gpu_rev is None:
                self.gpu_rev = rev

        self.configure_acks = 0
        self.heartbeat_count = 0
        self.errors: list[dict[str, Any]] = []
        self.raw_packets: list[dict[str, Any]] = []
        self.samples: list[dict[str, Any]] = []
        self.bytes_received = 0

        # Aggregated raw hardware counters across BOTH RDE (`src=0`) and APS (`src=1`)
        self.raw_counter_sums: dict[str, int] = {}
        self._rde_min_ts: Optional[int] = None
        self._rde_max_ts: Optional[int] = None

        self.aps_metadata: dict[str, Any] = {}
        self.aps_decoder_variant: Optional[str] = None
        self.aps_decoder_supported: Optional[bool] = None
        self.aps_chunk_count = 0
        self.aps_bytes_received = 0
        self.aps_decode_errors = 0
        self.aps_token_counts: dict[str, int] = {}
        self.aps_counter_group_packets: dict[str, int] = {}
        self.aps_heartbeat_count = 0
        self.aps_kick_start_count = 0
        self.aps_kick_end_count = 0
        self.aps_timestamp_count = 0
        self.aps_usc_cycles_total = 0
        self._aps_min_sys_tick: Optional[int] = None
        self._aps_max_sys_tick: Optional[int] = None
        self.aps_ring_buffers: dict[int, dict[str, Any]] = {}
        self.aps_timeline: list[dict[str, Any]] = []
        self._aps_last_ts: dict[int, tuple[int, int]] = {}
        self._aps_clock_offset: Optional[int] = None

    def _unpack_rde(self, raw_bytes: bytes, *, source_idx: Optional[int] = None) -> None:
        if not raw_bytes:
            return
        names: Optional[list[str]] = None
        if source_idx is not None and 0 <= source_idx < len(self.rde_sources) and self.rde_sources[source_idx]:
            names = self.rde_sources[source_idx]
        elif self.counter_names:
            names = self.counter_names
        unpacked = unpack_raw_counter_buffer(
            raw_bytes,
            counter_names=names,
            start_ticks=self.start_ticks,
            ms_per_tick=self.ms_per_tick,
        )
        if not unpacked:
            return
        for row in unpacked:
            ts = row.get("GRC_TIMESTAMP")
            if isinstance(ts, int) and ts > 0:
                if self._rde_min_ts is None or ts < self._rde_min_ts:
                    self._rde_min_ts = ts
                if self._rde_max_ts is None or ts > self._rde_max_ts:
                    self._rde_max_ts = ts
            for k, val in row.items():
                if k in _NON_SUMMED_RDE_COLS or not isinstance(val, int):
                    continue
                norm = str(k).lstrip("_").upper()
                self.raw_counter_sums[norm] = self.raw_counter_sums.get(norm, 0) + val
        if len(self.samples) < MAX_GPU_SAMPLES:
            self.samples.extend(unpacked[: MAX_GPU_SAMPLES - len(self.samples)])

    def _decode_aps_buffer(
        self,
        raw_bytes: bytes,
        *,
        ring_buffer: int,
        wire_ts: Optional[int] = None,
    ) -> None:
        if not raw_bytes:
            return
        res = aps_profiles.decode_aps_usc_buffer(
            raw_bytes,
            gpu_gen=self.gpu_gen,
            gpu_var=self.gpu_var,
            gpu_rev=self.gpu_rev,
            start_ticks=self.start_ticks,
            ms_per_tick=self.ms_per_tick,
            ring_buffer=ring_buffer,
            prev_ts=self._aps_last_ts.get(ring_buffer),
        )
        # AGX hardware APS ring buffers stamp `mach_continuous_time()` (includes device sleep),
        # whereas `DTGPUService` packet headers (`wire_ts`) and `start_ticks` use `mach_absolute_time()`.
        if (
            self._aps_clock_offset is None
            and wire_ts is not None
            and wire_ts > 0
            and res["lastTs"] is not None
            and self.ms_per_tick > 0
        ):
            hw_ts = res["lastTs"][0]
            delta_ticks = hw_ts - wire_ts
            self._aps_clock_offset = delta_ticks if abs(delta_ticks) * self.ms_per_tick > 1000.0 else 0
        if self._aps_clock_offset and res["timeline"] and self.start_ticks > 0 and self.ms_per_tick > 0:
            for pt in res["timeline"]:
                aligned_ticks = int(pt["sysTicks"]) - self._aps_clock_offset
                pt["ms"] = (
                    round((aligned_ticks - self.start_ticks) * self.ms_per_tick, 3)
                    if aligned_ticks >= self.start_ticks
                    else None
                )
        self.aps_decoder_supported = bool(res["supported"])
        if res["variant"]:
            self.aps_decoder_variant = str(res["variant"])
        self.aps_chunk_count += int(res["chunks"])
        self.aps_bytes_received += int(res["bytes"])
        self.aps_decode_errors += int(res["decodeErrors"])
        self.aps_heartbeat_count += int(res["heartbeatCount"])
        self.aps_kick_start_count += int(res["kickStartCount"])
        self.aps_kick_end_count += int(res["kickEndCount"])
        self.aps_timestamp_count += int(res["timestampCount"])
        self.aps_usc_cycles_total += int(res.get("uscCycleDeltaTotal") or 0)
        if res.get("minSysTick") is not None:
            mn = int(res["minSysTick"])
            if self._aps_min_sys_tick is None or mn < self._aps_min_sys_tick:
                self._aps_min_sys_tick = mn
        if res.get("maxSysTick") is not None:
            mx = int(res["maxSysTick"])
            if self._aps_max_sys_tick is None or mx > self._aps_max_sys_tick:
                self._aps_max_sys_tick = mx
        if res["lastTs"] is not None:
            self._aps_last_ts[ring_buffer] = res["lastTs"]

        for hash_str, val in (res.get("rawCounterSums") or {}).items():
            self.raw_counter_sums[hash_str] = self.raw_counter_sums.get(hash_str, 0) + int(val)

        for key, count in res["tokenCounts"].items():
            self.aps_token_counts[key] = self.aps_token_counts.get(key, 0) + int(count)
        pkt_total = 0
        for key, count in res["counterGroupPackets"].items():
            c = int(count)
            pkt_total += c
            self.aps_counter_group_packets[key] = self.aps_counter_group_packets.get(key, 0) + c

        rb_entry = self.aps_ring_buffers.setdefault(
            ring_buffer,
            {"chunks": 0, "bytes": 0, "counterPackets": 0, "timestamps": 0, "decodeErrors": 0},
        )
        rb_entry["chunks"] += int(res["chunks"])
        rb_entry["bytes"] += int(res["bytes"])
        rb_entry["counterPackets"] += pkt_total
        rb_entry["timestamps"] += int(res["timestampCount"])
        rb_entry["decodeErrors"] += int(res["decodeErrors"])

        if res["timeline"] and len(self.aps_timeline) < MAX_GPU_SAMPLES:
            remain = MAX_GPU_SAMPLES - len(self.aps_timeline)
            self.aps_timeline.extend(res["timeline"][:remain])

    def _handle_metadata_msg(self, payload: list[Any]) -> None:
        # msgType=8: [8, ts, accelID, profile, [configDict, ...]]
        profile = payload[3] if len(payload) > 3 and isinstance(payload[3], int) else None
        raw_cfgs = payload[4] if len(payload) > 4 else None
        entries = raw_cfgs if isinstance(raw_cfgs, list) else ([raw_cfgs] if isinstance(raw_cfgs, dict) else [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            rde = entry.get("RDERawCounters")
            if isinstance(rde, list):
                parsed_sources: list[list[str]] = []
                for src_cols in rde:
                    if isinstance(src_cols, list):
                        parsed_sources.append([str(c) for c in src_cols])
                if parsed_sources:
                    self.rde_sources = parsed_sources
                    if not self.counter_names and parsed_sources[0]:
                        self.counter_names = list(parsed_sources[0])
            gpu_vars = entry.get("GPUConfigurationVariables")
            if isinstance(gpu_vars, dict):
                self.gpu_config.update(gpu_vars)
                gen, var, rev = aps_profiles.resolve_gpu_gen_var_rev(self.gpu_config)
                if self.gpu_gen is None and gen is not None:
                    self.gpu_gen = gen
                if self.gpu_var is None and var is not None:
                    self.gpu_var = var
                if self.gpu_rev is None and rev is not None:
                    self.gpu_rev = rev
            meta: dict[str, Any] = dict(self.aps_metadata)
            if profile is not None:
                meta["profile"] = profile
            for src_key, dst_key in (
                ("CountPeriod", "countPeriod"),
                ("PulsePeriod", "pulsePeriod"),
                ("SystemTimePeriod", "systemTimePeriod"),
            ):
                if isinstance(entry.get(src_key), int):
                    meta[dst_key] = entry[src_key]
            if self.rde_sources:
                meta["rdeCounterCount"] = len(self.rde_sources[0])
                meta["rdeSourceCount"] = len(self.rde_sources)
            if isinstance(entry.get("APSConfig"), dict):
                aps_cfg = entry["APSConfig"]
                meta["apsConfig"] = {
                    k: aps_cfg[k]
                    for k in ("RingBufferSizeInKB", "BufferSizeInKB", "SystemTimePeriod", "SyncDrainMode")
                    if k in aps_cfg and isinstance(aps_cfg[k], (int, float, str, bool))
                }
            self.aps_metadata = meta

    def evaluate_derived(self, *, duration_s: Optional[float] = None) -> Optional[dict[str, Any]]:
        """Evaluate verified Xcode 27.2 GPU derived counter ASTs from collected raw hardware sums."""
        if not self.raw_counter_sums:
            return None
        delta_s: Optional[float] = None
        if (
            self._aps_min_sys_tick is not None
            and self._aps_max_sys_tick is not None
            and self._aps_max_sys_tick > self._aps_min_sys_tick
            and self.ms_per_tick > 0
        ):
            delta_s = (self._aps_max_sys_tick - self._aps_min_sys_tick) * self.ms_per_tick / 1000.0
        elif (
            self._rde_min_ts is not None
            and self._rde_max_ts is not None
            and self._rde_max_ts > self._rde_min_ts
            and self.ms_per_tick > 0
        ):
            delta_s = (self._rde_max_ts - self._rde_min_ts) * self.ms_per_tick / 1000.0
        elif duration_s is not None and duration_s > 0:
            delta_s = float(duration_s)

        gpu_cycles: Optional[float] = None
        rde_cycles = self.raw_counter_sums.get("GRC_GPU_CYCLES")
        if isinstance(rde_cycles, int) and rde_cycles > 0:
            gpu_cycles = float(rde_cycles)
        elif self.aps_usc_cycles_total > 0:
            gpu_cycles = float(self.aps_usc_cycles_total)

        cfg = dict(self.gpu_config)
        if self.gpu_gen is not None and "gpu_gen" not in cfg:
            cfg["gpu_gen"] = self.gpu_gen
        if self.gpu_var is not None and "gpu_var" not in cfg:
            cfg["gpu_var"] = self.gpu_var
        if self.gpu_rev is not None and "gpu_rev" not in cfg:
            cfg["gpu_rev"] = self.gpu_rev

        res = gpu_catalog.evaluate_gpu_derived_counters(
            self.raw_counter_sums,
            gpu_config=cfg,
            delta_seconds=delta_s,
            gpu_cycles=gpu_cycles,
            ms_per_tick=self.ms_per_tick,
        )
        if res["derivedCount"] == 0:
            return None
        return res

    def aps_summary(self) -> Optional[dict[str, Any]]:
        """Summarize decoded APS USC telemetry when APS buffers or metadata were observed."""
        if not (self.aps_chunk_count or self.aps_bytes_received or self.aps_metadata):
            return None
        sorted_groups = {
            k: self.aps_counter_group_packets[k]
            for k in sorted(self.aps_counter_group_packets, key=lambda x: int(x))
        }
        sorted_tokens = {
            k: self.aps_token_counts[k]
            for k in sorted(self.aps_token_counts, key=lambda x: int(x))
        }
        freqs = [
            float(pt["gpuFreqMHz"])
            for pt in self.aps_timeline
            if isinstance(pt.get("gpuFreqMHz"), (int, float))
        ]
        freq_summary = (
            {
                "min": round(min(freqs), 2),
                "avg": round(sum(freqs) / len(freqs), 2),
                "max": round(max(freqs), 2),
                "samples": len(freqs),
            }
            if freqs
            else None
        )
        summary: dict[str, Any] = {
            "decoderSupported": self.aps_decoder_supported,
            "decoderVariant": self.aps_decoder_variant,
            "chunks": self.aps_chunk_count,
            "bytes": self.aps_bytes_received,
            "totalTokens": sum(self.aps_token_counts.values()),
            "tokenCounts": sorted_tokens,
            "counterGroupPackets": sorted_groups,
            "totalCounterPackets": sum(sorted_groups.values()),
            "rawCountersDecoded": len(self.raw_counter_sums),
            "heartbeatCount": self.aps_heartbeat_count,
            "kickStartCount": self.aps_kick_start_count,
            "kickEndCount": self.aps_kick_end_count,
            "timestampCount": self.aps_timestamp_count,
            "decodeErrors": self.aps_decode_errors,
            "ringBuffers": {str(rb): self.aps_ring_buffers[rb] for rb in sorted(self.aps_ring_buffers)},
        }
        if freq_summary is not None:
            summary["gpuFreqMHz"] = freq_summary
        if self._aps_clock_offset:
            summary["clockOffsetTicks"] = self._aps_clock_offset
        for k in ("countPeriod", "pulsePeriod", "systemTimePeriod", "rdeCounterCount", "rdeSourceCount", "apsConfig"):
            if k in self.aps_metadata:
                summary[k] = self.aps_metadata[k]
        return summary

    def handle_notification(self, payload: Any) -> None:
        # Heartbeat: [3, mach_abs_time]
        if isinstance(payload, list) and len(payload) == 2 and payload[0] == 3:
            self.heartbeat_count += 1
            return

        # Configure ack: [2, mach_abs_time]
        if isinstance(payload, list) and len(payload) == 2 and payload[0] == 2:
            self.configure_acks += 1
            return

        # NSError notification from DTGPUService
        if hasattr(payload, "code") and hasattr(payload, "domain"):
            user_info = getattr(payload, "user_info", None) or {}
            desc = (
                user_info.get("NSLocalizedDescription")
                if isinstance(user_info, dict)
                else str(user_info)
            )
            self.errors.append(
                {
                    "code": int(getattr(payload, "code", -1)),
                    "domain": str(getattr(payload, "domain", "")),
                    "description": str(desc or ""),
                }
            )
            return

        if isinstance(payload, dict) and "counters" in payload and isinstance(payload["counters"], list):
            if not self.counter_names:
                self.counter_names = [str(c) for c in payload["counters"]]
            return

        if not (isinstance(payload, list) and payload):
            return

        msg_type = payload[0] if isinstance(payload[0], int) else -1
        if msg_type == 8:
            self._handle_metadata_msg(payload)
            if len(self.raw_packets) < 256:
                self.raw_packets.append({"msgType": 8, "parts": len(payload)})
            return

        # Multi-source APS / RDE wire message:
        # msgType=9: [9, ts, accelID, sampleType, length, NSData, rb, src]
        # msgType=6: [6, ts, accelID, sampleTypeOrCount, length, NSData, rb, src]
        if msg_type in (6, 9) and len(payload) >= 8 and isinstance(payload[5], (bytes, bytearray)):
            raw_bytes = bytes(payload[5])
            wire_ts = int(payload[1]) if isinstance(payload[1], int) else None
            sample_type = int(payload[3]) if isinstance(payload[3], int) else 0
            rb = int(payload[6]) if isinstance(payload[6], int) else 0
            src = int(payload[7]) if isinstance(payload[7], int) else 0
            if raw_bytes:
                self.bytes_received += len(raw_bytes)
                is_aps_usc = (msg_type == 9 and sample_type == 2) or (
                    msg_type == 6 and src >= len(self.rde_sources) and src > 0
                )
                if is_aps_usc:
                    self._decode_aps_buffer(raw_bytes, ring_buffer=rb, wire_ts=wire_ts)
                else:
                    self._unpack_rde(raw_bytes, source_idx=src)
            if len(self.raw_packets) < 256:
                self.raw_packets.append(
                    {
                        "msgType": msg_type,
                        "sampleType": sample_type,
                        "bytes": len(raw_bytes),
                        "rb": rb,
                        "src": src,
                    }
                )
            return

        # Full wire msgType=1: [1, ts, accelID, sampleCount, NSData, rb, src]
        if msg_type == 1 and len(payload) >= 7 and isinstance(payload[4], (bytes, bytearray)):
            raw_bytes = bytes(payload[4])
            wire_ts = int(payload[1]) if isinstance(payload[1], int) else None
            rb = int(payload[5]) if isinstance(payload[5], int) else 0
            src = int(payload[6]) if isinstance(payload[6], int) else 0
            if raw_bytes:
                self.bytes_received += len(raw_bytes)
                if src >= len(self.rde_sources) and src > 0 and self.aps_metadata:
                    self._decode_aps_buffer(raw_bytes, ring_buffer=rb, wire_ts=wire_ts)
                else:
                    self._unpack_rde(raw_bytes, source_idx=src)
            if len(self.raw_packets) < 256:
                self.raw_packets.append({"msgType": 1, "bytes": len(raw_bytes), "rb": rb, "src": src})
            return

        # Legacy / generic list payload (including compact `[1, accelID, bytes]` fixtures)
        pkt_meta: dict[str, Any] = {"msgType": msg_type, "parts": len(payload)}
        for part in payload[1:]:
            if isinstance(part, (bytes, bytearray)) and part:
                raw_bytes = bytes(part)
                self.bytes_received += len(raw_bytes)
                pkt_meta["bytes"] = pkt_meta.get("bytes", 0) + len(raw_bytes)
                self._unpack_rde(raw_bytes)
            elif isinstance(part, dict) and "counters" in part and isinstance(part["counters"], list):
                if not self.counter_names:
                    self.counter_names = [str(c) for c in part["counters"]]
        if len(self.raw_packets) < 256:
            self.raw_packets.append(pkt_meta)


def _make_gpu_service_cls(on_notification):
    from pymobiledevice3.dtx import DTXService, dtx_method, dtx_on_notification

    class GPUService(DTXService):
        IDENTIFIER = "com.apple.instruments.server.services.gpu"

        @dtx_method("requestDeviceGPUInfo")
        async def request_device_gpu_info(self): ...

        @dtx_method("enableMultiSourceCounters")
        async def enable_multi_source_counters(self): ...

        @dtx_method("enableShaderProfiler")
        async def enable_shader_profiler(self): ...

        @dtx_method("configureAPS:")
        async def configure_aps(self, config): ...

        @dtx_method("setAPSCounterConfig:")
        async def set_aps_counter_config(self, config): ...

        @dtx_method("configureCounters:counterProfile:interval:windowLimit:tracingPID:")
        async def configure_counters(
            self,
            accel_id: PInt64,
            profile: PInt64,
            interval_ns: PInt64,
            window_limit_ns: PInt64,
            tracing_pid: PInt32,
        ): ...

        @dtx_method("startCollectingCounters")
        async def start_collecting_counters(self): ...

        @dtx_method("stopCollectingCounters")
        async def stop_collecting_counters(self): ...

        @dtx_method("flushRemainingData")
        async def flush_remaining_data(self): ...

        @dtx_method("enableConsistentGPUPerformanceState:acceleratorID:")
        async def enable_consistent_perf_state(self, state: PInt64, accel_id: PInt64): ...

        @dtx_method("disableConsistentGPUPerformanceState:")
        async def disable_consistent_perf_state(self, accel_id: PInt64): ...

        @dtx_on_notification
        async def _notify(self, payload):
            on_notification(payload)

    return GPUService


async def query_gpu_info(dvt: Any) -> list[dict[str, Any]]:
    """Read-only `DTGPUService.requestDeviceGPUInfo` query."""
    svc_cls = _make_gpu_service_cls(lambda _payload: None)
    gpu = await dvt.dtx.open_channel(svc_cls)
    try:
        raw = await gpu.request_device_gpu_info()
        return summarize_gpu_info(raw)
    finally:
        await dvt.dtx.cancel_channel(gpu._channel)


def resolve_profile_request(
    profile_mode: str,
    supported_profiles: list[int],
    *,
    explicit_profile: Optional[int] = None,
    aps_config: Optional[dict[str, Any]] = None,
    shader_profiler: bool = False,
) -> tuple[Optional[int], str, bool]:
    """Resolve `(selected_profile_id, profile14_mode, enable_shader_profiler)` device-agnostically."""
    mode = (profile_mode or "auto").strip().lower()
    legacy_profiles = [p for p in supported_profiles if p not in APS_PROFILE_IDS]
    p14_mode = "rt"
    want_sp = bool(shader_profiler)

    if explicit_profile is not None:
        return int(explicit_profile), p14_mode, want_sp

    if mode == "one-pass":
        return (13 if 13 in supported_profiles else (supported_profiles[0] if supported_profiles else 13)), p14_mode, want_sp
    if mode in ("ray-tracing", "rt"):
        return (14 if 14 in supported_profiles else (13 if 13 in supported_profiles else None)), "rt", want_sp
    if mode in ("shader-timeline", "tl"):
        return (14 if 14 in supported_profiles else (13 if 13 in supported_profiles else None)), "tl", want_sp
    if mode == "shader-profiler":
        want_sp = True
        return (13 if 13 in supported_profiles else (legacy_profiles[0] if legacy_profiles else None)), p14_mode, want_sp
    if mode == "legacy-rde":
        return (legacy_profiles[0] if legacy_profiles else None), p14_mode, want_sp

    # Default `auto`: prefer legacy RDE on older non-APS GPUs, else APS Profile 13 (or user APS config profile).
    if legacy_profiles:
        return legacy_profiles[0], p14_mode, want_sp
    if aps_config is not None:
        counter_sub = (
            aps_config.get("CounterConfig") if isinstance(aps_config.get("CounterConfig"), dict) else {}
        )
        return (
            int(
                aps_config.get("Profile")
                or counter_sub.get("Profile")
                or (13 if 13 in supported_profiles else (supported_profiles[0] if supported_profiles else 13))
            ),
            p14_mode,
            want_sp,
        )
    if supported_profiles:
        return (13 if 13 in supported_profiles else supported_profiles[0]), p14_mode, want_sp
    return None, p14_mode, want_sp


async def collect(
    dvt: Any,
    data: dict[str, Any],
    start_ticks: int,
    ms_per_tick: float,
    *,
    tracing_pid: int = -1,
    interval_ns: Optional[int] = None,
    window_limit_ns: Optional[int] = None,
    profile: Optional[int] = None,
    profile_mode: str = "auto",
    aps_config: Optional[dict[str, Any]] = None,
    shader_profiler: bool = False,
) -> None:
    """Query GPU metadata and stream `DTGPUService` hardware counters when supported."""
    collector = GPUCounterCollector(start_ticks=start_ticks, ms_per_tick=ms_per_tick)
    svc_cls = _make_gpu_service_cls(collector.handle_notification)
    gpu = await dvt.dtx.open_channel(svc_cls)
    started = False
    aps_configured = False
    aps_config_source: Optional[str] = None
    selected_profile: Optional[int] = profile
    accel_id = 0
    try:
        raw_info = await gpu.request_device_gpu_info()
        gpu_info = summarize_gpu_info(raw_info)
        data["gpuInfo"] = gpu_info
        if not gpu_info:
            data["gpuCounters"] = {
                "status": "no_gpu_reported",
                "samples": [],
                "errors": collector.errors,
            }
            return

        primary = gpu_info[0]
        accel_id = int(primary["acceleratorId"])
        gpu_cfg = primary.get("gpuConfig") or {}
        collector.gpu_config = dict(gpu_cfg)
        gpu_gen, gpu_var, gpu_rev = aps_profiles.resolve_gpu_gen_var_rev(gpu_cfg)
        collector.gpu_gen = gpu_gen
        collector.gpu_var = gpu_var
        collector.gpu_rev = gpu_rev
        profiles = list(primary.get("supportedCounterProfiles") or [])

        selected_profile, profile14_mode, enable_sp = resolve_profile_request(
            profile_mode,
            profiles,
            explicit_profile=profile,
            aps_config=aps_config,
            shader_profiler=shader_profiler,
        )

        if selected_profile is None:
            data["gpuCounters"] = {
                "status": "no_counter_profile",
                "acceleratorId": accel_id,
                "profileMode": profile_mode,
                "supportedProfiles": profiles,
                "samples": [],
                "errors": collector.errors,
            }
            return

        effective_aps_config = aps_config
        if effective_aps_config is not None:
            aps_config_source = "user"
        elif selected_profile in APS_PROFILE_IDS:
            auto_cfg = aps_profiles.build_auto_aps_counter_config(
                gpu_cfg, profile=int(selected_profile), profile14_mode=profile14_mode
            )
            if auto_cfg is not None:
                effective_aps_config = auto_cfg
                aps_config_source = "auto"

        # APS-only device with neither user --aps-config nor built-in chip profile table.
        if selected_profile in APS_PROFILE_IDS and effective_aps_config is None:
            data["gpuCounters"] = {
                "status": "aps_config_required",
                "acceleratorId": accel_id,
                "profile": selected_profile,
                "profileMode": profile_mode,
                "supportedProfiles": profiles,
                "gpuType": gpu_cfg.get("gpu_type", ""),
                "note": (
                    "该 GPU 仅开放 APS 计数器配置（Profile 13/14），且内置配置表尚未收录该芯片；"
                    "请通过 --aps-config 提供对应芯片的 APS 配置（支持 configureAPS: 与 setAPSCounterConfig:），"
                    "当前已保存完整 GPU 硬件与显示元数据。"
                ),
                "samples": [],
                "errors": collector.errors,
            }
            data.setdefault("warnings", []).append(
                f"GPU {primary.get('deviceName') or gpu_cfg.get('gpu_type', '')} 仅支持 APS Profile {profiles}，"
                "内置配置表未收录该芯片且未提供 --aps-config，仅采集 GPU 硬件信息。"
            )
            return

        if primary.get("supportsAps") or len(profiles) > 1:
            try:
                await gpu.enable_multi_source_counters()
            except Exception:
                pass
        if enable_sp:
            try:
                await gpu.enable_shader_profiler()
            except Exception:
                pass
        if effective_aps_config is not None:
            aps_runtime_cfg, aps_counter_cfg = split_aps_config(effective_aps_config, int(selected_profile))
            if aps_runtime_cfg:
                await gpu.configure_aps(aps_runtime_cfg)
                aps_configured = True
            await gpu.set_aps_counter_config(aps_counter_cfg)
            aps_configured = True

        eff_interval = (
            int(interval_ns)
            if interval_ns is not None
            else (APS_DEFAULT_INTERVAL_NS if aps_config_source == "auto" else LEGACY_DEFAULT_INTERVAL_NS)
        )
        eff_window = (
            int(window_limit_ns)
            if window_limit_ns is not None
            else (APS_DEFAULT_WINDOW_LIMIT_NS if aps_config_source == "auto" else LEGACY_DEFAULT_WINDOW_LIMIT_NS)
        )

        await gpu.configure_counters(
            accel_id,
            int(selected_profile),
            eff_interval,
            eff_window,
            int(tracing_pid),
        )
        await asyncio.sleep(0.15)
        if collector.errors:
            data["gpuCounters"] = {
                "status": "configure_rejected",
                "acceleratorId": accel_id,
                "profile": selected_profile,
                "profileMode": profile_mode,
                "apsConfigured": aps_configured,
                "apsConfigSource": aps_config_source,
                "samples": [],
                "errors": collector.errors,
            }
            data.setdefault("warnings", []).append(
                f"DTGPUService 拒绝了 Profile {selected_profile}: {collector.errors[0].get('description', '')}"
            )
            return

        await gpu.start_collecting_counters()
        started = True
        try:
            await asyncio.sleep(float(data.get("duration") or 1.0))
        except asyncio.CancelledError:
            pass
    finally:
        if started:
            try:
                await gpu.stop_collecting_counters()
            except Exception:
                pass
            try:
                flushed = await gpu.flush_remaining_data()
                if isinstance(flushed, list):
                    for item in flushed:
                        collector.handle_notification(item)
                await asyncio.sleep(0.2)
            except Exception:
                pass
        try:
            await dvt.dtx.cancel_channel(gpu._channel)
        except Exception:
            pass
        if "gpuCounters" not in data:
            samples = compute_derived_ratios(collector.samples)
            aps_sum = collector.aps_summary()
            derived = collector.evaluate_derived(duration_s=float(data.get("duration") or 0.0) or None)
            has_data = bool(samples or collector.aps_chunk_count > 0 or collector.bytes_received > 0)
            result: dict[str, Any] = {
                "status": "collected" if has_data else "empty",
                "acceleratorId": accel_id,
                "profile": selected_profile,
                "profileMode": profile_mode,
                "apsConfigured": aps_configured,
                "apsConfigSource": aps_config_source,
                "counterNames": collector.counter_names,
                "sampleCount": len(samples),
                "bytesReceived": collector.bytes_received,
                "packetCount": len(collector.raw_packets),
                "heartbeatCount": collector.heartbeat_count,
                "errors": collector.errors,
                "samples": samples,
            }
            if aps_sum is not None:
                result["apsSummary"] = aps_sum
            if collector.aps_timeline:
                result["apsTimeline"] = collector.aps_timeline
            if derived is not None:
                result["derivedCounters"] = derived
            if collector.raw_counter_sums:
                result["rawCounterCount"] = len(collector.raw_counter_sums)
            data["gpuCounters"] = result
