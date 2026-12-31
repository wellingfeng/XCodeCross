"""Power Profiler & FramePacing signpost collection over ActivityTraceTap.

Subscribes only to structured Apple telemetry subsystems
(`com.apple.PerfPowerMetricMonitor`, `com.apple.StateReporting.*`,
`com.apple.FramePacing`, `com.apple.coreanimation`,
`com.apple.Metal.AGXSignposts`) and extracts numeric metrics only.
Never persists arbitrary system-wide log text.

Note on USB-connected captures:
When `charging == 1`, `System_Power_Usage` typically reads 0 %/hr and any
collected power telemetry MUST be treated as USB-connected diagnostic /
capability telemetry rather than detached-USB formal power A/B.
"""

from __future__ import annotations

import dataclasses
import math
import re
import struct
import time
from datetime import datetime
from typing import Any, Optional

# PerfPowerMetricMonitor Thermal_State uses NSProcessInfoThermalState (0..3).
POWER_THERMAL_LABELS: dict[int, str] = {
    0: "Nominal",
    1: "Fair",
    2: "Serious",
    3: "Critical",
}

POWER_SUBSYSTEMS: dict[str, list[str]] = {
    "com.apple.PerfPowerMetricMonitor": ["PowerMetrics", "SystemMetrics"],
    "com.apple.StateReporting.Heartbeat": ["Heartbeat"],
    "com.apple.StateReporting.Transition": ["Transition"],
    "com.apple.StateReporting.Volatile": ["Volatile"],
}

FRAME_PACING_SUBSYSTEMS: dict[str, list[str]] = {
    "com.apple.FramePacing": ["FramePacing", "Drawable", "ShaderCompiler", "Performance"],
    "com.apple.coreanimation": ["CAMetalLayer", "CAMetalLayer.Stalls"],
    "com.apple.Metal.AGXSignposts": ["ShaderTimeline"],
}

HTTP_TRACE_SUBSYSTEMS: dict[str, list[str]] = {
    "com.apple.CFNetwork.Instruments": ["HTTP Transactions"],
}

FRAME_PACING_LAUNCH_ENV: dict[str, str] = {
    "METAL_PERFORMANCE_PER_FRAME_SIGNPOSTS": "1",
    "FRAMEPACING_PER_DRAWABLE_SIGNPOSTS": "1",
    "METAL_PERFORMANCE_SHADER_COMPILER_STATS_SIGNPOSTS": "1",
}

_FORMAT_SPECIFIER = re.compile(
    r"%(?:\{([^}]*)\})?([-+ #0']*)(\d+|\*)?(?:\.(\d*|\*))?(hh|h|ll|l|q|j|z|t|L)?([a-zA-Z@%])"
)
_NAME_OPT = re.compile(r"(?:^|,)\s*name\s*=\s*([A-Za-z0-9_.-]+)")
_SIGNPOST_TIME_OPTS = ("signpost.description:begin_time", "signpost.description:end_time")

# Canonical field mapping for com.apple.PerfPowerMetricMonitor SystemMetrics.
_POWER_METRIC_MAP: dict[str, str] = {
    "System_Power_Usage": "systemPowerPctPerHr",
    "Thermal_State": "thermalState",
    "Charging_State": "charging",
    "Display_APL": "displayAPL",
    "Frame_Rate": "frameRate",
    "Display_Brightness_Percentage": "brightnessPct",
}

MAX_POWER_ROWS = 10_000
MAX_STATE_ROWS = 10_000
MAX_FRAME_PACING_ROWS = 20_000
MAX_HTTP_ROWS = 10_000


def _clean_number(value: Any) -> Optional[float | int]:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return round(value, 4)
    return None


def _decode_bytes_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    return str(value)


def _decode_signpost_arg_value(raw: Any) -> Any:
    """Decode an `os-signpost-arg` table `value` cell or tuple `(type, payload)`."""
    if raw is None or isinstance(raw, (int, float, str, bool)):
        return raw
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and isinstance(raw[0], (bytes, str)):
        vtype = _decode_bytes_str(raw[0])
        payload = raw[1]
        if payload is None or vtype == "private":
            return None
        if vtype == "string":
            return _decode_bytes_str(payload)
        if isinstance(payload, (bytes, bytearray)):
            raw_bytes = bytes(payload)
            if "decimal" in vtype:
                val = struct.unpack("<d", raw_bytes[:8].ljust(8, b"\x00"))[0]
                return val if math.isfinite(val) else None
            return int.from_bytes(raw_bytes[:8], "little")
        return payload
    if isinstance(raw, (bytes, bytearray)):
        return _decode_bytes_str(raw)
    return None


