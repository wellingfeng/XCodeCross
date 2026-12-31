"""Device-agnostic Apple Silicon CPU hardware PMC counter engine and Recount evaluator.

Works dynamically across any connected iPhone/iPad SoC (A12–A19+, M1–M4, and future
Apple Silicon chips) by reading the device's own `DeviceInfoService.kpepDatabase` and
`DeviceInfoService.allAnalysisModes` at runtime:
- Dynamically resolves default cycle/instruction/branch/cache events and aliases
  without hardcoding chip-specific event sets or counter limits.
- Selects any device-advertised Recount analysis submode (`bottlenecks`, `delivery`,
  `processing`, `instruction_mix`, `l1d_metrics`, etc.), walks its expression ASTs
  for required leaf PMU events, and respects the connected SoC's configurable PMC count.
- Decodes live `PERF_KPC_Data` (`0x2506000c` `flags=1/2` -> PMC slots 0..3 / 4..7),
  `PERF_KPC_Data_Thread` (`0x25060020`), and `PERF_KPC_CPU_Sample` (`0x25060028`)
  per CPU core inline inside `KdbufDemux` with bit-63 reload masking and 47-bit
  wrap handling.
- Evaluates the device's own Recount algebraic formulas via a safe AST evaluator
  (no `eval()`), supporting `+ - * /` and `max(...)` plus scalar and E/P cluster
  constants.
"""

from __future__ import annotations

import ast
import json
import math
import plistlib
import uuid
from typing import Any, Optional

# kdebug class 0x25 (DBG_PERF), subclass 0x06 (PERF_KPC)
PERF_KPC_DATA = 0x2506000C          # flags=1: PMC[0..3], flags=2: PMC[4..7]
PERF_KPC_DATA_THREAD = 0x25060020   # thread-scoped KPC data
PERF_KPC_CPU_SAMPLE = 0x25060028    # CPU sample KPC data
PERF_KPC_CLASS_MASK = 0xFFFF0000
PERF_KPC_SUBCLASS = 0x25060000

# XNU arm64 PMU counters are 47-bit wide; bit 63 is set by XNU on reload/arming.
_BIT63_MASK = (1 << 63) - 1
_PMC_WRAP_MOD = 1 << 47
_MAX_REASONABLE_DELTA = 1 << 42
_MAX_PMC_TIMESERIES = 5_000

# Preferred universal baseline PMC events (resolved dynamically against device's kpepDatabase).
PREFERRED_DEFAULT_EVENTS: tuple[tuple[str, ...], ...] = (
    ("CORE_ACTIVE_CYCLE", "Cycles", "FIXED_CYCLES"),
    ("INST_ALL", "Instructions", "FIXED_INSTRUCTIONS"),
    ("BRANCH_MISPRED_NONSPEC", "INST_BRANCH_MISPRED"),
    ("L1D_CACHE_MISS_LD", "L1D_CACHE_MISS_LD_NONSPEC"),
)


