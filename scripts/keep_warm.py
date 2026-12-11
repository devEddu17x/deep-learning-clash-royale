#!/usr/bin/env python3
"""Wake up the AWS SageMaker endpoint and keep it warm during a live demo."""

from __future__ import annotations

import argparse
import base64
from datetime import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_API_URL = os.environ.get(
    "CLASH_API_URL",
    "https://ereazb2s3b.execute-api.us-east-1.amazonaws.com/dev",
)

# Valid 1x1 black JPEG encoded as base64 for lightweight keep-alive probes.
PROBE_JPEG_BYTES = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000"
    "ffdb004300030202030202030303030403030405"
    "0805050404050a070706080c0a0c0c0b0a0b0b0d"
    "0e12100d0e110e0b0b1016101113141515150c0f"
    "171816141812141514ffc0000b08000100010101"
    "1100ffc4001f0000010501010101010100000000"
    "000000000102030405060708090a0bffc400b510"
    "0002010303020403050504040000017d01020300"
    "041105122131410613516107227114328191a108"
    "2342b1c11552d1f02433627282090a161718191a"
    "25262728292a3435363738393a43444546474849"
    "4a535455565758595a636465666768696a737475"
    "767778797a838485868788898a92939495969798"
    "999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9ba"
    "c2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2"
    "e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9faffda"
    "0008010100003f00fb28a2800affd9"
)
PROBE_FRAME_B64 = base64.b64encode(PROBE_JPEG_BYTES).decode("ascii")


def now_label() -> str:
    return datetime.now().strftime("%H:%M:%S")


def request_json(url: str, method: str = "GET", payload: dict | None = None, timeout: int = 15) -> tuple[int, dict]:
    data = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body


def wait_until_ready(base_url: str, poll_interval: int) -> None:
    status_url = f"{base_url}/status"
    warmup_url = f"{base_url}/warmup"

    code, info = request_json(status_url, method="GET")
    state = info.get("status", "unknown")
    cur = info.get("current_copy_count", 0)
    des = info.get("desired_copy_count", 0)
    print(f"[{now_label()}] Initial GET /status ({code}): status={state} copies={cur}/{des}")

    if state == "sleeping":
        w_code, w_info = request_json(warmup_url, method="POST", payload={})
        print(f"[{now_label()}] Triggered POST /warmup ({w_code}): status={w_info.get('status')}")
    elif state == "error":
        print(f"[{now_label()}] Endpoint returned status=error: {info}", file=sys.stderr)
        sys.exit(1)

    while True:
        if state == "ready":
            print(f"[{now_label()}] Endpoint is READY (copies={cur}/{des}).")
            return
        if state == "error":
            print(f"[{now_label()}] Endpoint entered status=error: {info}", file=sys.stderr)
            sys.exit(1)

        time.sleep(poll_interval)
        code, info = request_json(status_url, method="GET")
        state = info.get("status", "unknown")
        cur = info.get("current_copy_count", 0)
        des = info.get("desired_copy_count", 0)
        print(f"[{now_label()}] Poll /status ({code}): status={state} copies={cur}/{des}")


def send_keepalive_probe(base_url: str) -> None:
    predict_url = f"{base_url}/predict"
    payload = {
        "frames": [PROBE_FRAME_B64, PROBE_FRAME_B64, PROBE_FRAME_B64, PROBE_FRAME_B64],
        "timestamp_ms": int(time.time() * 1000),
    }
    start = time.perf_counter()
    code, body = request_json(predict_url, method="POST", payload=payload, timeout=20)
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 1)
    if code == 200:
        rec = body.get("recommendation")
        model_ms = body.get("inference_ms")
        print(
            f"[{now_label()}] Keep-alive POST /predict (200) in {elapsed_ms} ms "
            f"(model={model_ms} ms, rec={rec!r})"
        )
    else:
        print(f"[{now_label()}] Keep-alive POST /predict ({code}) in {elapsed_ms} ms: {body}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Wake up the SageMaker endpoint and keep it warm for a demo."
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_API_URL,
        help="Base URL of the AWS API Gateway stage.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=240,
        help="Keep-alive interval in seconds between /predict probes (default: 240).",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=15,
        help="Polling interval in seconds while waiting for status=ready (default: 15).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Wait until the endpoint is ready and exit without running the keep-alive loop.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    base_url = args.url.rstrip("/")

    try:
        wait_until_ready(base_url, poll_interval=args.poll_interval)
        if args.once:
            return

        print(
            f"[{now_label()}] Keep-alive loop active every {args.interval}s. "
            "Press Ctrl+C when the demo ends."
        )
        while True:
            send_keepalive_probe(base_url)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(
            f"\n[{now_label()}] Stopped keep-alive. AWS Scale-to-Zero will "
            "automatically shut down the GPU instance in ~20-25 minutes ($0/h idle)."
        )


if __name__ == "__main__":
    main()