def extract_named_arguments(format_string: str, decoded_args: list[dict[str, Any]]) -> dict[str, Any]:
    """Pair `%{public, name=...}` specifiers in `format_string` with decoded message args."""
    if not format_string or not decoded_args:
        return {}
    specs = [m for m in _FORMAT_SPECIFIER.finditer(format_string) if m.group(6) != "%"]
    if len(decoded_args) < len(specs):
        filtered = [m for m in specs if not any(opt in (m.group(1) or "") for opt in _SIGNPOST_TIME_OPTS)]
        if len(decoded_args) == len(filtered):
            specs = filtered
    if len(decoded_args) != len(specs):
        return {}
    out: dict[str, Any] = {}
    for spec, arg in zip(specs, decoded_args, strict=True):
        opts = spec.group(1) or ""
        match = _NAME_OPT.search(opts)
        if match:
            out[match.group(1)] = arg.get("value")
    return out


class SignpostCollector:
    """In-memory extractor for Power Profiler, StateReporting, and FramePacing signposts.

    Works on rows yielded by `AllTablesActivityTap` as well as offline test fixtures.
    Never retains arbitrary log lines or unrelated subsystems.
    """

    def __init__(
        self,
        *,
        duration: float,
        start_ticks: Optional[int] = None,
        ms_per_tick: Optional[float] = None,
        epoch_start: Optional[float] = None,
        target_pid: Optional[int] = None,
        enable_power: bool = True,
        enable_frame_pacing: bool = False,
        enable_http: bool = False,
    ):
        self.duration_ms = float(duration) * 1000.0
        self.start_ticks = start_ticks
        self.ms_per_tick = ms_per_tick
        self.epoch_start = epoch_start
        self.target_pid = target_pid
        self.enable_power = enable_power
        self.enable_frame_pacing = enable_frame_pacing
        self.enable_http = enable_http

        self.power_metrics: list[dict[str, Any]] = []
        self.state_events: list[dict[str, Any]] = []
        self.frame_pacing: list[dict[str, Any]] = []
        self.http_transactions: list[dict[str, Any]] = []
        self.thermal_from_power: list[dict[str, Any]] = []
        self._last_thermal: Optional[int] = None
        self._seen_power_keys: set[tuple[int, str]] = set()
        self._pending_arg_groups: dict[tuple[int, str, str], dict[str, Any]] = {}
        self.rows_seen = 0

    def _row_ms(self, row: Any, fallback_ms: Optional[float] = None) -> Optional[float]:
        raw_time = getattr(row, "time", None)
        if self.start_ticks is not None and self.ms_per_tick is not None:
            ticks = None
            if isinstance(raw_time, int):
                ticks = raw_time
            elif isinstance(raw_time, (bytes, bytearray)) and raw_time:
                ticks = int.from_bytes(raw_time, "little")
            if ticks is not None:
                ms = (ticks - self.start_ticks) * self.ms_per_tick
                if -500.0 <= ms <= self.duration_ms + 500.0:
                    return max(0.0, min(self.duration_ms, round(ms, 3)))
        dev_time = getattr(row, "device_time", None)
        if isinstance(dev_time, datetime) and self.epoch_start is not None:
            ms = (dev_time.timestamp() - self.epoch_start) * 1000.0
            if -500.0 <= ms <= self.duration_ms + 500.0:
                return max(0.0, min(self.duration_ms, round(ms, 3)))
        if fallback_ms is not None and 0.0 <= fallback_ms <= self.duration_ms:
            return round(fallback_ms, 3)
        return None

    def add_row(self, row: Any, *, fallback_ms: Optional[float] = None) -> None:
        self.rows_seen += 1
        table = getattr(row, "_table_name", None) or getattr(row, "table", None) or "os-signpost"
        subsystem = _decode_bytes_str(getattr(row, "subsystem", ""))
        category = _decode_bytes_str(getattr(row, "category", ""))
        if not subsystem:
            return

        if self.enable_power and subsystem == "com.apple.PerfPowerMetricMonitor":
            self._handle_power(row, table, category, fallback_ms)
        elif self.enable_power and subsystem.startswith("com.apple.StateReporting"):
            self._handle_state_reporting(row, table, subsystem, category, fallback_ms)
        elif self.enable_frame_pacing and (
            subsystem == "com.apple.FramePacing"
            or subsystem == "com.apple.Metal.AGXSignposts"
            or (subsystem == "com.apple.coreanimation" and category.startswith("CAMetalLayer"))
        ):
            self._handle_frame_pacing(row, table, subsystem, category, fallback_ms)
        elif self.enable_http and subsystem == "com.apple.CFNetwork.Instruments":
            self._handle_http(row, table, category, fallback_ms)

    def _emit_power_record(self, ms: float, named: dict[str, Any], event_type: str, ident_hex: str) -> None:
        # Deduplicate Begin/End pair emitted ~60ms apart for the same 1 Hz sample.
        bucket = int(round(ms / 250.0))
        dedup_key = (bucket, ident_hex)
        if event_type == "Begin" and dedup_key in self._seen_power_keys:
            return
        if dedup_key in self._seen_power_keys and event_type != "End":
            return

        record: dict[str, Any] = {"ms": round(ms, 3)}
        for src_name, dst_name in _POWER_METRIC_MAP.items():
            val = _clean_number(named.get(src_name))
            if val is not None:
                record[dst_name] = val

        # Keep extra numeric PerfPowerMetricMonitor fields (e.g. per-subsystem power if emitted).
        extra_numeric: dict[str, float | int] = {}
        for key, raw_val in named.items():
            if key in _POWER_METRIC_MAP:
                continue
            val = _clean_number(raw_val)
            if val is not None:
                extra_numeric[key] = val
        if extra_numeric:
            record["extra"] = extra_numeric

        if len(record) <= 1:
            return

        if "thermalState" in record:
            level = int(record["thermalState"])
            record["thermalState"] = level
            record["thermalLabel"] = POWER_THERMAL_LABELS.get(level, f"Unknown({level})")
            if self._last_thermal != level:
                self.thermal_from_power.append(
                    {
                        "ms": record["ms"],
                        "prevLevel": self._last_thermal,
                        "prevLabel": POWER_THERMAL_LABELS.get(self._last_thermal, "Unknown")
                        if self._last_thermal is not None
                        else None,
                        "level": level,
                        "label": record["thermalLabel"],
                        "source": "power-profiler",
                    }
                )
                self._last_thermal = level

        if "charging" in record:
            charging = bool(int(record["charging"]))
            record["charging"] = charging
            record["usbDiagnosticOnly"] = charging

        if event_type == "End" and dedup_key in self._seen_power_keys and self.power_metrics:
            # Replace the Begin entry for the same interval with the completed End measurement.
            self.power_metrics[-1] = record
        elif len(self.power_metrics) < MAX_POWER_ROWS:
            self.power_metrics.append(record)
            self._seen_power_keys.add(dedup_key)

    def _handle_power(self, row: Any, table: str, category: str, fallback_ms: Optional[float]) -> None:
        ms = self._row_ms(row, fallback_ms)
        if ms is None:
            return
        ident = getattr(row, "identifier", b"")
        ident_hex = ident.hex() if isinstance(ident, (bytes, bytearray)) else str(ident or "")

        if table == "os-signpost":
            event_type = _decode_bytes_str(getattr(row, "event_type", ""))
            fmt = _decode_bytes_str(getattr(row, "format_string", ""))
            decoded_args = getattr(row, "decoded_args", None)
            if decoded_args is None:
                raw_msg = getattr(row, "message", None)
                if raw_msg is not None:
                    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import (
                        decode_message_arguments,
                    )

                    decoded_args = decode_message_arguments(raw_msg)
            named = extract_named_arguments(fmt, decoded_args or [])
            if named:
                self._emit_power_record(ms, named, event_type, ident_hex)
        elif table == "os-signpost-arg":
            arg_name = _decode_bytes_str(getattr(row, "name", ""))
            sp_name = _decode_bytes_str(getattr(row, "signpost_name", ""))
            if not arg_name:
                return
            val = _decode_signpost_arg_value(getattr(row, "value", None))
            group_key = (int(round(ms / 50.0)), ident_hex, sp_name or category)
            group = self._pending_arg_groups.setdefault(group_key, {"_ms": ms})
            group[arg_name] = val

    def _handle_state_reporting(
        self, row: Any, table: str, subsystem: str, category: str, fallback_ms: Optional[float]
    ) -> None:
        if table != "os-signpost" or len(self.state_events) >= MAX_STATE_ROWS:
            return
        ms = self._row_ms(row, fallback_ms)
        if ms is None:
            return
        fmt = _decode_bytes_str(getattr(row, "format_string", ""))
        decoded_args = getattr(row, "decoded_args", None)
        if decoded_args is None and getattr(row, "message", None) is not None:
            from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments

            decoded_args = decode_message_arguments(row.message)
        named = extract_named_arguments(fmt, decoded_args or [])
        numeric = {k: v for k, raw in named.items() if (v := _clean_number(raw)) is not None}
        self.state_events.append(
            {
                "ms": round(ms, 3),
                "subsystem": subsystem,
                "category": category,
                "name": _decode_bytes_str(getattr(row, "name", "")),
                "eventType": _decode_bytes_str(getattr(row, "event_type", "")),
                **({"metrics": numeric} if numeric else {}),
            }
        )

    def _handle_frame_pacing(
        self, row: Any, table: str, subsystem: str, category: str, fallback_ms: Optional[float]
    ) -> None:
        if table != "os-signpost" or len(self.frame_pacing) >= MAX_FRAME_PACING_ROWS:
            return
        pid = getattr(row, "process", None)
        if self.target_pid is not None and isinstance(pid, int) and pid not in (0, self.target_pid):
            return
        ms = self._row_ms(row, fallback_ms)
        if ms is None:
            return
        fmt = _decode_bytes_str(getattr(row, "format_string", ""))
        decoded_args = getattr(row, "decoded_args", None)
        if decoded_args is None and getattr(row, "message", None) is not None:
            from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments

            decoded_args = decode_message_arguments(row.message)
        named = extract_named_arguments(fmt, decoded_args or [])
        numeric = {k: v for k, raw in named.items() if (v := _clean_number(raw)) is not None}
        self.frame_pacing.append(
            {
                "ms": round(ms, 3),
                "pid": pid if isinstance(pid, int) else None,
                "subsystem": subsystem,
                "category": category,
                "name": _decode_bytes_str(getattr(row, "name", "")),
                "eventType": _decode_bytes_str(getattr(row, "event_type", "")),
                **({"metrics": numeric} if numeric else {}),
            }
        )

    def _handle_http(self, row: Any, table: str, category: str, fallback_ms: Optional[float]) -> None:
        """Extract ONLY numeric/structural CFNetwork HTTP Transaction metrics (never URLs, headers, or payloads)."""
        if table != "os-signpost" or len(self.http_transactions) >= MAX_HTTP_ROWS:
            return
        pid = getattr(row, "process", None)
        if self.target_pid is not None and isinstance(pid, int) and pid not in (0, self.target_pid):
            return
        ms = self._row_ms(row, fallback_ms)
        if ms is None:
            return
        fmt = _decode_bytes_str(getattr(row, "format_string", ""))
        decoded_args = getattr(row, "decoded_args", None)
        if decoded_args is None and getattr(row, "message", None) is not None:
            from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments

            decoded_args = decode_message_arguments(row.message)
        named = extract_named_arguments(fmt, decoded_args or [])
        # Strictly retain numeric values only; drop all string fields (URLs, hostnames, headers, cookies).
        numeric = {k: v for k, raw in named.items() if (v := _clean_number(raw)) is not None}
        self.http_transactions.append(
            {
                "ms": round(ms, 3),
                "pid": pid if isinstance(pid, int) else None,
                "category": category,
                "name": _decode_bytes_str(getattr(row, "name", "")),
                "eventType": _decode_bytes_str(getattr(row, "event_type", "")),
                **({"metrics": numeric} if numeric else {}),
            }
        )

    def flush_pending_arg_groups(self) -> None:
        """Promote any `os-signpost-arg` groups that arrived without an `os-signpost` summary row."""
        if not self._pending_arg_groups:
            return
        for (bucket, ident_hex, _), values in sorted(self._pending_arg_groups.items()):
            ms = float(values.get("_ms", 0.0))
            if (int(round(ms / 250.0)), ident_hex) in self._seen_power_keys:
                continue
            named = {k: v for k, v in values.items() if k != "_ms"}
            self._emit_power_record(ms, named, "Event", ident_hex)
        self._pending_arg_groups.clear()

    def finish(self, data: dict[str, Any]) -> None:
        self.flush_pending_arg_groups()
        if self.enable_power:
            self.power_metrics.sort(key=lambda r: r["ms"])
            data["powerMetrics"] = self.power_metrics
            any_charging = any(bool(r.get("charging")) for r in self.power_metrics)
            any_discharging = any(r.get("charging") is False for r in self.power_metrics)
            summary: dict[str, Any] = {
                "samples": len(self.power_metrics),
                "stateEvents": len(self.state_events),
                "chargingObserved": any_charging,
                "dischargingObserved": any_discharging,
                "usbDiagnosticOnly": any_charging or not any_discharging,
            }
            if self.power_metrics:
                powers = [r["systemPowerPctPerHr"] for r in self.power_metrics if "systemPowerPctPerHr" in r]
                if powers:
                    summary["avgSystemPowerPctPerHr"] = round(sum(powers) / len(powers), 3)
                    summary["maxSystemPowerPctPerHr"] = round(max(powers), 3)
                thermals = [r["thermalLabel"] for r in self.power_metrics if "thermalLabel" in r]
                if thermals:
                    summary["lastThermalLabel"] = thermals[-1]
            data["powerSummary"] = summary
            if self.state_events:
                data["stateReporting"] = self.state_events
            if any_charging:
                data.setdefault("warnings", []).append(
                    "Power Profiler 检测到设备处于充电/USB 连接状态（Charging_State=1），功耗读数仅作连通性/能力诊断，不可作为脱离 USB 的正式功耗 A/B。"
                )
            elif not self.power_metrics:
                data.setdefault("warnings", []).append("未收到 PerfPowerMetricMonitor 功耗 signpost 样本。")
        if self.enable_frame_pacing:
            self.frame_pacing.sort(key=lambda r: r["ms"])
            data["framePacing"] = self.frame_pacing
            if not self.frame_pacing:
                data.setdefault("warnings", []).append(
                    "未收到 FramePacing / CAMetalLayer signpost。冷启动时需 --launch 以注入 FramePacing 环境变量。"
                )
        if self.enable_http:
            self.http_transactions.sort(key=lambda r: r["ms"])
            data["httpTransactions"] = self.http_transactions
            by_name: dict[str, int] = {}
            for ev in self.http_transactions:
                nm = str(ev.get("name") or ev.get("category") or "HTTP")
                by_name[nm] = by_name.get(nm, 0) + 1
            data["httpSummary"] = {
                "count": len(self.http_transactions),
                "byName": by_name,
            }


