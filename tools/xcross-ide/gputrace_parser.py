#!/usr/bin/env python3
"""
Pure-Python Offline Apple `.gputrace` Parser & RT Thumbnail Decoder for XCodeCross.

Supports:
  - Both `.gputrace` directories and `.zip` archives containing a `.gputrace` bundle
  - External traces (Xcode, iOS/iPad UE5 `r.CaptureMetal 1`, Unity) with ZERO dylib injection
  - Hybrid fusion when XCCapHelper sidecar `<trace>.xcgraph.json` is present alongside `.gputrace`
  - Decodes `cidx` index + `store0` zlib object pool + `MTSP` command/resource streams
  - Renders PNG thumbnails for raw `MTLTexture-*` and `CAMetalLayer-*` surfaces
    (BGRA8, RGBA8, RGBA16F tonemapped, Depth32F auto-contrasted, R8/RG8/R32F, etc.)
"""

from __future__ import annotations

import hashlib
import json
import math
import plistlib
import re
import struct
import zipfile
import zlib
from pathlib import Path
from typing import Any

from gpu_rdg_analyzer import analyze_frame_graph, pixel_format_info

XCROSS_ROOT = Path(__file__).resolve().parents[2]
RULES_PATH = XCROSS_ROOT / "rules" / "gputrace-mtsp.json"
CACHE_ROOT = XCROSS_ROOT / ".ultragamestudio" / "temp" / "rdg_cache"

_RULES_CACHE: dict[int, str] | None = None


def _load_fn_rules() -> dict[int, str]:
    global _RULES_CACHE
    if _RULES_CACHE is not None:
        return _RULES_CACHE
    mapping: dict[int, str] = {}
    if RULES_PATH.is_file():
        try:
            data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
            for k, v in (data.get("functions") or {}).items():
                mapping[int(k)] = str(v)
        except Exception:
            pass
    _RULES_CACHE = mapping
    return mapping


class _TraceReader:
    """Unified file accessor for either a `.gputrace` folder or a `.zip` containing one."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.is_zip = self.path.is_file() and self.path.suffix.lower() == ".zip"
        self._zf: zipfile.ZipFile | None = None
        self._prefix = ""
        self._entries: dict[str, str] = {}  # leaf_name -> full_key
        if self.is_zip:
            self._zf = zipfile.ZipFile(self.path, "r")
            for info in self._zf.infolist():
                if info.is_dir():
                    continue
                nm = info.filename.replace("\\", "/")
                if ".gputrace/" in nm:
                    base = nm.split(".gputrace/", 1)[1]
                    if "/" not in base and base:
                        self._entries[base] = nm
                        if not self._prefix:
                            self._prefix = nm.split(".gputrace/", 1)[0] + ".gputrace"
            if not self._entries:
                for info in self._zf.infolist():
                    if not info.is_dir():
                        leaf = info.filename.rsplit("/", 1)[-1]
                        self._entries[leaf] = info.filename
        else:
            root = self.path
            if root.is_dir() and not (root / "metadata").exists():
                sub = list(root.glob("*.gputrace"))
                if sub:
                    root = sub[0]
            self._root = root
            if root.is_dir():
                for f in root.iterdir():
                    if f.is_file():
                        self._entries[f.name] = str(f)

    def close(self) -> None:
        if self._zf is not None:
            self._zf.close()
            self._zf = None

    def names(self) -> list[str]:
        return sorted(self._entries.keys())

    def has(self, name: str) -> bool:
        return name in self._entries

    def read(self, name: str) -> bytes:
        key = self._entries.get(name)
        if not key:
            return b""
        if self.is_zip and self._zf is not None:
            return self._zf.read(key)
        return Path(key).read_bytes()

    def sha256_short(self) -> str:
        h = hashlib.sha256()
        for nm in ("metadata", "capture", "index"):
            if self.has(nm):
                h.update(self.read(nm)[:65536])
        if self.is_zip:
            h.update(str(self.path.stat().st_size).encode())
        return h.hexdigest()[:16]


def _parse_cidx_store(index_bytes: bytes, store_bytes: bytes) -> dict[str, bytes]:
    """Decode Apple `cidx` index + `store0` zlib-compressed object pool into `{key: raw_bytes}`."""
    if len(index_bytes) < 20 or index_bytes[:4] != b"xdic" or not store_bytes:
        return {}
    _magic, _v0, buckets, count1, _count2 = struct.unpack_from("<4sIIII", index_bytes, 0)
    if count1 <= 0 or count1 > 500000 or buckets > 10_000_000:
        return {}

    # 1. Decompress sequential zlib blocks in store0 -> map offset -> decompressed bytes
    blocks_by_off: dict[int, bytes] = {}
    off = 0
    n_store = len(store_bytes)
    while off < n_store:
        try:
            d = zlib.decompressobj()
            out = d.decompress(store_bytes[off:])
            consumed = len(store_bytes[off:]) - len(d.unused_data)
            if consumed <= 0:
                break
            blocks_by_off[off] = out
            off += consumed
        except Exception:
            nxt = store_bytes.find(b"\x78", off + 1)
            if nxt < 0:
                break
            off = nxt

    if not blocks_by_off:
        return {}

    # 2. Exact `cidx` layout:
    #    [0..20): header (magic="xdic", v0, buckets, count1, count2)
    #    [20 .. 20 + buckets*12): hash buckets
    #    [tbl_start .. tbl_start + count1*24): 24-byte entries (raw_len, z_len, store_off, pad, flags, pad2)
    #    [len_start .. len_start + count1*2): uint16 string lengths (including NUL)
    #    [str_start .. end): NUL-terminated string keys
    tbl_start = 20 + buckets * 12
    len_start = tbl_start + count1 * 24
    str_start = len_start + count1 * 2
    if str_start >= len(index_bytes):
        return {}

    names = [s.decode("utf-8", "replace") for s in index_bytes[str_start:].split(b"\x00") if s]
    result: dict[str, bytes] = {}
    for i in range(min(count1, len(names))):
        raw_len, z_len, store_off, _p1, _fl, _p2 = struct.unpack_from("<6I", index_bytes, tbl_start + i * 24)
        if store_off in blocks_by_off:
            result[names[i]] = blocks_by_off[store_off]
    return result


def _read_mtsp_typed_args(buf: bytes, start: int, sig: str) -> tuple[list[Any], int]:
    """Decode MTSP argument values according to Apple's compact type signature string."""
    args: list[Any] = []
    off = start
    i = 0
    n = len(sig)
    while i < n and off <= len(buf):
        ch = sig[i]
        if ch == "@":
            # Array/vector repeat count e.g. @3ul
            i += 1
            cnt_s = ""
            while i < n and sig[i].isdigit():
                cnt_s += sig[i]
                i += 1
            cnt = int(cnt_s) if cnt_s else 1
            # Read element type
            if i + 1 < n and sig[i:i + 2] == "ul":
                vals = []
                for _ in range(cnt):
                    if off + 8 <= len(buf):
                        vals.append(struct.unpack_from("<Q", buf, off)[0])
                        off += 8
                args.append(vals)
                i += 2
            elif i < n and sig[i] in ("u", "i", "f"):
                fmt = "<I" if sig[i] == "u" else ("<i" if sig[i] == "i" else "<f")
                vals = []
                for _ in range(cnt):
                    if off + 4 <= len(buf):
                        vals.append(struct.unpack_from(fmt, buf, off)[0])
                        off += 4
                args.append(vals)
                i += 1
            elif i < n and sig[i] in ("C", "t", "l", "d"):
                fmt = "<d" if sig[i] == "d" else ("<q" if sig[i] == "l" else "<Q")
                vals = []
                for _ in range(cnt):
                    if off + 8 <= len(buf):
                        vals.append(struct.unpack_from(fmt, buf, off)[0])
                        off += 8
                args.append(vals)
                i += 1
            else:
                i += 1
            continue

        if ch == "<":
            # Complex struct/pointer annotation e.g. <b> -> skip until '>'
            end_gt = sig.find(">", i)
            if end_gt < 0:
                break
            i = end_gt + 1
            # Usually represents a pointer or inline data blob (8 bytes)
            if off + 8 <= len(buf):
                args.append(struct.unpack_from("<Q", buf, off)[0])
                off += 8
            continue

        if i + 1 < n and sig[i:i + 2] == "ul":
            if off + 8 <= len(buf):
                args.append(struct.unpack_from("<Q", buf, off)[0])
                off += 8
            i += 2
        elif ch in ("C", "t"):
            if off + 8 <= len(buf):
                args.append(struct.unpack_from("<Q", buf, off)[0])
                off += 8
            i += 1
        elif ch == "l":
            if off + 8 <= len(buf):
                args.append(struct.unpack_from("<q", buf, off)[0])
                off += 8
            i += 1
        elif ch == "d":
            if off + 8 <= len(buf):
                args.append(struct.unpack_from("<d", buf, off)[0])
                off += 8
            i += 1
        elif ch in ("u", "i", "f"):
            fmt = "<I" if ch == "u" else ("<i" if ch == "i" else "<f")
            if off + 4 <= len(buf):
                args.append(struct.unpack_from(fmt, buf, off)[0])
                off += 4
            i += 1
        elif ch in ("S", "U"):
            nul = buf.find(b"\x00", off)
            if nul < 0:
                s = buf[off:].decode("utf-8", "replace")
                off = len(buf)
            else:
                s = buf[off:nul].decode("utf-8", "replace")
                off = (nul + 4) & ~3
            args.append(s)
            i += 1
        elif ch in ("b", "B", "c"):
            if off + 4 <= len(buf):
                args.append(buf[off])
                off += 4
            i += 1
        else:
            i += 1
    return args, off


