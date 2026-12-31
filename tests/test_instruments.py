"""Windows Instruments tests use in-memory counter batches and simulated device files."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import csv
import sys
from types import SimpleNamespace
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/xcross-deploy"))

from xcross_device.instruments import (
    heap,
    metal,
    metrics,
    parser,
    record as cap,
    target,
    timeline,
    vm,
    scheduling,
    wpa,
)


def opts(*flags):
    return parser().parse_args(["record", "--config", "example.json", *flags])


class Identity(unittest.IsolatedAsyncioTestCase):
    def test_ignore_arm64_link_register_not_thread_root(self):
        info = SimpleNamespace(pid=53, tid=19, runmode=[SimpleNamespace(name="KPERF_TI_RUNNING")])
        sample = SimpleNamespace(
            th_info=info,
            ktraces=[SimpleNamespace(tid=19)],
            cs_flags=[SimpleNamespace(name="CALLSTACK_VALID"), SimpleNamespace(name="CALLSTACK_64BIT")],
            cs_frames=[0x1000, 0x2000, 0x1234],
        )
        self.assertEqual(cap.user_pcs(sample, 53), [0x1000, 0x2000])
        self.assertFalse(cap.user_pcs(sample, 52))
        sample.cs_frames[-1] = 0
        self.assertEqual(cap.user_pcs(sample, 53), [0x1000, 0x2000])
        info.tid = 20
        self.assertFalse(cap.user_pcs(sample, 53))
        info.tid = 19
        info.runmode = []
        self.assertFalse(cap.user_pcs(sample, 53))
        sample.th_info = None
        self.assertFalse(cap.user_pcs(sample, 53))

    async def test_no_start_without_request(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.return_value = 0
        with self.assertRaises(ValueError):
            await target.running(pc, "sample", opts())
        pc.launch.assert_not_awaited()

    async def test_no_force_restart(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.return_value = 100
        pc.launch.return_value = 100
        self.assertEqual(await target.running(pc, "sample", opts("--foreground")), 100)
        pc.launch.assert_awaited_once_with(
            bundle_id="sample", arguments=[], kill_existing=False, start_suspended=False
        )
        pc.launch.return_value = 101
        with self.assertRaises(ValueError):
            await target.running(pc, "sample", opts("--foreground"))

    def test_pid_uuid_binding(self):
        shot = {"task_snapshots": {19: {"dyld_load_info": [{"imageUUID": "bbbb", "imageLoadAddress": 8192}]}}}
        self.assertEqual(cap.get_task(shot, 19, "BBBB")[1], 8192)
        for pid, uid in [(19, "ABCD"), (1, "BBBB")]:
            with self.assertRaises(ValueError):
                cap.get_task(shot, pid, uid)

    def test_memory_budget(self):
        with patch.object(cap, "TRACE_LIMIT", 4), self.assertRaises(ValueError):
            cap.StreamBuffer().put(b"12345")

    def test_scope(self):
        row = metrics.cpu_row(
            {"physFootprint": 5242880, "cpuUsage": 112.2, "memResidentSize": 1572864, "pid": 88}
        )
        self.assertEqual(row["footprint"], 5)
        self.assertEqual(row["cpu"], 112.2)
        self.assertEqual(row["resident"], 1.5)
        self.assertNotIn("pid", row)
        self.assertEqual(metrics.gpu_row({"CoreAnimationFramesPerSecond": 0})["fps"], 0)
        self.assertIsNone(metrics.gpu_row({})["gpu"])


class Export(unittest.TestCase):
    def test_wpa_leaf_first_unique_ids_and_nanosecond_units(self):
        data = {
            "app": "A & B",
            "pid": 11,
            "interval": 5,
            "frames": [
                dict(module="App", name="root", client=True),
                dict(module="lib", name="leaf<T>", client=False),
            ],
            "samples": [[10.125, 22, [0, 1]], [15.125, 22, [0, 1]]],
            "threadNames": {"22": "渲染线程"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            wpa.write(data, Path(tmp))
            root = ElementTree.parse(Path(tmp) / "time-profile.xml")
            rows = root.findall("node/row")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].findtext("sample-time"), "10125000")
            self.assertEqual(rows[0].findtext("weight"), "5000000")
            self.assertEqual(rows[0].findtext("thread/process/pid"), "11")
            self.assertTrue(rows[0].findall("thread")[0].attrib["fmt"].isascii())
            self.assertEqual([f.get("name") for f in rows[0].findall("backtrace/frame")], ["leaf<T>", "root"])
            ids = [x.get("id") for x in root.iter() if x.get("id")]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertTrue(all(x.get("ref") in ids for x in root.iter() if x.get("ref")))

    def test_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "result"
            data = {
                "samples": [[1.5, 200, [0, 1]], [2, 201, [1]], [6.5, 200, [0, 1]]],
                "frames": [
                    dict(name=name, file="", line=0, client=True, resolved=True, module="App")
                    for name in ("entry", "run;</script>")
                ],
                "pid": 12,
                "interval": 5,
                "threadNames": {"200": "game", "201": "render"},
                "app": "sample",
                "cpu": [dict(ms=10, cpu=101)],
                "graphics": [dict(ms=20, fps=30)],
            }
            timeline.save(data, dst)
            speed = json.loads((dst / "cpu.speedscope.json").read_text("utf8"))
            self.assertEqual([t["endValue"] for t in speed["profiles"]], [10, 5])
            events = json.loads((dst / "perfetto.json").read_text("utf8"))["traceEvents"]
            self.assertEqual(Counter(x["ph"] for x in events), Counter(M=4, C=2, i=3))
            self.assertEqual([x["ts"] for x in events if x["ph"] == "i"], [1500, 2000, 6500])
            self.assertEqual([x["pid"] for x in events if x["ph"] == "C"], [12, 0])
            self.assertNotIn("run;</script>", (dst / "report.html").read_text("utf8"))
            self.assertEqual(
                sum(
                    int(line.rsplit(" ", 1)[1])
                    for line in (dst / "cpu.folded").read_text("utf8").splitlines()
                ),
                3,
            )
            with self.assertRaises(FileExistsError):
                timeline.save(data, dst)

    def test_counter_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "counters"
            data = cap.prepare({"pid": 1, "app": "client", "cpu": [], "graphics": []}, [], {})
            timeline.save(data, dst)
            self.assertFalse((dst / "cpu.folded").exists())
            self.assertTrue((dst / "perfetto.json").exists())


class ThreadSchedule(unittest.TestCase):
    def test_interleaved_cores_and_unrelated_threads(self):
        s = scheduling.Schedule([17, 18], 1000, 0.5, 1)
        s.event(999, scheduling.MACH_SCHED, 0, 40, 0, 17)
        s.event(1020, scheduling.MACH_MKRUNNABLE, 3, 33, 17, 0)
        s.event(1050, scheduling.MACH_SCHED, 2, 35, 0, 17)
        s.event(1054, scheduling.MACH_SCHED, 3, 41, 0, 18)
        s.event(1064, scheduling.MACH_STKHANDOFF, 3, 18, 0, 50)
        s.event(1080, scheduling.MACH_SCHED, 2, 17, 0, 47)
        s.event(1100, scheduling.MACH_SCHED, 1, 36, 0, 17)
        dst: dict = {"warnings": []}
        s.finish(dst)
        self.assertEqual(dst["schedule"], [(25, 15, 17, 2, 15), (27, 5, 18, 3, None)])
        dst.update(pid=42, app="test", samples=[], frames=[])
        events = [e for e in timeline.trace_events(dst)["traceEvents"] if e["ph"] == "X"]
        self.assertEqual(
            [(e["tid"], e["ts"], e["dur"]) for e in events], [(17, 10, 15), (17, 25, 15), (18, 27, 5)]
        )

    def test_no_spans_across_gaps_or_ambiguous_wakes(self):
        s = scheduling.Schedule([5], 0, 1, 1)
        for t, old, new in [(10, 4, 5), (20, 5, 4), (40, 4, 5), (50, 5, 4)]:
            if t == 20:
                s.event(17, scheduling.MACH_MKRUNNABLE, 4, 1, 5, 0)
            s.event(t, scheduling.MACH_SCHED, 0, old, 0, new)
        s.event(55, scheduling.MACH_SCHED, 0, 4, 0, 5)
        s.event(58, scheduling.TRACE_LOST_EVENTS, 0, 0, 0, 0)
        s.event(66, scheduling.MACH_SCHED, 0, 5, 0, 4)
        dst: dict = {"warnings": []}
        s.finish(dst)
        self.assertEqual(dst["schedule"], [(10, 10, 5, 0, None), (40, 10, 5, 0, None)])
        self.assertEqual(dst["scheduleQuality"]["excludedWakeups"], 1)
        self.assertEqual(dst["scheduleQuality"]["gaps"], 1)


class HeapDiagnostics(unittest.IsolatedAsyncioTestCase):
    def test_missing_leak_count_is_not_zero(self):
        for response in (None, {}, {"SerializedGraph": b"x"}, {"LeakedCount": -1}, {"LeakedCount": True}):
            with self.assertRaises(ValueError):
                heap.checked_count(response)
        self.assertEqual(heap.checked_count({"LeakedCount": 0}), 0)
        self.assertEqual(heap.checked_count({"SerializedGraph": b"discard", "LeakedCount": 2}), 2)

    async def test_existing_app_during_heap_setup_is_not_relaunched(self):
        service = AsyncMock()
        pc = AsyncMock()
        service.launch_environment.return_value = {"sample": "1"}
        pc.process_identifier_for_bundle_identifier.return_value = 3
        with self.assertRaises(ValueError):
            await heap.launch_for_allocations(pc, "demo", service)
        pc.launch.assert_not_awaited()
        service.attach.assert_not_awaited()

    async def test_heap_attaches_only_to_the_verified_pid(self):
        service = AsyncMock()
        service.launch_environment.return_value = {"sample": "1"}
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.side_effect = [0, 15, 0, 14]
        pc.launch.return_value = 14
        pc.is_debuggable.return_value = True
        with self.assertRaises(ValueError):
            await heap.launch_for_allocations(pc, "demo", service)
        service.attach.assert_not_awaited()
        self.assertEqual(await heap.launch_for_allocations(pc, "demo", service), 14)
        self.assertFalse(pc.launch.await_args.kwargs["kill_existing"])
        service.attach.assert_awaited_once_with(14)

    async def test_early_end_of_allocations_is_not_a_complete_result(self):
        async def ended():
            yield object()

        stats = SimpleNamespace(add=lambda event: None)
        with self.assertRaisesRegex(ValueError, "提前结束"):
            await heap.collect(ended(), stats, 10)


class FileService:
    def __init__(self, payload):
        self.payload = payload
        self.root = metal.directories("Demo")[0] + "/capture.gputrace"
        self.closed = 0
        self.bad = False

    async def stat(self, path):
        if path == self.root and self.payload is None:
            return {"st_ifmt": "S_IFLNK", "LinkTarget": "unexpected"}
        if isinstance(self.payload, dict) and path == self.root:
            return {"st_ifmt": "S_IFDIR"}
        return {"st_ifmt": "S_IFREG", "st_size": len(self.load(path)), "st_mtime": 17}

    def load(self, path):
        return self.payload[path.rsplit("/", 1)[1]] if isinstance(self.payload, dict) else self.payload

    async def listdir(self, path):
        return list(self.payload)

    async def fopen(self, path, mode):
        if mode != "r":
            raise AssertionError("not read-only")
        import io

        return io.BytesIO(self.load(path))

    async def fread(self, handle, amt):
        return handle.read(amt)

    async def fclose(self, handle):
        handle.close()
        self.closed += 1

    async def get_file_hash(self, path):
        return b"wrong" if self.bad else hashlib.sha1(self.load(path), usedforsecurity=False).digest()


class ReadCapture(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_flag_stops_before_launch(self):
        args = parser().parse_args(["metal", "capture", "--config", "example.json"])
        with (
            patch.object(metal, "target_config", return_value={"executable": "Demo"}),
            patch.object(metal, "device", new=AsyncMock(return_value=("test", "26", False))),
            patch.object(metal, "lockdown_context") as open_service,
        ):
            with self.assertRaisesRegex(ValueError, "MetalCaptureEnabled"):
                await metal.main(args)
            open_service.assert_not_called()

    async def test_capture_uses_single_argument_and_never_restarts(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.side_effect = [27, 0]
        pc.launch.return_value = 32
        with self.assertRaisesRegex(ValueError, "已在运行"):
            await metal.request_frame(pc, "app")
        pc.launch.assert_not_called()
        self.assertEqual(await metal.request_frame(pc, "app"), 32)
        pc.launch.assert_awaited_once_with(
            bundle_id="app",
            arguments=['-ExecCmds="r.CaptureMetal 1"'],
            kill_existing=False,
            start_suspended=False,
        )

    async def test_only_new_stable_capture_is_taken(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.return_value = 3
        before = ["old.gputrace"]
        after = before + ["new.gputrace"]
        series = [{"foo": (n, "now")} for n in (1, 2, 3, 3, 3)]
        with (
            patch.object(metal.asyncio, "sleep", new=AsyncMock()),
            patch.object(
                metal, "traces", new=AsyncMock(side_effect=[before, after, after, after, after, after])
            ),
            patch.object(metal, "inventory", new=AsyncMock(side_effect=series)) as sizes,
        ):
            self.assertEqual(
                await metal.captured_path(None, before, pc, "app", 3, ("Documents",)), "new.gputrace"
            )
            self.assertEqual(sizes.await_count, 5)

    async def test_multiple_captures_or_target_change_stop(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.side_effect = [3, 4]
        with (
            patch.object(metal.asyncio, "sleep", new=AsyncMock()),
            patch.object(metal, "traces", new=AsyncMock(return_value=["new.gputrace", "other.gputrace"])),
        ):
            with self.assertRaisesRegex(ValueError, "多份"):
                await metal.captured_path(None, [], pc, "app", 3, ("Documents",))
            with self.assertRaisesRegex(ValueError, "已变更"):
                await metal.captured_path(None, [], pc, "app", 3, ("Documents",))

    async def test_frames_file_or_package(self):
        for payload in (b"x" * (1024**2 + 1), {"Info.plist": b"ok", "data": b"abc"}):
            svc = FileService(payload)
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "dest"
                result = await metal.pull(svc, svc.root, out)
                dest = Path(result["path"])
                if isinstance(payload, dict):
                    self.assertEqual((dest / "data").read_bytes(), b"abc")
                else:
                    self.assertEqual(dest.read_bytes(), payload)
                self.assertEqual(svc.closed, result["files"])
                with self.assertRaises(FileExistsError):
                    await metal.pull(svc, svc.root, out)

    async def test_reject_links_invalid_names_and_collisions(self):
        for payload in (
            None,
            {"..": b""},
            {"a": b"a", "A": b"b"},
            {"aux.txt": b"c"},
            {"a:b": b"d"},
            {"../bad": b"f"},
        ):
            svc = FileService(payload)
            with self.assertRaises(ValueError):
                await metal.inventory(svc, svc.root)

    async def test_no_publish_on_bad_checksum(self):
        svc = FileService(b"bad")
        svc.bad = True
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "dest"
            with self.assertRaises(ValueError):
                await metal.pull(svc, svc.root, out)
            self.assertEqual(svc.closed, 1)
            self.assertFalse((out / "capture.gputrace").exists())


class Measurements(unittest.IsolatedAsyncioTestCase):
    async def test_hud_only_on_requested_cold_launch(self):
        pc = AsyncMock()
        pc.process_identifier_for_bundle_identifier.side_effect = [12, 12, 0, 14]
        self.assertEqual(await target.running(pc, "app", opts("--metal-hud", "--launch")), 12)
        pc.launch.assert_not_called()
        pc.launch.return_value = 14
        self.assertEqual(await target.running(pc, "app", opts("--metal-hud", "--launch")), 14)
        pc.launch.assert_awaited_once_with(
            bundle_id="app",
            arguments=[],
            kill_existing=False,
            start_suspended=False,
            environment={"MTL_HUD_ENABLED": "1", "MTL_HUD_LOG_ENABLED": "1"},
        )

    def test_rates_require_pairs_and_reject_resets(self):
        a = {"cpuTotalUser": 1000, "diskBytesRead": 10, "diskBytesWritten": 30, "intWakeups": 7}
        b = {"cpuTotalUser": 250001000, "diskBytesRead": 1034, "diskBytesWritten": 0, "intWakeups": 8}
        for t, prev in ((100, None), (100, (100, a)), (100, (300, a))):
            self.assertEqual(metrics.rates(metrics.RATES, t, b, prev), {})
        self.assertEqual(
            metrics.rates(metrics.RATES, 600, b, (100, a)), {"userCPU": 50, "readKiBs": 2, "wakeups": 2}
        )
        self.assertEqual(
            metrics.rates(metrics.NETWORK, 1200, {"net.rx.bytes": 1024}, (200, {"net.rx.bytes": 0})),
            {"rxKiBs": 1},
        )
        self.assertIsNone(metrics.number(float("nan")))
        self.assertIsNone(metrics.number(-1))

    def test_custom_gpu_capture_locations_are_sandbox_relative(self):
        self.assertEqual(metal.directories("App", "Documents/Captures"), ("Documents/Captures",))
        for path in ("/tmp", "Library/../tmp", "Documents//out", "Documents/COM1", "D:/outside", "private"):
            with self.assertRaises(ValueError):
                metal.directories("App", path)

    def test_process_scope(self):
        self.assertIsNone(metrics.for_pid({2: {"pid": 3}}, 2))
        self.assertIsNone(metrics.for_pid({3: {"pid": 3}}, 2))
        self.assertEqual(metrics.for_pid({"2": {"energy.cost": 15}}, 2), {"energy.cost": 15})
        with self.assertRaises(ValueError):
            metal.directories("../test")
        self.assertIn(
            "Documents/OtherProject/Saved/Profiling/MetalCapture", metal.directories("OtherProject")
        )

    def test_hud_no_log_content_no_duplicate_and_csv_units(self):
        batches = []
        raw = SimpleNamespace(pid=13, message="private prefix metal-HUD: 56,12.3,9,16.67,7.7,17.1,8")
        metrics.add_hud(batches, 12, raw, 1)
        self.assertEqual(batches, [])
        for t in (1, 2):
            metrics.add_hud(batches, 13, raw, t)
        for bad in ("0,0,0,1", "1,1,1,1,-1", "1,2,3,nan,4", "1,2,3,1e400,5", "1,1,1,2,1 message"):
            self.assertIsNone(metrics.hud_batch("metal-HUD: " + bad))
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["intervals"], [16.67, 17.1])
        self.assertNotIn("private", timeline.encode(batches))
        with tempfile.TemporaryDirectory() as tmp:
            timeline.write_csv({"hud": batches}, Path(tmp))
            rows = (Path(tmp) / "hud-frames.csv").read_text("utf-8-sig").splitlines()
            self.assertEqual(rows[2], "57,17.1,8.0,1,12.3,9.0")

    def test_counter_scopes_and_columns(self):
        data = {
            "pid": 23,
            "app": "demo",
            "samples": [],
            "frames": [],
            "cpu": [dict(ms=500, writeKiBs=2)],
            "graphics": [dict(ms=499, gpu=42)],
            "energy": [dict(ms=500, energy=0)],
            "network": [dict(ms=510, txKiBs=0.7)],
        }
        events = timeline.trace_events(data)["traceEvents"]
        self.assertEqual(
            [(x["pid"], x["args"]["value"]) for x in events if x["ph"] == "C"],
            [(0, 42), (23, 2), (23, 0), (23, 0.7)],
        )
        with tempfile.TemporaryDirectory() as tmp:
            timeline.write_csv(data, Path(tmp))
            with (Path(tmp) / "counters.csv").open(encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(rows[0]["scope"], "device")
            self.assertEqual(rows[1]["Disk write (KiB/s)"], "2")
            self.assertEqual(rows[-1]["Network send (KiB/s)"], "0.7")
            self.assertEqual(rows[-1]["App CPU (%)"], "")

    def test_vm_distinguishes_address_union_and_page_counts(self):
        def region(start, size, tag, submap=False):
            return SimpleNamespace(
                start=start,
                size=size,
                user_tag=tag,
                type=None,
                is_submap=submap,
                page_shift=12,
                pages_resident=1,
                pages_swapped_out=0,
                pages_dirtied=1,
                path="/private/example",
            )

        def summary(*rows):
            return vm.summarize(SimpleNamespace(regions=rows, total_size=88))

        snap = summary(
            region(5, 20, 35),
            region(5, 10, 0),
            region(6, 20, 10),
            region(26, 4096, 30),
            region(0, 32768, 1, True),
        )
        self.assertEqual(snap["overlapBytes"], 20)
        self.assertEqual(snap["mappedUnionBytes"], 4117)
        self.assertEqual(snap["deviceTotalBytes"], 88)
        self.assertEqual(snap["excludedPageRegions"], 3)
        self.assertEqual(snap["submaps"], 1)
        self.assertEqual(snap["groups"]["STACK [30]"]["dirtyBytes"], 4096)
        self.assertNotIn("dirtyBytes", snap["groups"]["VM [0]"])
        self.assertNotIn("private", json.dumps(snap))
        self.assertEqual(
            snap["mappedUnionBytes"],
            snap["overlapBytes"] + sum(g["mappedBytes"] for g in snap["groups"].values()),
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "vm"
            vm.save({"snapshots": [snap, summary(region(26, 4096, 30), region(9000, 4096, 0))]}, dest)
            with (dest / "vm.csv").open(encoding="utf-8-sig") as f:
                rows = {x["category"]: x for x in csv.DictReader(f)}
            self.assertEqual(rows["VM [0]"]["delta_dirtyBytes"], "")
            self.assertEqual(rows["STACK [30]"]["delta_dirtyBytes"], "0")
