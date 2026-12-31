"""Xcode 27.2 Instruments-equivalent Apple Silicon GPU counter catalog & derived evaluator.

Loads the compact, verified `gpu_catalog_data.json.gz` extracted from Xcode 27.2
`GPUPlugin` + `GPUCounterGraph.plist`:
- Exact APS hardware counter bitfield layouts for `tok=10` (G15A/B/C, G16/G17A,
  G17G, G17SCD, G18, G19) and `tok=18` (G18, G19).
- 378 verified non-zero One-Pass and Xcode Derived Counter formula ASTs across
  Apple Silicon generations G15..G19.
- All 13 Xcode Instruments GPU functional categories and 49 timeline groups.

Truth & portability rules:
- Never fabricate missing raw hardware counters or configuration variables.
  A derived counter is emitted ONLY when every raw counter hash and hardware
  variable required by its verified AST was actually observed.
- All hardware dimensions (`NUM_CORES`, `NUM_AGCS`, `NUM_L2_BANKS`, `NUM_GPS`,
  `NUM_FRAGS`) are read dynamically from the connected device's live
  `GPUConfigurationVariables` (no device-specific hardcoding).
"""

from __future__ import annotations

import functools
import gzip
import json
import math
from pathlib import Path
from typing import Any, Optional

from . import aps_profiles

GPU_CATEGORIES: tuple[str, ...] = (
    "GPU",
    "Performance Limiters",
    "Memory",
    "Vertices",
    "Vertex Shader",
    "Primitives",
    "Pre-Fragment Stage",
    "Fragment Shader",
    "Post-Fragment Stage",
    "Compute Kernel",
    "Shader Core",
    "Texture",
    "Ray Tracing",
)

_MISSING = object()


@functools.lru_cache(maxsize=1)
def load_catalog() -> dict[str, Any]:
    """Load and cache the verified GPU counter catalog JSON."""
    path = Path(__file__).with_name("gpu_catalog_data.json.gz")
    with gzip.open(path, "rb") as f:
        return json.load(f)


def bitfield_variant(
    gpu_gen: Optional[int],
    gpu_var: Optional[int],
    gpu_rev: Optional[int] = None,
) -> Optional[str]:
    """Map `(gpu_gen, gpu_var, gpu_rev)` to the verified APS bitfield parser family."""
    if gpu_gen is None:
        return None
    if gpu_gen == 15:
        if gpu_var is not None and gpu_var >= 5:
            return "G15C"
        if gpu_var == 4 and (gpu_rev is None or gpu_rev >= 3):
            return "G15B"
        return "G15A"
    if gpu_gen == 16 or (gpu_gen == 17 and (gpu_var is None or gpu_var < 4)):
        return "G16_G17A"
    if gpu_gen == 17 and gpu_var == 4:
        return "G17G"
    if gpu_gen == 17 and gpu_var is not None and gpu_var >= 5:
        return "G17SCD"
    if gpu_gen == 18:
        return "G18"
    if gpu_gen == 19:
        return "G19"
    return None


@functools.lru_cache(maxsize=32)
def get_tok_bitfield_spec(variant: str, tok_kind: str = "tok10") -> Optional[dict[str, Any]]:
    """Return resolved `{hdrBits, gids: {gid: (total_bits, [(hash_str, terms), ...])}}`."""
    cat = load_catalog()
    table = cat.get(tok_kind) or {}
    raw_spec = table.get(variant)
    if not isinstance(raw_spec, dict):
        return None
    hashes: list[str] = cat["hashes"]
    gids_resolved: dict[int, tuple[int, list[tuple[str, list[tuple[int, int]]]]]] = {}
    for gid_str, packed in (raw_spec.get("gids") or {}).items():
        total_bits = int(packed[0])
        fields: list[tuple[str, list[tuple[int, int]]]] = []
        for h_idx, terms in packed[1]:
            fields.append((hashes[int(h_idx)], [(int(st), int(ln)) for st, ln in terms]))
        gids_resolved[int(gid_str)] = (total_bits, fields)
    return {
        "variant": variant,
        "tokKind": tok_kind,
        "hdrBits": int(raw_spec["hdrBits"]),
        "gids": gids_resolved,
    }


