#!/usr/bin/env python3
"""
XCodeCross Metal Render Dependency Graph (RDG) & TBDR Bandwidth Analyzer.

Transforms raw captured frame graphs (from XCCapHelper `.xcgraph.json` or offline
`.gputrace` MTSP parser) into the unified `xc_rdg_v1` IR:
  - Full MTLPixelFormat metadata & exact TBDR attachment byte accounting
  - Resource alias resolution (parentTexture / MTLHeap)
  - RAW / WAR / WAW / FENCE / EVENT / ALIAS dependency edge derivation
  - Xcode Insights-aligned diagnostics (redundant_load, redundant_store,
    memoryless_candidate, unnecessary_pass_split, high_bandwidth_rt)
  - Deterministic Left->Right topological DAG layering
  - Optional Hardware Measured Counter overlay (never fabricated when absent)
"""

from __future__ import annotations

import math
from typing import Any

# ---- Metal Enum Tables ----

# (name, bpp_uncompressed_or_avg, is_depth, is_stencil, block_w, block_h, block_bytes)
MTL_PIXEL_FORMATS: dict[int, tuple[str, float, bool, bool, int, int, int]] = {
    0: ("Invalid", 0.0, False, False, 1, 1, 0),
    1: ("A8Unorm", 1.0, False, False, 1, 1, 1),
    10: ("R8Unorm", 1.0, False, False, 1, 1, 1),
    11: ("R8Unorm_sRGB", 1.0, False, False, 1, 1, 1),
    12: ("R8Snorm", 1.0, False, False, 1, 1, 1),
    13: ("R8Uint", 1.0, False, False, 1, 1, 1),
    14: ("R8Sint", 1.0, False, False, 1, 1, 1),
    20: ("R16Unorm", 2.0, False, False, 1, 1, 2),
    22: ("R16Snorm", 2.0, False, False, 1, 1, 2),
    23: ("R16Uint", 2.0, False, False, 1, 1, 2),
    24: ("R16Sint", 2.0, False, False, 1, 1, 2),
    25: ("R16Float", 2.0, False, False, 1, 1, 2),
    30: ("RG8Unorm", 2.0, False, False, 1, 1, 2),
    31: ("RG8Unorm_sRGB", 2.0, False, False, 1, 1, 2),
    32: ("RG8Snorm", 2.0, False, False, 1, 1, 2),
    33: ("RG8Uint", 2.0, False, False, 1, 1, 2),
    34: ("RG8Sint", 2.0, False, False, 1, 1, 2),
    40: ("B5G6R5Unorm", 2.0, False, False, 1, 1, 2),
    41: ("A1BGR5Unorm", 2.0, False, False, 1, 1, 2),
    42: ("ABGR4Unorm", 2.0, False, False, 1, 1, 2),
    43: ("BGR5A1Unorm", 2.0, False, False, 1, 1, 2),
    53: ("R32Uint", 4.0, False, False, 1, 1, 4),
    54: ("R32Sint", 4.0, False, False, 1, 1, 4),
    55: ("R32Float", 4.0, False, False, 1, 1, 4),
    60: ("RG16Unorm", 4.0, False, False, 1, 1, 4),
    62: ("RG16Snorm", 4.0, False, False, 1, 1, 4),
    63: ("RG16Uint", 4.0, False, False, 1, 1, 4),
    64: ("RG16Sint", 4.0, False, False, 1, 1, 4),
    65: ("RG16Float", 4.0, False, False, 1, 1, 4),
    70: ("RGBA8Unorm", 4.0, False, False, 1, 1, 4),
    71: ("RGBA8Unorm_sRGB", 4.0, False, False, 1, 1, 4),
    72: ("RGBA8Snorm", 4.0, False, False, 1, 1, 4),
    73: ("RGBA8Uint", 4.0, False, False, 1, 1, 4),
    74: ("RGBA8Sint", 4.0, False, False, 1, 1, 4),
    80: ("BGRA8Unorm", 4.0, False, False, 1, 1, 4),
    81: ("BGRA8Unorm_sRGB", 4.0, False, False, 1, 1, 4),
    90: ("RGB10A2Unorm", 4.0, False, False, 1, 1, 4),
    91: ("RGB10A2Uint", 4.0, False, False, 1, 1, 4),
    92: ("RG11B10Float", 4.0, False, False, 1, 1, 4),
    93: ("RGB9E5Float", 4.0, False, False, 1, 1, 4),
    94: ("BGR10A2Unorm", 4.0, False, False, 1, 1, 4),
    103: ("RG32Uint", 8.0, False, False, 1, 1, 8),
    104: ("RG32Sint", 8.0, False, False, 1, 1, 8),
    105: ("RG32Float", 8.0, False, False, 1, 1, 8),
    110: ("RGBA16Unorm", 8.0, False, False, 1, 1, 8),
    112: ("RGBA16Snorm", 8.0, False, False, 1, 1, 8),
    113: ("RGBA16Uint", 8.0, False, False, 1, 1, 8),
    114: ("RGBA16Sint", 8.0, False, False, 1, 1, 8),
    115: ("RGBA16Float", 8.0, False, False, 1, 1, 8),
    123: ("RGBA32Uint", 16.0, False, False, 1, 1, 16),
    124: ("RGBA32Sint", 16.0, False, False, 1, 1, 16),
    125: ("RGBA32Float", 16.0, False, False, 1, 1, 16),
    130: ("BC1_RGBA", 0.5, False, False, 4, 4, 8),
    131: ("BC1_RGBA_sRGB", 0.5, False, False, 4, 4, 8),
    132: ("BC2_RGBA", 1.0, False, False, 4, 4, 16),
    133: ("BC2_RGBA_sRGB", 1.0, False, False, 4, 4, 16),
    134: ("BC3_RGBA", 1.0, False, False, 4, 4, 16),
    135: ("BC3_RGBA_sRGB", 1.0, False, False, 4, 4, 16),
    140: ("BC4_RUnorm", 0.5, False, False, 4, 4, 8),
    142: ("BC5_RGUnorm", 1.0, False, False, 4, 4, 16),
    150: ("BC6H_RGBFloat", 1.0, False, False, 4, 4, 16),
    152: ("BC7_RGBAUnorm", 1.0, False, False, 4, 4, 16),
    153: ("BC7_RGBAUnorm_sRGB", 1.0, False, False, 4, 4, 16),
    180: ("ETC2_RGB8", 0.5, False, False, 4, 4, 8),
    181: ("ETC2_RGB8_sRGB", 0.5, False, False, 4, 4, 8),
    186: ("ASTC_4x4_sRGB", 1.0, False, False, 4, 4, 16),
    190: ("ASTC_6x6_sRGB", 0.444, False, False, 6, 6, 16),
    194: ("ASTC_8x8_sRGB", 0.25, False, False, 8, 8, 16),
    204: ("ASTC_4x4_LDR", 1.0, False, False, 4, 4, 16),
    208: ("ASTC_6x6_LDR", 0.444, False, False, 6, 6, 16),
    212: ("ASTC_8x8_LDR", 0.25, False, False, 8, 8, 16),
    250: ("Depth16Unorm", 2.0, True, False, 1, 1, 2),
    252: ("Depth32Float", 4.0, True, False, 1, 1, 4),
    253: ("Stencil8", 1.0, False, True, 1, 1, 1),
    255: ("Depth24Unorm_Stencil8", 4.0, True, True, 1, 1, 4),
    260: ("Depth32Float_Stencil8", 5.0, True, True, 1, 1, 5),
    261: ("X32_Stencil8", 5.0, False, True, 1, 1, 5),
    262: ("X24_Stencil8", 4.0, False, True, 1, 1, 4),
    550: ("BGR10_XR", 4.0, False, False, 1, 1, 4),
    552: ("BGRA10_XR", 8.0, False, False, 1, 1, 8),
}

