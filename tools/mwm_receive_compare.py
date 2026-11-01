#!/usr/bin/env python3
"""Passive receive-side comparison for MWM IR across the rig's receivers.

Listens (no transmission) on the Tasmota receiver (via MQTT) and on one or
more ESPHome receivers (via their SSE event stream) for a fixed window, so a
single wand/hardware burst can be captured by every device at once. Each
received burst is converted to timings and reported; when counts line up the
bursts are compared device-to-device (Tasmota as the full-fidelity reference)
to expose receive-side skew/quantization per ESPHome platform.

Usage::

    # capture 15 s while you trigger the wand once
    python3 tools/mwm_receive_compare.py --duration 15

    # only the two ESPHome devices, 20 s
    python3 tools/mwm_receive_compare.py --devices bk7231n,t1 --duration 20

Requires: mosquitto_sub on PATH, network access to the devices/broker.
"""

from __future__ import annotations

import argparse
import http.client
import json
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import mwm  # noqa: E402
from _mqtt import load_mqtt  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
# reuse helpers from the timing harness if present
try:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "harness", Path(__file__).resolve().parent / "tuya_s18_timing_harness.py"
    )
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
except Exception:  # noqa: BLE001
    harness = None

_DEFAULT_MQTT = Path.home() / ".config" / "ir-remote-tools" / "mqtt.json"
_DEFAULT_ESPHOME = Path.home() / ".config" / "ir-remote-tools" / "esphome.json"


def _tasmota_bursts(mqtt: dict, duration: float) -> list[list[int]]:
    import subprocess

    broker = mqtt["broker"]
    try:
        ip = socket.gethostbyname(broker)
    except OSError:
        ip = broker
    cmd = [
        "mosquitto_sub",
        "-h",
        ip,
        "-p",
        str(mqtt["port"]),
        "-u",
        mqtt["username"],
        "-P",
        mqtt["password"],
        "-t",
        mqtt["receive"],
        "-W",
        str(int(duration) + 2),
        "-C",
        "100",
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=duration + 6
        )
    except Exception:  # noqa: BLE001
        return []
    bursts: list[list[int]] = []
    for line in result.stdout.splitlines():
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        ir = data.get("IrReceived") if isinstance(data, dict) else None
        if not isinstance(ir, dict) or not ir.get("RawData"):
            continue
        try:
            bursts.append(mwm.tasmota_timings(ir["RawData"]))
        except (ValueError, TypeError):
            continue
    return bursts


def _sse_lines(host: str, duration: float) -> list[str]:
    import subprocess

    url = f"http://{host}/events"
    try:
        result = subprocess.run(
            ["timeout", str(max(1, int(duration))), "curl", "-sN", url],
            capture_output=True,
            text=True,
            timeout=duration + 5,
        )
    except Exception:  # noqa: BLE001
        return []
    return result.stdout.splitlines()


def _esphome_bursts(lines: list[str]) -> list[list[int]]:
    if harness is not None:
        ansi = harness._ANSI_RE
        pronto_re = harness._PRONTO_RE
        pronto_to_timings = harness.pronto_to_timings
    else:
        import re

        ansi = re.compile(r"\x1b\[[0-9;]*m")
        pronto_re = re.compile(r"((?:[0-9A-Fa-f]{4}\s+){4,}[0-9A-Fa-f]{4})")

        def pronto_to_timings(tokens):
            if len(tokens) < 4:
                return None
            freq_word = int(tokens[1], 16)
            n_pairs = int(tokens[2], 16)
            unit = freq_word * 0.241246
            out = []
            idx = 4
            for _ in range(n_pairs):
                if idx + 1 >= len(tokens):
                    break
                out.append(int(round(int(tokens[idx], 16) * unit)))
                out.append(-int(round(int(tokens[idx + 1], 16) * unit)))
                idx += 2
            return out if out else None

    # Accumulate hex tokens per "Received Pronto" marker (multi-line bursts).
    token_bursts: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        payload = line[6:].strip() if line.startswith("data: ") else line.strip()
        text = ansi.sub("", payload)
        if "Received Pronto" in text:
            if current is not None:
                token_bursts.append(current)
            current = []
            continue
        if current is not None:
            for match in pronto_re.finditer(text):
                current.extend(match.group(1).split())
    if current is not None:
        token_bursts.append(current)
    if not token_bursts:
        for line in lines:
            payload = line[6:].strip() if line.startswith("data: ") else line.strip()
            text = ansi.sub("", payload)
            for match in pronto_re.finditer(text):
                token_bursts.append(match.group(1).split())

    bursts: list[list[int]] = []
    for toks in token_bursts:
        if len(toks) < 4:
            continue
        t = pronto_to_timings(toks)
        if t:
            bursts.append(t)
    return bursts