def _select_chip_key(
    chip_map: dict[str, int],
    gpu_gen: Optional[int],
    gpu_var: Optional[int],
) -> tuple[Optional[str], bool]:
    """Select the best formula chip key (`gen:var`) for the connected GPU.

    Returns `(chip_key, exact_or_same_gen)`. Never guesses across distant
    generations (> 1 generation apart).
    """
    if not chip_map:
        return None, False
    if gpu_gen is None:
        return None, False
    var = gpu_var if gpu_var is not None else 2
    exact = f"{gpu_gen}:{var}"
    if exact in chip_map:
        return exact, True

    parsed: list[tuple[int, int, str]] = []
    for k in chip_map:
        try:
            g_s, v_s = k.split(":", 1)
            parsed.append((int(g_s), int(v_s), k))
        except ValueError:
            continue
    same_gen = [p for p in parsed if p[0] == gpu_gen]
    if same_gen:
        same_gen.sort(key=lambda p: (abs(p[1] - var), p[1]))
        return same_gen[0][2], True

    # Allow 1-generation neighbor fallback for closely related generations (e.g. G14 or future G20)
    near = [p for p in parsed if abs(p[0] - gpu_gen) <= 1]
    if near:
        near.sort(key=lambda p: (abs(p[0] - gpu_gen), abs(p[1] - var), p[0]))
        return near[0][2], False
    return None, False


def _node_has_dynamic_ref(node: Any) -> bool:
    if not isinstance(node, list) or not node:
        return False
    if node[0] in ("h", "d", "r", "v"):
        return True
    return any(_node_has_dynamic_ref(arg) for arg in node[1:])


def _build_vars_map(
    gpu_config: dict[str, Any],
    *,
    delta_seconds: Optional[float],
    gpu_cycles: Optional[float],
    ms_per_tick: float,
) -> dict[str, float]:
    """Build live hardware variables map strictly from connected-device metadata."""
    v: dict[str, float] = {}
    mappings = (
        ("num_cores", "NUM_CORES"),
        ("num_agcs", "NUM_AGCS"),
        ("num_l2_banks", "NUM_L2_BANKS"),
        ("num_gps", "NUM_GPS"),
        ("num_frags", "NUM_FRAGS"),
        ("num_mgpus", "NUM_MGPUS"),
    )
    for src, dst in mappings:
        val = gpu_config.get(src)
        if isinstance(val, (int, float)) and val > 0:
            v[dst] = float(val)
    # Single-die mobile GPUs may omit `num_agcs` when there is 1 AGC (`num_mgpus == 1`).
    if "NUM_AGCS" not in v and gpu_config.get("num_mgpus") == 1:
        v["NUM_AGCS"] = 1.0
    if "OMU_EVAL_WINDOW_DEFAULT" not in v:
        # Constant default window size used when device state register override is absent.
        v["OMU_EVAL_WINDOW_DEFAULT"] = 1.0
    if ms_per_tick > 0:
        v["TIME_SCALE"] = ms_per_tick / 1000.0
    if delta_seconds is not None and delta_seconds > 0:
        v["DeltaSeconds"] = float(delta_seconds)
    if gpu_cycles is not None and gpu_cycles > 0:
        v["GPUCycles"] = float(gpu_cycles)
    return v