def _iter_mtsp_records(data: bytes):
    """Yield `(fn_enum, flags, sig, args, ret_val, raw_record)` from an MTSP stream."""
    if len(data) < 8 or data[:4] != b"MTSP":
        return
    off = 8
    n = len(data)
    while off + 44 <= n:
        rec_len, fn_enum = struct.unpack_from("<Ii", data, off)
        if rec_len < 44 or off + rec_len > n:
            break
        rec = data[off:off + rec_len]
        flags = struct.unpack_from("<I", rec, 32)[0]
        sig_end = rec.find(b"\x00", 36)
        if sig_end < 0 or sig_end > rec_len:
            off += rec_len
            continue
        sig = rec[36:sig_end].decode("ascii", "ignore")
        arg_off = (sig_end + 4) & ~3
        args, next_off = _read_mtsp_typed_args(rec, arg_off, sig)
        ret_val = None
        if (flags & 1) and next_off + 4 <= rec_len:
            rsig_end = rec.find(b"\x00", next_off)
            if 0 <= rsig_end <= rec_len:
                rsig = rec[next_off:rsig_end].decode("ascii", "ignore")
                val_off = (rsig_end + 4) & ~3
                rargs, _ = _read_mtsp_typed_args(rec, val_off, rsig)
                if rargs:
                    ret_val = rargs[0]
        yield fn_enum, flags, sig, args, ret_val, rec
        off += rec_len


def _parse_store_texture_desc(blob: bytes) -> dict[str, Any] | None:
    if len(blob) < 120:
        return None
    u64s = struct.unpack_from("<16Q", blob, 0)
    if u64s[0] != 0x78:
        return None
    return {
        "textureType": int(u64s[1]),
        "pixelFormat": int(u64s[2]),
        "width": int(u64s[3]),
        "height": int(u64s[4]),
        "depth": max(1, int(u64s[5])),
        "mipmapLevelCount": max(1, int(u64s[6])),
        "sampleCount": max(1, int(u64s[7])),
        "arrayLength": max(1, int(u64s[8])),
        "usage": int(u64s[11]),
        "storageMode": int(u64s[13]),
    }