def build_activity_config(
    *,
    power: bool = False,
    frame_pacing: bool = False,
    http_trace: bool = False,
    mach_timebase_numer: int = 125,
    mach_timebase_denom: int = 3,
    target_pid: int = -3,
) -> dict[str, Any]:
    """Construct verified iOS 17–26 `activitytracetap` configuration dictionary."""
    pairs: dict[str, list[str]] = {}
    if power:
        pairs.update({k: list(v) for k, v in POWER_SUBSYSTEMS.items()})
    if frame_pacing:
        for sub, cats in FRAME_PACING_SUBSYSTEMS.items():
            existing = pairs.setdefault(sub, [])
            for cat in cats:
                if cat not in existing:
                    existing.append(cat)
    if http_trace:
        for sub, cats in HTTP_TRACE_SUBSYSTEMS.items():
            existing = pairs.setdefault(sub, [])
            for cat in cats:
                if cat not in existing:
                    existing.append(cat)

    subsystems = sorted(pairs)
    predicate = " OR ".join(f'subsystem == "{s}"' for s in subsystems) if subsystems else "FALSEPREDICATE"
    return {
        "bm": 0,
        "combineDataScope": 0,
        "machTimebaseDenom": int(mach_timebase_denom),
        "machTimebaseNumer": int(mach_timebase_numer),
        "onlySignposts": 1,
        "signpostsAndLogs": 1,
        "includeSenderInfo": False,
        "includeWallTime": True,
        "enablePowerlogLogging": bool(power),
        "enableHTTPArchiveLogging": bool(http_trace),
        "logSubsystemsCategoryPairsToEnableV2": pairs,
        "pidToInjectCombineDYLIB": "-1",
        "predicate": predicate,
        "targetPID": int(target_pid),
        "trackPidToExecNameMapping": True,
        "trackExpiredPIDs": 1,
        "ur": 500,
    }


