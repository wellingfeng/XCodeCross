"""Pair target-thread scheduler events without retaining system-wide traces."""

from __future__ import annotations

MACH_SCHED = 0x01400000
MACH_STKHANDOFF = 0x01400008
MACH_MKRUNNABLE = 0x01400018
TRACE_LOST_EVENTS = 0x07020008
MAX_RUNS = 250_000


class Schedule:
    def __init__(self, tids, start, us_per_tick, duration):
        self.tids = set(tids)
        self.start = start
        self.end = start + duration * 1e6 / us_per_tick
        self.us_per_tick = us_per_tick
        self.running = {}
        self.ready = {}
        self.rows = []
        self.lost = 0
        self.mismatch = 0
        self.truncated = False

    def event(self, ts, code, cpu, tid, arg1, arg2):
        if ts < self.start or ts > self.end or self.truncated:
            return
        if code == TRACE_LOST_EVENTS:
            self.lost += 1
            self.ready.clear()
            self.running.clear()
            return
        if code == MACH_MKRUNNABLE:
            if arg1 in self.tids:
                self.ready[arg1] = ts
            return
        if code not in (MACH_SCHED, MACH_STKHANDOFF) or tid == arg2:
            return
        # XNU records the outgoing tid in the event and the incoming tid in arg2.
        # Pair on the same CPU. Drop both partial intervals at the time boundaries.
        previous = self.running.pop(cpu, None)
        if previous:
            owner, begin, wake = previous
            if owner == tid and ts >= begin:
                at = round((begin - self.start) * self.us_per_tick)
                duration = round((ts - self.start) * self.us_per_tick) - at
                wait = (
                    at - round((wake - self.start) * self.us_per_tick)
                    if wake is not None and begin >= wake
                    else None
                )
                if duration > 0:
                    if len(self.rows) >= MAX_RUNS:
                        self.truncated = True
                        return
                    self.rows.append((at, duration, tid, cpu, wait))
            else:
                self.mismatch += 1
        if arg2 in self.tids:
            self.running[cpu] = (arg2, ts, self.ready.pop(arg2, None))

    def finish(self, data):
        self.rows.sort()
        thread_end = {}
        core_end = {}
        ambiguous = 0
        result = []
        for at, duration, tid, cpu, wait in self.rows:
            if at < max(thread_end.get(tid, 0), core_end.get(cpu, 0)):
                self.mismatch += 1
                continue
            # A wakeup may be recorded while this thread is still executing.
            # Keep the measured run but do not attribute this ambiguous wait.
            if wait is not None and at - wait < thread_end.get(tid, 0):
                wait = None
                ambiguous += 1
            core_end[cpu] = thread_end[tid] = at + duration
            result.append((at, duration, tid, cpu, wait))
        data["schedule"] = result
        data["scheduleQuality"] = {
            "gaps": self.lost,
            "mismatches": self.mismatch,
            "truncated": self.truncated,
            "excludedWakeups": ambiguous,
        }
        if self.truncated:
            data["warnings"].append("调度记录已达上限，尾段不完整。请缩短录制。")
        if self.lost or self.mismatch:
            data["warnings"].append(
                f"调度数据有 {self.lost} 处丢失、{self.mismatch} 处切换不匹配，已排除不完整区间。"
            )
        if not result:
            data["warnings"].append("没有获得目标线程的完整调度区间。")


class Filter:
    """Keep the V2 header and non-scheduler events for the regular kperf parser."""

    def __init__(self, schedule, stacks):
        from pykdebugparser.kevent import KD_BUF_STRUCT
        from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import (
            RAW_VERSION2_BYTES,
            STACKSHOT_HEADER,
        )

        self.record = KD_BUF_STRUCT
        self.header = RAW_VERSION2_BYTES
        self.shot = STACKSHOT_HEADER
        self.schedule = schedule
        self.stacks = stacks
        self.started = False

    def select(self, data):
        if data.startswith((b"bplist", self.shot)):
            return b""
        offset = 0
        if not self.started:
            from pykdebugparser.kd_buf_parser import (
                KdHeaderV2,
                KdThreadmap,
                RAW_VERSION_SIZE,
                V2_EVENTS_ALIGNMENT,
            )

            if not data.startswith(self.header):
                raise ValueError("调度数据缺少预期的 kd_buf V2 头")
            header = KdHeaderV2.parse(data[RAW_VERSION_SIZE : RAW_VERSION_SIZE + KdHeaderV2.SIZE])
            offset = RAW_VERSION_SIZE + KdHeaderV2.SIZE + header.number_of_threads * KdThreadmap.SIZE
            offset += -offset % V2_EVENTS_ALIGNMENT
            self.started = True
        if offset > len(data) or (len(data) - offset) % self.record.size:
            raise ValueError("收到不完整的调度事件块")
        keep = bytearray(data[:offset]) if self.stacks else bytearray()
        block = memoryview(data)
        for ts, a, b, _, _, tid, debugid, cpu, _ in self.record.iter_unpack(block[offset:]):
            code = debugid & 0xFFFFFFFC
            if (code & 0xFFFF0000) == MACH_SCHED or code == TRACE_LOST_EVENTS:
                if code in (MACH_SCHED, MACH_STKHANDOFF, MACH_MKRUNNABLE, TRACE_LOST_EVENTS):
                    self.schedule.event(ts, code, cpu, tid, a, b)
            elif self.stacks:
                keep.extend(block[offset : offset + self.record.size])
            offset += self.record.size
        return bytes(keep)