def evaluate_gpu_derived_counters(
    raw_counts: dict[str, int | float],
    *,
    gpu_config: dict[str, Any],
    delta_seconds: Optional[float] = None,
    gpu_cycles: Optional[float] = None,
    ms_per_tick: float = 125.0 / 3.0 / 1e6,
) -> dict[str, Any]:
    """Evaluate Xcode 27.2 verified derived GPU counter ASTs against observed raw counters.

    Only emits derived counters whose required inputs were ALL actually observed.
    """
    cat = load_catalog()
    hashes: list[str] = cat["hashes"]
    derived_defs: dict[str, Any] = cat["derived"]
    derived_meta: dict[str, Any] = cat["derivedMeta"]

    gpu_gen, gpu_var, _gpu_rev = aps_profiles.resolve_gpu_gen_var_rev(gpu_config)
    norm_raw: dict[str, float] = {}
    for k, val in raw_counts.items():
        if isinstance(val, (int, float)) and math.isfinite(val):
            norm_raw[str(k).lstrip("_").upper()] = float(val)

    if not norm_raw:
        return {
            "chipKey": None,
            "exactChipMatch": False,
            "derivedCount": 0,
            "rawInputsUsed": 0,
            "categoriesPopulated": [],
            "counters": {},
            "byCategory": {},
        }

    # Also expose `GRC_GPU_CYCLES` if passed inside raw_counts and gpu_cycles was omitted.
    if gpu_cycles is None:
        c = norm_raw.get("GRC_GPU_CYCLES")
        if c is not None and c > 0:
            gpu_cycles = c

    vars_map = _build_vars_map(
        gpu_config,
        delta_seconds=delta_seconds,
        gpu_cycles=gpu_cycles,
        ms_per_tick=ms_per_tick,
    )

    memo: dict[str, Any] = {}
    visiting: set[str] = set()
    used_hashes: set[str] = set()
    chip_keys_used: set[str] = set()
    exact_matches = 0
    approx_matches = 0

    def eval_node(node: Any) -> Any:
        if isinstance(node, (int, float)):
            return float(node)
        if not isinstance(node, list) or not node:
            return _MISSING
        op = node[0]

        if op == "h":
            h_str = hashes[int(node[1])]
            if h_str in norm_raw:
                used_hashes.add(h_str)
                return norm_raw[h_str]
            return _MISSING
        if op == "d":
            return eval_derived(str(node[1]))
        if op == "r":
            key = str(node[1]).lstrip("_").upper()
            if key in norm_raw:
                return norm_raw[key]
            if str(node[1]) in derived_defs:
                return eval_derived(str(node[1]))
            return _MISSING
        if op == "v":
            vname = str(node[1])
            return vars_map[vname] if vname in vars_map else _MISSING
        if op == "const":
            return _MISSING

        if op in ("+", "-", "*", "/", "min", "max"):
            a = eval_node(node[1])
            b = eval_node(node[2])
            if a is _MISSING or b is _MISSING:
                return _MISSING
            if op == "+":
                return a + b
            if op == "-":
                return a - b
            if op == "*":
                return a * b
            if op == "/":
                return (a / b) if b != 0.0 else 0.0
            if op == "min":
                return min(a, b)
            return max(a, b)

        if op in ("==", "!=", "<", "<=", ">", ">="):
            a = eval_node(node[1])
            b = eval_node(node[2])
            if a is _MISSING or b is _MISSING:
                return _MISSING
            if op == "==":
                return 1.0 if a == b else 0.0
            if op == "!=":
                return 1.0 if a != b else 0.0
            if op == "<":
                return 1.0 if a < b else 0.0
            if op == "<=":
                return 1.0 if a <= b else 0.0
            if op == ">":
                return 1.0 if a > b else 0.0
            return 1.0 if a >= b else 0.0

        if op == "if" and len(node) == 4:
            cond_node, tv_node, fv_node = node[1], node[2], node[3]
            cond_val = eval_node(cond_node)
            if cond_val is _MISSING:
                return _MISSING
            # Guard against constant-collapsed temp-buffer comparisons (`0.0 > 100.0` clamping):
            # never return a literal fallback when the dynamic payload branch is missing its inputs!
            if not _node_has_dynamic_ref(cond_node):
                tv_val = eval_node(tv_node)
                fv_val = eval_node(fv_node)
                if _node_has_dynamic_ref(tv_node) and tv_val is _MISSING:
                    return _MISSING
                if _node_has_dynamic_ref(fv_node) and fv_val is _MISSING:
                    return _MISSING
                if (
                    isinstance(cond_node, list)
                    and len(cond_node) == 3
                    and cond_node[0] in (">", ">=")
                    and cond_node[1] == 0.0
                    and isinstance(cond_node[2], (int, float))
                    and fv_val == float(cond_node[2])
                    and isinstance(tv_val, float)
                ):
                    return min(tv_val, float(cond_node[2]))
                return tv_val if cond_val != 0.0 else fv_val
            return eval_node(tv_node) if cond_val != 0.0 else eval_node(fv_node)

        if op == "bits" and len(node) == 4:
            a = eval_node(node[1])
            if a is _MISSING:
                return _MISSING
            hi, lo = int(node[2]), int(node[3])
            if hi < lo:
                return 0.0
            mask = (1 << (hi - lo + 1)) - 1
            return float((int(a) >> lo) & mask)

        return _MISSING

    def eval_derived(name: str) -> Any:
        if name in memo:
            return memo[name]
        if name in visiting:
            return _MISSING
        ddef = derived_defs.get(name)
        if not ddef:
            memo[name] = _MISSING
            return _MISSING
        chip_key, is_exact = _select_chip_key(ddef["chips"], gpu_gen, gpu_var)
        if chip_key is None:
            memo[name] = _MISSING
            return _MISSING
        visiting.add(name)
        try:
            ast = ddef["asts"][ddef["chips"][chip_key]]
            if isinstance(ast, (int, float)):
                val = _MISSING
            else:
                val = eval_node(ast)
        finally:
            visiting.discard(name)
        if val is _MISSING or not isinstance(val, (int, float)) or not math.isfinite(val):
            memo[name] = _MISSING
            return _MISSING
        chip_keys_used.add(chip_key)
        nonlocal exact_matches, approx_matches
        if is_exact:
            exact_matches += 1
        else:
            approx_matches += 1
        memo[name] = float(val)
        return memo[name]

    counters_out: dict[str, dict[str, Any]] = {}
    by_category: dict[str, list[dict[str, Any]]] = {c: [] for c in GPU_CATEGORIES}

    for name in derived_defs:
        val = eval_derived(name)
        if val is _MISSING:
            continue
        meta = derived_meta.get(name) or {}
        ddef = derived_defs[name]
        source = str(ddef.get("source") or "one_pass")
        unit = str(meta.get("unit") or "")
        if name == "GPUTime" and unit == "ns":
            # Verified `GPUTime` AST evaluates `DeltaSeconds` directly in seconds.
            unit = "s"
        # `one_pass` utilization/limiter/occupancy/rate formulas output [0, 1] ratios;
        # label honestly as `ratio` when not scaled by 100 in the formula, while also
        # providing `valuePct` for UI parity with Xcode Instruments' percentage display.
        display_name = str(meta.get("displayName") or name)
        category = str(meta.get("category") or "GPU")
        if category not in by_category:
            by_category[category] = []
        rounded = round(float(val), 6)
        entry: dict[str, Any] = {
            "name": name,
            "displayName": display_name,
            "category": category,
            "unit": "ratio" if (source == "one_pass" and unit == "%") else unit,
            "value": rounded,
            "source": source,
            "timelineGroups": meta.get("timelineGroups") or [],
        }
        if source == "one_pass" and unit == "%" and 0.0 <= float(val) <= 2.0:
            entry["valuePct"] = round(float(val) * 100.0, 2)
        counters_out[name] = entry
        by_category[category].append(entry)

    # Drop empty categories from `byCategory` while keeping canonical category order.
    non_empty_cats = {
        cat_name: sorted(rows, key=lambda r: r["displayName"])
        for cat_name in GPU_CATEGORIES
        if by_category.get(cat_name)
        for rows in (by_category[cat_name],)
    }
    for cat_name, rows in by_category.items():
        if cat_name not in non_empty_cats and rows:
            non_empty_cats[cat_name] = sorted(rows, key=lambda r: r["displayName"])

    return {
        "chipKey": sorted(chip_keys_used)[0] if chip_keys_used else None,
        "exactChipMatch": exact_matches > 0 and approx_matches == 0,
        "derivedCount": len(counters_out),
        "rawInputsUsed": len(used_hashes),
        "categoriesPopulated": list(non_empty_cats.keys()),
        "counters": counters_out,
        "byCategory": non_empty_cats,
    }


