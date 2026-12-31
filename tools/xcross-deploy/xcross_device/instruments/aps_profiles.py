"""Apple Silicon APS GPU counter profile table and USC bitstream decoder.

Derived from Xcode 27.2 `GPUPlugin` (`setAPSCounterConfig:` One-Pass counter selection,
`(gpu_gen, gpu_var, gpu_rev)` resolution, `_supportsDPBRMANCounter`, and the G15–G19
APS USC hardware bitstream token + `tok=10`/`tok=18` counter bitfield parsers) and
verified live on iOS 26.0.1 (iPhone 16 Plus / A18 / G17A B0, Profiles 13 and 14).

Design rules:
- Only emit configurations, raw counter bitfields, and frequencies directly observed
  on hardware/wire.
- Never fabricate missing hardware counters or unsupported chip bitfields.
- Unknown or future chip generations fall back cleanly (`None` / `supported=False`)
  so callers preserve explicit `--aps-config` overrides and honest status reporting.
"""

from __future__ import annotations

import re
from typing import Any, Optional

BASE_GRC_NAMES: tuple[str, ...] = (
    "GRC_TIMESTAMP",
    "GRC_GPU_CYCLES",
    "GRC_ENCODER_ID",
    "GRC_KICK_TRACE_ID",
    "GRC_SAMPLE_TYPE",
)

# `counterConfigForGRC:` DPBRMAN mutual-exclusion hashes (`GPUPlugin:0x5550..0x55dc`).
DPBRMAN_MODERN_GRC = "_b08194796a2cb35a8699c8d23b129c582951d9d1941fbc8e36dbaafa02d474e7"
DPBRMAN_LEGACY_GRC = "_6c6b4958950feeff7717076797af362e443d3c99b08053bcf8ca2d302a9f67a6"

_VAR_LETTER_MAP: dict[str, int] = {
    "m": 1,
    "p": 3,
    "g": 4,
    "s": 5,
    "c": 6,
    "d": 7,
}

_REV_MAP: dict[str, int] = {
    "a0": 1,
    "a1": 2,
    "b0": 3,
    "b1": 4,
    "c0": 5,
    "c1": 6,
}