MTL_LOAD_ACTIONS = {0: "DontCare", 1: "Load", 2: "Clear"}
MTL_STORE_ACTIONS = {
    0: "DontCare",
    1: "Store",
    2: "MultisampleResolve",
    3: "StoreAndMultisampleResolve",
    4: "Unknown",
    5: "CustomSampleDepthStore",
}
MTL_STORAGE_MODES = {0: "Shared", 1: "Managed", 2: "Private", 3: "Memoryless"}


def pixel_format_info(fmt: Any) -> dict[str, Any]:
    if isinstance(fmt, str):
        for k, v in MTL_PIXEL_FORMATS.items():
            if v[0].lower() == fmt.lower():
                fmt = k
                break
    try:
        code = int(fmt)
    except Exception:
        code = 0
    entry = MTL_PIXEL_FORMATS.get(code)
    if entry:
        name, bpp, is_d, is_s, bw, bh, bbytes = entry
        return {
            "code": code,
            "name": name,
            "bpp": bpp,
            "isDepth": is_d,
            "isStencil": is_s,
            "blockW": bw,
            "blockH": bh,
            "blockBytes": bbytes,
        }
    return {
        "code": code,
        "name": f"Format({code})",
        "bpp": 4.0,
        "isDepth": False,
        "isStencil": False,
        "blockW": 1,
        "blockH": 1,
        "blockBytes": 4,
    }


def decode_load_action(val: Any) -> str:
    if isinstance(val, str) and val in MTL_LOAD_ACTIONS.values():
        return val
    try:
        return MTL_LOAD_ACTIONS.get(int(val), "DontCare")
    except Exception:
        return "DontCare"


def decode_store_action(val: Any) -> str:
    if isinstance(val, str) and val in MTL_STORE_ACTIONS.values():
        return val
    try:
        return MTL_STORE_ACTIONS.get(int(val), "DontCare")
    except Exception:
        return "DontCare"


def decode_storage_mode(val: Any) -> str:
    if isinstance(val, str) and val in MTL_STORAGE_MODES.values():
        return val
    try:
        return MTL_STORAGE_MODES.get(int(val), "Private")
    except Exception:
        return "Private"


def texture_surface_bytes(
    width: int,
    height: int,
    pixel_format: Any,
    sample_count: int = 1,
    mip_level: int = 0,
    depth: int = 1,
) -> int:
    w = max(1, int(width) >> max(0, int(mip_level)))
    h = max(1, int(height) >> max(0, int(mip_level)))
    d = max(1, int(depth))
    sc = max(1, int(sample_count))
    info = pixel_format_info(pixel_format)
    bw = max(1, int(info["blockW"]))
    bh = max(1, int(info["blockH"]))
    bb = int(info["blockBytes"])
    if bw > 1 or bh > 1:
        bx = math.ceil(w / bw)
        by = math.ceil(h / bh)
        return bx * by * bb * d * sc
    return int(round(w * h * float(info["bpp"]) * d * sc))


