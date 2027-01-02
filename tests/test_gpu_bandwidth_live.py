#!/usr/bin/env python3
"""Unit tests for XCodeCross Real-Time GPU Counters & Bandwidth Engine."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IDE_DIR = ROOT / "tools" / "xcross-ide"
if str(IDE_DIR) not in sys.path:
    sys.path.insert(0, str(IDE_DIR))

import gpu_bandwidth_live as gbl  # noqa: E402


class TestGpuBandwidthLive(unittest.TestCase):
    def test_build_point_mac_aps_profile13(self) -> None:
        flat = {
            "GPU Bandwidth": 54.75,
            "GPU Read Bandwidth": 27.85,
            "GPU Write Bandwidth": 26.90,
            "Last Level Cache Bandwidth": 69.48,
            "Last Level Cache Utilization": 14.04,
            "Last Level Cache Limiter": 23.08,
            "L1 Read Bandwidth": 171.06,
            "L1 Write Bandwidth": 130.98,
            "Imageblock L1 Read Bandwidth": 26.88,
            "Imageblock L1 Write Bandwidth": 23.78,
            "Buffer L1 Read Bandwidth": 1.41,
            "Buffer L1 Write Bandwidth": 0.25,
            "Threadgroup Memory L1 Read Bandwidth": 4.2,
            "Threadgroup Memory L1 Write Bandwidth": 3.1,
            "Register L1 Read Bandwidth": 0.79,
            "Register L1 Write Bandwidth": 0.83,
            "Instruction Throughput Utilization": 5.20,
            "Instruction Throughput Limiter": 29.15,
            "ALU Utilization": 8.56,
            "F32 Utilization": 4.71,
            "F16 Utilization": 3.60,
            "Integer and Complex Utilization": 7.99,
            "Integer and Conditional Utilization": 4.82,
            "Control Flow Utilization": 0.71,
            "Total Occupancy": 64.91,
            "FS Occupancy": 44.10,
            "Kernel Occupancy": 20.71,
            "VS Occupancy": 0.10,
            "Total SIMD Groups Inflight": 62.31,
            "Fragment SIMD Groups Inflight": 42.34,
            "Compute SIMD Groups Inflight": 19.88,
            "Top Performance Limiter": 67.65,
            "Texture Write Limiter": 40.40,
            "Texture Read Cache Limiter": 35.85,
            "Buffer L1 Miss Rate": 12.34,
            "Fragment Shader Launch Limiter": 41.35,
        }
        agx = {
            "gpuName": "Apple M4",
            "Device Utilization %": 22,
            "Renderer Utilization %": 20,
            "Tiler Utilization %": 18,
            "In use system memory": 700 * 1024 * 1024,
            "Alloc system memory": 2048 * 1024 * 1024,
        }
        pt = gbl.build_point_from_hw_counters(
            flat,
            ts=1000.5,
            elapsed_sec=1.5,
            source="mac_apple_silicon_aps_hw",
            device_name="Apple M4",
            aps_profile=13,
            dt_s=0.1,
            agx_stats=agx,
            fps=60.0,
        )
        self.assertTrue(pt["hwMeasured"])
        self.assertAlmostEqual(pt["totalGBps"], 54.75, places=2)
        self.assertAlmostEqual(pt["readGBps"], 27.85, places=2)
        self.assertAlmostEqual(pt["writeGBps"], 26.90, places=2)
        self.assertAlmostEqual(pt["llcGBps"], 69.48, places=2)
        self.assertAlmostEqual(pt["l1ReadGBps"], 171.06, places=2)
        self.assertAlmostEqual(pt["tileReadGBps"], 26.88, places=2)
        self.assertAlmostEqual(pt["instThroughputUtil"], 5.20, places=2)
        self.assertAlmostEqual(pt["instThroughputLim"], 29.15, places=2)
        self.assertAlmostEqual(pt["aluUtil"], 8.56, places=2)
        self.assertAlmostEqual(pt["totalOccupancy"], 64.91, places=2)
        self.assertAlmostEqual(pt["simdTotal"], 62.31, places=2)
        self.assertAlmostEqual(pt["topLimiter"], 67.65, places=2)
        self.assertAlmostEqual(pt["bufferL1MissPct"], 12.34, places=2)
        self.assertIsNone(pt["totalAluInst"])
        self.assertEqual(pt["vramInUseMB"], 700.0)
        self.assertEqual(pt["fps"], 60.0)

        cats = gbl.categorize_hw_counters(flat)
        self.assertIn("System & LLC Bandwidth", cats)
        self.assertIn("Internal Memory & L1 (Tile / Buffer)", cats)
        self.assertIn("Instructions & ALU Pipelines", cats)
        self.assertIn("Occupancy & SIMD Execution", cats)
        self.assertIn("Texture, Cache & Limiters", cats)

    def test_build_point_usb_explicit_instructions_and_af(self) -> None:
        flat = {
            "BytesReadFromMainMemory": 2 * (1024 ** 3),
            "BytesWrittenToMainMemory": 1 * (1024 ** 3),
            "AF Read Bandwidth": 8.5,
            "AF Write Bandwidth": 6.2,
            "VS ALU Instructions": 1_200_000,
            "FS ALU Instructions": 9_500_000,
            "Kernel ALU Instructions": 300_000,
        }
        pt = gbl.build_point_from_hw_counters(
            flat,
            ts=2000.0,
            elapsed_sec=0.5,
            source="usb_ios_aps_hw",
            device_name="Apple A18 GPU",
            aps_profile=13,
            dt_s=0.5,
        )
        self.assertAlmostEqual(pt["readGBps"], 4.0, places=2)
        self.assertAlmostEqual(pt["writeGBps"], 2.0, places=2)
        self.assertAlmostEqual(pt["totalGBps"], 6.0, places=2)
        self.assertAlmostEqual(pt["afReadGBps"], 8.5, places=2)
        self.assertAlmostEqual(pt["afWriteGBps"], 6.2, places=2)
        self.assertEqual(pt["totalAluInst"], 11_000_000)

    def test_manager_csv_export(self) -> None:
        mgr = gbl.LiveBandwidthManager()
        pt = gbl.build_point_from_hw_counters(
            {"GPU Bandwidth": 42.5, "GPU Read Bandwidth": 20.0, "GPU Write Bandwidth": 22.5, "ALU Utilization": 12.5},
            ts=100.0,
            elapsed_sec=0.1,
            source="mac_apple_silicon_aps_hw",
            device_name="Apple M4",
            aps_profile=13,
        )
        mgr._record_point(pt, gbl.categorize_hw_counters({"GPU Bandwidth": 42.5}), {"GPU Bandwidth": 42.5})
        raw = mgr.export_csv_bytes().decode("utf-8-sig")
        self.assertIn("totalGBps", raw)
        self.assertIn("instThroughputUtil", raw)
        self.assertIn("42.5", raw)
        snap = mgr.snapshot()
        self.assertEqual(len(snap["history"]), 1)
        self.assertAlmostEqual(snap["counterStats"]["GPU Bandwidth"]["peak"], 42.5, places=2)


if __name__ == "__main__":
    unittest.main()