# Deduplicated One-Pass RawCounterGRC hashes across Apple Silicon GPUs (G13..G20).
_GRC_HASHES: tuple[str, ...] = (
    "_00391c445bba5375176bef90c884fa6177900bb52376cac44bd9066d00c4c1f3",  # 0
    "_04d4411374e68233627aa77e33b97414d97097b7d3599dc0555f05e8ba0c27ad",  # 1
    "_0f214de435fcac756d84217b6540743235c7b1d500f32f8d0cb68aaaa75ac3e2",  # 2
    "_1827ca25b7318e2df60eb0fe4f0c290b43054021ec3233e1fcdcf7b622fe4589",  # 3
    "_190175e7010a5c90cc957e3f3eed64c3910111ef228808fbb2462cd269524ef5",  # 4
    "_3ee42b964ae05a0daaab1ed4621a4811bc2fe4e672fe5e3c84717c5b98184827",  # 5
    "_44b570b50d07ac48e94ccb4a92c113afe3626e472a1ab87b8f5374302c9c5f34",  # 6
    "_5c5c55d05fb355aa5be61ac63c88eb4a2a521a47dd8f79c18b5c1df163d5cb55",  # 7
    "_5fa064796fa00e51a16682635d496690f5bb01777755209762a8752a444bde93",  # 8
    "_66eb143526cb2fe1a9548d04703526e15e9c7a3614687612110568ab1c9e7f33",  # 9
    "_7646a8523871192073a29fb3af219f4dbddae3339e969e0da8ef8d84a3d46ec5",  # 10
    "_7c42e99464b33ee51de11bdd9f8cf11a14473f7061e75f7589a3578a7757abfd",  # 11
    "_7eba0657c66c2437c8d6952fb82117b9399d920ea84fa32c5bdc9d1dee49e290",  # 12
    "_8788387fa2f782d31f4553bc55eb34284415d12b986df376e394838d5075f058",  # 13
    "_8922765bce9a86586c4e9f2d8c17967bf71fc42fefdc94b60ac069f686424044",  # 14
    "_aac2d2ece8ff1acbf2ab0f821c8f1e4e2dbb2ca4c3a6918e2dc458dfab8ee05c",  # 15
    "_ae23bde9704f5d8ed4f6fe1bd07d71d94edccfc3853db7d008dce330be2b3844",  # 16
    "_ae304fc8bce5708ffef30935687e442d6bea78f814055a5fe6e3380013d7e507",  # 17
    "_bc236dcf3744edf6bcf329ae47088528b35ea5e0beac601cf6781545eb2327cc",  # 18
    "_c420303ee3c2ea941491fa0a071ec1553251898524fce318c3635bc711160395",  # 19
    "_c89f25b2a31116ea6540fc6b89b623da7d4cbc9b2349ce7dbe4423a1395da60a",  # 20
    "_c9bcd5df6397dc8477a12ddf9358bccbbb3d8e52fc3dadab320be9bbb14fe157",  # 21
    "_d856a24dfeb33f1dad922753efc16618fdf12ef3544115f2f5fffd93affab8d5",  # 22
    "_dc9d2c02b3df41ad60f6512a3823b2d0f9b735ae9c41650c4396bac13a7a3c5e",  # 23
    "_df3a8796e4c9960564543461607c8c201c2ea4c255c96231d0e7d1b50510f2cc",  # 24
    "_e7982344eb9c10ce1e1e9e179c01bb8a55934656fd5d499f956d6e35e42f1f10",  # 25
    "_eb1b52d1bee0dd7bb1d4f6345a6a34e9d9f75340093e425454be8205d717c2ba",  # 26
    "_f1f19f9b5367da3da259d84460e29e1286ac04d08bcde9ec343fab5a43ce7386",  # 27
    "_f30d812c264ead364d91a31eacd9fc8714703d9da79f2df8a51edc8b4e53bff3",  # 28
    "_f539a056fbd45e39d61b9d34af0ea1a305dd8af6f005b5aa29488f2c966e7f21",  # 29
    "_fa953797d6623765218f4f921adcc6a5994bbdbeffb8972600a1055083292e8a",  # 30
    "_fec93bc804b85a65d152fdd4747b95f2b6633ea518b6bb44a7bc87186198c2a8",  # 31
)

_P13_INDEX_SETS: tuple[tuple[int, ...], ...] = (
    (4, 7, 15, 21, 25),  # 0: G13, G14:3..4, G15:3
    (6, 7, 12, 19, 20, 21, 29),  # 1: G14:5..7
    (7, 21),  # 2: G15:1
    (1, 3, 5, 7, 8, 10, 11, 12, 13, 14, 16, 17, 19, 20, 21, 22, 23, 26, 27, 28, 29, 30, 31),  # 3: G15:4, G16:3..4
    (1, 3, 5, 6, 7, 8, 10, 11, 12, 13, 14, 16, 17, 19, 20, 21, 22, 23, 26, 27, 28, 29, 30, 31),  # 4: G15:5..7, G16:5..6
    (1, 2, 3, 5, 7, 8, 10, 11, 12, 13, 14, 16, 17, 18, 19, 20, 21, 22, 23, 26, 27, 28, 29, 30, 31),  # 5: G17:2..3 (A18)
    (1, 2, 3, 5, 7, 8, 9, 10, 11, 12, 14, 16, 17, 18, 19, 20, 21, 22, 23, 24, 26, 27, 28, 29, 30, 31),  # 6: G17:4, G18:1..3
    (1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16, 17, 18, 19, 20, 21, 22, 23, 24, 26, 27, 28, 29, 30, 31),  # 7: G17:5..7
    (0, 1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 14, 16, 17, 18, 19, 20, 21, 22, 23, 24, 26, 27, 28, 29, 30, 31),  # 8: G18:4
    (0, 1, 2, 3, 5, 7, 8, 9, 10, 11, 12, 14, 16, 17, 18, 19, 20, 21, 22, 23, 24, 26, 27, 28, 29, 30, 31),  # 9: G19:2..3
    (1, 2, 3, 5, 6, 7, 9, 12, 16, 18, 19, 20, 21, 23, 27, 28, 29, 30),  # 10: G19:4
    (1, 2, 3, 5, 6, 9, 12, 16, 18, 19, 20, 23, 27, 28, 29, 30),  # 11: G19:5..7
    (1, 2, 3, 5, 7, 9, 12, 16, 18, 19, 20, 21, 23, 27, 28, 29, 30),  # 12: G20:2..3
)