def parse_kpep_raw(raw: Any) -> dict[str, Any]:
    """Parse `DeviceInfoService.kpepDatabase` binary plist or dict into normalized structure."""
    parsed = plistlib.loads(raw) if isinstance(raw, (bytes, bytearray)) else raw
    if not isinstance(parsed, dict):
        return {"events": {}, "aliases": {}, "fixedCount": 0, "configCount": 0}
    sys_part = parsed.get("system") if isinstance(parsed.get("system"), dict) else {}
    cpu = sys_part.get("cpu") if isinstance(sys_part.get("cpu"), dict) else sys_part
    events_raw = cpu.get("events") if isinstance(cpu.get("events"), dict) else {}
    aliases_raw = cpu.get("aliases") if isinstance(cpu.get("aliases"), dict) else {}

    fixed_raw = cpu.get("fixed_counters")
    config_raw = cpu.get("config_counters")
    # Apple kpep uses bitmasks (e.g. fixed_counters=3 -> 2 fixed; config_counters=1020 -> 8 config),
    # while small fixture counts (<= 16 and not bitmasks like 1020) are handled cleanly too.
    fixed_count = _mask_or_count(fixed_raw, default=2, max_direct=2)
    config_count = _mask_or_count(config_raw, default=6, max_direct=12)

    events: dict[str, dict[str, Any]] = {}
    number_to_names: dict[int, list[str]] = {}
    for name, info in events_raw.items():
        sname = str(name)
        if not isinstance(info, dict):
            info = {}
        entry = {
            "name": sname,
            "number": info.get("number"),
            "countersMask": info.get("counters_mask"),
            "fixedCounter": info.get("fixed_counter"),
            "fallback": info.get("fallback"),
            "description": str(info.get("description") or ""),
        }
        events[sname] = entry
        if isinstance(entry["number"], int):
            number_to_names.setdefault(int(entry["number"]), []).append(sname)

    aliases: dict[str, str] = {}
    for alias, target in aliases_raw.items():
        if isinstance(target, str) and target:
            aliases[str(alias)] = target
        elif isinstance(target, dict) and isinstance(target.get("name"), str):
            aliases[str(alias)] = target["name"]

    return {
        "name": str(parsed.get("name") or ""),
        "architecture": str(cpu.get("architecture") or ""),
        "marketingName": str(cpu.get("marketing_name") or ""),
        "fixedCount": fixed_count,
        "configCount": config_count,
        "fixedMask": fixed_raw,
        "configMask": config_raw,
        "events": events,
        "aliases": aliases,
        "numberToNames": number_to_names,
    }


def _mask_or_count(val: Any, *, default: int, max_direct: int) -> int:
    if not isinstance(val, int) or val <= 0:
        return default
    # Bitmasks in Apple kpep have high bits set (e.g. 1020 = 0b1111111100, 252 = 0b11111100, 3 = 0b11).
    if val > max_direct:
        return val.bit_count()
    # Special case: `fixed_counters == 3` in real Apple kpep is bitmask 0b11 (2 fixed counters).
    if max_direct == 2 and val == 3:
        return 2
    return val


def resolve_event_name(kpep: dict[str, Any], requested: str) -> Optional[str]:
    """Resolve an event name or alias against the connected device's live `kpepDatabase`."""
    events = kpep.get("events") or {}
    aliases = kpep.get("aliases") or {}
    req = str(requested or "").strip()
    if not req:
        return None
    if req in events:
        return req
    if req in aliases:
        target = aliases[req]
        if target in events:
            return target
        return req
    # Case-insensitive fallback
    lower_map = {k.lower(): k for k in events}
    if req.lower() in lower_map:
        return lower_map[req.lower()]
    alias_lower = {k.lower(): v for k, v in aliases.items()}
    if req.lower() in alias_lower:
        t = alias_lower[req.lower()]
        return t if t in events else lower_map.get(t.lower(), t)
    return None


def resolve_default_cycle_event(kpep: dict[str, Any]) -> str:
    """Pick the best hardware cycle event supported by the connected SoC."""
    for candidate in ("CORE_ACTIVE_CYCLE", "Cycles", "FIXED_CYCLES", "CPU_CYCLES"):
        resolved = resolve_event_name(kpep, candidate)
        if resolved:
            return resolved
    for name in sorted(kpep.get("events") or {}):
        if "CYCLE" in name.upper():
            return name
    return "CORE_ACTIVE_CYCLE"


def resolve_default_pmc_events(kpep: dict[str, Any], *, max_events: Optional[int] = None) -> list[str]:
    """Pick up to `max_events` verified universal PMC events available on the connected SoC."""
    limit = max_events if max_events is not None else max(1, min(6, int(kpep.get("configCount") or 4)))
    chosen: list[str] = []
    for candidates in PREFERRED_DEFAULT_EVENTS:
        if len(chosen) >= limit:
            break
        for cand in candidates:
            resolved = resolve_event_name(kpep, cand)
            if resolved and resolved not in chosen:
                chosen.append(resolved)
                break
    return chosen


def parse_analysis_modes_raw(raw: Any) -> list[dict[str, Any]]:
    """Decode `DeviceInfoService.allAnalysisModes` JSON array into raw dicts."""
    if isinstance(raw, (bytes, bytearray)):
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    elif isinstance(raw, str):
        parsed = json.loads(raw)
    else:
        parsed = raw
    return [e for e in parsed if isinstance(e, dict)] if isinstance(parsed, list) else []