def compare_bursts(ref: list[int], other: list[int]) -> dict:
    if len(ref) > 1:
        ref = ref[:-1]
    if len(other) > 1:
        other = other[:-1]
    n = min(len(ref), len(other))
    if n == 0:
        return {"n_compared": 0, "mae": None, "marks_mae": None, "spaces_mae": None}
    errs = [abs((other[i] - ref[i]) / ref[i]) for i in range(n)]
    marks = [errs[i] for i in range(0, n, 2)]
    spaces = [errs[i] for i in range(1, n, 2)]
    return {
        "n_compared": n,
        "mae": sum(errs) / len(errs),
        "marks_mae": (sum(marks) / len(marks)) if marks else None,
        "spaces_mae": (sum(spaces) / len(spaces)) if spaces else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mqtt-json", default=str(_DEFAULT_MQTT))
    ap.add_argument("--esphome-json", default=str(_DEFAULT_ESPHOME))
    ap.add_argument(
        "--devices",
        default="tasmota,bk7231n,t1",
        help="comma list from {tasmota,bk7231n,t1}",
    )
    ap.add_argument("--duration", type=float, default=15.0)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    mqtt = load_mqtt(Path(args.mqtt_json))
    esphome_cfg = json.loads(Path(args.esphome_json).read_text())

    wanted = [d.strip() for d in args.devices.split(",") if d.strip()]
    hosts = {}
    if "bk7231n" in wanted:
        hosts["bk7231n"] = esphome_cfg.get("bk7231n")
    if "t1" in wanted:
        hosts["t1"] = esphome_cfg.get("t1")

    print(f"Listening for {args.duration}s on: {', '.join(wanted)}")
    print("Trigger your MWM wand/hardware now...")

    results: dict = {"started": datetime.now(timezone.utc).isoformat(), "duration": args.duration, "devices": {}}
    threads = {}
    holders = {}

    # Tasmota
    if "tasmota" in wanted:

        def run_tasmota():
            holders["tasmota"] = _tasmota_bursts(mqtt, args.duration)

        th = threading.Thread(target=run_tasmota, daemon=True)
        threads["tasmota"] = th
        th.start()

    # ESPHome devices
    for label, host in hosts.items():
        if not host:
            print(f"skip {label}: no host", file=sys.stderr)
            continue

        def run_esphome(h=host, lab=label):
            lines = _sse_lines(h, args.duration)
            holders[lab] = _esphome_bursts(lines)

        th = threading.Thread(target=run_esphome, daemon=True)
        threads[label] = th
        th.start()

    for th in threads.values():
        th.join()

    for label in wanted:
        if label in holders:
            bursts = holders[label]
            results["devices"][label] = {"n_bursts": len(bursts), "bursts": bursts}
            print(f"\n{label}: {len(bursts)} burst(s)")
            for i, b in enumerate(bursts):
                print(f"  burst {i + 1}: {len(b)} timings")

    # Compare against tasmota if present. Align by closest burst length so a
    # missed/extra burst on one device does not cascade into nonsense.
    if "tasmota" in results["devices"] and results["devices"]["tasmota"]["n_bursts"] > 0:
        ref_bursts = results["devices"]["tasmota"]["bursts"]
        print("\n=== Comparison vs tasmota (MAE) ===")
        for label in wanted:
            if label == "tasmota":
                continue
            bursts = results["devices"].get(label, {}).get("bursts", [])
            if not bursts:
                print(f"{label}: no bursts")
                continue
            for bi, b in enumerate(bursts):
                # best reference by length
                best_idx = min(range(len(ref_bursts)), key=lambda i: abs(len(ref_bursts[i]) - len(b)))
                diff = abs(len(ref_bursts[best_idx]) - len(b))
                m = compare_bursts(ref_bursts[best_idx], b)
                mae = (m["mae"] * 100) if m["mae"] is not None else float("nan")
                marks = (m["marks_mae"] * 100) if m["marks_mae"] is not None else float("nan")
                spaces = (m["spaces_mae"] * 100) if m["spaces_mae"] is not None else float("nan")
                print(
                    f"  {label} burst {bi + 1} ~ ref burst {best_idx + 1} "
                    f"(len {len(b)} vs {len(ref_bursts[best_idx])}, "
                    f"diff {diff}): compared={m['n_compared']} "
                    f"MAE={mae:+.2f}% marks={marks:+.2f}% spaces={spaces:+.2f}%"
                )

    if args.out:
        out_path = Path(args.out)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_path = Path("analysis") / f"mwm-receive-compare-{stamp}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2))
    print(f"\nresults written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