_CHIP_TO_P13_SET: dict[tuple[int, int], int] = {
    (13, 3): 0,
    (13, 4): 0,
    (13, 5): 0,
    (13, 6): 0,
    (13, 7): 0,
    (14, 3): 0,
    (14, 4): 0,
    (14, 5): 1,
    (14, 6): 1,
    (14, 7): 1,
    (15, 1): 2,
    (15, 3): 0,
    (15, 4): 3,
    (15, 5): 4,
    (15, 6): 4,
    (15, 7): 4,
    (16, 3): 3,
    (16, 4): 3,
    (16, 5): 4,
    (16, 6): 4,
    (17, 2): 5,
    (17, 3): 5,
    (17, 4): 6,
    (17, 5): 7,
    (17, 6): 7,
    (17, 7): 7,
    (18, 1): 6,
    (18, 2): 6,
    (18, 3): 6,
    (18, 4): 8,
    (19, 2): 9,
    (19, 3): 9,
    (19, 4): 10,
    (19, 5): 11,
    (19, 6): 11,
    (19, 7): 11,
    (20, 2): 12,
    (20, 3): 12,
}

_P14_RT_INDICES: tuple[int, ...] = (2, 18)
_P14_TL_INDICES: tuple[int, ...] = (23,)
_P14_CHIPS: frozenset[tuple[int, int]] = frozenset(
    {
        (15, 4),
        (15, 5),
        (15, 6),
        (15, 7),
        (16, 3),
        (16, 4),
        (16, 5),
        (16, 6),
        (17, 2),
        (17, 3),
        (17, 4),
        (17, 5),
        (17, 6),
        (17, 7),
        (18, 1),
        (18, 2),
        (18, 3),
        (18, 4),
        (19, 2),
        (19, 3),
        (19, 4),
        (19, 5),
        (19, 6),
        (19, 7),
        (20, 2),
        (20, 3),
    }
)

# Verified fixed-length `tok=10` hardware counter-group bit lengths (`GPUPlugin`).
_TOK10_G15: dict[int, int] = {
    0: 297,
    1: 200,
    2: 490,
    3: 214,
    4: 209,
    5: 85,
    6: 389,
    7: 330,
    8: 89,
    9: 425,
    10: 148,
    11: 38,
    12: 139,
    13: 245,
    14: 93,
    15: 157,
}
_TOK10_G16_G17A: dict[int, int] = {
    **_TOK10_G15,
    12: 173,
    13: 396,
}
_TOK10_G17G: dict[int, int] = {
    0: 320,
    1: 261,
    2: 309,
    3: 406,
    4: 268,
    5: 205,
    6: 355,
    7: 297,
    8: 113,
    9: 455,
    10: 149,
    11: 172,
    12: 222,
    13: 489,
    14: 74,
    15: 160,
    16: 170,
    17: 219,
    18: 225,
    19: 172,
}
_TOK10_G17SCD: dict[int, int] = {
    **_TOK10_G17G,
    0: 336,
}

