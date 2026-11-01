#!/usr/bin/env python3
"""Reusable timing-skew harness for ESPHome-flashed Tuya S18 IR blasters."""
from __future__ import annotations
import argparse, base64, http.client, json, re, socket, struct, sys, threading, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import mwm
from _mqtt import load_mqtt
_DEFAULT_MQTT = Path.home() / ".config" / "ir-remote-tools" / "mqtt.json"
_DEFAULT_ESPHOME = Path.home() / ".config" / "ir-remote-tools" / "esphome.json"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_PRONTO_RE = re.compile(r"((?:[0-9A-Fa-f]{4}\s+){4,}[0-9A-Fa-f]{4})")

def esphome_encode_timings(timings):
    data = struct.pack("<" + "i" * len(timings), *timings)
    return base64.b64encode(data).decode("ascii").replace("+", "-").replace("/", "_").rstrip("=")

def esphome_post_transmit(host, timings, carrier=38000):
    params = urllib.parse.urlencode({"carrier_frequency": carrier, "repeat_count": 1, "data": esphome_encode_timings(timings)})
    req = urllib.request.Request(f"http://{host}/infrared/IR%20Transmitter/transmit", data=params.encode("ascii"))
    with urllib.request.urlopen(req, timeout=10) as resp:
        if resp.status != 200:
            raise RuntimeError(f"ESPHome transmit failed: HTTP {resp.status}")

def capture_sse_lines(host, duration):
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

def extract_pronto(lines, expected_pairs=None):
    # A single Pronto capture is split across several SSE data lines: a
    # "Received Pronto: data=" marker followed by one or more hex chunks.
    # Accumulate tokens per marker so a multi-line burst is treated as one.
    bursts: list[list[str]] = []
    current: list[str] | None = None
    for line in lines:
        payload = line[6:].strip() if line.startswith("data: ") else line.strip()
        text = _ANSI_RE.sub("", payload)
        if "Received Pronto" in text:
            if current is not None:
                bursts.append(current)
            current = []
            continue
        if current is not None:
            for match in _PRONTO_RE.finditer(text):
                current.extend(match.group(1).split())
    if current is not None:
        bursts.append(current)
    # Fallback for captures without the marker line.
    if not bursts:
        for line in lines:
            payload = line[6:].strip() if line.startswith("data: ") else line.strip()
            text = _ANSI_RE.sub("", payload)
            for match in _PRONTO_RE.finditer(text):
                bursts.append(match.group(1).split())
    bursts = [b for b in bursts if len(b) >= 4]
    if not bursts:
        return None
    if expected_pairs is not None:
        def key(toks):
            try:
                np_ = int(toks[2], 16)
            except (ValueError, IndexError):
                np_ = 0
            return (abs(np_ - expected_pairs), -len(toks))
        return min(bursts, key=key)
    return max(bursts, key=len)

def pronto_to_timings(tokens):
    if not tokens or len(tokens) < 4:
        return None
    try:
        freq_word = int(tokens[1], 16)
        n_pairs = int(tokens[2], 16)
    except ValueError:
        return None
    unit_us = freq_word * 0.241246
    out = []
    idx = 4
    for _ in range(n_pairs):
        if idx + 1 >= len(tokens):
            break
        try:
            mark = int(tokens[idx], 16) * unit_us
            space = int(tokens[idx + 1], 16) * unit_us
        except ValueError:
            break
        out.append(int(round(mark)))
        out.append(-int(round(space)))
        idx += 2
    return out if out else None

def tasmota_capture_lines(mqtt, duration):
    import subprocess
    broker = mqtt["broker"]
    try:
        ip = socket.gethostbyname(broker)
    except OSError:
        ip = broker
    cmd = ["mosquitto_sub", "-h", ip, "-p", str(mqtt["port"]), "-u", mqtt["username"], "-P", mqtt["password"], "-t", mqtt["receive"], "-W", str(int(duration) + 2), "-C", "20"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=duration + 6)
    except Exception:
        return []
    return result.stdout.splitlines()

def parse_tasmota_timings(lines):
    best = None
    for line in lines:
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        ir = data.get("IrReceived") if isinstance(data, dict) else None
        if not isinstance(ir, dict) or not ir.get("RawData"):
            continue
        try:
            timings = mwm.tasmota_timings(ir["RawData"])
        except (ValueError, TypeError):
            continue
        if best is None or len(timings) > len(best):
            best = timings
    return best

def compare_timings(expected, received):
    if len(expected) > 1:
        expected = expected[:-1]
    if len(received) > 1:
        received = received[:-1]
    n = min(len(expected), len(received))
    if n == 0:
        return {"n_expected": len(expected), "n_received": len(received), "n_compared": 0, "mean_rel_error": None, "mean_abs_rel_error": None, "max_abs_rel_error": None, "marks_mean_rel_error": None, "spaces_mean_rel_error": None}
    errs = [(received[i] - expected[i]) / expected[i] for i in range(n)]
    marks = [errs[i] for i in range(0, n, 2)]
    spaces = [errs[i] for i in range(1, n, 2)]
    return {"n_expected": len(expected) + 1, "n_received": len(received) + 1, "n_compared": n, "mean_rel_error": sum(errs)/len(errs), "mean_abs_rel_error": sum(abs(e) for e in errs)/len(errs), "max_abs_rel_error": max(abs(e) for e in errs), "marks_mean_rel_error": (sum(marks)/len(marks)) if marks else None, "spaces_mean_rel_error": (sum(spaces)/len(spaces)) if spaces else None}