def _extract_identifiers(expr: str) -> set[str]:
    """Extract all variable identifiers referenced in a Recount algebraic expression."""
    names: set[str] = set()
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return names
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id not in ("max", "min", "abs"):
            names.add(node.id)
    return names


def list_recount_submodes(modes_raw: Any) -> list[dict[str, Any]]:
    """List every Recount analysis group & submode advertised by the connected device."""
    entries = parse_analysis_modes_raw(modes_raw)
    out: list[dict[str, Any]] = []
    for entry in entries:
        silicon = entry.get("silicon") if isinstance(entry.get("silicon"), dict) else {}
        platform = str(silicon.get("platform") or "")
        spec = entry.get("specification") if isinstance(entry.get("specification"), dict) else {}
        group_name = str(spec.get("name") or "")
        group_display = str(spec.get("displayName") or group_name)
        plat_block = _match_platform_block(spec.get("platforms") or [], platform, mode_name=None)
        supported_set = set(plat_block.get("supportedModeNames") or []) if plat_block else set()
        for sm in spec.get("modes") or []:
            if not isinstance(sm, dict) or not sm.get("name"):
                continue
            sm_name = str(sm["name"])
            out.append(
                {
                    "group": group_name,
                    "groupDisplayName": group_display,
                    "name": sm_name,
                    "displayName": str(sm.get("displayName") or sm_name),
                    "synopsis": str(sm.get("synopsis") or ""),
                    "supportedOnDevice": (sm_name in supported_set) if supported_set else True,
                    "metricCount": len(sm.get("metrics") or []),
                }
            )
    return out


def _match_platform_block(
    platforms: list[Any],
    platform_name: str,
    *,
    mode_name: Optional[str],
) -> Optional[dict[str, Any]]:
    """Match connected SoC's `platform` against `spec.platforms` (with graceful fallback)."""
    valid = [p for p in platforms if isinstance(p, dict)]
    if not valid:
        return None
    if platform_name:
        for p in valid:
            plist = [str(x) for x in (p.get("platforms") or [])]
            if platform_name in plist:
                if mode_name is None or mode_name in (p.get("supportedModeNames") or []):
                    return p
        # Second pass: exact platform match even if supportedModeNames omitted
        for p in valid:
            if platform_name in [str(x) for x in (p.get("platforms") or [])]:
                return p
    if mode_name:
        for p in valid:
            if mode_name in (p.get("supportedModeNames") or []):
                return p
    return valid[-1]


