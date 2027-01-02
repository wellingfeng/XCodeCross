#!/usr/bin/env python3
"""Background USB iOS device monitor for XCodeCross IDE.

Polls the Windows device bridge, auto-prepares newly attached devices
(pairing check / Developer Mode / Personalized DDI / RSD tunnel) and
broadcasts changes over the IDE event bus so Run Destinations update
without any manual refresh.
"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any

import signing_devices_ext as sd


def normalize_device(raw: dict[str, Any]) -> dict[str, Any]:
    d = dict(raw or {})
    udid = str(d.get("udid") or d.get("UniqueDeviceID") or "").strip()
    product_type = str(d.get("product_type") or d.get("ProductType") or "")
    product_version = str(d.get("product_version") or d.get("ProductVersion") or "")
    build_version = str(d.get("build_version") or d.get("BuildVersion") or "")
    name = str(d.get("name") or d.get("DeviceName") or "").strip() or "iOS Device"
    is_pad = product_type.lower().startswith("ipad")
    connection = str(d.get("connection_type") or d.get("ConnectionType") or "USB")
    d.update(
        {
            "udid": udid,
            "name": name,
            "product_type": product_type,
            "product_version": product_version,
            "build_version": build_version,
            "connection_type": connection,
            "is_pad": is_pad,
            "device_family": "iPad" if is_pad else ("iPhone" if product_type.lower().startswith("iphone") else "iOS Device"),
            "os_label": f"iOS {product_version}" if product_version else "iOS",
            "model_label": product_type or ("iPad" if is_pad else "iPhone"),
        }
    )
    d.setdefault("developer_mode_enabled", None)
    d.setdefault("paired", None)
    return d


class UsbDeviceMonitor:
    def __init__(self, bus: Any = None, interval: float = 2.0) -> None:
        self.bus = bus
        self.interval = max(0.5, float(interval))
        self._lock = threading.RLock()
        self._poll_lock = threading.Lock()
        self._devices: list[dict[str, Any]] = []
        self._ts = 0.0
        self._error = ""
        self._prepared: dict[str, dict[str, Any]] = {}
        self._preparing: set[str] = set()
        self._last_sig = ""
        self._last_udids: list[str] = []
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._scanned = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- lifecycle -----------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="xcross-usb-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # keep monitor alive
                with self._lock:
                    self._error = str(exc)
                    self._scanned.set()
            self._wake.wait(self.interval)
            self._wake.clear()

    def poll_now(self) -> None:
        self._wake.set()

    @staticmethod
    def _prepare_info(data: dict[str, Any]) -> dict[str, Any]:
        ddi = data.get("ddi") if isinstance(data.get("ddi"), dict) else {}
        tunnel = data.get("tunnel") if isinstance(data.get("tunnel"), dict) else {}
        return {
            "prepared": True,
            "ready": bool(data.get("ready")),
            "ddi_status": str(ddi.get("status") or ""),
            "tunnel_ok": bool(tunnel.get("ok")),
            "developer_mode_enabled": data.get("developer_mode_enabled"),
            "prepare_error": "" if data.get("ready") else str(data.get("hint") or data.get("developer_mode_error") or ""),
        }

    def note_prepare_result(self, udid: str, data: dict[str, Any]) -> None:
        if not udid or not isinstance(data, dict):
            return
        info = self._prepare_info(data)
        with self._lock:
            self._preparing.discard(udid)
            self._prepared[udid] = info
            self._merge_prepared(self._devices)
            sig = self._signature(self._devices)
            changed = sig != self._last_sig
            self._last_sig = sig
            devices_copy = copy.deepcopy(self._devices)
        if changed:
            self._publish(devices_copy, event_suffix="prepared")

    # ---- state ---------------------------------------------------------
    def wait_first(self, timeout: float = 2.0) -> None:
        self._scanned.wait(max(0.05, timeout))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            devices = copy.deepcopy(self._devices)
            return {
                "ok": True,
                "devices": devices,
                "count": len(devices),
                "ts": self._ts,
                "error": self._error,
                "monitoring": True,
            }

    def get_state(self, force: bool = False, timeout: float = 3.0) -> dict[str, Any]:
        if force:
            self.poll_once()
        else:
            self.wait_first(timeout)
        return self.snapshot()

    # ---- polling -------------------------------------------------------
    def _merge_prepared(self, devices: list[dict[str, Any]]) -> None:
        with self._lock:
            prepared = self._prepared
        for d in devices:
            udid = d.get("udid") or ""
            pinfo = prepared.get(udid)
            if pinfo:
                d.update(pinfo)
                d["prepared"] = True
                d["ready"] = bool(pinfo.get("ready"))
                d["status"] = "ready" if d["ready"] else "needs_setup"
            else:
                d.setdefault("prepared", False)
                d.setdefault("ready", False)
                d["status"] = "preparing" if udid in self._preparing else "connected"

    def _signature(self, devices: list[dict[str, Any]]) -> str:
        parts = []
        for d in sorted(devices, key=lambda x: str(x.get("udid") or "")):
            parts.append(
                "|".join(
                    str(x or "")
                    for x in (
                        d.get("udid"),
                        d.get("name"),
                        d.get("product_version"),
                        d.get("connection_type"),
                        d.get("status"),
                        d.get("ready"),
                        d.get("ddi_status"),
                        d.get("tunnel_ok"),
                        d.get("prepare_error"),
                    )
                )
            )
        return "||".join(parts)

    def _publish(self, devices: list[dict[str, Any]], event_suffix: str = "") -> None:
        if self.bus is None:
            return
        udids = [str(d.get("udid") or "") for d in devices]
        prev = self._last_udids
        added = [u for u in udids if u and u not in prev]
        removed = [u for u in prev if u and u not in udids]
        self._last_udids = udids
        payload = self.snapshot()
        payload["added_udids"] = added
        payload["removed_udids"] = removed
        payload["event"] = event_suffix or ("connected" if added else ("disconnected" if removed else "updated"))
        try:
            self.bus.publish("usb_devices", payload)
        except Exception:
            pass

    def poll_once(self) -> dict[str, Any]:
        if not self._poll_lock.acquire(blocking=False):
            return self.snapshot()
        try:
            res = sd.usb_devices()
            raw = res.get("devices") if isinstance(res, dict) else None
            if not isinstance(raw, list):
                raw = sd._extract_device_list(res)
            devices = [normalize_device(x) for x in raw if isinstance(x, dict)]
            udids = {d.get("udid") or "" for d in devices}
            with self._lock:
                # drop cached prepare info for unplugged devices so re-plug re-probes
                for old in list(self._prepared.keys()):
                    if old not in udids:
                        self._prepared.pop(old, None)
            self._merge_prepared(devices)

            sig = self._signature(devices)
            with self._lock:
                self._devices = devices
                self._ts = time.time()
                self._error = str(res.get("error") or "") if isinstance(res, dict) and not res.get("ok", True) else ""
                changed = sig != self._last_sig
                self._last_sig = sig
                self._scanned.set()
            if changed:
                self._publish(devices)

            # Auto-prepare newly attached devices (pair/DDI/tunnel check).
            for d in devices:
                udid = d.get("udid") or ""
                if not udid:
                    continue
                with self._lock:
                    if udid in self._preparing or udid in self._prepared:
                        continue
                    self._preparing.add(udid)
                d["status"] = "preparing"
                threading.Thread(target=self._probe_prepare, args=(udid,), name=f"usb-prepare-{udid[-6:]}", daemon=True).start()
            return self.snapshot()
        finally:
            self._poll_lock.release()

    def _probe_prepare(self, udid: str) -> None:
        info: dict[str, Any] = {
            "prepared": True,
            "ready": False,
            "ddi_status": "",
            "tunnel_ok": False,
            "prepare_error": "",
        }
        try:
            cli = sd._xcross_cli(
                ["install", "ios-device", "--action", "prepare", "--udid", udid, "--auto-setup"],
                timeout=60,
            )
            dr = cli.get("device_result") if isinstance(cli, dict) else None
            data = dr.get("data") if isinstance(dr, dict) else None
            if isinstance(data, dict):
                info.update(self._prepare_info(data))
            else:
                info["prepare_error"] = str(
                    (cli.get("error") if isinstance(cli, dict) else "")
                    or (dr.get("error") if isinstance(dr, dict) else "")
                    or "prepare 未返回有效数据"
                )
        except Exception as exc:
            info["prepare_error"] = str(exc)
        finally:
            with self._lock:
                self._preparing.discard(udid)
                self._prepared[udid] = info
                current = [d for d in self._devices if d.get("udid") == udid]
            if current:
                self._merge_prepared(self._devices)
                sig = self._signature(self._devices)
                with self._lock:
                    changed = sig != self._last_sig
                    self._last_sig = sig
                    devices_copy = copy.deepcopy(self._devices)
                if changed:
                    self._publish(devices_copy, event_suffix="prepared")
                self._wake.set()