def _parse_store_render_pass_desc(blob: bytes) -> list[dict[str, Any]]:
    """Decode repeating 136-byte attachment entries inside a store0 MTLRenderPassDescriptor."""
    if len(blob) < 152:
        return []
    tag = struct.unpack_from("<Q", blob, 0)[0]
    if tag != 0x78:
        return []
    atts: list[dict[str, Any]] = []
    # Header is 16 bytes, followed by N 136-byte attachment records and a 152-byte descriptor tail.
    # Order inside Apple's serialized MTLRenderPassDescriptor is strictly:
    #   color0..7 (slot_raw 0..7) -> depth (slot_raw 0xFFFFFFFFFFFFFFFF) -> stencil (immediately after depth).
    off = 16
    depth_seen = False
    stencil_seen = False
    att_end = len(blob) - 152 if len(blob) >= 16 + 136 + 152 else len(blob)
    while off + 136 <= att_end:
        slot_raw = struct.unpack_from("<Q", blob, off)[0]
        tex_ptr = struct.unpack_from("<Q", blob, off + 8)[0]
        level = struct.unpack_from("<Q", blob, off + 16)[0]
        slice_i = struct.unpack_from("<Q", blob, off + 24)[0]
        resolve_ptr = struct.unpack_from("<Q", blob, off + 40)[0]
        load_action = struct.unpack_from("<Q", blob, off + 72)[0]
        store_action = struct.unpack_from("<Q", blob, off + 80)[0]

        if not depth_seen and slot_raw <= 7:
            slot_name = f"color{slot_raw}"
            cc = list(struct.unpack_from("<4d", blob, off + 96))
        elif not depth_seen and slot_raw == 0xFFFFFFFFFFFFFFFF:
            slot_name = "depth"
            depth_seen = True
            cc = None
        elif depth_seen and not stencil_seen and (slot_raw == 0xFFFFFFFFFFFFFFFF or slot_raw <= 0xFFFFFFFF):
            slot_name = "stencil"
            stencil_seen = True
            cc = None
        else:
            break

        if tex_ptr != 0:
            atts.append({
                "slot": slot_name,
                "resourceId": hex(tex_ptr),
                "mipLevel": int(level) if level < 64 else 0,
                "slice": int(slice_i) if slice_i < 4096 else 0,
                "loadAction": int(load_action) if load_action <= 2 else 0,
                "storeAction": int(store_action) if store_action <= 5 else 0,
                "resolveResourceId": hex(resolve_ptr) if resolve_ptr != 0 else "",
                "clearColor": cc,
            })
        off += 136
        if stencil_seen:
            break
    return atts


