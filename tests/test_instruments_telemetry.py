"""Offline unit tests for Tier 1-3 Instruments telemetry collectors, decoders, and exports."""

from __future__ import annotations

import base64
import csv
import json
import plistlib
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/xcross-deploy"))

from xcross_device.instruments import (
    INSTRUMENTS_TEMPLATES,
    _validate_args,
    aps_profiles,
    cpu_counters,
    gpu_catalog,
    gpu_counters,
    kdebug_trace,
    main as instruments_main,
    parser,
    pmi,
    power,
    scheduling,
    target,
    timeline,
    wpa,
)


def _pack_ktrace_chunk(tag: int, subtag: int, payload: bytes) -> bytes:
    header = kdebug_trace.KTRACE_CHUNK_HEADER.pack(tag, subtag, len(payload))
    pad = (-len(payload)) & 7
    return header + payload + (b"\x00" * pad)


def _make_v2_kdbuf(events: list[tuple[int, int, int, int, int, int, int, int]]) -> bytes:
    """Build a valid V2 kd_buf buffer accepted by KdbufDemux."""
    from pykdebugparser.kevent import KD_BUF_STRUCT
    from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import RAW_VERSION2_BYTES

    # KdHeaderV2: number_of_threads(u32), pad(u32), is_64bit(u32), tick_freq(u64) -> inspect actual size!
    from pykdebugparser.kd_buf_parser import KdHeaderV2, RAW_VERSION_SIZE, V2_EVENTS_ALIGNMENT

    header = bytearray(KdHeaderV2.SIZE)
    prefix = bytearray(RAW_VERSION2_BYTES + bytes(header))
    pad = (-len(prefix)) % V2_EVENTS_ALIGNMENT
    prefix.extend(b"\x00" * pad)
    for ts, a, b, c, d, tid, debugid, cpu in events:
        prefix.extend(KD_BUF_STRUCT.pack(ts, a, b, c, d, tid, debugid, cpu, 0))
    return bytes(prefix)


class PowerAndSignposts(unittest.TestCase):
    def test_power_signpost_extraction_and_usb_diagnostic_flag(self):
        fmt = (
            "%{public, signpost.description:begin_time}llu\n"
            "%{public, signpost.description:end_time}llu\n"
            "System Power Usage = %{public, name=System_Power_Usage, units=%/hr}.2f %%/hr\n"
            "Thermal State = %{public, name=Thermal_State}ld \n"
            "Charging Status = %{public, name=Charging_State}d \n"
            "Display APL = %{public, name=Display_APL}.2f \n"
            "Frame Rate = %{public, name=Frame_Rate, units =fps}.2f FPS \n"
            "Display Brightness Percentage = %{public, name=Display_Brightness_Percentage, units=%}.2f %%\n"
        )
        args = [
            {"type": "fixed-decimal", "value": 0.0},
            {"type": "uint64", "value": 0},
            {"type": "uint64", "value": 1},
            {"type": "fixed-decimal", "value": 0.42},
            {"type": "fixed-decimal", "value": 60.0},
            {"type": "fixed-decimal", "value": 56.0},
        ]
        named = power.extract_named_arguments(fmt, args)
        self.assertEqual(named["Charging_State"], 1)
        self.assertEqual(named["Display_Brightness_Percentage"], 56.0)

        collector = power.SignpostCollector(
            duration=10,
            start_ticks=1000,
            ms_per_tick=0.001,
            enable_power=True,
            enable_frame_pacing=True,
            target_pid=42,
        )
        # Begin + End pair for the same 1 Hz sample should deduplicate to 1 row
        row_begin = SimpleNamespace(
            _table_name="os-signpost",
            subsystem="com.apple.PerfPowerMetricMonitor",
            category="PowerMetrics",
            name="SystemMetrics",
            event_type="Begin",
            format_string=fmt,
            decoded_args=args,
            identifier=b"\x01\x02",
            time=(1000 + 1_000_000).to_bytes(8, "little"),
            process=3239,
        )
        row_end = SimpleNamespace(**{**row_begin.__dict__, "event_type": "End", "time": (1000 + 1_050_000).to_bytes(8, "little")})
        # Unrelated log subsystem must be ignored (privacy)
        unrelated = SimpleNamespace(
            _table_name="os-log",
            subsystem="com.example.secret",
            category="Secret",
            format_string="token=%s",
            decoded_args=[{"type": "string", "value": "TOP_SECRET"}],
            time=(1000 + 2_000_000).to_bytes(8, "little"),
            process=99,
        )
        # FramePacing for target pid kept, other pid dropped
        fp_target = SimpleNamespace(
            _table_name="os-signpost",
            subsystem="com.apple.FramePacing",
            category="Drawable",
            name="Present",
            event_type="Event",
            format_string="ms=%{public, name=gpu_ms}.2f",
            decoded_args=[{"type": "fixed-decimal", "value": 8.25}],
            time=(1000 + 2_500_000).to_bytes(8, "little"),
            process=42,
        )
        fp_other = SimpleNamespace(**{**fp_target.__dict__, "process": 999})

        for row in (row_begin, row_end, unrelated, fp_target, fp_other):
            collector.add_row(row)

        data: dict = {"warnings": []}
        collector.finish(data)
        self.assertEqual(len(data["powerMetrics"]), 1)
        m = data["powerMetrics"][0]
        self.assertTrue(m["charging"])
        self.assertTrue(m["usbDiagnosticOnly"])
        self.assertEqual(m["thermalLabel"], "Nominal")
        self.assertEqual(m["brightnessPct"], 56.0)
        self.assertTrue(data["powerSummary"]["usbDiagnosticOnly"])
        self.assertTrue(any("Charging_State=1" in w for w in data["warnings"]))
        self.assertEqual(len(data["framePacing"]), 1)
        self.assertEqual(data["framePacing"][0]["metrics"]["gpu_ms"], 8.25)
        self.assertNotIn("TOP_SECRET", json.dumps(data))

    def test_activity_config_uses_verified_keys(self):
        cfg = power.build_activity_config(power=True, frame_pacing=True)
        self.assertTrue(cfg["enablePowerlogLogging"])
        self.assertTrue(cfg["onlySignposts"])
        self.assertIn("com.apple.PerfPowerMetricMonitor", cfg["logSubsystemsCategoryPairsToEnableV2"])
        self.assertIn("com.apple.FramePacing", cfg["logSubsystemsCategoryPairsToEnableV2"])