def capture_while(capture_fn, trigger, duration, pre_delay=0.5):
    holder = {"data": []}
    def worker():
        try:
            res = capture_fn(duration)
            holder["data"] = res if res is not None else []
        except Exception:
            holder["data"] = []
    th = threading.Thread(target=worker, daemon=True)
    th.start()
    time.sleep(pre_delay)
    trigger()
    th.join()
    return holder["data"]

def make_frames():
    out = []
    for n in (1, 8, 16):
        out.append((f"mwm-{n}byte", mwm.build_frame([0x67] * n)))
    return out

def fmt_pct(x):
    if x is None:
        return "n/a"
    return f"{x * 100:+.2f}%"

def mwm_send_frame(mqtt, frame):
    from _mqtt import send_frame as _send_frame
    _send_frame(mqtt, mwm, frame)

def run_device(label, host, mqtt, frames, repeats, do_send, do_receive, timeout, results):
    print(f"\n=== {label} ({host}) ===")
    dev_result = {"host": host, "send": [], "receive": []}
    for name, frame in frames:
        expected = mwm.raw_timings(frame)
        print(f"\n-- pattern {name}: {frame.hex().upper()} ({len(frame)} bytes) --")
        if do_send:
            send_runs = []
            for i in range(repeats):
                def trigger():
                    esphome_post_transmit(host, list(expected))
                lines = capture_while(lambda d: tasmota_capture_lines(mqtt, d), trigger, timeout)
                received = parse_tasmota_timings(lines)
                metrics = compare_timings(list(expected), received or [])
                send_runs.append({"repeat": i + 1, "received_timings": received, "metrics": metrics})
                print(f"  send  rep{i + 1}: compared={metrics['n_compared']} MAE={fmt_pct(metrics['mean_abs_rel_error'])} marks={fmt_pct(metrics['marks_mean_rel_error'])} spaces={fmt_pct(metrics['spaces_mean_rel_error'])}")
                time.sleep(0.5)
            dev_result["send"].append({"pattern": name, "frame_hex": frame.hex().upper(), "expected_timings": expected, "runs": send_runs})
        if do_receive:
            recv_runs = []
            for i in range(repeats):
                def trigger():
                    mwm_send_frame(mqtt, frame)
                lines = capture_while(lambda d: capture_sse_lines(host, d), trigger, timeout)
                pronto = extract_pronto(lines, len(expected) // 2)
                received = pronto_to_timings(pronto) if pronto else None
                metrics = compare_timings(list(expected), received or [])
                recv_runs.append({"repeat": i + 1, "pronto": " ".join(pronto) if pronto else None, "received_timings": received, "metrics": metrics})
                print(f"  recv  rep{i + 1}: compared={metrics['n_compared']} MAE={fmt_pct(metrics['mean_abs_rel_error'])} marks={fmt_pct(metrics['marks_mean_rel_error'])} spaces={fmt_pct(metrics['spaces_mean_rel_error'])}")
                time.sleep(0.5)
            dev_result["receive"].append({"pattern": name, "frame_hex": frame.hex().upper(), "expected_timings": expected, "runs": recv_runs})
    results[label] = dev_result

def main():
    ap = argparse.ArgumentParser(description="Tuya S18 timing harness")
    ap.add_argument("--mqtt-json", default=str(_DEFAULT_MQTT))
    ap.add_argument("--esphome-json", default=str(_DEFAULT_ESPHOME))
    ap.add_argument("--device", choices=["bk7231n", "t1", "all"], default="all")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--timeout", type=float, default=6.0)
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--no-receive", action="store_true")
    args = ap.parse_args()
    mqtt = load_mqtt(Path(args.mqtt_json))
    esphome_cfg = json.loads(Path(args.esphome_json).read_text())
    do_send = not args.no_send
    do_receive = not args.no_receive
    device_keys = ["bk7231n", "t1"] if args.device == "all" else [args.device]
    frames = make_frames()
    results = {"run_at": datetime.now(timezone.utc).isoformat(), "mqtt_receive_topic": mqtt.get("receive"), "devices": {}}
    for key in device_keys:
        host = esphome_cfg.get(key)
        if not host:
            print(f"skip {key}: no host", file=sys.stderr)
            continue
        try:
            socket.create_connection((host, 80), timeout=3).close()
        except OSError as exc:
            print(f"skip {key} ({host}): not reachable ({exc})", file=sys.stderr)
            continue
        run_device(key, host, mqtt, frames, args.repeats, do_send, do_receive, args.timeout, results["devices"])
    print("\n=== SUMMARY (mean abs rel error) ===")
    for label, dev in results["devices"].items():
        print(f"{label}:")
        for entry in dev.get("send", []):
            maes = [r["metrics"]["mean_abs_rel_error"] for r in entry["runs"] if r["metrics"]["mean_abs_rel_error"] is not None]
            avg = (sum(maes) / len(maes)) if maes else None
            print(f"  send  {entry['pattern']}: {fmt_pct(avg)}")
        for entry in dev.get("receive", []):
            maes = [r["metrics"]["mean_abs_rel_error"] for r in entry["runs"] if r["metrics"]["mean_abs_rel_error"] is not None]
            avg = (sum(maes) / len(maes)) if maes else None
            print(f"  recv  {entry['pattern']}: {fmt_pct(avg)}")
    if args.out:
        out_path = Path(args.out)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        out_path = Path("analysis") / f"tuya-s18-timing-{stamp}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2))
    print(f"\nresults written to {out_path}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