def _decode_texture_to_png(raw: bytes, out_png: Path, max_dim: int = 384) -> bool:
    """Decode an Apple `.gputrace` raw `MTLTexture-*` or `CAMetalLayer-*` file into a preview PNG."""
    if len(raw) < 96 or raw[:8] != b"erutpac\x00":
        return False
    try:
        from PIL import Image
    except ImportError:
        return False

    _magic, _v0, _v1, _hdr_flag, _ttype, fmt, width, height, _depth, bpr, bpi = struct.unpack_from("<8sHHIQQQQQQQ", raw, 0)
    if width <= 0 or height <= 0 or width > 16384 or height > 16384 or bpi <= 0:
        return False

    # Pixel payload begins at offset specified by header uint32 at byte 12 (typically 256B = 0x100)
    if 64 <= _hdr_flag <= 16384 and (_hdr_flag + bpi) <= len(raw):
        pix_off = int(_hdr_flag)
    else:
        pix_off = max(0, len(raw) - bpi)
    pix = raw[pix_off:pix_off + bpi]
    if len(pix) < bpr * height:
        # fallback to end-aligned
        if len(raw) >= bpi:
            pix = raw[len(raw) - bpi:]
        else:
            return False

    img = None
    try:
        if fmt in (80, 81):  # BGRA8Unorm / sRGB
            img = Image.frombytes("RGBA", (int(width), int(height)), pix, "raw", "BGRA", int(bpr), 1)
        elif fmt in (70, 71, 73, 74):  # RGBA8Unorm / sRGB / Uint / Sint
            img = Image.frombytes("RGBA", (int(width), int(height)), pix, "raw", "RGBA", int(bpr), 1)
        elif fmt == 72:  # RGBA8Snorm (e.g. GBuffer Normal [-1,1] -> [0,255])
            step = max(1, int(max(width, height) // max_dim))
            tw = max(1, int(width) // step)
            th = max(1, int(height) // step)
            rgb_bytes = bytearray(tw * th * 4)
            out_i = 0
            for y in range(th):
                row_off = (y * step) * int(bpr)
                for x in range(tw):
                    po = row_off + (x * step) * 4
                    rgb_bytes[out_i] = pix[po] ^ 0x80
                    rgb_bytes[out_i + 1] = pix[po + 1] ^ 0x80
                    rgb_bytes[out_i + 2] = pix[po + 2] ^ 0x80
                    rgb_bytes[out_i + 3] = 255
                    out_i += 4
            img = Image.frombytes("RGBA", (tw, th), bytes(rgb_bytes))
        elif fmt in (10, 11, 1, 253):  # R8 / A8 / Stencil8
            img = Image.frombytes("L", (int(width), int(height)), pix, "raw", "L", int(bpr), 1).convert("RGBA")
        elif fmt == 250:  # Depth16Unorm (e.g. Shadow Map)
            step = max(1, int(max(width, height) // max_dim))
            tw = max(1, int(width) // step)
            th = max(1, int(height) // step)
            vals = []
            vmin = 65535
            vmax = 0
            for y in range(th):
                row_off = (y * step) * int(bpr)
                for x in range(tw):
                    po = row_off + (x * step) * 2
                    v = struct.unpack_from("<H", pix, po)[0]
                    vals.append(v)
                    if v < vmin:
                        vmin = v
                    if v > vmax:
                        vmax = v
            span = max(1, vmax - vmin) if vmax > vmin else 0
            rgb_bytes = bytearray(tw * th * 4)
            out_i = 0
            for v in vals:
                c = 255 if span == 0 else int(max(0.0, min(1.0, (v - vmin) / float(span))) * 255.0 + 0.5)
                rgb_bytes[out_i] = c
                rgb_bytes[out_i + 1] = c
                rgb_bytes[out_i + 2] = c
                rgb_bytes[out_i + 3] = 255
                out_i += 4
            img = Image.frombytes("RGBA", (tw, th), bytes(rgb_bytes))
        elif fmt in (115,):  # RGBA16Float
            # Fast pure-Python / struct decode with downsampling for huge textures
            step = max(1, int(max(width, height) // max_dim))
            tw = max(1, int(width) // step)
            th = max(1, int(height) // step)
            rgb_bytes = bytearray(tw * th * 4)
            out_i = 0
            for y in range(th):
                row_off = (y * step) * int(bpr)
                for x in range(tw):
                    po = row_off + (x * step) * 8
                    r, g, b, _a = struct.unpack_from("<eeee", pix, po)
                    for ch in (r, g, b):
                        if not math.isfinite(ch) or ch < 0.0:
                            ch = 0.0
                        v = max(0.0, min(1.0, ch))
                        rgb_bytes[out_i] = int(v * 255.0 + 0.5)
                        out_i += 1
                    rgb_bytes[out_i] = 255
                    out_i += 1
            img = Image.frombytes("RGBA", (tw, th), bytes(rgb_bytes))
        elif fmt in (252, 55, 260):  # Depth32Float / R32Float / Depth32Float_Stencil8 (depth plane)
            step = max(1, int(max(width, height) // max_dim))
            tw = max(1, int(width) // step)
            th = max(1, int(height) // step)
            vals = []
            vmin = float("inf")
            vmax = float("-inf")
            for y in range(th):
                row_off = (y * step) * int(bpr)
                for x in range(tw):
                    po = row_off + (x * step) * 4
                    v = struct.unpack_from("<f", pix, po)[0]
                    vals.append(v)
                    if math.isfinite(v):
                        if v < vmin:
                            vmin = v
                        if v > vmax:
                            vmax = v
            flat = (not math.isfinite(vmin)) or (vmax - vmin < 1e-7)
            span = 1.0 if flat else (vmax - vmin)
            rgb_bytes = bytearray(tw * th * 4)
            out_i = 0
            for v in vals:
                if flat or not math.isfinite(v):
                    c = 255
                else:
                    c = int(max(0.0, min(1.0, (v - vmin) / span)) * 255.0 + 0.5)
                rgb_bytes[out_i] = c
                rgb_bytes[out_i + 1] = c
                rgb_bytes[out_i + 2] = c
                rgb_bytes[out_i + 3] = 255
                out_i += 4
            img = Image.frombytes("RGBA", (tw, th), bytes(rgb_bytes))
        elif fmt in (90, 94):  # RGB10A2 / BGR10A2
            step = max(1, int(max(width, height) // max_dim))
            tw = max(1, int(width) // step)
            th = max(1, int(height) // step)
            rgb_bytes = bytearray(tw * th * 4)
            out_i = 0
            for y in range(th):
                row_off = (y * step) * int(bpr)
                for x in range(tw):
                    po = row_off + (x * step) * 4
                    w32 = struct.unpack_from("<I", pix, po)[0]
                    c0 = ((w32) & 0x3FF) * 255 // 1023
                    c1 = ((w32 >> 10) & 0x3FF) * 255 // 1023
                    c2 = ((w32 >> 20) & 0x3FF) * 255 // 1023
                    if fmt == 94:
                        c0, c2 = c2, c0
                    rgb_bytes[out_i] = c0
                    rgb_bytes[out_i + 1] = c1
                    rgb_bytes[out_i + 2] = c2
                    rgb_bytes[out_i + 3] = 255
                    out_i += 4
            img = Image.frombytes("RGBA", (tw, th), bytes(rgb_bytes))
        elif fmt == 92:  # RG11B10Float
            step = max(1, int(max(width, height) // max_dim))
            tw = max(1, int(width) // step)
            th = max(1, int(height) // step)
            rgb_bytes = bytearray(tw * th * 4)
            out_i = 0

            def _ufloat(bits: int, m_bits: int) -> float:
                exp = (bits >> m_bits) & 0x1F
                mant = bits & ((1 << m_bits) - 1)
                if exp == 0:
                    return (mant / float(1 << m_bits)) * (2.0 ** -14)
                if exp == 31:
                    return 0.0
                return (1.0 + mant / float(1 << m_bits)) * (2.0 ** (exp - 15))

            for y in range(th):
                row_off = (y * step) * int(bpr)
                for x in range(tw):
                    po = row_off + (x * step) * 4
                    w32 = struct.unpack_from("<I", pix, po)[0]
                    r = _ufloat(w32 & 0x7FF, 6)
                    g = _ufloat((w32 >> 11) & 0x7FF, 6)
                    b = _ufloat((w32 >> 22) & 0x3FF, 5)
                    for ch in (r, g, b):
                        v = ch / (1.0 + ch)
                        v = pow(max(0.0, min(1.0, v)), 1.0 / 2.2)
                        rgb_bytes[out_i] = int(v * 255.0 + 0.5)
                        out_i += 1
                    rgb_bytes[out_i] = 255
                    out_i += 1
            img = Image.frombytes("RGBA", (tw, th), bytes(rgb_bytes))
    except Exception:
        return False

    if img is None:
        return False
    if max(img.width, img.height) > max_dim:
        img.thumbnail((max_dim, max_dim))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_png, format="PNG")
    return True


def _extract_thumbnails(reader: _TraceReader, trace_sha: str) -> dict[str, dict[str, Any]]:
    """Decode all `MTLTexture-*` and `CAMetalLayer-*` files to cached PNGs.
    Returns map: raw_filename -> {pngPath, width, height, pixelFormat, aliasTarget}."""
    thumb_dir = CACHE_ROOT / trace_sha / "thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    raw_names = [n for n in reader.names() if n.startswith("MTLTexture-") or n.startswith("CAMetalLayer-")]
    out: dict[str, dict[str, Any]] = {}

    # Resolve alias files (tiny files containing the target texture filename)
    aliases: dict[str, str] = {}
    for nm in raw_names:
        b = reader.read(nm)
        if 8 <= len(b) <= 128 and b[:8] != b"erutpac\x00":
            txt = b.decode("ascii", "ignore").strip("\x00\r\n ")
            if txt in raw_names:
                aliases[nm] = txt
                continue
        if len(b) >= 96 and b[:8] == b"erutpac\x00":
            _m, _v0, _v1, _hf, _tt, fmt, w, h, _d, _bpr, _bpi = struct.unpack_from("<8sHHIQQQQQQQ", b, 0)
            png_path = thumb_dir / (re.sub(r"[^A-Za-z0-9._-]+", "_", nm) + ".png")
            ok = png_path.is_file() or _decode_texture_to_png(b, png_path)
            out[nm] = {
                "rawFile": nm,
                "pngPath": str(png_path) if ok else "",
                "width": int(w),
                "height": int(h),
                "pixelFormat": int(fmt),
                "isDrawable": nm.startswith("CAMetalLayer-"),
            }

    for src, tgt in aliases.items():
        if tgt in out:
            rec = dict(out[tgt])
            rec["rawFile"] = src
            rec["aliasTarget"] = tgt
            out[src] = rec
    return out


def _parse_mtsp_offline(reader: _TraceReader, store_map: dict[str, bytes], thumbs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Build raw frame graph purely from `.gputrace` MTSP binary streams (no sidecar required)."""
    fn_map = _load_fn_rules()
    resources: dict[str, dict[str, Any]] = {}
    tex_to_rawfile: dict[str, str] = {}

    # 1. Parse all `device-resources-*` and `delta-device-resources-*` files
    res_files = [n for n in reader.names() if ("device-resources-" in n and "unused" not in n)]
    # Sort so main device-resources runs before delta
    res_files.sort(key=lambda s: (1 if "delta-" in s else 0, s))

    last_tex_ptr = ""
    for rf in res_files:
        for fn_enum, _flags, _sig, args, ret_val, _rec in _iter_mtsp_records(reader.read(rf)):
            op = fn_map.get(fn_enum, "")
            if op == "device.newTextureWithDescriptor" and ret_val:
                tid = hex(int(ret_val))
                last_tex_ptr = tid
                desc_key = next((a for a in args if isinstance(a, str) and a in store_map), "")
                td = _parse_store_texture_desc(store_map[desc_key]) if desc_key else None
                rec = resources.setdefault(tid, {"id": tid, "kind": "texture", "label": ""})
                if td:
                    rec.update(td)
            elif op == "texture.newTextureView" and ret_val and args:
                tid = hex(int(ret_val))
                last_tex_ptr = tid
                desc_key = next((a for a in args if isinstance(a, str) and a in store_map and _parse_store_texture_desc(store_map[a]) is not None), "")
                if desc_key:
                    # This is actually device.newTextureWithDescriptor:iosurface:plane: (e.g. CAMetalLayer drawable)
                    td = _parse_store_texture_desc(store_map[desc_key])
                    rec = resources.setdefault(tid, {"id": tid, "kind": "texture", "label": ""})
                    if td:
                        rec.update(td)
                else:
                    parent_id = hex(int(args[0])) if isinstance(args[0], int) else ""
                    parent = resources.get(parent_id) or {}
                    rec = resources.setdefault(tid, {
                        "id": tid,
                        "kind": "texture",
                        "label": "",
                        "width": parent.get("width", 0),
                        "height": parent.get("height", 0),
                        "depth": parent.get("depth", 1),
                        "pixelFormat": parent.get("pixelFormat", 0),
                        "sampleCount": parent.get("sampleCount", 1),
                        "storageMode": parent.get("storageMode", 2),
                        "usage": parent.get("usage", 0),
                        "parentTextureId": parent_id,
                    })
                    if parent_id:
                        rec["parentTextureId"] = parent_id
            elif op == "texture.setLabel" and len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], str):
                tid = hex(int(args[0]))
                rec = resources.setdefault(tid, {"id": tid, "kind": "texture", "label": ""})
                rec["label"] = args[1]
                if "cametallayer" in args[1].lower() or "drawable" in args[1].lower():
                    rec["isDrawable"] = True
            elif op == "device.newBufferWithLength" and ret_val:
                bid = hex(int(ret_val))
                blen = next((int(a) for a in args[1:] if isinstance(a, int) and a > 0), 0)
                resources.setdefault(bid, {"id": bid, "kind": "buffer", "label": "", "byteSize": blen, "storageMode": 0})
            elif op == "buffer.setLabel" and len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], str):
                bid = hex(int(args[0]))
                rec = resources.setdefault(bid, {"id": bid, "kind": "buffer", "label": "", "byteSize": 0})
                rec["label"] = args[1]
            elif op == "device.newFence" and ret_val:
                fid = hex(int(ret_val))
                resources.setdefault(fid, {"id": fid, "kind": "fence", "label": ""})
            elif op == "fence.setLabel" and len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], str):
                fid = hex(int(args[0]))
                rec = resources.setdefault(fid, {"id": fid, "kind": "fence", "label": ""})
                rec["label"] = args[1]
            elif op == "internal.textureDataRef":
                fname = next((a for a in args if isinstance(a, str) and (a.startswith("MTLTexture-") or a.startswith("CAMetalLayer-"))), "")
                tptr = hex(int(args[0])) if (args and isinstance(args[0], int) and args[0] > 0x10000) else last_tex_ptr
                if fname and tptr:
                    tex_to_rawfile[tptr] = fname
            else:
                # Catch any internal record referencing `MTLTexture-*` or `CAMetalLayer-*` filename
                fname = next((a for a in args if isinstance(a, str) and (a.startswith("MTLTexture-") or a.startswith("CAMetalLayer-"))), "")
                if fname:
                    tptr = hex(int(args[0])) if (args and isinstance(args[0], int) and args[0] > 0x10000) else last_tex_ptr
                    if tptr:
                        tex_to_rawfile[tptr] = fname

    # Also match `MTLTexture-<N>-...` creation order to textures if not explicitly bound via internal record
    # In device-resources, textures are created in sequential order matching MTLTexture-20, 21, ...
    ordered_tex_ids = [rid for rid, r in resources.items() if r.get("kind") == "texture" and not r.get("isDrawable")]
    mtl_raws = sorted(
        [nm for nm in thumbs.keys() if nm.startswith("MTLTexture-")],
        key=lambda s: int(re.search(r"MTLTexture-(\d+)", s).group(1)) if re.search(r"MTLTexture-(\d+)", s) else 0,
    )
    cam_raws = [nm for nm in thumbs.keys() if nm.startswith("CAMetalLayer-")]

    # Bind exact-match raw files to textures (by dims + format in order)
    used_raws = set(tex_to_rawfile.values())
    for rid in ordered_tex_ids:
        if rid in tex_to_rawfile:
            continue
        r = resources[rid]
        for nm in mtl_raws:
            if nm in used_raws:
                continue
            th = thumbs[nm]
            if th["width"] == r.get("width") and th["height"] == r.get("height") and th["pixelFormat"] == r.get("pixelFormat"):
                tex_to_rawfile[rid] = nm
                used_raws.add(nm)
                break
    for rid, r in resources.items():
        if r.get("isDrawable") and rid not in tex_to_rawfile and cam_raws:
            tex_to_rawfile[rid] = cam_raws[0]

    for rid, raw_nm in tex_to_rawfile.items():
        if rid in resources and raw_nm in thumbs:
            resources[rid]["rawFile"] = raw_nm
            if thumbs[raw_nm].get("pngPath"):
                resources[rid]["previewUrl"] = "/api/raw-file?path=" + str(thumbs[raw_nm]["pngPath"])

    # 2. Parse `capture` (fallback `unsorted-capture`) MTSP stream
    cap_bytes = reader.read("capture") or reader.read("unsorted-capture")
    cbs: list[dict[str, Any]] = []
    cb_by_ptr: dict[int, dict[str, Any]] = {}
    cb_debug_stack: dict[int, list[str]] = {}
    encoders: list[dict[str, Any]] = []
    enc_by_ptr: dict[int, dict[str, Any]] = {}

    def ensure_cb(ptr: int) -> dict[str, Any]:
        rec = cb_by_ptr.get(ptr)
        if rec is None:
            rec = {
                "id": f"cb_{len(cbs)}",
                "ptr": hex(ptr),
                "index": len(cbs),
                "label": "",
                "frameIndex": 0,
                "hasPresent": False,
                "encoders": [],
                "gpuTimeUs": 0.0,
            }
            cb_by_ptr[ptr] = rec
            cb_debug_stack[ptr] = []
            cbs.append(rec)
        return rec

    def add_binding(enc_rec: dict[str, Any], list_key: str, res_id: str, kind: str, stage: str, slot: int, access: str) -> None:
        arr = enc_rec[list_key]
        for it in arr:
            if it["resourceId"] == res_id and it["stage"] == stage and it["slot"] == slot:
                return
        res = resources.get(res_id) or {}
        arr.append({
            "resourceId": res_id,
            "label": res.get("label") or "",
            "kind": kind,
            "stage": stage,
            "slot": slot,
            "access": access,
        })

    for fn_enum, _flags, _sig, args, ret_val, _rec in _iter_mtsp_records(cap_bytes):
        op = fn_map.get(fn_enum, "")
        if not op:
            # Check for CAMetalLayer texture ref inside capture stream
            fname = next((a for a in args if isinstance(a, str) and a.startswith("CAMetalLayer-")), "")
            if fname and fname in thumbs and args and isinstance(args[0], int):
                tid = hex(int(args[0]))
                if tid in resources:
                    resources[tid]["isDrawable"] = True
                    resources[tid]["rawFile"] = fname
                    if thumbs[fname].get("pngPath"):
                        resources[tid]["previewUrl"] = "/api/raw-file?path=" + str(thumbs[fname]["pngPath"])
            continue

        if op == "cmdBuf.pushDebugGroup" and len(args) >= 2 and isinstance(args[0], int):
            ensure_cb(args[0])
            cb_debug_stack[args[0]].append(str(args[1]))
        elif op == "cmdBuf.popDebugGroup" and args and isinstance(args[0], int):
            stk = cb_debug_stack.get(args[0])
            if stk:
                stk.pop()
        elif op == "cmdBuf.setLabel" and len(args) >= 2 and isinstance(args[0], int):
            ensure_cb(args[0])["label"] = str(args[1])
        elif op in ("cmdBuf.presentDrawable", "cmdBuf.presentDrawableAtTime", "cmdBuf.presentDrawableAfterMinDuration") and args and isinstance(args[0], int):
            ensure_cb(args[0])["hasPresent"] = True
        elif op == "cmdBuf.renderCommandEncoderWithDescriptor" and args and isinstance(args[0], int) and ret_val:
            cb = ensure_cb(args[0])
            desc_key = next((a for a in args if isinstance(a, str) and a in store_map), "")
            atts = _parse_store_render_pass_desc(store_map[desc_key]) if desc_key else []
            for a in atts:
                res = resources.get(a["resourceId"]) or {}
                a.setdefault("label", res.get("label") or "")
                a.setdefault("width", res.get("width") or 0)
                a.setdefault("height", res.get("height") or 0)
                a.setdefault("depth", res.get("depth") or 1)
                a.setdefault("pixelFormat", res.get("pixelFormat") or 0)
                a.setdefault("sampleCount", res.get("sampleCount") or 1)
                a.setdefault("storageMode", res.get("storageMode") if "storageMode" in res else 2)
            enc_id = f"enc_{len(encoders)}"
            enc_rec = {
                "id": enc_id,
                "index": len(encoders),
                "commandBufferId": cb["id"],
                "type": "render",
                "label": "",
                "debugGroups": list(cb_debug_stack.get(args[0]) or []),
                "drawCount": 0,
                "dispatchCount": 0,
                "blitCount": 0,
                "blitBytes": 0,
                "attachments": atts,
                "reads": [],
                "writes": [],
                "syncIn": [],
                "syncOut": [],
            }
            encoders.append(enc_rec)
            enc_by_ptr[int(ret_val)] = enc_rec
            cb["encoders"].append(enc_id)
        elif op in ("cmdBuf.computeCommandEncoder", "cmdBuf.computeCommandEncoderWithDescriptor", "cmdBuf.computeCommandEncoderWithDispatchType") and args and isinstance(args[0], int) and ret_val:
            cb = ensure_cb(args[0])
            enc_id = f"enc_{len(encoders)}"
            enc_rec = {
                "id": enc_id,
                "index": len(encoders),
                "commandBufferId": cb["id"],
                "type": "compute",
                "label": "",
                "debugGroups": list(cb_debug_stack.get(args[0]) or []),
                "drawCount": 0,
                "dispatchCount": 0,
                "blitCount": 0,
                "blitBytes": 0,
                "attachments": [],
                "reads": [],
                "writes": [],
                "syncIn": [],
                "syncOut": [],
            }
            encoders.append(enc_rec)
            enc_by_ptr[int(ret_val)] = enc_rec
            cb["encoders"].append(enc_id)
        elif op in ("cmdBuf.blitCommandEncoder", "cmdBuf.blitCommandEncoderWithDescriptor") and args and isinstance(args[0], int) and ret_val:
            cb = ensure_cb(args[0])
            enc_id = f"enc_{len(encoders)}"
            enc_rec = {
                "id": enc_id,
                "index": len(encoders),
                "commandBufferId": cb["id"],
                "type": "blit",
                "label": "",
                "debugGroups": list(cb_debug_stack.get(args[0]) or []),
                "drawCount": 0,
                "dispatchCount": 0,
                "blitCount": 0,
                "blitBytes": 0,
                "attachments": [],
                "reads": [],
                "writes": [],
                "syncIn": [],
                "syncOut": [],
            }
            encoders.append(enc_rec)
            enc_by_ptr[int(ret_val)] = enc_rec
            cb["encoders"].append(enc_id)
        elif op in ("renderEnc.setLabel", "computeEnc.setLabel", "blitEnc.setLabel") and len(args) >= 2 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                er["label"] = str(args[1])
        elif op in ("renderEnc.pushDebugGroup", "computeEnc.pushDebugGroup") and len(args) >= 2 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                dg = str(args[1])
                if dg and dg not in er["debugGroups"]:
                    er["debugGroups"].append(dg)
        elif op == "renderEnc.setColorStoreAction" and len(args) >= 3 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                slot_nm = f"color{int(args[2])}"
                for a in er["attachments"]:
                    if a.get("slot") == slot_nm:
                        a["storeAction"] = int(args[1])
        elif op == "renderEnc.setDepthStoreAction" and len(args) >= 2 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                for a in er["attachments"]:
                    if a.get("slot") == "depth":
                        a["storeAction"] = int(args[1])
        elif op == "renderEnc.setStencilStoreAction" and len(args) >= 2 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                for a in er["attachments"]:
                    if a.get("slot") == "stencil":
                        a["storeAction"] = int(args[1])
        elif op == "renderEnc.setFragmentTexture" and len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1] != 0:
                add_binding(er, "reads", hex(args[1]), "texture", "fragment", int(args[2]), "read")
        elif op == "renderEnc.setVertexTexture" and len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1] != 0:
                add_binding(er, "reads", hex(args[1]), "texture", "vertex", int(args[2]), "read")
        elif op == "renderEnc.setFragmentBuffer" and len(args) >= 4 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1] != 0:
                add_binding(er, "reads", hex(args[1]), "buffer", "fragment", int(args[3]), "read")
        elif op == "renderEnc.setVertexBuffer" and len(args) >= 4 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1] != 0:
                add_binding(er, "reads", hex(args[1]), "buffer", "vertex", int(args[3]), "read")
        elif op.startswith("renderEnc.draw") and args and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                er["drawCount"] += 1
        elif op == "computeEnc.setTexture" and len(args) >= 3 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1] != 0:
                tid = hex(args[1])
                res = resources.get(tid) or {}
                # MTLTextureUsageShaderWrite = 2
                if int(res.get("usage") or 0) & 2:
                    add_binding(er, "writes", tid, "texture", "compute", int(args[2]), "write")
                else:
                    add_binding(er, "reads", tid, "texture", "compute", int(args[2]), "read")
        elif op in ("computeEnc.dispatchThreadgroups", "computeEnc.dispatchThreads") and args and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                er["dispatchCount"] += 1
        elif op in ("blitEnc.copyFromTexture", "blitEnc.copyFromTextureSimple") and len(args) >= 2 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                er["blitCount"] += 1
                # Full copyFromTexture: args = [self, src, ss, sl, so, sz, dst, ds, dl, do]
                src_ptr = args[1] if isinstance(args[1], int) else 0
                dst_ptr = args[6] if (len(args) >= 7 and isinstance(args[6], int)) else (args[2] if (len(args) >= 3 and isinstance(args[2], int)) else 0)
                if src_ptr:
                    add_binding(er, "reads", hex(src_ptr), "texture", "blit", 0, "read")
                if dst_ptr:
                    add_binding(er, "writes", hex(dst_ptr), "texture", "blit", 0, "write")
        elif op == "blitEnc.copyFromBuffer" and len(args) >= 6 and isinstance(args[0], int):
            er = enc_by_ptr.get(args[0])
            if er:
                er["blitCount"] += 1
                er["blitBytes"] += int(args[5]) if isinstance(args[5], int) else 0
                if isinstance(args[1], int) and args[1]:
                    add_binding(er, "reads", hex(args[1]), "buffer", "blit", 0, "read")
                if isinstance(args[3], int) and args[3]:
                    add_binding(er, "writes", hex(args[3]), "buffer", "blit", 0, "write")
        elif op == "blitEnc.generateMipmapsForTexture" and len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1]:
                er["blitCount"] += 1
                add_binding(er, "reads", hex(args[1]), "texture", "blit", 0, "read")
                add_binding(er, "writes", hex(args[1]), "texture", "blit", 0, "write")
        elif op in ("renderEnc.updateFence", "computeEnc.updateFence", "blitEnc.updateFence") and len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1]:
                fid = hex(args[1])
                fres = resources.setdefault(fid, {"id": fid, "kind": "fence", "label": f"Fence {fid[-6:]}"})
                er["syncOut"].append({"kind": "fence", "id": fid, "label": fres.get("label") or "", "stages": int(args[2]) if len(args) >= 3 and isinstance(args[2], int) else 0})
        elif op in ("renderEnc.waitForFence", "computeEnc.waitForFence", "blitEnc.waitForFence") and len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], int):
            er = enc_by_ptr.get(args[0])
            if er and args[1]:
                fid = hex(args[1])
                fres = resources.setdefault(fid, {"id": fid, "kind": "fence", "label": f"Fence {fid[-6:]}"})
                er["syncIn"].append({"kind": "fence", "id": fid, "label": fres.get("label") or "", "stages": int(args[2]) if len(args) >= 3 and isinstance(args[2], int) else 0})

    # Extract device name from store0 if available
    dev_name = "Apple GPU"
    for blob in store_map.values():
        m = re.search(rb"Apple [A-Za-z0-9 ]{2,40}", blob)
        if m:
            dev_name = m.group().decode("ascii", "ignore").strip()
            break

    return {
        "schema": "xc_frame_graph_raw_v1",
        "deviceName": dev_name,
        "capturedFrames": 1,
        "commandBuffers": cbs,
        "encoders": encoders,
        "resources": resources,
    }


def _attach_thumbs_to_sidecar(sidecar: dict[str, Any], offline_raw: dict[str, Any], thumbs: dict[str, dict[str, Any]]) -> None:
    """Enrich live XCCapHelper sidecar resources with real PNG thumbnails extracted from `.gputrace`."""
    # Map by label first, then by (width, height, pixelFormat) order
    off_by_label: dict[str, dict[str, Any]] = {}
    for r in (offline_raw.get("resources") or {}).values():
        lbl = str(r.get("label") or "")
        if lbl and r.get("previewUrl"):
            off_by_label[lbl] = r

    used_raw: set[str] = set()
    for r in (sidecar.get("resources") or {}).values():
        if r.get("kind") != "texture":
            continue
        lbl = str(r.get("label") or "")
        if lbl in off_by_label:
            r["previewUrl"] = off_by_label[lbl]["previewUrl"]
            r["rawFile"] = off_by_label[lbl].get("rawFile") or ""
            if r["rawFile"]:
                used_raw.add(r["rawFile"])

    # Drawable fallback
    cam_thumbs = [t for k, t in thumbs.items() if k.startswith("CAMetalLayer-") and t.get("pngPath")]
    mtl_thumbs = sorted(
        [t for k, t in thumbs.items() if k.startswith("MTLTexture-") and t.get("pngPath")],
        key=lambda t: int(re.search(r"MTLTexture-(\d+)", t["rawFile"]).group(1)) if re.search(r"MTLTexture-(\d+)", t["rawFile"]) else 0,
    )
    for r in (sidecar.get("resources") or {}).values():
        if r.get("kind") != "texture" or r.get("previewUrl"):
            continue
        lbl = str(r.get("label") or "").lower()
        if r.get("isDrawable") or "cametallayer" in lbl or "drawable" in lbl:
            if cam_thumbs:
                r["previewUrl"] = "/api/raw-file?path=" + str(cam_thumbs[0]["pngPath"])
                r["rawFile"] = cam_thumbs[0]["rawFile"]
                continue
        for th in mtl_thumbs:
            if th["rawFile"] in used_raw:
                continue
            if th["width"] == r.get("width") and th["height"] == r.get("height") and th["pixelFormat"] == r.get("pixelFormat"):
                r["previewUrl"] = "/api/raw-file?path=" + str(th["pngPath"])
                r["rawFile"] = th["rawFile"]
                used_raw.add(th["rawFile"])
                break


def _backfill_deferred_store_actions(sidecar: dict[str, Any], offline_raw: dict[str, Any]) -> None:
    """Resolve Unknown (5) deferred storeActions in sidecar render passes using offline MTSP records."""
    sc_renders = [e for e in (sidecar.get("encoders") or []) if e.get("type") == "render"]
    off_renders = [e for e in (offline_raw.get("encoders") or []) if e.get("type") == "render"]
    if not sc_renders or not off_renders:
        return
    # Match in order when counts align, or by (label, attachment slot count)
    if len(sc_renders) == len(off_renders):
        pairs = list(zip(sc_renders, off_renders))
    else:
        pairs = []
        used: set[int] = set()
        for se in sc_renders:
            slbl = str(se.get("label") or "")
            sslots = {a.get("slot") for a in (se.get("attachments") or [])}
            for idx, oe in enumerate(off_renders):
                if idx in used:
                    continue
                if str(oe.get("label") or "") == slbl and {a.get("slot") for a in (oe.get("attachments") or [])} == sslots:
                    pairs.append((se, oe))
                    used.add(idx)
                    break
    for se, oe in pairs:
        off_by_slot = {a.get("slot"): a for a in (oe.get("attachments") or [])}
        for sa in se.get("attachments") or []:
            if int(sa.get("storeAction") or 0) == 4:  # MTLStoreActionUnknown
                oa = off_by_slot.get(sa.get("slot"))
                if oa is not None and int(oa.get("storeAction") or 0) != 4:
                    sa["storeAction"] = int(oa["storeAction"])


def _find_sidecar(trace_path: Path) -> Path | None:
    p = trace_path.resolve()
    cands = [
        Path(str(p) + ".xcgraph.json"),
        p.with_suffix(".gputrace.xcgraph.json"),
        p / "xc_frame_graph.json",
    ]
    for c in cands:
        if c.is_file():
            return c
    return None


def _find_hw_counters(trace_path: Path) -> dict[str, Any] | None:
    p = trace_path.resolve()
    for c in (Path(str(p) + ".xchw.json"), p.with_suffix(".gputrace.xchw.json")):
        if c.is_file():
            try:
                return json.loads(c.read_text(encoding="utf-8"))
            except Exception:
                pass
    return None


def parse_gputrace(
    trace_path: str | Path,
    *,
    force_offline: bool = False,
    hw_counters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse a `.gputrace` directory or `.zip` into the unified `xc_rdg_v1` IR with RT thumbnails."""
    p = Path(trace_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"gputrace not found: {p}")

    reader = _TraceReader(p)
    try:
        trace_sha = reader.sha256_short()
        meta_raw = reader.read("metadata")
        meta: dict[str, Any] = {}
        if meta_raw:
            try:
                pl = plistlib.loads(meta_raw)
                if isinstance(pl, dict):
                    meta = {str(k): v for k, v in pl.items()}
            except Exception:
                pass

        store_map = _parse_cidx_store(reader.read("index"), reader.read("store0"))
        thumbs = _extract_thumbnails(reader, trace_sha)
        offline_raw = _parse_mtsp_offline(reader, store_map, thumbs)

        sidecar_path = None if force_offline else _find_sidecar(p)
        hw = hw_counters if hw_counters is not None else _find_hw_counters(p)

        if sidecar_path is not None:
            sidecar_raw = json.loads(sidecar_path.read_text(encoding="utf-8"))
            _attach_thumbs_to_sidecar(sidecar_raw, offline_raw, thumbs)
            _backfill_deferred_store_actions(sidecar_raw, offline_raw)
            raw_to_analyze = sidecar_raw
            source = "hybrid" if thumbs else "xc_helper_live"
        else:
            raw_to_analyze = offline_raw
            source = "gputrace_mtsp"

        rdg = analyze_frame_graph(
            raw_to_analyze,
            source=source,
            trace_path=str(p),
            trace_name=p.name,
            trace_sha256=trace_sha,
            hw_counters=hw,
        )
        rdg["metadata"] = {
            "capturedFrames": int(meta.get("DYCaptureEngine.captured_frames_count") or rdg.get("capturedFrames") or 1),
            "interposeVersion": meta.get("DYCaptureSession.interpose_feature_version"),
            "uuid": meta.get("(uuid)") or "",
            "rawTextureCount": len(thumbs),
            "sidecarUsed": sidecar_path is not None,
        }
        rdg["thumbnails"] = [
            {
                "rawFile": t["rawFile"],
                "previewUrl": "/api/raw-file?path=" + str(t["pngPath"]) if t.get("pngPath") else "",
                "width": t["width"],
                "height": t["height"],
                "pixelFormat": pixel_format_info(t["pixelFormat"])["name"],
                "isDrawable": bool(t.get("isDrawable")),
            }
            for t in thumbs.values()
        ]
        return rdg
    finally:
        reader.close()