# Max delta in Mach ticks (~170 us at 24 MHz) allowed when deriving GPU clock
# from consecutive 20-bit USC counters, avoiding wrap-around aliasing across idle gaps.
_MAX_FREQ_DELTA_SYS_TICKS = 4096


def resolve_gpu_gen_var_rev(
    gpu_config: dict[str, Any],
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """Resolve Apple GPU `(gen, var, rev)` using the exact `GPUPlugin` mapping rules."""
    gen: Optional[int] = None
    raw_gen = gpu_config.get("gpu_gen")
    if isinstance(raw_gen, int) and raw_gen > 0:
        gen = raw_gen
    else:
        gpu_type = str(gpu_config.get("gpu_type") or "")
        match = re.match(r"^[Gg](\d+)", gpu_type)
        if match:
            gen = int(match.group(1))

    var: Optional[int] = None
    raw_var = gpu_config.get("gpu_var")
    if isinstance(raw_var, int) and raw_var > 0:
        var = raw_var
    elif isinstance(raw_var, str) and raw_var.strip():
        var = _VAR_LETTER_MAP.get(raw_var.strip().lower())

    if var is None:
        num_mgpus = gpu_config.get("num_mgpus")
        num_cores = gpu_config.get("num_cores")
        if num_mgpus == 8:
            var = 7
        elif num_mgpus == 4:
            var = 6
        elif num_mgpus == 2:
            var = 5
        elif isinstance(num_cores, int) and num_cores > 0:
            if num_cores > 6:
                var = 4
            elif num_cores >= 3:
                var = 3
            else:
                var = 1

    rev: Optional[int] = None
    raw_rev = gpu_config.get("gpu_rev")
    if isinstance(raw_rev, int) and raw_rev > 0:
        rev = raw_rev
    elif isinstance(raw_rev, str) and raw_rev.strip():
        rev = _REV_MAP.get(raw_rev.strip().lower())

    return gen, var, rev


def supports_dpbrman_counter(gen: int, var: int, rev: Optional[int]) -> bool:
    """Exact `_supportsDPBRMANCounter` rule from `GPUPlugin:0x5550..0x55dc`."""
    if gen == 17:
        return var < 4
    if gen == 16:
        if var != 3:
            return True
        return rev is not None and rev > 2
    if gen == 15:
        if var in (5, 6):
            return rev is not None and rev > 2
        if var == 7:
            return rev is not None and rev > 0
        if var == 4:
            return rev is not None and rev > 4
        return False
    return False


def build_auto_aps_counter_config(
    gpu_config: dict[str, Any],
    *,
    profile: int = 13,
    profile14_mode: str = "rt",
) -> Optional[dict[str, Any]]:
    """Build a chip-matched `setAPSCounterConfig:` dictionary for Apple Silicon APS profiles.

    Returns `None` for unknown/unsupported `(gpu_gen, gpu_var)` combinations so callers
    can gracefully fall back to `aps_config_required`.
    """
    gen, var, rev = resolve_gpu_gen_var_rev(gpu_config)
    if gen is None or var is None:
        return None
    chip = (gen, var)

    if int(profile) == 13:
        set_id = _CHIP_TO_P13_SET.get(chip)
        if set_id is None:
            return None
        enables = [_GRC_HASHES[i] for i in _P13_INDEX_SETS[set_id]]
    elif int(profile) == 14:
        if chip not in _P14_CHIPS:
            return None
        indices = _P14_TL_INDICES if profile14_mode == "tl" else _P14_RT_INDICES
        enables = [_GRC_HASHES[i] for i in indices]
    else:
        return None

    excluded = DPBRMAN_LEGACY_GRC if supports_dpbrman_counter(gen, var, rev) else DPBRMAN_MODERN_GRC
    names = [*BASE_GRC_NAMES, *(name for name in enables if name != excluded)]
    return {
        "Profile": int(profile),
        "RawCounterGRCs": [{"Name": name, "Options": {}} for name in names],
    }


def aps_decoder_spec(
    gpu_gen: Optional[int],
    gpu_var: Optional[int],
    gpu_rev: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Return the verified APS USC bitstream token specification for `(gpu_gen, gpu_var, gpu_rev)`.

    Covers G15 (A/B/C), G16, G17 (A/P/G/S/C/D), G18 (`tok=10` + `tok=18`), and
    G19 (`tok=10` + `tok=18` with compact headers) verified from Xcode 27.2 `GPUPlugin`.
    Unknown future generations return `None`.
    """
    if gpu_gen is None:
        return None
    from . import gpu_catalog

    bf_var = gpu_catalog.bitfield_variant(gpu_gen, gpu_var, gpu_rev)
    if gpu_gen == 15:
        return {
            "variant": "g15",
            "bitfieldVariant": bf_var,
            "subBits": 4,
            "tok10Lens": _TOK10_G15,
            "tok18Lens": None,
            "g17gFamily": False,
            "g18Family": False,
            "g19Delta": 0,
        }
    if gpu_gen == 16 or (gpu_gen == 17 and (gpu_var is None or gpu_var < 4)):
        return {
            "variant": "g16_g17a",
            "bitfieldVariant": bf_var,
            "subBits": 4,
            "tok10Lens": _TOK10_G16_G17A,
            "tok18Lens": None,
            "g17gFamily": False,
            "g18Family": False,
            "g19Delta": 0,
        }
    if gpu_gen == 17 and gpu_var == 4:
        return {
            "variant": "g17g",
            "bitfieldVariant": bf_var,
            "subBits": 5,
            "tok10Lens": _TOK10_G17G,
            "tok18Lens": None,
            "g17gFamily": True,
            "g18Family": False,
            "g19Delta": 0,
        }
    if gpu_gen == 17 and gpu_var is not None and gpu_var >= 5:
        return {
            "variant": "g17scd",
            "bitfieldVariant": bf_var,
            "subBits": 5,
            "tok10Lens": _TOK10_G17SCD,
            "tok18Lens": None,
            "g17gFamily": True,
            "g18Family": False,
            "g19Delta": 0,
        }
    if gpu_gen in (18, 19) and bf_var:
        t10_spec = gpu_catalog.get_tok_bitfield_spec(bf_var, "tok10")
        t18_spec = gpu_catalog.get_tok_bitfield_spec(bf_var, "tok18")
        if t10_spec and t18_spec:
            return {
                "variant": "g18" if gpu_gen == 18 else "g19",
                "bitfieldVariant": bf_var,
                "subBits": 5,
                "tok10Lens": {gid: info[0] for gid, info in t10_spec["gids"].items()},
                "tok18Lens": {gid: info[0] for gid, info in t18_spec["gids"].items()},
                "g17gFamily": True,
                "g18Family": True,
                "g19Delta": 1 if gpu_gen == 19 else 0,
            }
    return None


def _read_bits(buf: bytes, bit_pos: int, nbits: int) -> int:
    byte_idx = bit_pos >> 3
    bit_off = bit_pos & 7
    need = (bit_off + nbits + 7) >> 3
    if byte_idx + need > len(buf):
        chunk = buf[byte_idx:] + b"\x00" * (byte_idx + need - len(buf))
    else:
        chunk = buf[byte_idx : byte_idx + need]
    val = int.from_bytes(chunk, "little")
    return (val >> bit_off) & ((1 << nbits) - 1)


def _is_remaining_zero(buf: bytes, bit_pos: int, limit_bit: int) -> bool:
    if bit_pos >= limit_bit:
        return True
    byte_idx = bit_pos >> 3
    bit_off = bit_pos & 7
    end_byte = limit_bit >> 3
    if bit_off:
        if (buf[byte_idx] >> bit_off) != 0:
            return False
        byte_idx += 1
    return not any(buf[byte_idx:end_byte])


def _unpack_counter_packet_fields(
    buf: bytes,
    pkt_start_bit: int,
    fields: list[tuple[str, list[tuple[int, int]]]],
    raw_sums: dict[str, int],
) -> None:
    """Extract and accumulate verified raw counter bitfields from one `tok=10`/`tok=18` packet."""
    for hash_str, terms in fields:
        val = 0
        for bit_start, bit_len in terms:
            val += _read_bits(buf, pkt_start_bit + bit_start, bit_len)
        raw_sums[hash_str] = raw_sums.get(hash_str, 0) + val


def decode_aps_usc_buffer(
    blob: bytes,
    *,
    gpu_gen: Optional[int],
    gpu_var: Optional[int],
    gpu_rev: Optional[int] = None,
    chunk_size: int = 4096,
    start_ticks: int = 0,
    ms_per_tick: float = 125.0 / 3.0 / 1e6,
    ring_buffer: int = 0,
    prev_ts: Optional[tuple[int, int]] = None,
) -> dict[str, Any]:
    """Decode one or more 4096-byte Apple Silicon APS USC bitstream chunks.

    Extracts exact token counts, per-group hardware counter packet counts (`tok=10`/`tok=18`),
    actual numeric raw hardware counter sums (`rawCounterSums`) using verified `GPUPlugin`
    bitfield specs, heartbeat/pulse counts (`tok=1`), kick start/end markers (`tok=11`/`12`),
    and real hardware GPU core operating frequency derived from `(sys_ts, usc)` pairs (`tok=2`/`3`).
    """
    spec = aps_decoder_spec(gpu_gen, gpu_var, gpu_rev)
    if spec is None:
        return {
            "supported": False,
            "variant": None,
            "bytes": len(blob),
            "chunks": max(1, (len(blob) + chunk_size - 1) // chunk_size) if blob else 0,
            "decodeErrors": 0,
            "firstErrorBit": None,
            "tokenCounts": {},
            "counterGroupPackets": {},
            "rawCounterSums": {},
            "uscCycleDeltaTotal": 0,
            "minSysTick": None,
            "maxSysTick": None,
            "heartbeatCount": 0,
            "kickStartCount": 0,
            "kickEndCount": 0,
            "timestampCount": 0,
            "timeline": [],
            "lastTs": prev_ts,
        }

    from . import gpu_catalog

    sub_bits: int = spec["subBits"]
    tok10_lens: dict[int, int] = spec["tok10Lens"]
    tok18_lens: Optional[dict[int, int]] = spec["tok18Lens"]
    g17g_family: bool = spec["g17gFamily"]
    g18_family: bool = spec["g18Family"]
    g19_delta: int = spec["g19Delta"]
    bf_var: Optional[str] = spec.get("bitfieldVariant")
    tok10_bf = gpu_catalog.get_tok_bitfield_spec(bf_var, "tok10") if bf_var else None
    tok18_bf = gpu_catalog.get_tok_bitfield_spec(bf_var, "tok18") if (bf_var and tok18_lens) else None
    tok10_gids_bf = tok10_bf["gids"] if tok10_bf else {}
    tok18_gids_bf = tok18_bf["gids"] if tok18_bf else {}

    chunk_bits = max(8, int(chunk_size) * 8)
    total_bits = len(blob) * 8
    mach_freq_mhz = (1e-3 / ms_per_tick) if ms_per_tick > 0 else 24.0

    tok_counts: dict[str, int] = {}
    group_counts: dict[str, int] = {}
    raw_counter_sums: dict[str, int] = {}
    timeline: list[dict[str, Any]] = []
    decode_errors = 0
    first_error_bit: Optional[int] = None
    chunks_seen = 0
    ts_count = 0
    usc_cycle_delta_total = 0
    min_sys_tick: Optional[int] = None
    max_sys_tick: Optional[int] = None
    era = 256
    last_sys = prev_ts[0] if prev_ts else 0
    last_pair: Optional[tuple[int, int]] = prev_ts

    def _record_ts(sys_ts: int, usc: int) -> None:
        nonlocal ts_count, last_pair, usc_cycle_delta_total, min_sys_tick, max_sys_tick
        ts_count += 1
        if min_sys_tick is None or sys_ts < min_sys_tick:
            min_sys_tick = sys_ts
        if max_sys_tick is None or sys_ts > max_sys_tick:
            max_sys_tick = sys_ts
        if last_pair is not None:
            s0, u0 = last_pair
            ds = sys_ts - s0
            du = (usc - u0) & 0xFFFFF
            if 0 < ds <= _MAX_FREQ_DELTA_SYS_TICKS and du > 0:
                usc_cycle_delta_total += du
                freq_mhz = round(du * mach_freq_mhz / ds, 2)
                ms_val = (
                    round((sys_ts - start_ticks) * ms_per_tick, 3)
                    if (start_ticks > 0 and sys_ts >= start_ticks and ms_per_tick > 0)
                    else None
                )
                timeline.append(
                    {
                        "ms": ms_val,
                        "sysTicks": sys_ts,
                        "uscTicks": usc,
                        "gpuFreqMHz": freq_mhz,
                        "ringBuffer": ring_buffer,
                    }
                )
        last_pair = (sys_ts, usc)

    pos = 0
    while pos < total_bits:
        chunk_end = min(total_bits, ((pos // chunk_bits) + 1) * chunk_bits)
        if _is_remaining_zero(blob, pos, chunk_end):
            if pos % chunk_bits != 0:
                chunks_seen += 1
            pos = chunk_end
            continue

        b0 = _read_bits(blob, pos, 2)
        tok = -1
        nbits = 0
        pkt_fields = None

        if b0 == 0:
            tok = 0
            nbits = (18 - g19_delta) if _read_bits(blob, pos + 10 - g19_delta, 1) else (15 - g19_delta)
        elif b0 == 1:
            b1 = _read_bits(blob, pos + 2, 2)
            if b1 == 0:
                tok, nbits = 1, 4
            elif b1 == 1:
                b2 = _read_bits(blob, pos + 4, 2)
                if b2 == 0:
                    tok, nbits = 2, 26
                    last_sys += era
                    _record_ts(last_sys, _read_bits(blob, pos + 6, 20))
                elif b2 == 1:
                    tok, nbits = 3, 83
                    usc = _read_bits(blob, pos + 6, 20)
                    sys_ts = _read_bits(blob, pos + 26, 54)
                    era = 1 << (_read_bits(blob, pos + 80, 3) + 6)
                    last_sys = sys_ts
                    _record_ts(sys_ts, usc)
                elif b2 == 2 and g17g_family:
                    tok = 17
                    if g18_family:
                        nbits = (26 - g19_delta) if _read_bits(blob, pos + 14 - g19_delta, 1) else (23 - g19_delta)
                    else:
                        nbits = 22 if _read_bits(blob, pos + 14, 1) else 19
            elif b1 == 2:
                tok = 5
                if g19_delta:
                    nbits = 16 if _read_bits(blob, pos + 4, 1) else 15
                elif g17g_family:
                    nbits = 16
                else:
                    nbits = 15 if _read_bits(blob, pos + 4, 1) else 16
            elif b1 == 3:
                tok, nbits = 6, 12 - g19_delta
        elif b0 == 2:
            b1 = _read_bits(blob, pos + 2, 2)
            if b1 == 0:
                tok = 7
                nbits = (60 - g19_delta) if _read_bits(blob, pos + 12 - g19_delta, 1) else (18 - g19_delta)
            elif b1 == 1 and (not g17g_family or g18_family):
                tok = 8
                mode = _read_bits(blob, pos + 12 - g19_delta, 2)
                if mode == 0:
                    nbits = (52 - g19_delta) if _read_bits(blob, pos + 26 - g19_delta, 1) else (32 - g19_delta)
                elif mode == 1:
                    nbits = (136 - g19_delta) if _read_bits(blob, pos + 110 - g19_delta, 1) else (116 - g19_delta)
                elif mode == 2:
                    nbits = (23 - g19_delta) if _read_bits(blob, pos + 14 - g19_delta, 1) else (79 - g19_delta)
                else:
                    nbits = (54 - g19_delta) if _read_bits(blob, pos + 45 - g19_delta, 1) else (110 - g19_delta)
            elif b1 == 2:
                tok = 9
                if g18_family:
                    if _read_bits(blob, pos + 12 - g19_delta, 1) == 0:
                        nbits = 14 - g19_delta
                    elif _read_bits(blob, pos + 13 - g19_delta, 1) == 1:
                        nbits = 46 - g19_delta
                    else:
                        nbits = 19 - g19_delta
                elif g17g_family:
                    if _read_bits(blob, pos + 12, 1) == 0:
                        nbits = 14
                    elif _read_bits(blob, pos + 13, 1) == 1:
                        nbits = 46
                    else:
                        tok = -1
                else:
                    nbits = 44
            elif b1 == 3:
                sub = _read_bits(blob, pos + 4, sub_bits)
                if sub in tok10_lens:
                    tok = 10
                    nbits = tok10_lens[sub]
                    key = str(sub)
                    group_counts[key] = group_counts.get(key, 0) + 1
                    bf_entry = tok10_gids_bf.get(sub)
                    if bf_entry:
                        pkt_fields = bf_entry[1]
        elif b0 == 3:
            b1 = _read_bits(blob, pos + 2, 2)
            b2 = _read_bits(blob, pos + 4, 2)
            if b1 == 0 and b2 == 0:
                tok, nbits = 11, 73
            elif b1 == 0 and b2 == 1:
                tok, nbits = 12, (26 if g17g_family else 22)
            elif b1 == 0 and b2 == 2 and tok18_lens is not None:
                sub = _read_bits(blob, pos + 6, 5)
                if sub in tok18_lens:
                    tok = 18
                    nbits = tok18_lens[sub]
                    key = str(sub)
                    group_counts[key] = group_counts.get(key, 0) + 1
                    bf_entry = tok18_gids_bf.get(sub)
                    if bf_entry:
                        pkt_fields = bf_entry[1]
            elif b1 == 1 and b2 == 0:
                tok, nbits = 13, 8
            elif b1 == 1 and b2 == 1:
                tok, nbits = 14, 8
            elif b1 == 2 and b2 == 0:
                tok, nbits = 15, 19
            elif b1 == 3 and b2 == 0:
                tok, nbits = 16, 6

        if tok < 0 or nbits <= 0 or pos + nbits > chunk_end:
            decode_errors += 1
            if first_error_bit is None:
                first_error_bit = pos
            chunks_seen += 1
            pos = chunk_end
            continue

        if pkt_fields:
            _unpack_counter_packet_fields(blob, pos, pkt_fields, raw_counter_sums)

        tkey = str(tok)
        tok_counts[tkey] = tok_counts.get(tkey, 0) + 1
        pos += nbits
        if tok == 16:
            chunks_seen += 1
            pos = chunk_end

    return {
        "supported": True,
        "variant": spec["variant"],
        "bytes": len(blob),
        "chunks": chunks_seen,
        "decodeErrors": decode_errors,
        "firstErrorBit": first_error_bit,
        "tokenCounts": tok_counts,
        "counterGroupPackets": group_counts,
        "rawCounterSums": raw_counter_sums,
        "uscCycleDeltaTotal": usc_cycle_delta_total,
        "minSysTick": min_sys_tick,
        "maxSysTick": max_sys_tick,
        "heartbeatCount": tok_counts.get("1", 0),
        "kickStartCount": tok_counts.get("11", 0),
        "kickEndCount": tok_counts.get("12", 0),
        "timestampCount": ts_count,
        "timeline": timeline,
        "lastTs": last_pair,
    }
