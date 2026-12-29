#!/usr/bin/env python3
"""
cinnado-s2-bridge: Local-only HTTP <-> MQTT/Home Assistant/Frigate bridge for Cinnado S2 cameras.
Zero cloud dependencies. Runs as a lightweight Docker container alongside Home Assistant, Mosquitto, and Frigate.
"""

import hashlib
import ipaddress
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import paho.mqtt.client as mqtt

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("s2-bridge")

HTTP_PORT = int(os.environ.get("HTTP_PORT", "8765"))
WAKE_PORT = int(os.environ.get("WAKE_PORT", "12911"))
MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
AGENT_PATH = Path(os.environ.get("AGENT_PATH", "/app/local_agent.sh"))
KEEPALIVE_PATH = Path(os.environ.get("KEEPALIVE_PATH", "/app/s2_keepalive"))
TUNE_PATH = Path(os.environ.get("TUNE_PATH", "/app/s2_tune"))
CAMERAS_PATH = Path(os.environ.get("CAMERAS_PATH", "/data/cameras.json"))
ALLOWED_TZS = ["MST7", "PST8PDT", "MST7MDT", "CST6CDT", "EST5EDT", "UTC0"]
STATE_PATH = DATA_DIR / "state.json"
ALLOWED_SUBNET = ipaddress.ip_network(os.environ.get("ALLOWED_SUBNET", "192.168.1.0/24"))
AWAKE_TIMEOUT_SEC = int(os.environ.get("AWAKE_TIMEOUT_SEC", "20"))
OTA_ENABLED = os.environ.get("OTA_ENABLED", "true").lower() in ("1", "true", "yes")
BRIDGE_PUBLIC_URL = os.environ.get("BRIDGE_PUBLIC_URL", "http://192.168.1.100:8765").rstrip("/")

MAC_RE = re.compile(r"^[0-9a-f]{12}$")


def norm_mac(raw: str) -> str:
    return re.sub(r"[^0-9a-fA-F]", "", raw or "").lower()


def clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(float(val))
        return max(lo, min(hi, n))
    except (TypeError, ValueError):
        return default


class CameraState:
    def __init__(self, mac: str, cfg: dict[str, Any]):
        self.mac = mac  # 12 lowercase hex chars
        self.cam_id = cfg["id"]  # e.g. "cam_front"
        self.name = cfg.get("name", self.cam_id)
        self.ip = str(ipaddress.IPv4Address(cfg["ip"]))
        self.frigate_name = cfg.get("frigate_name", "")
        self.siren_enabled = bool(cfg.get("siren_enabled", True))
        self.siren_sec = clamp_int(cfg.get("siren_sec", 5), 1, 10, 5)

        # Persistent desired config
        self.awake_sec = clamp_int(cfg.get("awake_sec", 90), 10, 300, 90)
        self.pir_range = clamp_int(cfg.get("pir_range", 2), 1, 3, 2)
        self.video_kbps = clamp_int(cfg.get("video_kbps", 3072), 512, 4096, 3072)
        self.video_minqp = clamp_int(cfg.get("video_minqp", 24), 20, 36, 24)
        self.tz = cfg.get("tz", "MST7") if cfg.get("tz", "MST7") in ALLOWED_TZS else "MST7"
        self.motion_alerts = True
        self.config_rev = 1
        self.applied_rev = 0

        # Wake-scoped / live state
        self.awake = False
        self.last_sync = 0.0
        self.last_wake_id = ""
        self.stay_awake = False
        self.floodlight_desired = 0
        self.floodlight_reported = 0
        self.sleep_now_id = 0
        self.sleep_now_exp = 0.0
        self.siren_cmd_id = 0
        self.siren_cmd_exp = 0.0
        self.siren_ack_id = 0

        # Telemetry
        self.battery_pct: int | None = None
        self.battery_mv: int | None = None
        self.charging: bool | None = None
        self.agent_ver = ""
        self.agent_md5 = ""
        self.last_seen_iso = ""

        # Runtime guards
        self.snap_in_flight = False
        self.frigate_enabled: bool | None = None
        self.ota_wakes: dict[str, set[str]] = {}
        self.wake_conn: socket.socket | None = None
        self.wake_req_until = 0.0

    def to_persist(self) -> dict[str, Any]:
        return {
            "awake_sec": self.awake_sec,
            "pir_range": self.pir_range,
            "video_kbps": self.video_kbps,
            "video_minqp": self.video_minqp,
            "tz": self.tz,
            "motion_alerts": self.motion_alerts,
            "config_rev": self.config_rev,
            "applied_rev": self.applied_rev,
            "battery_pct": self.battery_pct,
            "battery_mv": self.battery_mv,
            "charging": self.charging,
            "agent_ver": self.agent_ver,
            "agent_md5": self.agent_md5,
            "last_seen_iso": self.last_seen_iso,
        }

    def load_persist(self, data: dict[str, Any]) -> None:
        self.awake_sec = clamp_int(data.get("awake_sec", self.awake_sec), 10, 300, self.awake_sec)
        self.pir_range = clamp_int(data.get("pir_range", self.pir_range), 1, 3, self.pir_range)
        self.video_kbps = clamp_int(data.get("video_kbps", self.video_kbps), 512, 4096, self.video_kbps)
        self.video_minqp = clamp_int(data.get("video_minqp", self.video_minqp), 20, 36, self.video_minqp)
        tz = str(data.get("tz", self.tz))
        if tz in ALLOWED_TZS:
            self.tz = tz
        self.motion_alerts = bool(data.get("motion_alerts", True))
        self.config_rev = clamp_int(data.get("config_rev", 1), 1, 10**9, 1)
        self.applied_rev = clamp_int(data.get("applied_rev", 0), 0, 10**9, 0)
        self.battery_pct = data.get("battery_pct")
        self.battery_mv = data.get("battery_mv")
        self.charging = data.get("charging")
        self.agent_ver = str(data.get("agent_ver", ""))
        self.agent_md5 = str(data.get("agent_md5", ""))
        self.last_seen_iso = str(data.get("last_seen_iso", ""))