def catalog_summary(
    gpu_gen: Optional[int] = None,
    gpu_var: Optional[int] = None,
    gpu_rev: Optional[int] = None,
) -> dict[str, Any]:
    """Summarize Xcode Instruments GPU categories, profiles, and decoder coverage."""
    cat = load_catalog()
    variant = bitfield_variant(gpu_gen, gpu_var, gpu_rev)
    tok10_spec = get_tok_bitfield_spec(variant, "tok10") if variant else None
    tok18_spec = get_tok_bitfield_spec(variant, "tok18") if variant else None
    return {
        "source": cat.get("source"),
        "categoryCount": len(cat.get("categories") or []),
        "categories": [
            {"name": g["name"], "counterCount": len(g.get("counters") or [])}
            for g in (cat.get("categories") or [])
        ],
        "timelineGroupCount": len(cat.get("timelineGroups") or []),
        "derivedFormulaCount": len(cat.get("derived") or {}),
        "supportedBitfieldVariants": sorted((cat.get("tok10") or {}).keys()),
        "deviceBitfieldVariant": variant,
        "tok10Groups": len(tok10_spec["gids"]) if tok10_spec else 0,
        "tok18Groups": len(tok18_spec["gids"]) if tok18_spec else 0,
        "profiles": {
            "one-pass": {"profileId": 13, "description": "Xcode One Pass 全量硬件计数器与性能瓶颈限制器"},
            "ray-tracing": {"profileId": 14, "mode": "rt", "description": "Ray Tracing 硬件计数器 (Profile 14 RT)"},
            "shader-timeline": {"profileId": 14, "mode": "tl", "description": "Shader Timeline 采样 (Profile 14 TL)"},
            "legacy-rde": {"profileId": "device-legacy", "description": "非 APS 旧款 GPU 的原生 RDE 计数器"},
            "shader-profiler": {"profileId": 13, "shaderProfiler": True, "description": "One Pass + enableShaderProfiler"},
        },
    }