def select_recount_mode(
    modes_raw: Any,
    mode_name: str,
    *,
    kpep: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Resolve a Recount analysis mode (group name or submode name) for the connected SoC.

    Walks expression dependencies automatically to determine the exact required leaf
    hardware PMU events, platform constants, and metric definitions.
    """
    entries = parse_analysis_modes_raw(modes_raw)
    target = str(mode_name or "").strip().lower()
    if not target:
        return None

    matched_entry = None
    matched_submode = None
    for entry in entries:
        spec = entry.get("specification") if isinstance(entry.get("specification"), dict) else {}
        gname = str(spec.get("name") or "").lower()
        submodes = [sm for sm in (spec.get("modes") or []) if isinstance(sm, dict)]
        for sm in submodes:
            if str(sm.get("name") or "").lower() == target:
                matched_entry = entry
                matched_submode = sm
                break
        if matched_submode is not None:
            break
        if gname == target and submodes:
            init_name = str(spec.get("initialModeName") or "").lower()
            matched_entry = entry
            matched_submode = next(
                (sm for sm in submodes if str(sm.get("name") or "").lower() == init_name),
                submodes[0],
            )
            break

    if matched_entry is None or matched_submode is None:
        return None

    silicon = matched_entry.get("silicon") if isinstance(matched_entry.get("silicon"), dict) else {}
    platform = str(silicon.get("platform") or "")
    cpmu = silicon.get("cpmu") if isinstance(silicon.get("cpmu"), dict) else {}
    spec = matched_entry.get("specification") or {}
    submode_name = str(matched_submode.get("name") or "")
    plat_block = _match_platform_block(spec.get("platforms") or [], platform, mode_name=submode_name)
    if not plat_block:
        return None

    expressions: dict[str, str] = {
        str(k): str(v) for k, v in (plat_block.get("expressions") or {}).items() if isinstance(v, str)
    }
    constants: dict[str, Any] = dict(plat_block.get("constants") or {})
    if isinstance(silicon.get("constants"), dict):
        constants.update(silicon["constants"])
    periods: dict[str, int] = {
        str(k): int(v) for k, v in (plat_block.get("periods") or {}).items() if isinstance(v, int)
    }
    ev_dict = (matched_entry.get("eventDictionary") or {}).get("namesToEvents") or {}

    metrics_meta: list[dict[str, Any]] = []
    metric_names: list[str] = []
    for m in matched_submode.get("metrics") or []:
        if not isinstance(m, dict) or not m.get("name"):
            continue
        mname = str(m["name"])
        metric_names.append(mname)
        metrics_meta.append(
            {
                "name": mname,
                "displayName": str(m.get("displayName") or mname),
                "shortDisplayName": str(m.get("shortDisplayName") or m.get("displayName") or mname),
                "aggregation": str(m.get("aggregation") or ""),
                "synopsis": str(m.get("synopsis") or ""),
            }
        )

    # Walk expressions starting from submode metrics to collect every required leaf PMU event.
    needed_exprs: dict[str, str] = {}
    leaf_events: list[str] = []
    seen_exprs: set[str] = set()
    queue = list(metric_names)
    while queue:
        sym = queue.pop(0)
        if sym in seen_exprs:
            continue
        seen_exprs.add(sym)
        if sym in expressions:
            expr = expressions[sym]
            needed_exprs[sym] = expr
            for ident in sorted(_extract_identifiers(expr)):
                if ident in constants:
                    continue
                if ident in expressions:
                    if ident not in seen_exprs:
                        queue.append(ident)
                else:
                    if ident not in leaf_events:
                        leaf_events.append(ident)
        elif sym in ev_dict and sym not in leaf_events:
            leaf_events.append(sym)

    # Filter/resolve against connected device's kpepDatabase when provided.
    resolved_events: list[str] = []
    missing_events: list[str] = []
    event_name_map: dict[str, str] = {}
    for ev in leaf_events:
        mapped_name = ev
        dict_entry = ev_dict.get(ev)
        if isinstance(dict_entry, dict) and isinstance(dict_entry.get("name"), str) and dict_entry["name"]:
            mapped_name = str(dict_entry["name"])
        if kpep and kpep.get("events"):
            res = resolve_event_name(kpep, mapped_name) or resolve_event_name(kpep, ev)
            if res:
                event_name_map[ev] = res
                if res not in resolved_events:
                    resolved_events.append(res)
            else:
                missing_events.append(ev)
        else:
            event_name_map[ev] = mapped_name
            if mapped_name not in resolved_events:
                resolved_events.append(mapped_name)

    max_config = int(cpmu.get("configurableCount") or (kpep.get("configCount") if kpep else 8) or 8)
    exact_platform = platform in [str(x) for x in (plat_block.get("platforms") or [])]

    return {
        "group": str(spec.get("name") or ""),
        "groupDisplayName": str(spec.get("displayName") or spec.get("name") or ""),
        "mode": submode_name,
        "displayName": str(matched_submode.get("displayName") or submode_name),
        "synopsis": str(matched_submode.get("synopsis") or ""),
        "platform": platform,
        "exactPlatformMatch": exact_platform,
        "configurableCount": max_config,
        "requiredEvents": resolved_events,
        "missingEvents": missing_events,
        "eventNameMap": event_name_map,
        "expressions": needed_exprs,
        "allExpressions": expressions,
        "constants": constants,
        "periods": periods,
        "metrics": metrics_meta,
    }


def _safe_eval_expr(expr: str, env: dict[str, float]) -> Optional[float]:
    """Safely evaluate a Recount arithmetic expression (`+ - * / max min abs`). No `eval()`."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return None

    def _ev(node: ast.AST) -> Optional[float]:
        if isinstance(node, ast.Expression):
            return _ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id in env:
                return float(env[node.id])
            return None
        if isinstance(node, ast.UnaryOp):
            val = _ev(node.operand)
            if val is None:
                return None
            if isinstance(node.op, ast.USub):
                return -val
            if isinstance(node.op, ast.UAdd):
                return +val
            return None
        if isinstance(node, ast.BinOp):
            a = _ev(node.left)
            b = _ev(node.right)
            if a is None or b is None:
                return None
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                return (a / b) if b != 0.0 else 0.0
            return None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            if fname not in ("max", "min", "abs"):
                return None
            args = [_ev(arg) for arg in node.args]
            if any(x is None for x in args) or not args:
                return None
            vals = [float(x) for x in args if x is not None]
            if fname == "max":
                return max(vals)
            if fname == "min":
                return min(vals)
            return abs(vals[0])
        return None

    result = _ev(tree)
    if result is None or not math.isfinite(result):
        return None
    return result


def evaluate_recount_mode(
    event_totals: dict[str, int | float],
    recount_spec: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate a connected device's Recount expressions against observed hardware PMC totals.

    When a platform constant varies by core cluster (e.g. `MAP_BW: {"efficiency": 5, "performance": 10}`),
    evaluates honestly for each cluster (`byCluster`) without hiding the distinction.
    """
    expressions: dict[str, str] = recount_spec.get("allExpressions") or recount_spec.get("expressions") or {}
    constants: dict[str, Any] = recount_spec.get("constants") or {}
    metrics_meta: list[dict[str, Any]] = recount_spec.get("metrics") or []
    event_name_map: dict[str, str] = recount_spec.get("eventNameMap") or {}

    # Discover cluster names if any constant is a cluster dict (e.g. efficiency / performance)
    clusters: list[str] = []
    for val in constants.values():
        if isinstance(val, dict):
            for ck in val:
                if str(ck) not in clusters:
                    clusters.append(str(ck))

    def _eval_all(cluster: Optional[str]) -> dict[str, float]:
        env: dict[str, float] = {k: float(v) for k, v in event_totals.items() if isinstance(v, (int, float))}
        for alias_ident, hw_name in event_name_map.items():
            if hw_name in env and alias_ident not in env:
                env[alias_ident] = env[hw_name]
        for cname, cval in constants.items():
            if isinstance(cval, (int, float)):
                env[cname] = float(cval)
            elif isinstance(cval, dict) and cluster and isinstance(cval.get(cluster), (int, float)):
                env[cname] = float(cval[cluster])
        # Multi-pass dependency resolution (expressions can reference other expressions like `slot`, `useful`)
        computed: dict[str, float] = {}
        for _ in range(max(1, len(expressions) + 1)):
            progressed = False
            for ename, expr in expressions.items():
                if ename in computed:
                    continue
                val = _safe_eval_expr(expr, env)
                if val is not None:
                    computed[ename] = val
                    env[ename] = val
                    progressed = True
            if not progressed:
                break
        return computed

    if clusters:
        per_cluster = {cl: _eval_all(cl) for cl in clusters}
        # Primary representative cluster: prefer "performance" if present, else first cluster
        primary_cl = "performance" if "performance" in per_cluster else clusters[0]
        primary_vals = per_cluster[primary_cl]
    else:
        per_cluster = {}
        primary_cl = None
        primary_vals = _eval_all(None)

    metrics_out: list[dict[str, Any]] = []
    for meta in metrics_meta:
        mname = meta["name"]
        if mname not in primary_vals:
            continue
        row: dict[str, Any] = {
            "name": mname,
            "displayName": meta["displayName"],
            "aggregation": meta.get("aggregation") or "",
            "value": round(primary_vals[mname], 6),
        }
        if per_cluster:
            cl_map = {
                cl: round(vals[mname], 6)
                for cl, vals in per_cluster.items()
                if mname in vals
            }
            if len(set(cl_map.values())) > 1:
                row["byCluster"] = cl_map
                row["primaryCluster"] = primary_cl
        metrics_out.append(row)

    return {
        "group": recount_spec.get("group"),
        "mode": recount_spec.get("mode"),
        "displayName": recount_spec.get("displayName"),
        "platform": recount_spec.get("platform"),
        "exactPlatformMatch": recount_spec.get("exactPlatformMatch"),
        "clusterConstantsPresent": bool(clusters),
        "metrics": metrics_out,
    }


def compute_universal_cpu_metrics(
    event_totals: dict[str, int],
    *,
    duration_s: Optional[float] = None,
    active_cpus: Optional[int] = None,
) -> dict[str, Any]:
    """Compute universal architectural CPU ratios strictly from actually observed hardware PMCs."""
    cycles = event_totals.get("CORE_ACTIVE_CYCLE") or event_totals.get("FIXED_CYCLES")
    insts = event_totals.get("INST_ALL") or event_totals.get("FIXED_INSTRUCTIONS")
    br_misp = event_totals.get("BRANCH_MISPRED_NONSPEC") or event_totals.get("INST_BRANCH_MISPRED")
    br_all = event_totals.get("INST_BRANCH") or event_totals.get("BRANCH_INST_NONSPEC")
    l1d_ld_miss = event_totals.get("L1D_CACHE_MISS_LD") or event_totals.get("L1D_CACHE_MISS_LD_NONSPEC")
    l1d_st_miss = event_totals.get("L1D_CACHE_MISS_ST") or event_totals.get("L1D_CACHE_MISS_ST_NONSPEC")
    l1i_miss = event_totals.get("L1I_CACHE_MISS_DEMAND")

    out: dict[str, Any] = {}
    if isinstance(cycles, int) and cycles > 0 and isinstance(insts, int) and insts > 0:
        out["ipc"] = round(insts / cycles, 4)
        out["cpi"] = round(cycles / insts, 4)
    if isinstance(br_misp, int) and isinstance(br_all, int) and br_all > 0:
        out["branchMispredictRatePct"] = round(100.0 * br_misp / br_all, 4)
    if isinstance(br_misp, int) and isinstance(insts, int) and insts > 0:
        out["branchMispredictMpki"] = round(1000.0 * br_misp / insts, 4)
    if isinstance(l1d_ld_miss, int) and isinstance(insts, int) and insts > 0:
        out["l1dLoadMissMpki"] = round(1000.0 * l1d_ld_miss / insts, 4)
    if isinstance(l1d_st_miss, int) and isinstance(insts, int) and insts > 0:
        out["l1dStoreMissMpki"] = round(1000.0 * l1d_st_miss / insts, 4)
    if isinstance(l1i_miss, int) and isinstance(insts, int) and insts > 0:
        out["l1iMissMpki"] = round(1000.0 * l1i_miss / insts, 4)
    if isinstance(cycles, int) and cycles > 0 and duration_s and duration_s > 0:
        out["aggregateActiveGHz"] = round(cycles / (duration_s * 1e9), 4)
        if active_cpus and active_cpus > 0:
            out["avgPerActiveCoreMHz"] = round(cycles / (duration_s * active_cpus * 1e6), 2)
    return out


def build_pmc_trigger(
    events: list[str],
    *,
    mode: str = "timer",
    interval_ns: int = 5_000_000,
    pmi_event: Optional[str] = None,
    pmi_threshold: int = 1_000_000,
    callstacks: bool = False,
    callstack_depth: int = 128,
    recount_mode: Optional[str] = None,
    uuid_str: Optional[str] = None,
) -> dict[str, Any]:
    """Build a verified `CoreProfileSessionTap` hardware PMC trigger (`tk=1` timer or `tk=2` PMI).

    Action list `ta`:
    - `[0]`: sample thread info
    - `[2]`: sample KPC counters (`PERF_KPC_Data` `0x2506000c`)
    - `[1, 1, 0]`: sample user callstack (only when `callstacks=True`)
    - `[4, event_name, "", 0]`: program each hardware PMU counter (`addPMCEventNamed:`)
    """
    clean_events = [str(e).strip() for e in events if str(e).strip()]
    if not clean_events:
        raise ValueError("至少需要指定一个 CPU PMU 计数器事件")

    actions: list[list[Any]] = [[0], [2]]
    if callstacks:
        actions.append([1, 1, 0])
    for ev in clean_events:
        actions.append([4, ev, "", 0])

    trig_uuid = uuid_str or str(uuid.uuid4())
    if mode == "pmi":
        thresh = int(pmi_threshold)
        if thresh < 10_000:
            raise ValueError("PMI 周期阈值过小（最小 10000），避免设备中断风暴")
        trigger: dict[str, Any] = {
            "tk": 2,
            "pmiem": str(pmi_event or clean_events[0]),
            "pmiet": thresh,
            "ta": actions,
            "uuid": trig_uuid,
        }
    else:
        trigger = {
            "tk": 1,
            "ti": max(1_000_000, int(interval_ns)),
            "ta": actions,
            "uuid": trig_uuid,
        }
    if callstacks:
        trigger["csd"] = int(callstack_depth)
    if recount_mode:
        # Literal Apple key spelling observed in DVTInstrumentsFoundation DTKTraceTapConfig
        trigger["recount-configuation-analysis-mode"] = str(recount_mode)
    return trigger


def _pmc_delta(prev: int, cur: int) -> int:
    """Compute monotonic hardware counter delta handling bit-63 arming flag and 47-bit wrap."""
    p = prev & _BIT63_MASK
    c = cur & _BIT63_MASK
    if c >= p:
        d = c - p
    else:
        d = (c - p) & (_PMC_WRAP_MOD - 1)
    return d if 0 <= d <= _MAX_REASONABLE_DELTA else 0


class PmcCounterTracker:
    """Inline `kd_buf` decoder for `PERF_KPC_Data` (`0x2506000c` `flags=1/2` -> up to 8 PMC slots).

    Maintains per-CPU monotonic baselines, accumulates per-CPU and total hardware event
    deltas, and emits bounded time-series samples for timeline/CSV/Perfetto visualization.
    """

    def __init__(
        self,
        event_names: list[str],
        start_ticks: int,
        ms_per_tick: float,
        duration: float,
        *,
        kpep: Optional[dict[str, Any]] = None,
        recount_spec: Optional[dict[str, Any]] = None,
        target_tids: Optional[set[int]] = None,
    ):
        self.event_names = list(event_names)
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.duration = float(duration)
        self.end = start_ticks + duration * 1000.0 / ms_per_tick
        self.kpep = kpep
        self.recount_spec = recount_spec
        self.target_tids = set(target_tids) if target_tids else None

        # Pending low 4 slots (flags=1) waiting to pair with high 4 slots (flags=2) on the same CPU
        self._pending_lo: dict[int, tuple[int, tuple[int, int, int, int]]] = {}
        self._prev_by_cpu: dict[int, list[Optional[int]]] = {}
        self.totals_by_slot: list[int] = [0] * max(8, len(self.event_names))
        self.per_cpu_by_slot: dict[int, list[int]] = {}
        self.samples_count = 0
        self.events_seen = 0
        self.timeseries: list[dict[str, Any]] = []
        self._last_ts_bucket = -1
        self._bucket_deltas: list[int] = [0] * max(8, len(self.event_names))

    def apply_kpc_config_header(self, kpc_config: list[int], kpc_classes: int = 0) -> None:
        """Refine slot-to-event mapping when a `bplist` header reports exact `kpc_config`."""
        if not kpc_config or not self.kpep:
            return
        num_to_names: dict[int, list[str]] = self.kpep.get("numberToNames") or {}
        mapped: list[str] = []
        # When fixed counters class bit (0x1) is set, fixed counters occupy slots 0..fixedCount-1.
        if kpc_classes & 0x1:
            fixed_names = [
                n
                for n, info in sorted(
                    (self.kpep.get("events") or {}).items(),
                    key=lambda kv: (kv[1].get("fixedCounter") if isinstance(kv[1].get("fixedCounter"), int) else 99),
                )
                if isinstance(info.get("fixedCounter"), int)
            ]
            mapped.extend(fixed_names)
        for cfg_word in kpc_config:
            if not isinstance(cfg_word, int) or cfg_word == 0:
                continue
            ev_num = cfg_word & 0xFFFF
            candidates = num_to_names.get(ev_num) or []
            # Prefer a candidate already in our requested event_names!
            chosen = next((c for c in candidates if c in self.event_names), candidates[0] if candidates else None)
            if chosen:
                mapped.append(chosen)
        if len(mapped) >= len(self.event_names):
            # Only replace if every requested event is accounted for or slots align cleanly.
            if all(e in mapped for e in self.event_names):
                self.event_names = mapped
                if len(self.totals_by_slot) < len(mapped):
                    pad = len(mapped) - len(self.totals_by_slot)
                    self.totals_by_slot.extend([0] * pad)
                    self._bucket_deltas.extend([0] * pad)

    def _commit_slots(self, ts: int, cpu: int, slot_offset: int, vals: tuple[int, int, int, int]) -> None:
        nslots = len(self.event_names)
        if slot_offset >= nslots:
            return
        prev_row = self._prev_by_cpu.setdefault(cpu, [None] * max(8, nslots))
        cpu_totals = self.per_cpu_by_slot.setdefault(cpu, [0] * max(8, nslots))
        if len(prev_row) < nslots:
            prev_row.extend([None] * (nslots - len(prev_row)))
        if len(cpu_totals) < nslots:
            cpu_totals.extend([0] * (nslots - len(cpu_totals)))

        any_delta = False
        for i in range(4):
            slot = slot_offset + i
            if slot >= nslots:
                break
            cur = int(vals[i])
            prev = prev_row[slot]
            prev_row[slot] = cur
            if prev is None:
                continue
            delta = _pmc_delta(prev, cur)
            if delta > 0:
                self.totals_by_slot[slot] += delta
                cpu_totals[slot] += delta
                self._bucket_deltas[slot] += delta
                any_delta = True

        if any_delta:
            self.samples_count += 1
            ms = (ts - self.start) * self.ms_per_tick
            bucket = int(ms // 100.0)  # 100 ms aggregation bins for clean timelines/CSVs
            if bucket > self._last_ts_bucket and self._last_ts_bucket >= 0:
                self._flush_bucket(self._last_ts_bucket)
            self._last_ts_bucket = bucket

    def _flush_bucket(self, bucket: int) -> None:
        if len(self.timeseries) >= _MAX_PMC_TIMESERIES:
            self._bucket_deltas = [0] * len(self._bucket_deltas)
            return
        row: dict[str, Any] = {"ms": round((bucket + 1) * 100.0, 1)}
        has_nonzero = False
        for i, name in enumerate(self.event_names):
            val = self._bucket_deltas[i]
            row[name] = val
            if val > 0:
                has_nonzero = True
        if has_nonzero:
            self.timeseries.append(row)
        self._bucket_deltas = [0] * len(self._bucket_deltas)

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        if (code & PERF_KPC_CLASS_MASK) != PERF_KPC_SUBCLASS:
            return
        if ts < self.start or ts > self.end:
            return
        if self.target_tids is not None and tid not in self.target_tids:
            return
        if code not in (PERF_KPC_DATA, PERF_KPC_DATA_THREAD, PERF_KPC_CPU_SAMPLE):
            return
        self.events_seen += 1
        if flags == 1 or flags == 0:
            self._commit_slots(ts, cpu, 0, (a, b, c, d))
        elif flags == 2:
            self._commit_slots(ts, cpu, 4, (a, b, c, d))

    def finish(self, data: dict[str, Any]) -> None:
        if self._last_ts_bucket >= 0:
            self._flush_bucket(self._last_ts_bucket)

        totals = {name: int(self.totals_by_slot[i]) for i, name in enumerate(self.event_names)}
        per_cpu = {
            str(cpu): {name: int(vals[i]) for i, name in enumerate(self.event_names) if i < len(vals)}
            for cpu, vals in sorted(self.per_cpu_by_slot.items())
        }
        active_cpus = sum(1 for vals in self.per_cpu_by_slot.values() if any(v > 0 for v in vals))
        universal = compute_universal_cpu_metrics(
            totals, duration_s=self.duration if self.duration > 0 else None, active_cpus=active_cpus or None
        )

        result: dict[str, Any] = {
            "status": "collected" if (self.events_seen > 0 and any(v > 0 for v in totals.values())) else "empty",
            "events": list(self.event_names),
            "kpcEventsSeen": self.events_seen,
            "sampleUpdates": self.samples_count,
            "activeCpuCount": active_cpus,
            "totals": totals,
            "perCpuTotals": per_cpu,
            "universalMetrics": universal,
            "timeseries": self.timeseries,
        }
        if self.recount_spec is not None and any(v > 0 for v in totals.values()):
            result["recount"] = evaluate_recount_mode(totals, self.recount_spec)
        data["cpuCounters"] = result