class KdebugTrackersAndKtrace(unittest.TestCase):
    def test_clips_hitch_and_render_formulas(self):
        # 60 Hz => 16.667 ms refresh interval
        r = 1000.0 / 60.0
        self.assertEqual(kdebug_trace.classify_hitch(10.0, r)[1], "Low")
        self.assertEqual(kdebug_trace.classify_hitch(25.0, r)[1], "Moderate")
        self.assertEqual(kdebug_trace.classify_hitch(40.0, r)[1], "High")

        res = kdebug_trace.compute_hitch(100.0, 33.333, 175.0, r)
        self.assertAlmostEqual(res["hitchDurationMs"], 41.667, places=2)
        self.assertEqual(res["severity"], "High")

        # Render baseline: ((3 - 1) / 2) * r = r
        self.assertEqual(kdebug_trace.classify_render_hitch(r * 0.9, r, 3)[1], "Low")
        self.assertEqual(kdebug_trace.classify_render_hitch(r * 1.5, r, 3)[1], "Moderate")
        self.assertEqual(kdebug_trace.classify_render_hitch(r * 2.1, r, 3)[1], "High")

    def test_kdbuf_demux_thermal_hitches_metal_and_schedule(self):
        ms_per_tick = 1.0 / 24_000.0  # 24 MHz Apple Silicon timebase
        start = 100_000
        tick = lambda ms: start + round(ms / ms_per_tick)

        sched = scheduling.Schedule([7], start, ms_per_tick * 1000, 10)
        thermal = kdebug_trace.ThermalTracker(start, ms_per_tick, 10)
        hitches = kdebug_trace.HitchTracker(start, ms_per_tick, 10)
        metal = kdebug_trace.MetalTraceTracker(start, ms_per_tick, 10)
        demux = kdebug_trace.KdbufDemux(
            stacks=True, schedule=sched, thermal=thermal, hitches=hitches, metal=metal
        )

        refresh_ticks = round(16.6667 / ms_per_tick)
        events = [
            # Thermal transition 0 -> 20 (Serious)
            (tick(10.0), 0, 20, 0, 0, 1, kdebug_trace.THERMAL_PRESSURE_CODE, 0),
            # CA VSync with 60 Hz refresh interval in arg3
            (tick(16.0), 1, 0, refresh_ticks, 0, 2, kdebug_trace.CA_VSYNC, 0),
            # CA Server Render Begin/End (4.0 ms)
            (tick(20.0), 0, 0, 0, 0, 3, kdebug_trace.CA_SERVER_RENDER | 1, 1),
            (tick(24.0), 0, 0, 0, 0, 3, kdebug_trace.CA_SERVER_RENDER | 2, 1),
            # Server Frame Stall Begin/End (40 ms -> High at 60 Hz)
            (tick(30.0), 99, 0, 0, 0, 3, kdebug_trace.CA_SERVER_FRAME_STALL | 1, 1),
            (tick(70.0), 99, 0, 0, 0, 3, kdebug_trace.CA_SERVER_FRAME_STALL | 2, 1),
            # AGX Vertex & Fragment Kicks + TAOOM + CA Metal Present
            (tick(40.0), 501, 0, 0, 0, 4, kdebug_trace.AGX_VERTEX_KICK_START, 0),
            (tick(42.5), 501, 0, 0, 0, 4, kdebug_trace.AGX_VERTEX_KICK_END, 0),
            (tick(43.0), 502, 0, 0, 0, 4, kdebug_trace.AGX_FRAGMENT_KICK_START, 0),
            (tick(49.0), 502, 0, 0, 0, 4, kdebug_trace.AGX_FRAGMENT_KICK_END, 0),
            (tick(50.0), 0, 0, 0, 0, 4, kdebug_trace.AGX_TAOOM, 0),
            (tick(51.0), 0, 0, 0, 0, 4, kdebug_trace.CA_METAL_PRESENT_REQUEST, 0),
            # Metal Client CmdBuffer Committed -> Completed (12 ms)
            (tick(60.0), 801, 0, 0, 0, 7, kdebug_trace.MTL_CLIENT_CMD_BUF_COMMITTED[0], 2),
            (tick(72.0), 801, 0, 0, 0, 7, kdebug_trace.MTL_CLIENT_CMD_BUF_COMPLETED[0], 2),
            # Scheduler switch for tid 7
            (tick(80.0), 0, 7, 0, 0, 1, scheduling.MACH_SCHED, 0),
            (tick(85.0), 0, 1, 0, 0, 7, scheduling.MACH_SCHED, 0),
            # One kperf event (class 0x07) that MUST be retained in output bytes!
            (tick(90.0), 1, 2, 3, 4, 7, kdebug_trace.kdbg_code(0x07, 0x01, 0x04), 0),
        ]
        blob = _make_v2_kdbuf(events)
        kept = demux.select(blob)
        self.assertGreater(len(kept), 0)
        self.assertLess(len(kept), len(blob))

        data: dict = {"warnings": []}
        sched.finish(data)
        thermal.finish(data)
        hitches.finish(data)
        metal.finish(data)

        self.assertEqual(len(data["schedule"]), 1)
        self.assertEqual(len(data["thermal"]), 1)
        self.assertEqual(data["thermal"][0]["label"], "Serious")
        self.assertEqual(data["hitches"]["vsyncCount"], 1)
        self.assertAlmostEqual(data["hitches"]["refreshRateHz"], 60.0, delta=0.1)
        self.assertEqual(data["hitches"]["serverRenderCount"], 1)
        self.assertEqual(data["hitches"]["hitchCount"], 1)
        self.assertEqual(data["hitches"]["events"][0]["severity"], "High")
        self.assertEqual(data["metalTrace"]["taoomCount"], 1)
        self.assertEqual(data["metalTrace"]["presentCount"], 1)
        self.assertIn("AGX Vertex Kick", data["metalTrace"]["stages"])
        self.assertIn("AGX Fragment Kick", data["metalTrace"]["stages"])
        self.assertIn("Metal CmdBuffer", data["metalTrace"]["stages"])

    def test_parse_ktrace_v3_chunks_and_no_fabricated_clpc(self):
        mach_plist = plistlib.dumps({"hw_model": "D94AP", "cpu_count": 6}, fmt=plistlib.FMT_BINARY)
        iokit_plist = plistlib.dumps(
            {"AGXAccelerator": {"model": "Apple A18 GPU", "gpu-core-count": 5}}, fmt=plistlib.FMT_BINARY
        )
        tb_payload = struct.pack("<QQII", 1000, 2000, 125, 3) + b"\x00" * 16
        blob = (
            _pack_ktrace_chunk(kdebug_trace.KTRACE_MAGIC_V3, 1, b"\x00" * 32)
            + _pack_ktrace_chunk(kdebug_trace.KTRACE_TAG_TIMEBASE, 1, tb_payload)
            + _pack_ktrace_chunk(kdebug_trace.KTRACE_TAG_MACHINE, 1, mach_plist)
            + _pack_ktrace_chunk(kdebug_trace.KTRACE_TAG_IOKIT, 1, iokit_plist)
            + _pack_ktrace_chunk(kdebug_trace.KTRACE_TAG_STACKSHOT, 1, b"shot")
        )
        info = kdebug_trace.parse_ktrace_v3(blob)
        self.assertEqual(info["format"], "ktrace-v3")
        self.assertEqual(info["chunkCount"], 5)
        self.assertTrue(info["hasStackshot"])
        self.assertEqual(info["machine"]["hw_model"], "D94AP")
        self.assertEqual(info["timebase"]["numer"], 125)
        self.assertEqual(info["iokit"]["matchedServices"][0]["service"], "AGXAccelerator")
        self.assertFalse(info["clpcPowerRailsPresent"])

        # When a real CLPC bplist chunk IS present, parse it accurately.
        clpc_plist = plistlib.dumps({"packageMilliWatts": 3250.5, "gpuMilliWatts": 1410.0}, fmt=plistlib.FMT_BINARY)
        info2 = kdebug_trace.parse_ktrace_v3(blob + _pack_ktrace_chunk(0x9001, 0, clpc_plist))
        self.assertTrue(info2["clpcPowerRailsPresent"])
        self.assertEqual(info2["clpcSamples"][0]["gpuMilliWatts"], 1410.0)