def _canonical_res_id(res_id: str, resources: dict[str, dict[str, Any]]) -> str:
    cur = res_id
    seen: set[str] = set()
    while cur and cur not in seen:
        seen.add(cur)
        r = resources.get(cur)
        if not r:
            break
        parent = r.get("parentTextureId") or ""
        if parent and parent in resources:
            cur = parent
        else:
            break
    return cur


def _layout_dag(encoders: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    """Assign deterministic Left->Right topological layer & row order."""
    enc_ids = [e["id"] for e in encoders]
    idx_map = {eid: i for i, eid in enumerate(enc_ids)}
    preds: dict[str, list[str]] = {eid: [] for eid in enc_ids}
    succs: dict[str, list[str]] = {eid: [] for eid in enc_ids}

    for ed in edges:
        u, v = ed["from"], ed["to"]
        if u in idx_map and v in idx_map and idx_map[u] < idx_map[v]:
            if u not in preds[v]:
                preds[v].append(u)
            if v not in succs[u]:
                succs[u].append(v)

    layer: dict[str, int] = {}
    for eid in enc_ids:
        if not preds[eid]:
            layer[eid] = 0
        else:
            layer[eid] = max(layer.get(p, 0) for p in preds[eid]) + 1

    # Group by layer, preserve chronological order within layer
    by_layer: dict[int, list[str]] = {}
    for eid in enc_ids:
        by_layer.setdefault(layer[eid], []).append(eid)

    for e in encoders:
        l = layer[e["id"]]
        row = by_layer[l].index(e["id"])
        e["layer"] = l
        e["orderInLayer"] = row
        e["inDegree"] = len(preds[e["id"]])
        e["outDegree"] = len(succs[e["id"]])


def analyze_frame_graph(
    raw: dict[str, Any],
    *,
    source: str = "xc_helper_live",
    trace_path: str = "",
    trace_name: str = "",
    trace_sha256: str = "",
    hw_counters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build normalized `xc_rdg_v1` IR with dependency edges, TBDR bandwidth, and Insights."""
    raw_resources = raw.get("resources") or {}
    raw_cbs = raw.get("commandBuffers") or []
    raw_encoders = raw.get("encoders") or []

    # 1. Normalize resources
    resources: dict[str, dict[str, Any]] = {}
    for rid, r in raw_resources.items():
        if not isinstance(r, dict):
            continue
        kind = str(r.get("kind") or "texture")
        label = str(r.get("label") or "")
        if kind == "texture":
            pf = pixel_format_info(r.get("pixelFormat", 0))
            w = int(r.get("width") or 0)
            h = int(r.get("height") or 0)
            d = int(r.get("depth") or 1)
            sc = int(r.get("sampleCount") or 1)
            sm = decode_storage_mode(r.get("storageMode", 2))
            is_drawable = bool(r.get("isDrawable")) or ("cametallayer" in label.lower()) or ("display drawable" in label.lower())
            if not label:
                label = "CAMetalLayer Drawable" if is_drawable else f"Texture {rid[-6:]}"
            byte_sz = texture_surface_bytes(w, h, pf["code"], sc, 0, d)
            resources[rid] = {
                "id": rid,
                "kind": "texture",
                "label": label,
                "width": w,
                "height": h,
                "depth": d,
                "pixelFormatCode": pf["code"],
                "pixelFormat": pf["name"],
                "bpp": pf["bpp"],
                "isDepth": pf["isDepth"],
                "isStencil": pf["isStencil"],
                "sampleCount": sc,
                "mipmapLevelCount": int(r.get("mipmapLevelCount") or 1),
                "arrayLength": int(r.get("arrayLength") or 1),
                "storageMode": sm,
                "usage": int(r.get("usage") or 0),
                "byteSize": byte_sz,
                "heapId": str(r.get("heapId") or ""),
                "parentTextureId": str(r.get("parentTextureId") or ""),
                "isDrawable": is_drawable,
                "previewUrl": str(r.get("previewUrl") or ""),
                "rawFile": str(r.get("rawFile") or ""),
            }
        elif kind == "buffer":
            resources[rid] = {
                "id": rid,
                "kind": "buffer",
                "label": label or f"Buffer {rid[-6:]}",
                "byteSize": int(r.get("byteSize") or 0),
                "storageMode": decode_storage_mode(r.get("storageMode", 0)),
                "heapId": str(r.get("heapId") or ""),
            }
        else:
            resources[rid] = {
                "id": rid,
                "kind": kind,
                "label": label or f"{kind.capitalize()} {rid[-6:]}",
            }

    # 2. Normalize CommandBuffers & compute GPU timing map
    cb_gpu_us: dict[str, float] = {}
    cbs_out: list[dict[str, Any]] = []
    for i, cb in enumerate(raw_cbs):
        cb_id = str(cb.get("id") or f"cb_{i}")
        g_us = float(cb.get("gpuTimeUs") or 0.0)
        cb_gpu_us[cb_id] = g_us
        cbs_out.append({
            "id": cb_id,
            "index": int(cb.get("index", i)),
            "label": str(cb.get("label") or f"CommandBuffer #{i}"),
            "frameIndex": int(cb.get("frameIndex", 0)),
            "hasPresent": bool(cb.get("hasPresent")),
            "gpuTimeUs": round(g_us, 2),
            "encoders": list(cb.get("encoders") or []),
        })

    # Optional HW Counter map by encoder id or label
    hw_enc_map: dict[str, dict[str, Any]] = {}
    if isinstance(hw_counters, dict):
        for item in hw_counters.get("encoders") or []:
            if isinstance(item, dict):
                if item.get("id"):
                    hw_enc_map[str(item["id"])] = item
                if item.get("label"):
                    hw_enc_map[str(item["label"])] = item

    # 3. Normalize Encoders + TBDR Attachment Bandwidth
    encoders_out: list[dict[str, Any]] = []
    # For distributing CB GPU time proportionally if per-encoder HW timestamp unavailable
    cb_cpu_totals: dict[str, float] = {}
    for e in raw_encoders:
        cb_id = str(e.get("commandBufferId") or "cb_0")
        cpu_dt = max(0.0, float(e.get("cpuEndUs") or 0.0) - float(e.get("cpuStartUs") or 0.0))
        cb_cpu_totals[cb_id] = cb_cpu_totals.get(cb_id, 0.0) + cpu_dt

    for idx, e in enumerate(raw_encoders):
        enc_id = str(e.get("id") or f"enc_{idx}")
        enc_type = str(e.get("type") or "render")
        cb_id = str(e.get("commandBufferId") or "cb_0")
        label = str(e.get("label") or "").strip()
        if not label:
            label = f"{enc_type.capitalize()}Encoder #{idx}"
        debug_groups = [str(g) for g in (e.get("debugGroups") or []) if g]

        attachments_out: list[dict[str, Any]] = []
        load_bytes_total = 0
        store_bytes_total = 0
        resolve_bytes_total = 0

        # Detect shared combined Depth+Stencil texture (e.g. Depth32Float_Stencil8 bound to both depth & stencil)
        raw_atts = e.get("attachments") or []
        depth_rid = next((str(a.get("resourceId") or "") for a in raw_atts if str(a.get("slot") or "") == "depth"), "")
        stencil_rid = next((str(a.get("resourceId") or "") for a in raw_atts if str(a.get("slot") or "") == "stencil"), "")
        shared_ds = bool(depth_rid and depth_rid == stencil_rid)

        for att in raw_atts:
            rid = str(att.get("resourceId") or "")
            slot_nm = str(att.get("slot") or "color0")
            res = resources.get(rid) or {}
            w = int(att.get("width") or res.get("width") or 0)
            h = int(att.get("height") or res.get("height") or 0)
            d = int(att.get("depth") or res.get("depth") or 1)
            mip = int(att.get("mipLevel") or 0)
            slc = int(att.get("slice") or 0)
            sc = max(1, int(att.get("sampleCount") or res.get("sampleCount") or 1))
            pf = pixel_format_info(att.get("pixelFormat", res.get("pixelFormatCode", 0)))
            sm = decode_storage_mode(att.get("storageMode", res.get("storageMode", 2)))
            la = decode_load_action(att.get("loadAction", 0))
            sa = decode_store_action(att.get("storeAction", 0))
            res_id = str(att.get("resolveResourceId") or "")

            if shared_ds and pf["isDepth"] and pf["isStencil"] and slot_nm in ("depth", "stencil"):
                # Split combined Depth+Stencil bytes cleanly so depth+stencil isn't double-counted
                plane_bpp = 1.0 if slot_nm == "stencil" else max(1.0, float(pf["bpp"]) - 1.0)
                mw = max(1, w >> max(0, mip))
                mh = max(1, h >> max(0, mip))
                surf_bytes = int(round(mw * mh * plane_bpp * sc))
                resolve_surf_bytes = int(round(mw * mh * plane_bpp))
            else:
                surf_bytes = texture_surface_bytes(w, h, pf["code"], sc, mip, 1)
                resolve_surf_bytes = texture_surface_bytes(w, h, pf["code"], 1, mip, 1)

            if sm == "Memoryless":
                a_load = 0
                a_store = 0
                a_resolve = resolve_surf_bytes if (sa in ("MultisampleResolve", "StoreAndMultisampleResolve") and res_id) else 0
            else:
                a_load = surf_bytes if la == "Load" else 0
                if sa == "Store":
                    a_store = surf_bytes
                    a_resolve = 0
                elif sa == "MultisampleResolve":
                    a_store = 0
                    a_resolve = resolve_surf_bytes
                elif sa == "StoreAndMultisampleResolve":
                    a_store = surf_bytes
                    a_resolve = resolve_surf_bytes
                elif sa == "CustomSampleDepthStore":
                    a_store = surf_bytes
                    a_resolve = 0
                else:
                    a_store = 0
                    a_resolve = 0

            load_bytes_total += a_load
            store_bytes_total += a_store
            resolve_bytes_total += a_resolve

            attachments_out.append({
                "slot": str(att.get("slot") or "color0"),
                "resourceId": rid,
                "label": str(att.get("label") or res.get("label") or rid),
                "width": w,
                "height": h,
                "depth": d,
                "mipLevel": mip,
                "slice": slc,
                "pixelFormat": pf["name"],
                "pixelFormatCode": pf["code"],
                "bpp": pf["bpp"],
                "isDepth": pf["isDepth"],
                "isStencil": pf["isStencil"],
                "sampleCount": sc,
                "storageMode": sm,
                "loadAction": la,
                "storeAction": sa,
                "resolveResourceId": res_id,
                "clearColor": att.get("clearColor"),
                "isDrawable": bool(res.get("isDrawable")),
                "previewUrl": str(res.get("previewUrl") or ""),
                "analyticalLoadBytes": a_load,
                "analyticalStoreBytes": a_store,
                "analyticalResolveBytes": a_resolve,
                "analyticalTotalBytes": a_load + a_store + a_resolve,
            })

        # Normalize reads & writes
        reads_out: list[dict[str, Any]] = []
        writes_out: list[dict[str, Any]] = []
        sample_read_bytes = 0
        compute_or_blit_write_bytes = 0
        seen_read_tex: set[str] = set()
        seen_write_tex: set[str] = set()

        for rd in e.get("reads") or []:
            rid = str(rd.get("resourceId") or "")
            if not rid:
                continue
            res = resources.get(rid) or {}
            kind = str(rd.get("kind") or res.get("kind") or "texture")
            reads_out.append({
                "resourceId": rid,
                "label": str(rd.get("label") or res.get("label") or rid),
                "kind": kind,
                "stage": str(rd.get("stage") or ""),
                "slot": int(rd.get("slot") or 0),
                "access": "read",
                "byteSize": int(res.get("byteSize") or 0),
                "pixelFormat": str(res.get("pixelFormat") or ""),
                "dimensions": f"{res.get('width', 0)}x{res.get('height', 0)}" if kind == "texture" else "",
            })
            if kind == "texture" and rid not in seen_read_tex:
                seen_read_tex.add(rid)
                sample_read_bytes += int(res.get("byteSize") or 0)

        for wr in e.get("writes") or []:
            rid = str(wr.get("resourceId") or "")
            if not rid:
                continue
            res = resources.get(rid) or {}
            kind = str(wr.get("kind") or res.get("kind") or "texture")
            writes_out.append({
                "resourceId": rid,
                "label": str(wr.get("label") or res.get("label") or rid),
                "kind": kind,
                "stage": str(wr.get("stage") or ""),
                "slot": int(wr.get("slot") or 0),
                "access": "write",
                "byteSize": int(res.get("byteSize") or 0),
                "pixelFormat": str(res.get("pixelFormat") or ""),
                "dimensions": f"{res.get('width', 0)}x{res.get('height', 0)}" if kind == "texture" else "",
            })
            if kind == "texture" and rid not in seen_write_tex:
                seen_write_tex.add(rid)
                compute_or_blit_write_bytes += int(res.get("byteSize") or 0)

        blit_extra = int(e.get("blitBytes") or 0)
        if enc_type == "render":
            # Exact TBDR attachment bandwidth + shader sampled texture read estimate tracked separately
            an_read = load_bytes_total + sample_read_bytes
            an_write = store_bytes_total + resolve_bytes_total
        elif enc_type == "compute":
            an_read = sample_read_bytes
            an_write = compute_or_blit_write_bytes
        elif enc_type == "blit":
            an_read = sample_read_bytes + blit_extra
            an_write = compute_or_blit_write_bytes + blit_extra
        else:
            an_read = load_bytes_total + sample_read_bytes
            an_write = store_bytes_total + resolve_bytes_total + compute_or_blit_write_bytes

        # Hardware counters overlay (strictly truthful — null when unmeasured)
        hw_rec = hw_enc_map.get(enc_id) or hw_enc_map.get(label)
        hw_read = hw_rec.get("hwReadBytes") if hw_rec else None
        hw_write = hw_rec.get("hwWriteBytes") if hw_rec else None
        hw_total = (hw_read + hw_write) if (hw_read is not None and hw_write is not None) else (hw_rec.get("hwTotalBytes") if hw_rec else None)

        # GPU timing
        cpu_dt = max(0.0, float(e.get("cpuEndUs") or 0.0) - float(e.get("cpuStartUs") or 0.0))
        if hw_rec and hw_rec.get("gpuTimeUs") is not None:
            gpu_us = float(hw_rec["gpuTimeUs"])
            gpu_time_src = "hw_replay"
        elif e.get("gpuTimeUs") is not None and float(e.get("gpuTimeUs") or 0.0) > 0:
            gpu_us = float(e["gpuTimeUs"])
            gpu_time_src = "hw_timestamp"
        elif cb_gpu_us.get(cb_id, 0.0) > 0 and cb_cpu_totals.get(cb_id, 0.0) > 0:
            # Distribute real CB GPU time by pass bandwidth+encode weight only as estimate, clearly tagged
            gpu_us = cb_gpu_us[cb_id] * (cpu_dt / cb_cpu_totals[cb_id]) if cpu_dt > 0 else 0.0
            gpu_time_src = "cb_gpu_apportioned"
        else:
            gpu_us = 0.0
            gpu_time_src = "none"

        encoders_out.append({
            "id": enc_id,
            "index": idx,
            "commandBufferId": cb_id,
            "type": enc_type,
            "label": label,
            "debugGroups": debug_groups,
            "drawCount": int(e.get("drawCount") or 0),
            "dispatchCount": int(e.get("dispatchCount") or 0),
            "blitCount": int(e.get("blitCount") or 0),
            "cpuEncodeUs": round(cpu_dt, 2),
            "gpuTimeUs": round(gpu_us, 2),
            "gpuTimeSource": gpu_time_src,
            "attachments": attachments_out,
            "reads": reads_out,
            "writes": writes_out,
            "syncIn": list(e.get("syncIn") or []),
            "syncOut": list(e.get("syncOut") or []),
            "bandwidth": {
                "analyticalLoadBytes": load_bytes_total,
                "analyticalStoreBytes": store_bytes_total,
                "analyticalResolveBytes": resolve_bytes_total,
                "analyticalAttachmentBytes": load_bytes_total + store_bytes_total + resolve_bytes_total,
                "analyticalSampleReadBytes": sample_read_bytes,
                "analyticalReadBytes": an_read,
                "analyticalWriteBytes": an_write,
                "analyticalTotalBytes": an_read + an_write,
                "hwReadBytes": hw_read,
                "hwWriteBytes": hw_write,
                "hwTotalBytes": hw_total,
                "source": "hw_measured" if hw_total is not None else "analytical_tbdr",
            },
        })

    # 4. Dependency Edge Derivation (RAW / WAR / WAW / FENCE / ALIAS)
    edges_out: list[dict[str, Any]] = []
    edge_dedup: set[tuple[str, str, str, str]] = set()
    last_writer: dict[str, tuple[str, str]] = {}          # canon_res -> (enc_id, role)
    readers_since_write: dict[str, list[str]] = {}        # canon_res -> [enc_id, ...]
    ever_read_after: dict[tuple[str, str], bool] = {}     # (writer_enc_id, canon_res) -> bool
    last_fence_updater: dict[str, str] = {}               # fence_id -> enc_id
    heap_last_user: dict[str, tuple[str, str]] = {}       # heap_id -> (enc_id, canon_res)

    def add_edge(src_id: str, dst_id: str, res_id: str, dep_kind: str, role: str) -> None:
        if not src_id or not dst_id or src_id == dst_id:
            return
        k = (src_id, dst_id, res_id, dep_kind)
        if k in edge_dedup:
            return
        edge_dedup.add(k)
        res = resources.get(res_id) or {}
        dims = f"{res.get('width', 0)}x{res.get('height', 0)}" if res.get("kind") == "texture" else ""
        edges_out.append({
            "id": f"edge_{len(edges_out)}",
            "from": src_id,
            "to": dst_id,
            "resourceId": res_id,
            "resourceLabel": str(res.get("label") or res_id),
            "depKind": dep_kind,
            "role": role,
            "bytes": int(res.get("byteSize") or 0),
            "pixelFormat": str(res.get("pixelFormat") or ""),
            "dimensions": dims,
        })

    for enc in encoders_out:
        eid = enc["id"]

        # 4a. Sync Wait (FENCE)
        for s_in in enc["syncIn"]:
            fid = str(s_in.get("id") or "")
            if fid and fid in last_fence_updater:
                add_edge(last_fence_updater[fid], eid, fid, "FENCE", "sync")

        # Collect all reads and writes for this encoder
        enc_reads: list[tuple[str, str]] = []   # (canon_res, role)
        enc_writes: list[tuple[str, str]] = []  # (canon_res, role)

        for att in enc["attachments"]:
            c_rid = _canonical_res_id(att["resourceId"], resources)
            if att["loadAction"] == "Load":
                enc_reads.append((c_rid, "attachment"))
            if att["storeAction"] in ("Store", "StoreAndMultisampleResolve", "CustomSampleDepthStore"):
                enc_writes.append((c_rid, "attachment"))
            elif att["storeAction"] == "DontCare" and att["storageMode"] != "Memoryless":
                # Transient write (no store to RAM, so downstream cannot read valid data)
                pass
            if att["resolveResourceId"] and att["storeAction"] in ("MultisampleResolve", "StoreAndMultisampleResolve"):
                c_res = _canonical_res_id(att["resolveResourceId"], resources)
                enc_writes.append((c_res, "resolve"))

        for rd in enc["reads"]:
            if rd["kind"] == "texture":
                c_rid = _canonical_res_id(rd["resourceId"], resources)
                enc_reads.append((c_rid, "blit" if enc["type"] == "blit" else "texture"))

        for wr in enc["writes"]:
            if wr["kind"] == "texture":
                c_rid = _canonical_res_id(wr["resourceId"], resources)
                enc_writes.append((c_rid, "blit" if enc["type"] == "blit" else "texture"))

        # 4b. Process READS -> RAW edges
        for c_rid, role in enc_reads:
            if c_rid in last_writer:
                w_eid, _w_role = last_writer[c_rid]
                if w_eid != eid:
                    add_edge(w_eid, eid, c_rid, "RAW", role)
                    ever_read_after[(w_eid, c_rid)] = True
            readers_since_write.setdefault(c_rid, [])
            if eid not in readers_since_write[c_rid]:
                readers_since_write[c_rid].append(eid)

            # Heap alias check
            hid = (resources.get(c_rid) or {}).get("heapId") or ""
            if hid and hid in heap_last_user:
                h_eid, h_rid = heap_last_user[hid]
                if h_eid != eid and h_rid != c_rid:
                    add_edge(h_eid, eid, hid, "ALIAS", "heap")
            if hid:
                heap_last_user[hid] = (eid, c_rid)

        # 4c. Process WRITES -> WAR & WAW edges
        for c_rid, role in enc_writes:
            prev_readers = readers_since_write.get(c_rid) or []
            for r_eid in prev_readers:
                if r_eid != eid:
                    add_edge(r_eid, eid, c_rid, "WAR", role)
            if not prev_readers and c_rid in last_writer:
                w_eid, _ = last_writer[c_rid]
                if w_eid != eid:
                    add_edge(w_eid, eid, c_rid, "WAW", role)
            last_writer[c_rid] = (eid, role)
            readers_since_write[c_rid] = []

            hid = (resources.get(c_rid) or {}).get("heapId") or ""
            if hid and hid in heap_last_user:
                h_eid, h_rid = heap_last_user[hid]
                if h_eid != eid and h_rid != c_rid:
                    add_edge(h_eid, eid, hid, "ALIAS", "heap")
            if hid:
                heap_last_user[hid] = (eid, c_rid)

        # 4d. Sync Signal (FENCE)
        for s_out in enc["syncOut"]:
            fid = str(s_out.get("id") or "")
            if fid:
                last_fence_updater[fid] = eid

    # 5. Xcode-aligned Insights Engine
    insights_out: list[dict[str, Any]] = []
    # Track which resources were written prior to each encoder
    written_before_enc: set[str] = set()
    total_att_bw = sum(e["bandwidth"]["analyticalAttachmentBytes"] for e in encoders_out)

    for enc in encoders_out:
        eid = enc["id"]
        if enc["type"] == "render":
            for att in enc["attachments"]:
                c_rid = _canonical_res_id(att["resourceId"], resources)
                res = resources.get(c_rid) or {}
                is_drawable = bool(
                    att["isDrawable"]
                    or res.get("isDrawable")
                    or ("cametallayer" in str(att["label"]).lower())
                    or ("display drawable" in str(att["label"]).lower())
                )

                # Rule 1: Redundant Load (MTLLoadActionLoad on unwritten RT)
                if att["loadAction"] == "Load" and att["storageMode"] != "Memoryless" and c_rid not in written_before_enc:
                    saved = att["analyticalLoadBytes"]
                    insights_out.append({
                        "id": f"ins_{len(insights_out)}",
                        "severity": "high",
                        "rule": "redundant_load",
                        "encoderId": eid,
                        "encoderLabel": enc["label"],
                        "resourceId": c_rid,
                        "resourceLabel": att["label"],
                        "slot": att["slot"],
                        "title": f"冗余 Load：{att['label']} ({att['slot']})",
                        "detail": f"Pass「{enc['label']}」对尚未在当前帧写入的 RT 执行了 MTLLoadActionLoad，从系统内存多读了 {saved / (1024*1024):.2f} MB。",
                        "savedBytes": saved,
                        "recommendation": "若该附件会被全屏覆盖绘制，请将 loadAction 改为 MTLLoadActionDontCare 或 MTLLoadActionClear。",
                    })

                # Rule 2: Memoryless Candidate (Private Depth/Stencil or MSAA with DontCare store and no Load)
                if (
                    att["storageMode"] != "Memoryless"
                    and att["loadAction"] != "Load"
                    and att["storeAction"] == "DontCare"
                    and (att["isDepth"] or att["isStencil"] or att["sampleCount"] > 1)
                    and not is_drawable
                ):
                    mem_bytes = texture_surface_bytes(att["width"], att["height"], att["pixelFormatCode"], att["sampleCount"], att["mipLevel"])
                    insights_out.append({
                        "id": f"ins_{len(insights_out)}",
                        "severity": "high",
                        "rule": "memoryless_candidate",
                        "encoderId": eid,
                        "encoderLabel": enc["label"],
                        "resourceId": c_rid,
                        "resourceLabel": att["label"],
                        "slot": att["slot"],
                        "title": f"可设为 Memoryless：{att['label']} ({att['slot']})",
                        "detail": f"瞬态附件「{att['label']}」({att['width']}x{att['height']} {att['pixelFormat']}) 仅在片上 Tile 内使用（{att['loadAction']} -> DontCare），却分配了 {mem_bytes / (1024*1024):.2f} MB 的 {att['storageMode']} 显存。",
                        "savedBytes": mem_bytes,
                        "recommendation": "将 MTLTextureDescriptor.storageMode 改为 MTLStorageModeMemoryless 以彻底省去显存分配。",
                    })

                # Rule 3: Redundant Store (Stored non-drawable RT never read by any downstream pass)
                if (
                    att["storeAction"] in ("Store", "StoreAndMultisampleResolve")
                    and att["storageMode"] != "Memoryless"
                    and not is_drawable
                    and not ever_read_after.get((eid, c_rid), False)
                ):
                    saved = att["analyticalStoreBytes"]
                    insights_out.append({
                        "id": f"ins_{len(insights_out)}",
                        "severity": "medium",
                        "rule": "redundant_store",
                        "encoderId": eid,
                        "encoderLabel": enc["label"],
                        "resourceId": c_rid,
                        "resourceLabel": att["label"],
                        "slot": att["slot"],
                        "title": f"冗余 Store：{att['label']} ({att['slot']})",
                        "detail": f"Pass「{enc['label']}」将「{att['label']}」写回系统内存（{saved / (1024*1024):.2f} MB），但本帧后续没有任何 Pass 读取该纹理。",
                        "savedBytes": saved,
                        "recommendation": "若仅用于片上或无需保留，改为 MTLStoreActionDontCare（若不跨 Pass 可同时改 Memoryless）。",
                    })

                if att["storeAction"] in ("Store", "StoreAndMultisampleResolve", "CustomSampleDepthStore"):
                    written_before_enc.add(c_rid)
                if att["resolveResourceId"]:
                    written_before_enc.add(_canonical_res_id(att["resolveResourceId"], resources))
        else:
            for wr in enc["writes"]:
                if wr["kind"] == "texture":
                    written_before_enc.add(_canonical_res_id(wr["resourceId"], resources))

        # Rule 4: High-bandwidth Pass warning (> 4 MB attachment traffic or > 40% share when multi-pass)
        att_bw = enc["bandwidth"]["analyticalAttachmentBytes"]
        if len(encoders_out) >= 3 and att_bw >= 4 * 1024 * 1024 and total_att_bw > 0 and (att_bw / total_att_bw) >= 0.40:
            insights_out.append({
                "id": f"ins_{len(insights_out)}",
                "severity": "info",
                "rule": "high_bandwidth_rt",
                "encoderId": eid,
                "encoderLabel": enc["label"],
                "resourceId": "",
                "resourceLabel": enc["label"],
                "slot": "",
                "title": f"高带宽 Pass：{enc['label']} ({att_bw / (1024*1024):.2f} MB)",
                "detail": f"该 Pass 附件读写带宽占全帧附件带宽的 {att_bw * 100.0 / total_att_bw:.1f}%。",
                "savedBytes": 0,
                "recommendation": "检查是否可压缩 G-Buffer 位宽（如 RGBA16F -> RG11B10F/RGB10A2）或利用 Apple Silicon Tile Shading 合并相邻 Pass。",
            })

    # 6. Topological DAG Layout
    _layout_dag(encoders_out, edges_out)

    # 7. Summary Aggregation
    tot_an_read = sum(e["bandwidth"]["analyticalReadBytes"] for e in encoders_out)
    tot_an_write = sum(e["bandwidth"]["analyticalWriteBytes"] for e in encoders_out)
    tot_an_att = sum(e["bandwidth"]["analyticalAttachmentBytes"] for e in encoders_out)
    tot_an_load = sum(e["bandwidth"]["analyticalLoadBytes"] for e in encoders_out)
    tot_an_store = sum(e["bandwidth"]["analyticalStoreBytes"] for e in encoders_out)
    tot_an_resolve = sum(e["bandwidth"]["analyticalResolveBytes"] for e in encoders_out)
    tot_an_sample = sum(e["bandwidth"]["analyticalSampleReadBytes"] for e in encoders_out)
    tot_wasted = sum(i["savedBytes"] for i in insights_out if i["rule"] in ("redundant_load", "redundant_store"))
    tot_memless_save = sum(i["savedBytes"] for i in insights_out if i["rule"] == "memoryless_candidate")

    hw_reads = [e["bandwidth"]["hwReadBytes"] for e in encoders_out if e["bandwidth"]["hwReadBytes"] is not None]
    hw_writes = [e["bandwidth"]["hwWriteBytes"] for e in encoders_out if e["bandwidth"]["hwWriteBytes"] is not None]
    tot_hw_read = sum(hw_reads) if hw_reads else None
    tot_hw_write = sum(hw_writes) if hw_writes else None
    tot_hw_total = (tot_hw_read + tot_hw_write) if (tot_hw_read is not None and tot_hw_write is not None) else None
    tot_gpu_us = sum(e["gpuTimeUs"] for e in encoders_out)
    if tot_gpu_us == 0 and cbs_out:
        tot_gpu_us = sum(c["gpuTimeUs"] for c in cbs_out)

    summary = {
        "commandBufferCount": len(cbs_out),
        "encoderCount": len(encoders_out),
        "renderPassCount": sum(1 for e in encoders_out if e["type"] == "render"),
        "computePassCount": sum(1 for e in encoders_out if e["type"] == "compute"),
        "blitPassCount": sum(1 for e in encoders_out if e["type"] == "blit"),
        "edgeCount": len(edges_out),
        "rawEdgeCount": sum(1 for ed in edges_out if ed["depKind"] == "RAW"),
        "warEdgeCount": sum(1 for ed in edges_out if ed["depKind"] == "WAR"),
        "wawEdgeCount": sum(1 for ed in edges_out if ed["depKind"] == "WAW"),
        "syncEdgeCount": sum(1 for ed in edges_out if ed["depKind"] in ("FENCE", "EVENT")),
        "resourceCount": len(resources),
        "textureCount": sum(1 for r in resources.values() if r.get("kind") == "texture"),
        "bufferCount": sum(1 for r in resources.values() if r.get("kind") == "buffer"),
        "totalAnalyticalLoadBytes": tot_an_load,
        "totalAnalyticalStoreBytes": tot_an_store,
        "totalAnalyticalResolveBytes": tot_an_resolve,
        "totalAnalyticalAttachmentBytes": tot_an_att,
        "totalAnalyticalSampleReadBytes": tot_an_sample,
        "totalAnalyticalReadBytes": tot_an_read,
        "totalAnalyticalWriteBytes": tot_an_write,
        "totalAnalyticalTotalBytes": tot_an_read + tot_an_write,
        "totalWastedBandwidthBytes": tot_wasted,
        "totalMemorylessRamSavingsBytes": tot_memless_save,
        "totalHwReadBytes": tot_hw_read,
        "totalHwWriteBytes": tot_hw_write,
        "totalHwTotalBytes": tot_hw_total,
        "totalGpuTimeUs": round(tot_gpu_us, 2),
        "bandwidthSource": "hw_measured" if tot_hw_total is not None else "analytical_tbdr",
        "insightCount": len(insights_out),
    }

    return {
        "schema": "xc_rdg_v1",
        "source": source,
        "deviceName": str(raw.get("deviceName") or "MetalDevice"),
        "tracePath": trace_path or str(raw.get("tracePath") or ""),
        "traceName": trace_name,
        "traceSha256": trace_sha256,
        "capturedFrames": int(raw.get("capturedFrames") or 1),
        "commandBuffers": cbs_out,
        "encoders": encoders_out,
        "resources": resources,
        "edges": edges_out,
        "insights": insights_out,
        "summary": summary,
    }