def make_all_tables_activity_tap(dvt: Any, config: dict[str, Any]):
    """Create an `ActivityTraceTap` subclass that decodes ALL tables including `os-signpost-arg`."""
    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import (
        ActivityTraceTap,
        Table,
        decode_str,
    )
    from pymobiledevice3.services.dvt.instruments.tap import Tap

    class AllTablesActivityTap(ActivityTraceTap):
        def __init__(self, provider, custom_config: dict[str, Any]):
            Tap.__init__(self, provider, self.IDENTIFIER, custom_config)
            self.stack = []
            self.generation = 0
            self.background = 0
            self.tables = []
            self._carry = b""
            self._time_mapping = None

        def _handle_define_table(self, word: int):
            distance = 4
            table_raw = Table(*self.stack[-distance:])
            raw_cols = [c.split(b"\x00", 1)[0].decode() for c in table_raw.columns]
            table = Table(
                name=table_raw.name.split(b"\x00", 1)[0].decode(),
                columns=raw_cols,
                unknown0=table_raw.unknown0,
                unknown2=table_raw.unknown2,
            )
            seen: dict[str, int] = {}
            fields: list[str] = []
            for col in raw_cols:
                ident = col.replace("-", "_") or "col"
                if ident in seen:
                    seen[ident] += 1
                    ident = f"{ident}_{seen[ident]}"
                else:
                    seen[ident] = 0
                fields.append(ident)
            table.row_class = dataclasses.make_dataclass(
                "row",
                fields
                + [
                    ("device_time", Optional[datetime], dataclasses.field(default=None)),
                    ("_table_name", str, dataclasses.field(default=table.name)),
                ],
            )
            del self.stack[-distance:]
            self.tables.append(table)

        def _handle_end_row(self, word: int):
            generation = word & 0xFF
            table = self.tables[generation]
            row = self.stack[-len(table.columns) :]
            del self.stack[-len(table.columns) :]
            if table.row_class is None:
                return None
            message = table.row_class(*row)
            if hasattr(message, "process"):
                message.process = (
                    0 if message.process is None else int.from_bytes(message.process[0], "little")
                )
            if hasattr(message, "thread") and message.thread is not None:
                message.thread = int.from_bytes(message.thread[0], "little")
            for field_name in (
                "message_type",
                "format_string",
                "subsystem",
                "category",
                "sender_image_path",
                "event_type",
                "name",
                "signpost_name",
            ):
                if hasattr(message, field_name):
                    val = getattr(message, field_name)
                    if isinstance(val, bytes):
                        setattr(message, field_name, decode_str(val) if val else "")
            if hasattr(message, "time"):
                message.device_time = self._device_time(message.time)
            return message

    return AllTablesActivityTap(dvt, config)


async def collect(
    dvt: Any,
    collector: SignpostCollector,
    origin: float,
    clock: dict[str, Any],
    *,
    power: bool = False,
    frame_pacing: bool = False,
    http_trace: bool = False,
) -> None:
    """Stream selected signposts over `activitytracetap` into `collector` until cancelled."""
    config = build_activity_config(
        power=power,
        frame_pacing=frame_pacing,
        http_trace=http_trace,
        mach_timebase_numer=int(clock.get("numer", 125)),
        mach_timebase_denom=int(clock.get("denom", 3)),
        target_pid=-3,
    )
    async with make_all_tables_activity_tap(dvt, config) as tap:
        async for row in tap:
            fallback_ms = (time.perf_counter() - origin) * 1000.0
            collector.add_row(row, fallback_ms=fallback_ms)