class Bridge:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.cameras: dict[str, CameraState] = {}
        self.by_id: dict[str, CameraState] = {}
        self.by_ip: dict[str, CameraState] = {}
        self.cmd_seq = int(time.time()) % 100000
        self._load_cameras()
        self._load_state()

        self.mqtt = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id="cinnado-s2-bridge",
        )
        if MQTT_USER:
            self.mqtt.username_pw_set(MQTT_USER, MQTT_PASS)
        self.mqtt.will_set("cinnado/bridge/status", "offline", qos=1, retain=True)
        self.mqtt.on_connect = self._on_mqtt_connect
        self.mqtt.on_message = self._on_mqtt_message

    def _load_cameras(self) -> None:
        raw = json.loads(CAMERAS_PATH.read_text())
        for entry in raw:
            m = norm_mac(entry["mac"])
            if not MAC_RE.match(m):
                raise ValueError(f"Invalid MAC in cameras.json: {entry['mac']}")
            ip_obj = ipaddress.IPv4Address(entry["ip"])
            if ip_obj not in ALLOWED_SUBNET:
                raise ValueError(f"Camera IP {ip_obj} outside allowed subnet {ALLOWED_SUBNET}")
            cam = CameraState(m, entry)
            self.cameras[m] = cam
            self.by_id[cam.cam_id] = cam
            self.by_ip[cam.ip] = cam
        log.info("Loaded %d camera(s): %s", len(self.cameras), list(self.by_id.keys()))

    def _load_state(self) -> None:
        if not STATE_PATH.exists():
            return
        try:
            saved = json.loads(STATE_PATH.read_text())
            for mac, cdata in saved.items():
                if mac in self.cameras:
                    self.cameras[mac].load_persist(cdata)
        except Exception as e:
            log.warning("Failed loading %s: %s", STATE_PATH, e)

    def _save_state_unlocked(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        payload = {m: c.to_persist() for m, c in self.cameras.items()}
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.replace(tmp, STATE_PATH)

    def get_agent_bytes_and_md5(self) -> tuple[bytes, str]:
        data = AGENT_PATH.read_bytes()
        return data, hashlib.md5(data).hexdigest()

    # ---------------- MQTT & HA Discovery ----------------

    def _on_mqtt_connect(self, client: mqtt.Client, _ud: Any, _flags: Any, rc: Any, _props: Any = None) -> None:
        log.info("MQTT connected (rc=%s)", rc)
        client.publish("cinnado/bridge/status", "online", qos=1, retain=True)
        client.subscribe("homeassistant/status")
        client.subscribe("frigate/available")
        client.subscribe("cinnado/+/cmd/#")
        self.publish_all_discovery()
        self.reconcile_frigate_all()

    def publish_all_discovery(self) -> None:
        for cam in self.cameras.values():
            self._publish_cam_discovery(cam)
            self._publish_cam_state(cam)

    def _publish_cam_discovery(self, cam: CameraState) -> None:
        base = f"cinnado/{cam.cam_id}"
        dev = {
            "identifiers": [f"cinnado_s2_{cam.mac}"],
            "name": cam.name,
            "manufacturer": "Cinnado",
            "model": "S2 Local",
            "sw_version": cam.agent_ver or "local",
        }
        avail_bridge = [{"topic": "cinnado/bridge/status"}]
        avail_awake = [
            {"topic": "cinnado/bridge/status"},
            {"topic": f"{base}/awake", "payload_available": "ON", "payload_not_available": "OFF"},
        ]

        entities: list[tuple[str, str, dict[str, Any]]] = [
            ("sensor", "battery", {
                "name": "Battery", "device_class": "battery", "unit_of_measurement": "%",
                "state_class": "measurement", "state_topic": f"{base}/battery_pct",
                "availability": avail_bridge,
            }),
            ("sensor", "voltage", {
                "name": "Battery Voltage", "device_class": "voltage", "unit_of_measurement": "V",
                "state_class": "measurement", "entity_category": "diagnostic",
                "state_topic": f"{base}/battery_v", "availability": avail_bridge,
            }),
            ("binary_sensor", "charging", {
                "name": "Charging", "device_class": "battery_charging",
                "state_topic": f"{base}/charging", "availability": avail_bridge,
            }),
            ("binary_sensor", "awake", {
                "name": "Awake", "device_class": "connectivity",
                "state_topic": f"{base}/awake", "availability": avail_bridge,
            }),
            ("binary_sensor", "wake", {
                "name": "Motion Wake", "device_class": "motion", "off_delay": 30,
                "state_topic": f"{base}/wake", "availability": avail_bridge,
            }),
            ("binary_sensor", "pending_settings", {
                "name": "Settings Pending", "entity_category": "diagnostic",
                "state_topic": f"{base}/pending_settings", "availability": avail_bridge,
            }),
            ("sensor", "last_seen", {
                "name": "Last Seen", "device_class": "timestamp", "entity_category": "diagnostic",
                "state_topic": f"{base}/last_seen", "availability": avail_bridge,
            }),
            ("sensor", "agent_version", {
                "name": "Agent Version", "entity_category": "diagnostic",
                "state_topic": f"{base}/agent_ver", "availability": avail_bridge,
            }),
            ("camera", "snapshot", {
                "name": "Latest Wake", "topic": f"{base}/snapshot",
                "availability": avail_bridge,
            }),
            ("light", "floodlight", {
                "name": "Floodlight", "schema": "json", "brightness": True, "brightness_scale": 100,
                "state_topic": f"{base}/floodlight", "command_topic": f"{base}/cmd/floodlight",
                "availability": avail_awake, "availability_mode": "all",
            }),
            ("switch", "stay_awake", {
                "name": "Extend Wake", "icon": "mdi:eye-outline",
                "state_topic": f"{base}/stay_awake", "command_topic": f"{base}/cmd/stay_awake",
                "availability": avail_awake, "availability_mode": "all",
            }),
            ("button", "wake_camera", {
                "name": "Wake Camera", "icon": "mdi:power",
                "command_topic": f"{base}/cmd/wake",
                "availability": avail_bridge,
            }),
            ("binary_sensor", "wake_link", {
                "name": "Wake Link", "device_class": "connectivity", "entity_category": "diagnostic",
                "state_topic": f"{base}/wake_link", "availability": avail_bridge,
            }),
            ("button", "sleep_now", {
                "name": "Sleep Now", "icon": "mdi:power-sleep",
                "command_topic": f"{base}/cmd/sleep_now",
                "availability": avail_awake, "availability_mode": "all",
            }),
            ("switch", "motion_alerts", {
                "name": "Motion Alerts", "icon": "mdi:bell-outline", "entity_category": "config",
                "state_topic": f"{base}/motion_alerts", "command_topic": f"{base}/cmd/motion_alerts",
                "availability": avail_bridge,
            }),
            ("number", "awake_sec", {
                "name": "Awake Duration", "unit_of_measurement": "s", "entity_category": "config",
                "min": 10, "max": 300, "step": 5, "mode": "box",
                "state_topic": f"{base}/awake_sec", "command_topic": f"{base}/cmd/awake_sec",
                "availability": avail_bridge,
            }),
            ("number", "pir_range", {
                "name": "PIR Sensitivity", "entity_category": "config",
                "min": 1, "max": 3, "step": 1, "mode": "slider",
                "state_topic": f"{base}/pir_range", "command_topic": f"{base}/cmd/pir_range",
                "availability": avail_bridge,
            }),
            ("number", "video_kbps", {
                "name": "Video Bitrate", "unit_of_measurement": "kbps", "entity_category": "config",
                "min": 512, "max": 4096, "step": 256, "mode": "slider", "icon": "mdi:speedometer",
                "state_topic": f"{base}/video_kbps", "command_topic": f"{base}/cmd/video_kbps",
                "availability": avail_bridge,
            }),
            ("number", "video_minqp", {
                "name": "Video Min QP", "entity_category": "config",
                "min": 20, "max": 36, "step": 1, "mode": "slider", "icon": "mdi:quality-high",
                "state_topic": f"{base}/video_minqp", "command_topic": f"{base}/cmd/video_minqp",
                "availability": avail_bridge,
            }),
            ("select", "tz", {
                "name": "Timezone", "entity_category": "config", "icon": "mdi:clock-outline",
                "options": ALLOWED_TZS,
                "state_topic": f"{base}/tz", "command_topic": f"{base}/cmd/tz",
                "availability": avail_bridge,
            }),
        ]

        if cam.siren_enabled:
            entities.append(("button", "siren", {
                "name": "Trigger Siren", "icon": "mdi:bullhorn",
                "command_topic": f"{base}/cmd/siren",
                "availability": avail_awake, "availability_mode": "all",
            }))

        for platform, obj_id, cfg in entities:
            cfg = dict(cfg)
            cfg["unique_id"] = f"cinnado_{cam.mac}_{obj_id}"
            cfg["device"] = dev
            topic = f"homeassistant/{platform}/cinnado_{cam.mac}/{obj_id}/config"
            self.mqtt.publish(topic, json.dumps(cfg), qos=1, retain=True)

    def _publish_cam_state(self, cam: CameraState) -> None:
        base = f"cinnado/{cam.cam_id}"
        self.mqtt.publish(f"{base}/awake", "ON" if cam.awake else "OFF", qos=1, retain=True)
        self.mqtt.publish(f"{base}/wake_link", "ON" if cam.wake_conn is not None else "OFF", qos=1, retain=True)
        self.mqtt.publish(f"{base}/stay_awake", "ON" if cam.stay_awake else "OFF", qos=1, retain=True)
        self.mqtt.publish(f"{base}/motion_alerts", "ON" if cam.motion_alerts else "OFF", qos=1, retain=True)
        self.mqtt.publish(f"{base}/awake_sec", str(cam.awake_sec), qos=1, retain=True)
        self.mqtt.publish(f"{base}/pir_range", str(cam.pir_range), qos=1, retain=True)
        self.mqtt.publish(f"{base}/video_kbps", str(cam.video_kbps), qos=1, retain=True)
        self.mqtt.publish(f"{base}/video_minqp", str(cam.video_minqp), qos=1, retain=True)
        self.mqtt.publish(f"{base}/tz", cam.tz, qos=1, retain=True)
        pending = "ON" if cam.applied_rev != cam.config_rev else "OFF"
        self.mqtt.publish(f"{base}/pending_settings", pending, qos=1, retain=True)
        light_val = cam.floodlight_desired if cam.awake else 0
        light_state = {"state": "ON" if light_val > 0 else "OFF", "brightness": light_val}
        self.mqtt.publish(f"{base}/floodlight", json.dumps(light_state), qos=1, retain=True)
        if cam.battery_pct is not None:
            self.mqtt.publish(f"{base}/battery_pct", str(cam.battery_pct), qos=1, retain=True)
        if cam.battery_mv is not None:
            self.mqtt.publish(f"{base}/battery_v", f"{cam.battery_mv / 1000.0:.3f}", qos=1, retain=True)
        if cam.charging is not None:
            self.mqtt.publish(f"{base}/charging", "ON" if cam.charging else "OFF", qos=1, retain=True)
        if cam.last_seen_iso:
            self.mqtt.publish(f"{base}/last_seen", cam.last_seen_iso, qos=1, retain=True)
        if cam.agent_ver:
            self.mqtt.publish(f"{base}/agent_ver", cam.agent_ver, qos=1, retain=True)

    def _set_frigate_locked(self, cam: CameraState, enabled: bool, force: bool = False) -> None:
        if not cam.frigate_name:
            return
        if not force and cam.frigate_enabled is enabled:
            return
        cam.frigate_enabled = enabled
        payload = "ON" if enabled else "OFF"
        topic = f"frigate/{cam.frigate_name}/enabled/set"
        log.info("Frigate %s -> %s", cam.frigate_name, payload)
        self.mqtt.publish(topic, payload, qos=1, retain=False)

    def _set_frigate(self, cam: CameraState, enabled: bool, force: bool = False) -> None:
        with self.lock:
            self._set_frigate_locked(cam, enabled, force=force)

    def reconcile_frigate_all(self) -> None:
        with self.lock:
            for cam in self.cameras.values():
                self._set_frigate_locked(cam, cam.awake, force=True)

    def _on_mqtt_message(self, _client: mqtt.Client, _ud: Any, msg: mqtt.MQTTMessage) -> None:
        topic = msg.topic
        payload = msg.payload.decode("utf-8", errors="ignore").strip()
        if topic == "homeassistant/status" and payload == "online":
            log.info("Home Assistant online — republishing discovery")
            self.publish_all_discovery()
            return
        if topic == "frigate/available" and payload == "online":
            log.info("Frigate online — reconciling camera enabled states")
            self.reconcile_frigate_all()
            return

        parts = topic.split("/")
        if len(parts) != 4 or parts[0] != "cinnado" or parts[2] != "cmd":
            return
        cam_id, action = parts[1], parts[3]
        with self.lock:
            cam = self.by_id.get(cam_id)
            if not cam:
                return
            now = time.time()
            changed_persist = False
            if action == "floodlight":
                if not cam.awake:
                    log.info("%s asleep — ignoring floodlight command", cam_id)
                    return
                try:
                    j = json.loads(payload)
                    if str(j.get("state", "")).upper() == "OFF":
                        cam.floodlight_desired = 0
                    else:
                        cam.floodlight_desired = clamp_int(j.get("brightness", 100), 1, 100, 100)
                except Exception:
                    return
            elif action == "stay_awake":
                if not cam.awake and payload.upper() == "ON":
                    return
                cam.stay_awake = payload.upper() == "ON"
            elif action == "wake":
                if cam.awake:
                    log.info("%s already awake — ignoring wake press", cam_id)
                    return
                cam.wake_req_until = now + 30.0
                log.info("%s: remote wake requested (conn=%s)", cam_id, cam.wake_conn is not None)
                threading.Thread(target=self._wake_pulse_worker, args=(cam,), daemon=True).start()
                return
            elif action == "sleep_now":
                if cam.awake:
                    self.cmd_seq += 1
                    cam.sleep_now_id = self.cmd_seq
                    cam.sleep_now_exp = now + 15.0
                    cam.stay_awake = False
            elif action == "siren" and cam.siren_enabled:
                if cam.awake:
                    self.cmd_seq += 1
                    cam.siren_cmd_id = self.cmd_seq
                    cam.siren_cmd_exp = now + 10.0
            elif action == "motion_alerts":
                cam.motion_alerts = payload.upper() == "ON"
                changed_persist = True
            elif action == "awake_sec":
                cam.awake_sec = clamp_int(payload, 10, 300, cam.awake_sec)
                cam.config_rev += 1
                changed_persist = True
            elif action == "pir_range":
                cam.pir_range = clamp_int(payload, 1, 3, cam.pir_range)
                cam.config_rev += 1
                changed_persist = True
            elif action == "video_kbps":
                cam.video_kbps = clamp_int(payload, 512, 4096, cam.video_kbps)
                cam.config_rev += 1
                changed_persist = True
            elif action == "video_minqp":
                cam.video_minqp = clamp_int(payload, 20, 36, cam.video_minqp)
                cam.config_rev += 1
                changed_persist = True
            elif action == "tz":
                if payload in ALLOWED_TZS:
                    cam.tz = payload
                    cam.config_rev += 1
                    changed_persist = True
                else:
                    return
            else:
                return

            if changed_persist:
                self._save_state_unlocked()
            self._publish_cam_state(cam)

    # ---------------- ATBM6441 TCP Keepalive Wake Server ----------------

    def _wake_server_loop(self) -> None:
        srv = socket.create_server(("0.0.0.0", WAKE_PORT), reuse_port=False)
        srv.settimeout(2.0)
        log.info("WakeServer listening on 0.0.0.0:%d (ATBM6441 raw TCP)", WAKE_PORT)
        try:
            while not self.stop_event.is_set():
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                peer_ip = addr[0]
                threading.Thread(target=self._wake_client_loop, args=(conn, peer_ip), daemon=True).start()
        finally:
            srv.close()

    def _wake_client_loop(self, conn: socket.socket, peer_ip: str) -> None:
        cam = self.by_ip.get(peer_ip)
        if not cam:
            log.warning("WakeServer rejected unknown peer %s", peer_ip)
            conn.close()
            return
        registered = False
        try:
            conn.settimeout(10.0)
            hdr = conn.recv(2, socket.MSG_WAITALL)
            if hdr != b"s2":
                log.warning("WakeServer ignoring non-s2 handshake %r from %s", hdr, peer_ip)
                return
            with self.lock:
                old = cam.wake_conn
                cam.wake_conn = conn
                registered = True
            if old:
                try:
                    old.close()
                except OSError:
                    pass
            log.info("Wake link UP for %s (%s)", cam.cam_id, peer_ip)
            self._publish_cam_state(cam)
            conn.settimeout(150.0)
            while not self.stop_event.is_set():
                data = conn.recv(256)
                if not data:
                    break
                log.debug("Wake keepalive %d B from %s", len(data), cam.cam_id)
        except OSError:
            pass
        finally:
            if registered:
                with self.lock:
                    if cam.wake_conn is conn:
                        cam.wake_conn = None
                log.info("Wake link DOWN for %s (%s)", cam.cam_id, peer_ip)
                self._publish_cam_state(cam)
            try:
                conn.close()
            except OSError:
                pass

    def _wake_pulse_worker(self, cam: CameraState) -> None:
        while not self.stop_event.is_set():
            with self.lock:
                if cam.awake or time.time() > cam.wake_req_until:
                    return
                conn = cam.wake_conn
            if conn is not None:
                try:
                    conn.sendall(b"wakeup")
                    log.info("Sent b'wakeup' to %s (%s)", cam.cam_id, cam.ip)
                except OSError as e:
                    log.warning("Wake send failed for %s: %s", cam.cam_id, e)
            self.stop_event.wait(2.0)

    # ---------------- Snapshot & Timeout Watchdog ----------------

    def _grab_snapshot_async(self, cam: CameraState) -> None:
        with self.lock:
            if cam.snap_in_flight:
                return
            cam.snap_in_flight = True

        def worker() -> None:
            try:
                # Wait briefly so agent applies clock sync (TZ/date) and s2_tune before snapshot
                time.sleep(1.5)
                cmd = [
                    "ffmpeg", "-nostdin", "-v", "error",
                    "-rtsp_transport", "tcp",
                    "-i", f"rtsp://{cam.ip}:10554/live/ch0",
                    "-frames:v", "1", "-q:v", "3",
                    "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
                ]
                res = subprocess.run(cmd, capture_output=True, timeout=12, check=True)
                if res.stdout and len(res.stdout) > 1000:
                    self.mqtt.publish(f"cinnado/{cam.cam_id}/snapshot", res.stdout, qos=0, retain=True)
                    log.info("Published %d B wake snapshot for %s", len(res.stdout), cam.cam_id)
            except Exception as e:
                log.warning("Snapshot failed for %s: %s", cam.cam_id, e)
            finally:
                with self.lock:
                    cam.snap_in_flight = False
                    if cam.awake:
                        self._set_frigate_locked(cam, True)

        threading.Thread(target=worker, daemon=True).start()

    def _mark_asleep(self, cam: CameraState, reason: str) -> None:
        with self.lock:
            if not cam.awake:
                return
            cam.awake = False
            cam.stay_awake = False
            cam.floodlight_desired = 0
            cam.floodlight_reported = 0
            cam.sleep_now_exp = 0.0
            cam.siren_cmd_exp = 0.0
            self._set_frigate_locked(cam, False)
            try:
                self._save_state_unlocked()
            except Exception as e:
                log.warning("Failed saving state on sleep: %s", e)
        log.info("%s -> ASLEEP (%s)", cam.cam_id, reason)
        self._publish_cam_state(cam)

    def watchdog_loop(self) -> None:
        while not self.stop_event.wait(2.0):
            now = time.time()
            expired: list[CameraState] = []
            with self.lock:
                for cam in self.cameras.values():
                    if cam.awake and (now - cam.last_sync) > AWAKE_TIMEOUT_SEC:
                        expired.append(cam)
            for cam in expired:
                self._mark_asleep(cam, f"timeout>{AWAKE_TIMEOUT_SEC}s")

    # ---------------- HTTP Sync Handler ----------------

    def handle_sync(self, peer_ip: str, qs: dict[str, list[str]]) -> tuple[int, str]:
        mac = norm_mac((qs.get("mac") or [""])[0])
        with self.lock:
            cam = self.cameras.get(mac)
            if not cam:
                log.warning("Rejected unknown MAC %r from %s", mac, peer_ip)
                return 403, "ERR=UNKNOWN_MAC\n"
            if peer_ip != cam.ip:
                log.warning("Peer IP mismatch for %s: got %s expected %s", cam.cam_id, peer_ip, cam.ip)
                return 403, "ERR=IP_MISMATCH\n"

            now = time.time()
            wake_id = (qs.get("wake") or [""])[0][:32]
            is_new_wake = (not cam.awake) or (bool(wake_id) and wake_id != cam.last_wake_id)
            if is_new_wake:
                cam.stay_awake = False
                cam.floodlight_desired = 0
                cam.floodlight_reported = 0
                cam.sleep_now_exp = 0.0
                cam.siren_cmd_exp = 0.0
            cam.awake = True
            cam.last_sync = now
            if wake_id:
                cam.last_wake_id = wake_id

            persist_dirty = is_new_wake
            raw_pct = (qs.get("pct") or [""])[0]
            if raw_pct.isdigit() and 0 <= int(raw_pct) <= 100:
                v = int(raw_pct)
                if cam.battery_pct != v:
                    cam.battery_pct = v
                    persist_dirty = True
            raw_mv = (qs.get("mv") or [""])[0]
            if raw_mv.isdigit() and 2500 <= int(raw_mv) <= 5000:
                v = int(raw_mv)
                if cam.battery_mv != v:
                    cam.battery_mv = v
                    persist_dirty = True
            raw_chg = (qs.get("chg") or [""])[0]
            if raw_chg in ("0", "1"):
                v = raw_chg == "1"
                if cam.charging != v:
                    cam.charging = v
                    persist_dirty = True
            if "ver" in qs and qs["ver"][0]:
                v = qs["ver"][0][:24]
                if cam.agent_ver != v:
                    cam.agent_ver = v
                    persist_dirty = True
            if "md5" in qs and qs["md5"][0]:
                v = qs["md5"][0][:32].lower()
                if cam.agent_md5 != v:
                    cam.agent_md5 = v
                    persist_dirty = True
            raw_rev = (qs.get("rev") or [""])[0]
            if raw_rev.isdigit() and int(raw_rev) > 0:
                v = int(raw_rev)
                if cam.applied_rev != v:
                    cam.applied_rev = v
                    persist_dirty = True
            raw_light = (qs.get("light") or [""])[0]
            if raw_light.isdigit() and 0 <= int(raw_light) <= 100:
                cam.floodlight_reported = int(raw_light)
            raw_sack = (qs.get("siren_ack") or [""])[0]
            if raw_sack.isdigit():
                cam.siren_ack_id = int(raw_sack)

            cam.last_seen_iso = datetime.now(timezone.utc).isoformat()
            if persist_dirty:
                try:
                    self._save_state_unlocked()
                except Exception as e:
                    log.warning("Failed saving state: %s", e)

            utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            effective_stay = cam.stay_awake or (cam.floodlight_desired > 0)
            lines = [
                "PROTO=2",
                f"EPOCH={int(now)}",
                f"UTC={utc_str}",
                f"CONFIG_REV={cam.config_rev}",
                f"AWAKE_SEC={cam.awake_sec}",
                f"PIR_RANGE={cam.pir_range}",
                f"VIDEO_KBPS={cam.video_kbps}",
                f"VIDEO_MINQP={cam.video_minqp}",
                f"TZ_STR={cam.tz}",
                f"STAY_AWAKE={'1' if effective_stay else '0'}",
                f"FLOODLIGHT_PCT={cam.floodlight_desired}",
                f"SLEEP_NOW={'1' if (cam.sleep_now_exp > now) else '0'}",
            ]

            if cam.siren_enabled and cam.siren_cmd_exp > now and cam.siren_ack_id != cam.siren_cmd_id:
                lines.append(f"SIREN_ID={cam.siren_cmd_id}")
                lines.append(f"SIREN_SEC={cam.siren_sec}")

            if OTA_ENABLED and AGENT_PATH.exists():
                _, latest_md5 = self.get_agent_bytes_and_md5()
                if cam.agent_md5 and cam.agent_md5 != latest_md5:
                    wset = cam.ota_wakes.setdefault(latest_md5, set())
                    wk = wake_id or str(int(now))
                    if wk in wset or len(wset) < 2:
                        wset.add(wk)
                        lines.append(f"OTA_URL={BRIDGE_PUBLIC_URL}/s2/agent.sh")
                        lines.append(f"OTA_MD5={latest_md5}")

            lines.append("END=1")
            body = "\n".join(lines) + "\n"
            motion_alerts = cam.motion_alerts

        self._publish_cam_state(cam)
        if is_new_wake:
            log.info("%s -> AWAKE (wake=%s, bat=%s%% %smV chg=%s)",
                     cam.cam_id, wake_id, cam.battery_pct, cam.battery_mv, cam.charging)
            if motion_alerts:
                self.mqtt.publish(f"cinnado/{cam.cam_id}/wake", "ON", qos=1, retain=False)
            self._grab_snapshot_async(cam)
        return 200, body

    def handle_bye(self, peer_ip: str, qs: dict[str, list[str]]) -> tuple[int, str]:
        mac = norm_mac((qs.get("mac") or [""])[0])
        with self.lock:
            cam = self.cameras.get(mac)
            if not cam or peer_ip != cam.ip:
                return 403, "ERR=FORBIDDEN\n"
        self._mark_asleep(cam, "bye")
        return 200, "OK=1\n"

    def run(self) -> None:
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                log.debug("HTTP %s - " + fmt, self.client_address[0], *args)

            def _send(self, code: int, body: bytes, ctype: str = "text/plain") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                u = urlparse(self.path)
                qs = parse_qs(u.query)
                peer = self.client_address[0]
                if u.path == "/healthz":
                    self._send(200, b"ok\n")
                elif u.path == "/s2/sync":
                    code, txt = bridge.handle_sync(peer, qs)
                    self._send(code, txt.encode())
                elif u.path == "/s2/bye":
                    code, txt = bridge.handle_bye(peer, qs)
                    self._send(code, txt.encode())
                elif u.path == "/s2/agent.md5":
                    if not AGENT_PATH.exists():
                        self._send(404, b"missing\n")
                    else:
                        _, md5 = bridge.get_agent_bytes_and_md5()
                        self._send(200, f"{md5}  local_agent.sh\n".encode())
                elif u.path == "/s2/agent.sh":
                    if not AGENT_PATH.exists():
                        self._send(404, b"missing\n")
                    else:
                        data, _ = bridge.get_agent_bytes_and_md5()
                        self._send(200, data, "text/x-shellscript")
                elif u.path == "/s2/s2_keepalive.md5":
                    if not KEEPALIVE_PATH.exists():
                        self._send(404, b"missing\n")
                    else:
                        md5 = hashlib.md5(KEEPALIVE_PATH.read_bytes()).hexdigest()
                        self._send(200, f"{md5}  s2_keepalive\n".encode())
                elif u.path == "/s2/s2_keepalive":
                    if not KEEPALIVE_PATH.exists():
                        self._send(404, b"missing\n")
                    else:
                        self._send(200, KEEPALIVE_PATH.read_bytes(), "application/octet-stream")
                elif u.path == "/s2/s2_tune.md5":
                    if not TUNE_PATH.exists():
                        self._send(404, b"missing\n")
                    else:
                        md5 = hashlib.md5(TUNE_PATH.read_bytes()).hexdigest()
                        self._send(200, f"{md5}  s2_tune\n".encode())
                elif u.path == "/s2/s2_tune":
                    if not TUNE_PATH.exists():
                        self._send(404, b"missing\n")
                    else:
                        self._send(200, TUNE_PATH.read_bytes(), "application/octet-stream")
                else:
                    self._send(404, b"not found\n")

        self.mqtt.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
        self.mqtt.loop_start()
        wd = threading.Thread(target=self.watchdog_loop, daemon=True)
        wd.start()
        ws = threading.Thread(target=self._wake_server_loop, daemon=True)
        ws.start()

        httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), Handler)

        def shutdown_handler(_signum: int, _frame: Any) -> None:
            log.info("Shutting down cleanly...")
            self.stop_event.set()
            for cam in self.cameras.values():
                self._set_frigate(cam, False, force=True)
            self.mqtt.publish("cinnado/bridge/status", "offline", qos=1, retain=True)
            threading.Thread(target=httpd.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown_handler)
        signal.signal(signal.SIGINT, shutdown_handler)

        log.info("Listening on 0.0.0.0:%d (MQTT %s:%d, OTA=%s)", HTTP_PORT, MQTT_HOST, MQTT_PORT, OTA_ENABLED)
        try:
            httpd.serve_forever()
        finally:
            self.mqtt.loop_stop()
            self.mqtt.disconnect()


if __name__ == "__main__":
    Bridge().run()