class GpuAndPmi(unittest.IsolatedAsyncioTestCase):
    def test_gpu_info_and_raw_counter_unpack(self):
        raw = [
            {
                "device-name": "A18",
                "accelerator-id": 4294968112,
                "agx-tracecode-version": "3.44.5",
                "supported-counter-profiles": [13, 14],
                "recommended-max-working-set-size": 5 * 1024**3,
                "perf-state": {"available": True, "enabled": False},
                "displays": [{"width": 1290, "height": 2796, "max-refresh-rate": 60}],
                "counter-profile-configs": [
                    [{"AcceleratorID": 4294968112, "GPUConfigurationVariables": {"gpu_type": "G17A", "num_cores": 5}}]
                ],
            }
        ]
        summary = gpu_counters.summarize_gpu_info(raw)
        self.assertEqual(summary[0]["deviceName"], "A18")
        self.assertTrue(summary[0]["supportsAps"])
        self.assertFalse(summary[0]["supportsLegacyRde"])
        self.assertEqual(summary[0]["gpuConfig"]["gpu_type"], "G17A")

        # Unpack 2 samples x 3 uint64 counters + heartbeat + NSError handling
        collector = gpu_counters.GPUCounterCollector(
            start_ticks=1_000_000,
            ms_per_tick=1.0 / 1_000_000.0,
            counter_names=["GRC_TIMESTAMP", "GRC_GPU_CYCLES", "GRC_ENCODER_ID"],
        )
        collector.handle_notification([3, 12345678])
        self.assertEqual(collector.heartbeat_count, 1)
        collector.handle_notification(
            SimpleNamespace(code=1, domain="com.apple.DTGPUService", user_info={"NSLocalizedDescription": "test err"})
        )
        self.assertEqual(collector.errors[0]["code"], 1)

        buf = struct.pack("<6Q", 1_000_000, 500_000, 10, 2_000_000, 800_000, 11)
        collector.handle_notification([1, 4294968112, buf])
        self.assertEqual(len(collector.samples), 2)
        derived = gpu_counters.compute_derived_ratios(collector.samples)
        self.assertEqual(derived[0]["ms"], 0.0)
        self.assertEqual(derived[1]["ms"], 1.0)
        self.assertEqual(derived[1]["gpuCyclesPerMs"], 800_000.0)

    def test_pmi_trigger_kpep_and_analysis_modes(self):
        trig = pmi.build_pmi_trigger("CORE_ACTIVE_CYCLE", 1_000_000, recount_mode="bottleneck")
        self.assertEqual(trig["tk"], 2)
        self.assertEqual(trig["pmiem"], "CORE_ACTIVE_CYCLE")
        self.assertEqual(trig["pmiet"], 1_000_000)
        self.assertEqual(trig[pmi.RECOUNT_ANALYSIS_MODE_KEY], "bottleneck")

        with self.assertRaises(ValueError):
            pmi.build_pmi_trigger("CORE_ACTIVE_CYCLE", 100)

        fake_tap = SimpleNamespace(_config={"tc": [{"tk": 1, "ti": 5_000_000}, {"tk": 3, "kdf2": [0x07FF0000]}]})
        pmi.apply_pmi_trigger(fake_tap, event_mnemonic="CORE_ACTIVE_CYCLE", threshold=2_000_000)
        self.assertEqual([t["tk"] for t in fake_tap._config["tc"]], [2, 3])

        kpep_raw = plistlib.dumps(
            {
                "name": "as4-2",
                "version": [1, 0],
                "system": {
                    "cpu": {
                        "architecture": "arm64",
                        "fixed_counters": 2,
                        "config_counters": 8,
                        "aliases": {"Cycles": {}},
                        "events": {"CORE_ACTIVE_CYCLE": {}, "RETIRE_UOP": {}},
                    }
                },
            },
            fmt=plistlib.FMT_BINARY,
        )
        kpep_info = pmi.parse_kpep_database(kpep_raw)
        self.assertEqual(kpep_info["name"], "as4-2")
        self.assertEqual(kpep_info["eventCount"], 2)
        self.assertIn("Cycles", kpep_info["aliases"])

        modes_json = json.dumps(
            [
                {
                    "silicon": {"platform": "t8140", "marketingName": "iPhone 16 Plus", "cpmu": {"counterCount": 10}},
                    "eventDictionary": {"namesToEvents": {"CORE_ACTIVE_CYCLE": 1}},
                    "specification": {"name": "bottleneck", "displayName": "CPU Bottlenecks", "modes": [{"name": "delivery"}]},
                }
            ]
        ).encode("utf-8")
        modes_info = pmi.parse_analysis_modes(modes_json)
        self.assertEqual(modes_info["silicon"]["platform"], "t8140")
        self.assertEqual(modes_info["modes"][0]["submodes"], ["delivery"])

    async def test_frame_pacing_launch_env_on_cold_start(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.side_effect = [0, 77]
        pc.launch.return_value = 77
        args = parser().parse_args(["record", "--config", "example.json", "--frame-pacing", "--launch"])
        self.assertEqual(await target.running(pc, "app", args), 77)
        env = pc.launch.await_args.kwargs["environment"]
        self.assertEqual(env["METAL_PERFORMANCE_PER_FRAME_SIGNPOSTS"], "1")
        self.assertEqual(env["FRAMEPACING_PER_DRAWABLE_SIGNPOSTS"], "1")


class TelemetryExportsAndCli(unittest.TestCase):
    def test_full_telemetry_export_csv_perfetto_html_and_pmi_weights(self):
        data = {
            "app": "DemoApp",
            "ios": "26.0.1",
            "pid": 42,
            "duration": 5,
            "recorded": "2026-12-31T14:30:00+08:00",
            "samplingMode": "pmi",
            "interval": None,
            "uuid": "AAAA",
            "pmi": {"event": "CORE_ACTIVE_CYCLE", "threshold": 1_000_000, "silicon": {"platform": "t8140"}},
            "symbols": {"unique": 1, "resolved": 1, "otherResolved": 0, "lines": 0, "clientSamples": 1},
            "frames": [dict(name="Tick", file="", line=0, client=True, resolved=True, module="DemoApp")],
            "samples": [[100.0, 7, [0]], [200.0, 7, [0]]],
            "threadNames": {"7": "Main"},
            "cpu": [dict(ms=500.0, cpu=55.0)],
            "graphics": [dict(ms=500.0, fps=60.0, gpu=32.0)],
            "warnings": [],
            "powerMetrics": [
                dict(
                    ms=1000.0,
                    systemPowerPctPerHr=0.0,
                    thermalState=0,
                    thermalLabel="Nominal",
                    charging=True,
                    usbDiagnosticOnly=True,
                    displayAPL=0.3,
                    frameRate=60.0,
                    brightnessPct=56.0,
                )
            ],
            "powerSummary": dict(samples=1, usbDiagnosticOnly=True, chargingObserved=True, lastThermalLabel="Nominal"),
            "thermal": [dict(ms=1500.0, prevLevel=0, prevLabel="Nominal", level=10, label="Fair", source="kdebug")],
            "hitches": dict(
                refreshIntervalMs=16.667,
                refreshRateHz=60.0,
                vsyncCount=300,
                serverRenderCount=1,
                serverRenderP50Ms=4.0,
                serverRenderP95Ms=4.0,
                serverRenderMaxMs=4.0,
                hitchCount=1,
                totalHitchMs=35.0,
                hitchTimeRatioMsPerSec=7.0,
                severityCounts={"Low": 0, "Moderate": 0, "High": 1},
                events=[dict(ms=2000.0, durMs=35.0, frameDropCount=2.1, severity="High", kind="server-frame-stall", frameId=12)],
                renderSpans=[dict(ms=1000.0, durMs=4.0, cpu=1, tid=3)],
            ),
            "metalTrace": dict(
                totalEvents=12,
                spanCount=1,
                taoomCount=0,
                presentCount=60,
                metalfxCount=0,
                stages={"AGX Fragment Kick": dict(count=1, totalMs=6.0, p50Ms=6.0, p95Ms=6.0, maxMs=6.0)},
                spans=[dict(stage="AGX Fragment Kick", ms=1200.0, durMs=6.0, id=1, cpu=0, tid=4)],
            ),
            "gpuInfo": [dict(deviceName="A18", gpuConfig={"gpu_type": "G17A", "num_cores": 5}, supportedCounterProfiles=[13, 14])],
            "gpuCounters": dict(
                status="collected",
                samples=[dict(ms=1000.0, GRC_TIMESTAMP=1000, GRC_GPU_CYCLES=500000, gpuCyclesPerMs=500000.0)],
            ),
            "ktraceInfo": dict(format="ktrace-v3", chunkCount=5, clpcPowerRailsPresent=False),
        }

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            timeline.save(data, out)
            for fname in (
                "capture.json",
                "counters.csv",
                "power-metrics.csv",
                "thermal.csv",
                "hitches.csv",
                "metal-trace.csv",
                "gpu-counters.csv",
                "perfetto.json",
                "cpu.speedscope.json",
                "cpu.folded",
                "time-profile.xml",
                "report.html",
            ):
                self.assertTrue((out / fname).is_file(), f"missing {fname}")

            # PMI weight in Speedscope and WPA XML
            speed = json.loads((out / "cpu.speedscope.json").read_text("utf8"))
            self.assertEqual(speed["profiles"][0]["unit"], "none")
            self.assertEqual(speed["profiles"][0]["weights"], [1_000_000, 1_000_000])

            xml_root = ElementTree.parse(out / "time-profile.xml")
            self.assertEqual(xml_root.findtext("node/row/weight"), "1000000")

            # Perfetto contains all new categories
            trace = json.loads((out / "perfetto.json").read_text("utf8"))["traceEvents"]
            cats = {e.get("cat") for e in trace}
            self.assertTrue({"power", "thermal", "hitch", "CA Render", "Metal/AGX", "gpu-counters"} <= cats)

            # HTML contains new telemetry panels
            html_text = (out / "report.html").read_text("utf8")
            self.assertIn("powerPanel", html_text)
            self.assertIn("hitchPanel", html_text)
            self.assertIn("metalPanel", html_text)
            self.assertIn("gpuPanel", html_text)

            # Offline export replay works cleanly on enriched capture.json
            reout = Path(tmp) / "reexport"
            self.assertEqual(instruments_main(["export", str(out / "capture.json"), "--out", str(reout)]), 0)
            self.assertTrue((reout / "power-metrics.csv").is_file())
            self.assertTrue((reout / "metal-trace.csv").is_file())

    def test_cli_flags_and_probe_subcommand(self):
        cli = parser()
        a = cli.parse_args(["record", "--config", "c.json", "--all-telemetry", "--cpu-pmi"])
        self.assertTrue(a.all_telemetry)
        self.assertEqual(a.cpu_pmi, 1_000_000)
        self.assertEqual(a.pmc_event, "CORE_ACTIVE_CYCLE")

        p = cli.parse_args(["probe", "--udid", "00008140-TEST", "--wireless", "--remote-address", "[fe80::1]:54321"])
        self.assertEqual(p.command, "probe")
        self.assertEqual(p.udid, "00008140-TEST")
        self.assertTrue(p.wireless)
        self.assertEqual(p.remote_address, "[fe80::1]:54321")

    def test_zero_config_cli_validation_and_discovery_commands(self):
        cli = parser()

        # System mode auto-sets counters_only and expands device-wide telemetry only
        sys_args = cli.parse_args(["record", "--system", "--all-telemetry", "--seconds", "5"])
        _validate_args(cli, sys_args)
        self.assertTrue(sys_args.counters_only)
        self.assertTrue(sys_args.power_profiler)
        self.assertTrue(sys_args.metal_trace)
        self.assertTrue(sys_args.gpu_counters)
        self.assertFalse(sys_args.gauges)
        self.assertFalse(sys_args.schedule)

        # --all-processes alias behaves identically
        alias_args = cli.parse_args(["record", "--all-processes", "--power-profiler"])
        _validate_args(cli, alias_args)
        self.assertTrue(alias_args.system)
        self.assertTrue(alias_args.counters_only)

        # Bundle / PID modes auto-set counters_only when --binary/--dsym are absent
        bid_args = cli.parse_args(["record", "--bundle-id", "com.example.game", "--all-telemetry"])
        _validate_args(cli, bid_args)
        self.assertTrue(bid_args.counters_only)
        self.assertTrue(bid_args.gauges)
        self.assertTrue(bid_args.schedule)

        pid_args = cli.parse_args(["record", "--pid", "321", "--thermal"])
        _validate_args(cli, pid_args)
        self.assertTrue(pid_args.counters_only)
        self.assertEqual(pid_args.pid, 321)

        # Discovery commands parse cleanly
        apps_args = cli.parse_args(["apps", "--all", "--json", "--wireless"])
        self.assertEqual(apps_args.command, "apps")
        self.assertTrue(apps_args.include_system)
        self.assertTrue(apps_args.as_json)

        procs_args = cli.parse_args(["processes", "--apps-only", "--json"])
        self.assertEqual(procs_args.command, "processes")
        self.assertTrue(procs_args.apps_only)

        # Invalid combinations fail validation cleanly
        for bad_argv in (
            ["record", "--seconds", "5"],  # no target selector
            ["record", "--system", "--pid", "10"],  # mutually exclusive
            ["record", "--config", "c.json", "--bundle-id", "com.a.b"],
            ["record", "--pid", "0"],
            ["record", "--pid", "10", "--launch"],
            ["record", "--system", "--launch"],
            ["record", "--system", "--schedule"],
            ["record", "--system", "--cpu-pmi"],
            ["record", "--bundle-id", "com.a.b", "--cpu-pmi"],  # no binary/dsym
            ["record", "--bundle-id", "com.a.b", "--wireless", "--metal-hud"],
            ["metal", "list", "--bundle-id", "com.a.b", "--wireless"],
            ["probe", "--remote-address", "not-a-valid-addr"],
        ):
            parsed = cli.parse_args(bad_argv)
            with self.assertRaises(SystemExit, msg=f"expected error for {bad_argv}"):
                _validate_args(cli, parsed)

    def test_remote_address_and_rsd_metadata_helpers(self):
        self.assertIsNone(target.parse_remote_address(None))
        self.assertEqual(target.parse_remote_address("192.168.1.50:49152"), ("192.168.1.50", 49152))
        self.assertEqual(target.parse_remote_address("[fe80::1234]:62078"), ("fe80::1234", 62078))
        for bad in ("192.168.1.50", "host:0", "host:70000", "host:abc", "a/b:1234", "[::1]"):
            with self.assertRaises(ValueError):
                target.parse_remote_address(bad)

        fake_rsd = SimpleNamespace(
            product_version="26.0.1",
            peer_info={
                "Properties": {
                    "OSVersion": "26.0.1",
                    "BuildVersion": "23A355",
                    "ProductType": "iPhone17,4",
                    "UniqueDeviceID": "00008140-TEST",
                    "DeviceName": "TestPhone",
                }
            },
        )
        meta = target.rsd_device_meta(fake_rsd)
        self.assertEqual(meta["ios"], "26.0.1")
        self.assertEqual(meta["osbuild"], "23A355")
        self.assertEqual(meta["productType"], "iPhone17,4")

        old_rsd = SimpleNamespace(product_version="16.7", peer_info={"Properties": {"OSVersion": "16.7"}})
        with self.assertRaises(ValueError):
            target.rsd_device_meta(old_rsd)

        # Unambiguous /private/var -> /var bundle matching even when multiple apps share executable name
        path_map = {
            target._norm_ios_path("/private/var/containers/Bundle/Application/AAA/Client.app"): "com.a.client",
            target._norm_ios_path("/private/var/containers/Bundle/Application/BBB/Client.app"): "com.b.client",
        }
        exe_map = {"Client": {"com.a.client", "com.b.client"}, "UniqueApp": {"com.unique.app"}}
        self.assertEqual(
            target.match_process_bundle_id(
                "Client", "/var/containers/Bundle/Application/BBB/Client.app/Client", path_map, exe_map
            ),
            "com.b.client",
        )
        # Ambiguous executable without matching path must return "" rather than guessing
        self.assertEqual(target.match_process_bundle_id("Client", "", path_map, exe_map), "")
        self.assertEqual(target.match_process_bundle_id("UniqueApp", "", path_map, exe_map), "com.unique.app")

    def test_system_mode_export_no_duplicate_pid0_and_report_labels(self):
        data = {
            "app": "iPhone17,4 (System)",
            "ios": "26.0.1",
            "osbuild": "23A355",
            "scope": "system",
            "transport": "wireless-rsd",
            "samplingMode": "system",
            "pid": 0,
            "duration": 5,
            "interval": None,
            "recorded": "2026-12-31T15:30:00+08:00",
            "cpu": [],
            "graphics": [dict(ms=1000.0, fps=60.0, gpu=25.0, tiler=10.0, renderer=20.0)],
            "powerMetrics": [
                dict(
                    ms=1000.0,
                    systemPowerPctPerHr=14.5,
                    thermalState=0,
                    thermalLabel="Nominal",
                    charging=False,
                    usbDiagnosticOnly=False,
                    displayAPL=0.35,
                    frameRate=60.0,
                    brightnessPct=50.0,
                )
            ],
            "powerSummary": dict(samples=1, usbDiagnosticOnly=False, chargingObserved=False, lastThermalLabel="Nominal"),
            "frames": [],
            "samples": [],
            "symbols": {"unique": 0, "resolved": 0, "otherResolved": 0, "lines": 0, "clientSamples": 0},
            "warnings": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "sys"
            timeline.save(data, out)
            trace = json.loads((out / "perfetto.json").read_text("utf8"))["traceEvents"]
            proc_names = [e for e in trace if e.get("ph") == "M" and e.get("name") == "process_name"]
            self.assertEqual(len(proc_names), 1)
            self.assertEqual(proc_names[0]["pid"], 0)
            html_text = (out / "report.html").read_text("utf8")
            self.assertIn("整机模式", html_text)
            self.assertIn("无线 RSD", html_text)
            self.assertFalse((out / "cpu.folded").exists())


# Real captured 4096-byte A18 (G17A B0, Profile 13) APS USC ring-buffer chunk (zlib + base64).
_LIVE_A18_APS_CHUNK_B64 = (
    "eNoLnGrKcOWsqX0B44IOr3zmBQXrfjZyM7iG9GsyTC0+yx/DoKF1Wrrh0s5n7HoMIoEbxRivnIMo1qrg"
    "WlABVfwkkeEqVPFf84ZPUMW2PxivnAcr/sDEAANxjDDWAWYG7OCAJDbRHzhUM6zotGPEIZW1CJcdKMCc"
    "gTTwQIxEDXsYSdRwQBbJ48RqfiBOpEKHELEeBtYScIQtSrrIsmJBdt0DJgfBUAEtB87Yz8ziDF1dZ8QW"
    "tEFjt+oIgytY8QluuBEVrHAmPy5r0rE6EmeMOPxiwSU1gY8Yb90hMZAboknU8IGNRA0M5UgeZyfWWfHE"
    "ms7PMApGwSgYBaNgFIyCUTAKRsEoGAXEAwBJxk+2"
)


class ApsConfigAndPidContinuity(unittest.IsolatedAsyncioTestCase):
    def test_aps_profile_resolution_dpbrman_and_auto_config(self):
        # Verify DTXService primitive type hints resolve at runtime (guards against
        # `from __future__ import annotations` + local PInt64/PInt32 import NameError).
        import typing
        from pymobiledevice3.dtx import PInt32, PInt64

        svc_cls = gpu_counters._make_gpu_service_cls(lambda _p: None)
        hints = typing.get_type_hints(svc_cls.configure_counters)
        self.assertIs(hints["accel_id"], PInt64)
        self.assertIs(hints["profile"], PInt64)
        self.assertIs(hints["interval_ns"], PInt64)
        self.assertIs(hints["window_limit_ns"], PInt64)
        self.assertIs(hints["tracing_pid"], PInt32)

        # G17A has gpu_var='A' (unmapped letter), resolved via num_cores=5 -> var=3
        self.assertEqual(
            aps_profiles.resolve_gpu_gen_var_rev(
                {"gpu_type": "G17A", "gpu_gen": 17, "gpu_var": "A", "gpu_rev": "B0", "num_cores": 5, "num_mgpus": 1}
            ),
            (17, 3, 3),
        )
        self.assertEqual(
            aps_profiles.resolve_gpu_gen_var_rev({"gpu_type": "G16P", "gpu_var": "P", "gpu_rev": "B0"}),
            (16, 3, 3),
        )
        self.assertEqual(
            aps_profiles.resolve_gpu_gen_var_rev({"gpu_gen": 17, "num_mgpus": 4, "gpu_rev": "A1"}),
            (17, 6, 2),
        )
        self.assertTrue(aps_profiles.supports_dpbrman_counter(17, 3, 3))
        self.assertFalse(aps_profiles.supports_dpbrman_counter(17, 4, 3))
        self.assertTrue(aps_profiles.supports_dpbrman_counter(16, 3, 3))
        self.assertFalse(aps_profiles.supports_dpbrman_counter(16, 3, 2))
        self.assertTrue(aps_profiles.supports_dpbrman_counter(15, 5, 3))
        self.assertFalse(aps_profiles.supports_dpbrman_counter(14, 5, 3))

        p13 = aps_profiles.build_auto_aps_counter_config(
            {"gpu_type": "G17A", "gpu_gen": 17, "gpu_var": "A", "gpu_rev": "B0", "num_cores": 5},
            profile=13,
        )
        self.assertIsNotNone(p13)
        self.assertEqual(p13["Profile"], 13)
        self.assertEqual(len(p13["RawCounterGRCs"]), 30)
        self.assertEqual([g["Name"] for g in p13["RawCounterGRCs"][:5]], list(aps_profiles.BASE_GRC_NAMES))

        p14_rt = aps_profiles.build_auto_aps_counter_config({"gpu_gen": 17, "num_cores": 5}, profile=14)
        p14_tl = aps_profiles.build_auto_aps_counter_config(
            {"gpu_gen": 17, "num_cores": 5}, profile=14, profile14_mode="tl"
        )
        self.assertEqual(len(p14_rt["RawCounterGRCs"]), 7)
        self.assertEqual(len(p14_tl["RawCounterGRCs"]), 6)

        # Unknown future chip returns None so caller falls back cleanly to aps_config_required.
        self.assertIsNone(aps_profiles.build_auto_aps_counter_config({"gpu_type": "G99Z", "gpu_gen": 99}, profile=13))

    def test_decode_live_a18_aps_usc_buffer_and_collector_exports(self):
        chunk = zlib.decompress(base64.b64decode(_LIVE_A18_APS_CHUNK_B64))
        self.assertEqual(len(chunk), 4096)

        decoded = aps_profiles.decode_aps_usc_buffer(
            chunk, gpu_gen=17, gpu_var=3, start_ticks=0, ms_per_tick=125.0 / 3.0 / 1e6, ring_buffer=0
        )
        self.assertTrue(decoded["supported"])
        self.assertEqual(decoded["variant"], "g16_g17a")
        self.assertEqual(decoded["decodeErrors"], 0)
        self.assertEqual(decoded["chunks"], 1)
        self.assertEqual(decoded["timestampCount"], 14)
        self.assertEqual(sum(decoded["counterGroupPackets"].values()), 26)
        self.assertEqual(len(decoded["counterGroupPackets"]), 9)
        self.assertGreater(len(decoded["timeline"]), 0)
        avg_mhz = sum(p["gpuFreqMHz"] for p in decoded["timeline"]) / len(decoded["timeline"])
        self.assertAlmostEqual(avg_mhz, 338.0, delta=1.0)

        # G18 and G19 are supported; unknown future generation G25 reports supported=False without fake errors.
        self.assertIsNotNone(aps_profiles.aps_decoder_spec(18, 3))
        self.assertIsNotNone(aps_profiles.aps_decoder_spec(19, 3))
        g25_res = aps_profiles.decode_aps_usc_buffer(chunk, gpu_gen=25, gpu_var=3)
        self.assertFalse(g25_res["supported"])
        self.assertEqual(g25_res["decodeErrors"], 0)
        self.assertGreater(len(decoded["rawCounterSums"]), 0)

        # Sleep-offset alignment: hardware APS `mach_continuous_time` leading `mach_absolute_time` by 500 s.
        first_sys_tick = decoded["timeline"][0]["sysTicks"] - 256
        sleep_ticks = int(500_000 / (125.0 / 3.0 / 1e6))
        aligned_start = first_sys_tick - sleep_ticks - int(500 / (125.0 / 3.0 / 1e6))
        wire_ts_abs = first_sys_tick - sleep_ticks
        collector_sleep = gpu_counters.GPUCounterCollector(
            start_ticks=aligned_start, ms_per_tick=125.0 / 3.0 / 1e6, gpu_gen=17, gpu_var=3
        )
        collector_sleep.handle_notification([9, wire_ts_abs, 4294968112, 2, len(chunk), chunk, 0, 1])
        self.assertGreater(collector_sleep.aps_summary()["clockOffsetTicks"], 0)
        self.assertAlmostEqual(collector_sleep.aps_timeline[-1]["ms"], 500.0, delta=1.0)

        # Full collector flow with msgType=2/8/9 (APS + RDE) and timeline/CSV/HTML export.
        collector = gpu_counters.GPUCounterCollector(start_ticks=first_sys_tick, ms_per_tick=125.0 / 3.0 / 1e6)
        collector.handle_notification([2, first_sys_tick])
        collector.handle_notification(
            [
                8,
                first_sys_tick,
                4294968112,
                13,
                [
                    {
                        "AcceleratorID": 4294968112,
                        "CountPeriod": 32768,
                        "PulsePeriod": 2048,
                        "SystemTimePeriod": 256,
                        "GPUConfigurationVariables": {
                            "gpu_type": "G17A",
                            "gpu_gen": 17,
                            "gpu_var": "A",
                            "gpu_rev": "B0",
                            "num_cores": 5,
                            "num_mgpus": 1,
                        },
                        "RDERawCounters": [["GRC_TIMESTAMP", "GRC_GPU_CYCLES", "GRC_ENCODER_ID"]],
                    }
                ],
            ]
        )
        collector.handle_notification([9, first_sys_tick, 4294968112, 2, len(chunk), chunk, 0, 1])
        rde_blob = struct.pack("<6Q", first_sys_tick + 1000, 50_000, 1, first_sys_tick + 2000, 60_000, 2)
        collector.handle_notification([9, first_sys_tick, 4294968112, 3, len(rde_blob), rde_blob, 0, 0])

        aps_sum = collector.aps_summary()
        self.assertIsNotNone(aps_sum)
        self.assertEqual(aps_sum["decodeErrors"], 0)
        self.assertEqual(aps_sum["totalCounterPackets"], 26)
        self.assertEqual(aps_sum["countPeriod"], 32768)
        self.assertEqual(aps_sum["rdeCounterCount"], 3)
        self.assertAlmostEqual(aps_sum["gpuFreqMHz"]["avg"], 338.0, delta=1.0)
        self.assertEqual(len(collector.samples), 2)

        data = {
            "app": "iPhone17,4 (System)",
            "ios": "26.0.1",
            "scope": "system",
            "transport": "usb-rsd",
            "pid": 0,
            "duration": 5,
            "recorded": "2026-12-31T12:00:00+08:00",
            "cpu": [],
            "graphics": [{"ms": 1000.0, "gpu": 1.0, "fps": 60.0, "tiler": 0.0, "renderer": 1.0}],
            "gpuInfo": [{"deviceName": "A18", "gpuConfig": {"gpu_type": "G17A", "num_cores": 5}}],
            "gpuCounters": {
                "status": "collected",
                "profile": 13,
                "apsConfigured": True,
                "apsConfigSource": "auto",
                "samples": collector.samples,
                "apsSummary": aps_sum,
                "apsTimeline": collector.aps_timeline,
                "errors": [],
            },
            "frames": [],
            "samples": [],
            "symbols": {"unique": 0, "resolved": 0, "otherResolved": 0, "lines": 0, "clientSamples": 0},
            "warnings": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "aps-out"
            timeline.save(data, out)
            self.assertTrue((out / "gpu-aps-timeline.csv").is_file())
            self.assertTrue((out / "gpu-counters.csv").is_file())
            trace = json.loads((out / "perfetto.json").read_text("utf8"))["traceEvents"]
            freq_events = [e for e in trace if e.get("cat") == "gpu-aps" and e.get("name") == "GPU Core Frequency (MHz)"]
            self.assertGreater(len(freq_events), 0)
            html_text = (out / "report.html").read_text("utf8")
            self.assertIn("gpuApsWrap", html_text)
            self.assertIn("g16_g17a", html_text)

    async def test_auto_aps_config_and_unknown_chip_fallback(self):
        chunk = zlib.decompress(base64.b64decode(_LIVE_A18_APS_CHUNK_B64))
        notify_cb = None

        def fake_svc_factory(on_notify):
            nonlocal notify_cb
            notify_cb = on_notify
            return object

        fake_gpu = AsyncMock()
        fake_gpu._channel = 9
        fake_gpu.request_device_gpu_info.return_value = [
            {
                "device-name": "A18",
                "accelerator-id": 4294968112,
                "supported-counter-profiles": [13, 14],
                "counter-profile-configs": [
                    {
                        "GPUConfigurationVariables": {
                            "gpu_type": "G17A",
                            "gpu_gen": 17,
                            "gpu_var": "A",
                            "gpu_rev": "B0",
                            "num_cores": 5,
                            "num_mgpus": 1,
                        }
                    }
                ],
            }
        ]
        fake_gpu.flush_remaining_data.return_value = [
            [9, 1000, 4294968112, 2, len(chunk), chunk, 0, 1],
        ]
        fake_dvt = SimpleNamespace(
            dtx=SimpleNamespace(open_channel=AsyncMock(return_value=fake_gpu), cancel_channel=AsyncMock())
        )
        data: dict = {"duration": 0.05, "warnings": []}
        with patch.object(gpu_counters, "_make_gpu_service_cls", side_effect=fake_svc_factory):
            await gpu_counters.collect(fake_dvt, data, 0, 125.0 / 3.0 / 1e6, tracing_pid=-1)

        fake_gpu.set_aps_counter_config.assert_awaited_once()
        sent_cfg = fake_gpu.set_aps_counter_config.await_args.args[0]
        self.assertEqual(sent_cfg["Profile"], 13)
        self.assertEqual(len(sent_cfg["RawCounterGRCs"]), 30)
        fake_gpu.configure_counters.assert_awaited_once_with(4294968112, 13, 50_000, 0, -1)
        self.assertEqual(data["gpuCounters"]["status"], "collected")
        self.assertEqual(data["gpuCounters"]["apsConfigSource"], "auto")
        self.assertTrue(data["gpuCounters"]["apsConfigured"])
        self.assertEqual(data["gpuCounters"]["apsSummary"]["decodeErrors"], 0)
        self.assertEqual(data["gpuCounters"]["apsSummary"]["totalCounterPackets"], 26)

        # Unknown future chip (G99Z) falls back cleanly to aps_config_required without calling setAPSCounterConfig:
        fake_gpu2 = AsyncMock()
        fake_gpu2._channel = 10
        fake_gpu2.request_device_gpu_info.return_value = [
            {
                "device-name": "FutureGPU",
                "accelerator-id": 999,
                "supported-counter-profiles": [13, 14],
                "counter-profile-configs": [{"GPUConfigurationVariables": {"gpu_type": "G99Z", "gpu_gen": 99}}],
            }
        ]
        fake_dvt2 = SimpleNamespace(
            dtx=SimpleNamespace(open_channel=AsyncMock(return_value=fake_gpu2), cancel_channel=AsyncMock())
        )
        data2: dict = {"duration": 0.05, "warnings": []}
        with patch.object(gpu_counters, "_make_gpu_service_cls", return_value=object):
            await gpu_counters.collect(fake_dvt2, data2, 0, 1.0, tracing_pid=-1)
        fake_gpu2.set_aps_counter_config.assert_not_awaited()
        self.assertEqual(data2["gpuCounters"]["status"], "aps_config_required")

    async def test_aps_config_invokes_configure_aps_and_set_aps_counter_config(self):
        aps_cfg = {
            "APSConfig": {"Duration": 5, "RingBufferSizeInKB": 1024, "NumRingBuffers": 2},
            "CounterConfig": {"Profile": 14, "RawCounterGRCs": [{"Name": "GRC_GPU_CYCLES"}]},
        }
        runtime_cfg, counter_cfg = gpu_counters.split_aps_config(aps_cfg, 13)
        self.assertEqual(runtime_cfg["RingBufferSizeInKB"], 1024)
        self.assertEqual(counter_cfg["Profile"], 14)

        fake_gpu = AsyncMock()
        fake_gpu._channel = 7
        fake_gpu.request_device_gpu_info.return_value = [
            {
                "device-name": "A18",
                "accelerator-id": 4294968112,
                "supported-counter-profiles": [13, 14],
                "counter-profile-configs": [{"GPUConfigurationVariables": {"gpu_type": "G17A", "num_cores": 5}}],
            }
        ]
        fake_dvt = SimpleNamespace(
            dtx=SimpleNamespace(open_channel=AsyncMock(return_value=fake_gpu), cancel_channel=AsyncMock())
        )
        data: dict = {"duration": 0.05, "warnings": []}
        with patch.object(gpu_counters, "_make_gpu_service_cls", return_value=object):
            await gpu_counters.collect(fake_dvt, data, 0, 1.0, tracing_pid=-1, aps_config=aps_cfg)
        fake_gpu.configure_aps.assert_awaited_once_with(aps_cfg["APSConfig"])
        fake_gpu.set_aps_counter_config.assert_awaited_once_with(aps_cfg["CounterConfig"])
        fake_gpu.configure_counters.assert_awaited_once_with(4294968112, 14, 1_000_000, 10_000_000, -1)
        self.assertTrue(data["gpuCounters"]["apsConfigured"])

    async def test_verify_pid_unchanged_detects_exit_or_reuse(self):
        expected = {"pid": 555, "name": "Demo", "startDate": "2026-12-31T07:00:00+00:00"}
        with patch.object(
            target,
            "resolve_pid_info",
            new=AsyncMock(side_effect=[expected, {**expected, "startDate": "2026-12-31T07:05:00+00:00"}, ValueError("missing")]),
        ):
            await target.verify_pid_unchanged(object(), expected)
            with self.assertRaisesRegex(ValueError, "复用"):
                await target.verify_pid_unchanged(object(), expected)
            with self.assertRaisesRegex(ValueError, "退出"):
                await target.verify_pid_unchanged(object(), expected)

    def test_gpu_catalog_13_categories_derived_evaluation_and_g18_g19_bitstream(self):
        cat = gpu_catalog.load_catalog()
        self.assertEqual(len(cat["categories"]), 13)
        self.assertGreaterEqual(len(cat["derived"]), 370)

        # Evaluate real live A18 APS chunk raw counter bitfields + synthetic RDE cycle counters.
        chunk = zlib.decompress(base64.b64decode(_LIVE_A18_APS_CHUNK_B64))
        decoded = aps_profiles.decode_aps_usc_buffer(chunk, gpu_gen=17, gpu_var=3)
        raw_sums = dict(decoded["rawCounterSums"])
        # Verify real hardware bitfields unpacked from the live A18 chunk.
        self.assertGreater(len(raw_sums), 10)
        # Provide full set of hashes referenced by AF Bandwidth's verified AST.
        derived_spec = cat["derived"]
        self.assertIn("AF Bandwidth", derived_spec)
        af_entry = derived_spec["AF Bandwidth"]
        test_raw = dict(raw_sums)

        def collect_hashes(node):
            if isinstance(node, list) and node:
                if node[0] == "h" and len(node) == 2 and isinstance(node[1], int):
                    test_raw[cat["hashes"][node[1]]] = 1_000_000
                else:
                    for sub in node[1:]:
                        collect_hashes(sub)

        for ast_node in af_entry["asts"]:
            collect_hashes(ast_node)
        gpu_cfg = {
            "gpu_type": "G17A",
            "gpu_gen": 17,
            "gpu_var": "A",
            "gpu_rev": "B0",
            "num_cores": 5,
            "num_mgpus": 1,
            "num_l2_banks": 2,
        }
        ev = gpu_catalog.evaluate_gpu_derived_counters(
            test_raw,
            gpu_config=gpu_cfg,
            gpu_cycles=50_000_000.0,
            delta_seconds=1.0,
        )
        self.assertIn("AF Bandwidth", ev["counters"])
        self.assertGreater(ev["counters"]["AF Bandwidth"]["value"], 0.0)
        self.assertGreater(len(ev["byCategory"]), 0)

        # Zero-fabrication guard: empty raw_sums must NEVER emit counters (even clamp-guarded ones).
        empty_ev = gpu_catalog.evaluate_gpu_derived_counters(
            {}, gpu_config=gpu_cfg, gpu_cycles=1000.0, delta_seconds=1.0
        )
        self.assertEqual(empty_ev["derivedCount"], 0)
        self.assertEqual(empty_ev["counters"], {})

        # Synthesize a valid G18 and G19 APS chunk with tok=18 (6-bit tag 0x23 + 5-bit gid=0) and tok=10 (gid=0).
        def build_chunk_with_tok18_and_tok10(variant_name: str, is_g19: bool) -> bytes:
            t10_spec = gpu_catalog.get_tok_bitfield_spec(variant_name, "tok10")
            t18_spec = gpu_catalog.get_tok_bitfield_spec(variant_name, "tok18")
            self.assertIsNotNone(t10_spec)
            self.assertIsNotNone(t18_spec)
            bits = 0
            pos = 0

            def push(val: int, width: int) -> None:
                nonlocal bits, pos
                bits |= (val & ((1 << width) - 1)) << pos
                pos += width

            # tok=18: 6-bit tag 0x23 (b0=3, b1=0, b2=2), 5-bit gid=0, payload bits with value=17 on first field
            g18_gid = min(t18_spec["gids"].keys())
            g18_len, g18_fields = t18_spec["gids"][g18_gid]
            t18_start = pos
            push(0x23, 6)
            push(g18_gid, 5)
            # Zero-fill payload then poke value 17 at first term of first field
            t18_payload_bits = g18_len - 11
            push(0, t18_payload_bits)
            if g18_fields and g18_fields[0][1]:
                f_start, f_len = g18_fields[0][1][0]
                bits |= (17 & ((1 << f_len) - 1)) << (t18_start + f_start)

            # tok=10: 4-bit tag 0xE (b0=2, b1=3), 5-bit gid=min
            g10_gid = min(t10_spec["gids"].keys())
            g10_len, g10_fields = t10_spec["gids"][g10_gid]
            t10_start = pos
            push(0xE, 4)
            push(g10_gid, 5)
            push(0, g10_len - 9)
            if g10_fields and g10_fields[0][1]:
                f_start, f_len = g10_fields[0][1][0]
                bits |= (23 & ((1 << f_len) - 1)) << (t10_start + f_start)

            # tok=6 (b0=1, b1=3 -> 0xD): 12 bits on G18, 11 bits on G19 (-1 bit shift), followed by tok=1 (0x1, 4 bits)
            push(0xD, 4)
            push(1, (11 if is_g19 else 12) - 4)
            push(0x1, 4)

            raw_bytes = bits.to_bytes((pos + 7) // 8, "little")
            return raw_bytes.ljust(4096, b"\x00")

        g18_chunk = build_chunk_with_tok18_and_tok10("G18", is_g19=False)
        res18 = aps_profiles.decode_aps_usc_buffer(g18_chunk, gpu_gen=18, gpu_var=3)
        self.assertTrue(res18["supported"])
        self.assertEqual(res18["variant"], "g18")
        self.assertEqual(res18["decodeErrors"], 0)
        self.assertEqual(res18["tokenCounts"].get("18"), 1)
        self.assertEqual(res18["tokenCounts"].get("10"), 1)
        self.assertEqual(res18["tokenCounts"].get("6"), 1)
        self.assertEqual(res18["tokenCounts"].get("1"), 1)
        self.assertGreater(len(res18["rawCounterSums"]), 0)

        g19_chunk = build_chunk_with_tok18_and_tok10("G19", is_g19=True)
        res19 = aps_profiles.decode_aps_usc_buffer(g19_chunk, gpu_gen=19, gpu_var=3)
        self.assertTrue(res19["supported"])
        self.assertEqual(res19["variant"], "g19")
        self.assertEqual(res19["decodeErrors"], 0)
        self.assertEqual(res19["tokenCounts"].get("18"), 1)
        self.assertEqual(res19["tokenCounts"].get("10"), 1)
        self.assertEqual(res19["tokenCounts"].get("6"), 1)
        self.assertEqual(res19["tokenCounts"].get("1"), 1)

    def test_gpu_profile_modes_and_legacy_rde_device(self):
        self.assertEqual(gpu_counters.resolve_profile_request("auto", [13, 14]), (13, "rt", False))
        self.assertEqual(gpu_counters.resolve_profile_request("ray-tracing", [13, 14]), (14, "rt", False))
        self.assertEqual(gpu_counters.resolve_profile_request("shader-timeline", [13, 14]), (14, "tl", False))
        self.assertEqual(gpu_counters.resolve_profile_request("shader-profiler", [13, 14]), (13, "rt", True))
        self.assertEqual(gpu_counters.resolve_profile_request("legacy-rde", [0, 1, 13]), (0, "rt", False))
        # Legacy non-APS iPhone (only Profile 0) automatically uses Profile 0 without APS config!
        self.assertEqual(gpu_counters.resolve_profile_request("auto", [0, 1]), (0, "rt", False))

        # Display metadata supports BOTH pixel-width/pixel-height and legacy width/height.
        info = gpu_counters.summarize_gpu_info(
            [
                {
                    "device-name": "A14",
                    "accelerator-id": 123,
                    "supported-counter-profiles": [0],
                    "displays": [{"display-id": 1, "pixel-width": 1170, "pixel-height": 2532, "is-main-display": True}],
                    "counter-profile-configs": [{"GPUConfigurationVariables": {"gpu_type": "G13P", "num_cores": 4, "num_l2_banks": 2}}],
                }
            ]
        )
        self.assertEqual(info[0]["displays"][0]["width"], 1170)
        self.assertEqual(info[0]["displays"][0]["height"], 2532)
        self.assertEqual(info[0]["gpuConfig"]["num_l2_banks"], 2)
        self.assertTrue(info[0]["supportsLegacyRde"])
        self.assertFalse(info[0]["supportsAps"])

    def test_cpu_pmc_multi_soc_kpep_recount_and_tracker(self):
        # 1. Older 6-PMC SoC (t8101) vs modern 8-PMC SoC (t8140) vs unknown future SoC (t8160).
        kpep_6pmc = cpu_counters.parse_kpep_raw(
            {
                "name": "t8101",
                "system": {
                    "cpu": {
                        "architecture": "arm64",
                        "marketing_name": "A14",
                        "fixed_counters": 3,      # bitmask 0b11 -> 2 fixed
                        "config_counters": 252,   # bitmask 0b11111100 -> 6 config
                        "aliases": {"Cycles": "FIXED_CYCLES", "Instructions": "FIXED_INSTRUCTIONS"},
                        "events": {
                            "FIXED_CYCLES": {"number": 0x02, "fixed_counter": 0},
                            "FIXED_INSTRUCTIONS": {"number": 0x8C, "fixed_counter": 1},
                            "INST_BRANCH_MISPRED": {"number": 0xCB},
                            "L1D_CACHE_MISS_LD": {"number": 0xBF},
                        },
                    }
                },
            }
        )
        self.assertEqual(kpep_6pmc["fixedCount"], 2)
        self.assertEqual(kpep_6pmc["configCount"], 6)
        self.assertEqual(cpu_counters.resolve_event_name(kpep_6pmc, "Cycles"), "FIXED_CYCLES")
        self.assertEqual(cpu_counters.resolve_default_cycle_event(kpep_6pmc), "FIXED_CYCLES")
        defaults_6 = cpu_counters.resolve_default_pmc_events(kpep_6pmc)
        self.assertEqual(defaults_6[:2], ["FIXED_CYCLES", "FIXED_INSTRUCTIONS"])

        kpep_8pmc = cpu_counters.parse_kpep_raw(
            {
                "name": "t8140",
                "system": {
                    "cpu": {
                        "fixed_counters": 3,
                        "config_counters": 1020,  # bitmask -> 8 config
                        "aliases": {"Cycles": "FIXED_CYCLES"},
                        "events": {
                            "CORE_ACTIVE_CYCLE": {"number": 0x02},
                            "INST_ALL": {"number": 0x8C},
                            "MAP_DISPATCH_BUBBLE": {"number": 0xD6},
                            "BRANCH_MISPRED_NONSPEC": {"number": 0xCB},
                            "L1D_CACHE_MISS_LD": {"number": 0xBF},
                        },
                    }
                },
            }
        )
        self.assertEqual(kpep_8pmc["configCount"], 8)
        self.assertEqual(cpu_counters.resolve_default_cycle_event(kpep_8pmc), "CORE_ACTIVE_CYCLE")

        # 2. Device-advertised allAnalysisModes Recount AST evaluator with E/P cluster constants.
        modes_raw = [
            {
                "silicon": {"platform": "t8140", "marketingName": "A18", "cpmu": {"configurableCount": 8}},
                "eventDictionary": {
                    "namesToEvents": {
                        "cycles": {"name": "CORE_ACTIVE_CYCLE"},
                        "insts": {"name": "INST_ALL"},
                        "bubbles": {"name": "MAP_DISPATCH_BUBBLE"},
                    }
                },
                "specification": {
                    "name": "bottleneck",
                    "displayName": "Bottlenecks",
                    "initialModeName": "bottlenecks",
                    "modes": [
                        {
                            "name": "bottlenecks",
                            "displayName": "Top Bottlenecks",
                            "metrics": [
                                {"name": "ipc_expr", "displayName": "IPC", "aggregation": "mean"},
                                {"name": "bubble_pct", "displayName": "Dispatch Bubble %", "aggregation": "mean"},
                            ],
                        }
                    ],
                    "platforms": [
                        {
                            "platforms": ["t8140"],
                            "supportedModeNames": ["bottlenecks"],
                            "expressions": {
                                "ipc_expr": "insts / cycles",
                                "bubble_pct": "100.0 * bubbles / (cycles * MAP_BW)",
                            },
                            "constants": {
                                "MAP_BW": {"efficiency": 4.0, "performance": 8.0},
                            },
                        }
                    ],
                },
            }
        ]
        spec = cpu_counters.select_recount_mode(modes_raw, "bottlenecks", kpep=kpep_8pmc)
        self.assertIsNotNone(spec)
        self.assertTrue(spec["exactPlatformMatch"])
        self.assertEqual(
            set(spec["requiredEvents"]), {"CORE_ACTIVE_CYCLE", "INST_ALL", "MAP_DISPATCH_BUBBLE"}
        )

        # 3. PmcCounterTracker inline 8-slot PERF_KPC_Data decoding (bit-63 mask + 47-bit wrap + Recount eval).
        events = [
            "CORE_ACTIVE_CYCLE",
            "INST_ALL",
            "MAP_DISPATCH_BUBBLE",
            "BRANCH_MISPRED_NONSPEC",
            "L1D_CACHE_MISS_LD",
        ]
        tracker = cpu_counters.PmcCounterTracker(
            events,
            start_ticks=1000,
            ms_per_tick=1.0,
            duration=2.0,
            kpep=kpep_8pmc,
            recount_spec=spec,
        )
        # First sample establishes baseline on CPU 0 (with bit 63 set on counter 0, and near 47-bit wrap on counter 1)
        bit63 = 1 << 63
        near_wrap = (1 << 47) - 500
        tracker.event(1100, cpu_counters.PERF_KPC_DATA, 1, 0, 10, bit63 | 1_000_000, near_wrap, 200_000, 100)
        tracker.event(1100, cpu_counters.PERF_KPC_DATA, 2, 0, 10, 50, 0, 0, 0)
        # Second sample adds deltas: +1_000_000 cycles, +2_000_000 insts (wrapped!), +400_000 bubbles, +2000 br misp, +1000 l1d miss
        tracker.event(
            1300,
            cpu_counters.PERF_KPC_DATA,
            1,
            0,
            10,
            bit63 | 2_000_000,
            (near_wrap + 2_000_000) & ((1 << 47) - 1),
            600_000,
            2100,
        )
        tracker.event(1300, cpu_counters.PERF_KPC_DATA, 2, 0, 10, 1050, 0, 0, 0)

        out: dict = {}
        tracker.finish(out)
        cc = out["cpuCounters"]
        self.assertEqual(cc["status"], "collected")
        self.assertEqual(cc["totals"]["CORE_ACTIVE_CYCLE"], 1_000_000)
        self.assertEqual(cc["totals"]["INST_ALL"], 2_000_000)
        self.assertEqual(cc["totals"]["MAP_DISPATCH_BUBBLE"], 400_000)
        self.assertEqual(cc["totals"]["BRANCH_MISPRED_NONSPEC"], 2_000)
        self.assertEqual(cc["totals"]["L1D_CACHE_MISS_LD"], 1_000)
        self.assertAlmostEqual(cc["universalMetrics"]["ipc"], 2.0, places=3)
        self.assertAlmostEqual(cc["universalMetrics"]["cpi"], 0.5, places=3)
        self.assertAlmostEqual(cc["universalMetrics"]["branchMispredictMpki"], 1.0, places=3)
        self.assertAlmostEqual(cc["universalMetrics"]["l1dLoadMissMpki"], 0.5, places=3)
        # Recount evaluation with cluster constants: performance (MAP_BW=8 -> 5%), efficiency (MAP_BW=4 -> 10%)
        rc_metrics = {m["name"]: m for m in cc["recount"]["metrics"]}
        self.assertAlmostEqual(rc_metrics["ipc_expr"]["value"], 2.0, places=3)
        self.assertAlmostEqual(rc_metrics["bubble_pct"]["byCluster"]["performance"], 5.0, places=3)
        self.assertAlmostEqual(rc_metrics["bubble_pct"]["byCluster"]["efficiency"], 10.0, places=3)

        # Verify KdbufDemux inspects kpc_config bplist header without error.
        demux = kdebug_trace.KdbufDemux(stacks=False, pmc=tracker)
        hdr = plistlib.dumps({"kpc_config": [0x02, 0x8C, 0xD6, 0xCB, 0xBF], "kpc_classes": 0x2}, fmt=plistlib.FMT_BINARY)
        self.assertEqual(demux.select(hdr), b"")

    def test_promotion_hitches_hangs_syscalls_vm_faults_runtime_and_http_privacy(self):
        # 1. ProMotion 10-120 Hz variable refresh in HitchTracker.
        ht = kdebug_trace.HitchTracker(start_ticks=0, ms_per_tick=1.0, duration=5.0)
        # Start at 120 Hz (8.333 ms) then drop to 24 Hz (41.667 ms) then back to 120 Hz.
        ht.event(100, kdebug_trace.CA_VSYNC, 0, 0, 1, 0, 0, 8, 0)
        ht.event(108, kdebug_trace.CA_VSYNC, 0, 0, 1, 0, 0, 8, 0)
        ht.event(116, kdebug_trace.CA_VSYNC, 0, 0, 1, 0, 0, 8, 0)
        # A 20 ms hitch at 120 Hz (8 ms interval) = 2.5 frame drops -> High severity!
        ht.event(120, kdebug_trace.CA_SERVER_FRAME_STALL, 1, 0, 1, 10, 0, 0, 0)
        ht.event(140, kdebug_trace.CA_SERVER_FRAME_STALL, 2, 0, 1, 10, 0, 0, 0)
        # Drop display refresh to 10 Hz ProMotion idle (100 ms interval).
        ht.event(240, kdebug_trace.CA_VSYNC, 0, 0, 1, 0, 0, 100, 0)
        h_out: dict = {}
        ht.finish(h_out)
        self.assertTrue(h_out["hitches"]["variableRefresh"])
        self.assertAlmostEqual(h_out["hitches"]["minRefreshHz"], 10.0, delta=0.5)
        self.assertAlmostEqual(h_out["hitches"]["maxRefreshHz"], 125.0, delta=1.0)
        self.assertEqual(h_out["hitches"]["events"][0]["severity"], "High")

        # 2. HangTracker (Microhang 250ms / Hang 500ms / Severe Hang 2000ms) excluding idle sleep loops.
        hangs = kdebug_trace.HangTracker(start_ticks=0, ms_per_tick=1.0, duration=10.0)
        cfrl_outer_sleep = kdebug_trace.kdbg_code(0x21, 0x11, 0x01)
        cfrl_active_src0 = kdebug_trace.kdbg_code(0x21, 0x11, 0x08)
        # Outer CFRunLoopRun sleep (3000ms idle wait) MUST NOT be reported as a hang!
        hangs.event(10, cfrl_outer_sleep, 1, 0, 1, 0, 0, 0, 0)
        hangs.event(3010, cfrl_outer_sleep, 2, 0, 1, 0, 0, 0, 0)
        # Fast 50ms callback (not a hang)
        hangs.event(100, cfrl_active_src0, 1, 0, 1, 0, 0, 0, 0)
        hangs.event(150, cfrl_active_src0, 2, 0, 1, 0, 0, 0, 0)
        # 300ms Microhang
        hangs.event(200, cfrl_active_src0, 1, 0, 1, 0, 0, 0, 0)
        hangs.event(500, cfrl_active_src0, 2, 0, 1, 0, 0, 0, 0)
        # 700ms Hang
        hangs.event(600, cfrl_active_src0, 1, 0, 1, 0, 0, 0, 0)
        hangs.event(1300, cfrl_active_src0, 2, 0, 1, 0, 0, 0, 0)
        # 2500ms Severe Hang
        hangs.event(1500, cfrl_active_src0, 1, 0, 1, 0, 0, 0, 0)
        hangs.event(4000, cfrl_active_src0, 2, 0, 1, 0, 0, 0, 0)
        hang_out: dict = {}
        hangs.finish(hang_out)
        self.assertEqual(hang_out["hangs"]["runloopIterations"], 4)
        self.assertEqual(hang_out["hangs"]["microhangCount"], 1)
        self.assertEqual(hang_out["hangs"]["hangCount"], 1)
        self.assertEqual(hang_out["hangs"]["severeHangCount"], 1)
        self.assertEqual(hang_out["hangs"]["totalHangCount"], 3)

        # 3. SyscallTracker + VmFaultTracker + RuntimeTraceTracker.
        sc = kdebug_trace.SyscallTracker(start_ticks=0, ms_per_tick=1.0, duration=5.0)
        bsd_read = kdebug_trace.kdbg_code(0x04, 0x0C, 3)
        mach_msg = kdebug_trace.kdbg_code(0x01, 0x0C, 31)
        sc.event(10, bsd_read, 1, 0, 1, 0, 0, 0, 0)
        sc.event(12, bsd_read, 2, 0, 1, 0, 0, 0, 0)
        sc.event(20, mach_msg, 1, 0, 1, 0, 0, 0, 0)
        sc.event(25, mach_msg, 2, 0, 1, 0, 0, 0, 0)
        sc_out: dict = {}
        sc.finish(sc_out)
        self.assertEqual(sc_out["syscalls"]["bsdCount"], 1)
        self.assertEqual(sc_out["syscalls"]["machCount"], 1)

        vmf = kdebug_trace.VmFaultTracker(start_ticks=0, ms_per_tick=1.0, duration=5.0)
        cow = kdebug_trace.kdbg_code(0x01, 0x30, 0x02)
        vmf.event(10, cow, 1, 0, 1, 0, 0, 0, 0)
        vmf.event(11, cow, 2, 0, 1, 0, 0, 0, 0)
        vmf_out: dict = {}
        vmf.finish(vmf_out)
        self.assertEqual(vmf_out["vmFaults"]["totalCount"], 1)
        self.assertIn("CopyOnWrite", vmf_out["vmFaults"]["byFaultType"])

        rt = kdebug_trace.RuntimeTraceTracker(0, 1.0, 5.0, enable_ane=True, enable_gcd=True, enable_dyld=True)
        rt.event(10, kdebug_trace.kdbg_code(0x06, 0x1B, 1), 1, 0, 1, 0, 0, 0, 0)
        rt.event(14, kdebug_trace.kdbg_code(0x06, 0x1B, 1), 2, 0, 1, 0, 0, 0, 0)
        rt_out: dict = {}
        rt.finish(rt_out)
        self.assertEqual(rt_out["runtimeTrace"]["domains"]["ane"]["spanCount"], 1)

        # 4. HTTP Tracing privacy check: URLs/Headers MUST be stripped, numeric metrics retained.
        cfg = power.build_activity_config(http_trace=True)
        self.assertTrue(cfg["enableHTTPArchiveLogging"])
        self.assertIn("com.apple.CFNetwork.Instruments", cfg["logSubsystemsCategoryPairsToEnableV2"])
        collector = power.SignpostCollector(duration=5.0, enable_power=False, enable_http=True)
        collector.add_row(
            SimpleNamespace(
                _table_name="os-signpost",
                subsystem="com.apple.CFNetwork.Instruments",
                category="HTTP Transactions",
                name="Transaction",
                event_type="End",
                process=42,
                format_string="url=%{public, name=url}s status=%{public, name=statusCode}d bytes=%{public, name=rxBytes}llu",
                decoded_args=[
                    {"value": "https://secret.example.com/private?token=abc"},
                    {"value": 200},
                    {"value": 4096},
                ],
            ),
            fallback_ms=100.0,
        )
        http_out: dict = {}
        collector.finish(http_out)
        self.assertEqual(len(http_out["httpTransactions"]), 1)
        row = http_out["httpTransactions"][0]
        self.assertEqual(row["metrics"], {"statusCode": 200, "rxBytes": 4096})
        self.assertNotIn("secret.example.com", json.dumps(http_out))

    def test_templates_counters_cli_and_new_csv_perfetto_exports(self):
        cli = parser()
        # Every template parses cleanly in both --system and --bundle-id modes.
        for tpl in INSTRUMENTS_TEMPLATES:
            sys_args = cli.parse_args(["record", "--system", "--template", tpl])
            _validate_args(cli, sys_args)
            self.assertFalse(sys_args.gauges)
            self.assertFalse(sys_args.schedule)

            app_args = cli.parse_args(["record", "--bundle-id", "com.example.app", "--template", tpl])
            _validate_args(cli, app_args)

        # --cpu-counters and --pmc-events work in --system mode without --binary/--dsym!
        pmc_args = cli.parse_args(
            ["record", "--system", "--pmc-events", "CORE_ACTIVE_CYCLE,INST_ALL", "--cpu-counter-mode", "bottlenecks"]
        )
        _validate_args(cli, pmc_args)
        self.assertTrue(pmc_args.cpu_counters)

        # --gpu-profile implies --gpu-counters.
        gp_args = cli.parse_args(["record", "--system", "--gpu-profile", "ray-tracing"])
        _validate_args(cli, gp_args)
        self.assertTrue(gp_args.gpu_counters)

        # Offline `xcross instruments counters --category templates --json` works without a device!
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = instruments_main(["counters", "--category", "templates", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(len(parsed["templates"]), len(INSTRUMENTS_TEMPLATES))

        # Full CSV / Perfetto / HTML export with new sections.
        data = {
            "app": "iPhone (System)",
            "ios": "26.0.1",
            "scope": "system",
            "transport": "usb-rsd",
            "pid": 0,
            "duration": 5,
            "recorded": "2026-12-31T12:00:00+08:00",
            "cpu": [],
            "graphics": [{"ms": 1000.0, "gpu": 5.0, "fps": 120.0, "tiler": 1.0, "renderer": 4.0}],
            "gpuCounters": {
                "status": "collected",
                "profile": 13,
                "profileMode": "one-pass",
                "samples": [],
                "derivedCounters": {
                    "derivedCount": 1,
                    "byCategory": {
                        "Memory": [
                            {
                                "name": "AF Bandwidth",
                                "displayName": "AF Bandwidth",
                                "category": "Memory",
                                "value": 1.25,
                                "unit": "GB/s",
                                "source": "xcode_derived",
                            }
                        ]
                    },
                    "counters": {
                        "AF Bandwidth": {
                            "displayName": "AF Bandwidth",
                            "category": "Bandwidth",
                            "value": 1.25,
                            "unit": "GB/s",
                            "source": "xcode_derived",
                        }
                    },
                },
            },
            "cpuCounters": {
                "status": "collected",
                "events": ["CORE_ACTIVE_CYCLE", "INST_ALL"],
                "kpcEventsSeen": 20,
                "activeCpuCount": 4,
                "totals": {"CORE_ACTIVE_CYCLE": 1000000, "INST_ALL": 2000000},
                "universalMetrics": {"ipc": 2.0, "cpi": 0.5},
                "recount": {
                    "mode": "bottlenecks",
                    "platform": "t8140",
                    "metrics": [{"name": "ipc", "displayName": "IPC", "value": 2.0, "aggregation": "mean"}],
                },
                "timeseries": [{"ms": 100.0, "CORE_ACTIVE_CYCLE": 500000, "INST_ALL": 1000000}],
            },
            "hangs": {
                "runloopIterations": 5,
                "microhangCount": 1,
                "hangCount": 0,
                "severeHangCount": 0,
                "totalHangCount": 1,
                "totalHangMs": 300.0,
                "maxHangMs": 300.0,
                "events": [{"ms": 200.0, "durMs": 300.0, "severity": "Microhang", "tid": 1, "cpu": 0, "code": "0x1"}],
            },
            "syscalls": {
                "totalCount": 2,
                "bsdCount": 1,
                "machCount": 1,
                "totalMs": 3.0,
                "p50Ms": 1.0,
                "p95Ms": 2.0,
                "maxMs": 2.0,
                "topSyscalls": [{"kind": "bsd", "syscallNumber": 3, "count": 1, "totalMs": 1.0, "maxMs": 1.0}],
            },
            "vmFaults": {
                "totalCount": 1,
                "totalMs": 1.0,
                "p50Ms": 1.0,
                "p95Ms": 1.0,
                "maxMs": 1.0,
                "byFaultType": {"CopyOnWrite": {"count": 1, "totalMs": 1.0, "maxMs": 1.0}},
            },
            "httpTransactions": [{"ms": 100.0, "pid": 42, "category": "HTTP Transactions", "name": "Txn", "eventType": "End", "metrics": {"statusCode": 200}}],
            "frames": [],
            "samples": [],
            "symbols": {"unique": 0, "resolved": 0, "otherResolved": 0, "lines": 0, "clientSamples": 0},
            "warnings": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "full-out"
            timeline.save(data, out)
            for fname in (
                "gpu-derived-counters.csv",
                "cpu-counters.csv",
                "cpu-recount.csv",
                "hangs.csv",
                "syscalls.csv",
                "vm-faults.csv",
                "http-transactions.csv",
                "perfetto.json",
                "report.html",
            ):
                self.assertTrue((out / fname).is_file(), f"missing {fname}")
            trace = json.loads((out / "perfetto.json").read_text("utf8"))["traceEvents"]
            cats = {e.get("cat") for e in trace}
            self.assertTrue({"cpu-counters", "hang", "http"} <= cats)
            html_text = (out / "report.html").read_text("utf8")
            self.assertIn("gpuDerivedWrap", html_text)
            self.assertIn("cpuPmcPanel", html_text)
            self.assertIn("sysTracePanel", html_text)


if __name__ == "__main__":
    unittest.main()
