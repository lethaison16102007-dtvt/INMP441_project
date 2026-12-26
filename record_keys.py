"""
Keystroke PCM Dataset Recorder & Merger for ESP32-S3 (INMP441 + D:\protocol.py).

Records binary PCM16 streams on COM8 @ 921600 for keys: a, k, l, s, space.
Outputs per key in D:\ESP\inmp441_project\key_dataset\:
  - key_<name>_stream.bin : Exact raw UART binary stream from ESP32-S3 (55 AA + seq + ts + PCM16 + CRC16)
  - key_<name>.pcm        : Pure raw PCM16 (signed int16 LE, 16 kHz, Mono)
  - key_<name>.wav        : Standard WAV (16 kHz, 16-bit, Mono)
  - key_<name>_log.csv    : Per-packet seqid / timestamp / packet loss log

And merges all keys into combined files in D:\ESP\inmp441_project\key_dataset\:
  - all_keys_stream.bin   : Combined D:\protocol.py framed binary stream (continuous seq 0..N-1, Lost=0, BadCRC=0)
  - all_keys.pcm          : Combined raw PCM16 stream (a -> k -> l -> s -> space)
  - all_keys.wav          : Combined WAV file
  - all_keys_manifest.csv : Exact segment boundaries (key, seq_start, seq_end, sample_start, sample_end, duration_s, peak, rms)
"""

import argparse
import csv
import json
import math
import os
import struct
import sys
import time
import wave
try:
    import winsound
except ImportError:
    winsound = None

PROTOCOL_DIR = r"D:\\"
if PROTOCOL_DIR not in sys.path:
    sys.path.insert(0, PROTOCOL_DIR)

import protocol  # noqa: E402

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2
EXPECTED_PAYLOAD = 2048
KEYS_ORDER = ["a", "k", "l", "s", "space"]
DEFAULT_OUT_DIR = r"D:\ESP\inmp441_project\key_dataset"


def compute_audio_stats(pcm_bytes: bytes):
    n = len(pcm_bytes) // SAMPLE_WIDTH
    if n == 0:
        return 0, 0, 0, 0.0, 0.0
    samples = struct.unpack(f"<{n}h", pcm_bytes)
    mn = min(samples)
    mx = max(samples)
    peak = max(abs(mn), abs(mx))
    mean = sum(samples) / n
    var = max(0.0, (sum(s * s for s in samples) / n) - mean * mean)
    rms = math.sqrt(var)
    return n, mn, mx, peak, rms


def _beep(freq: int, dur_ms: int) -> None:
    if winsound is not None:
        try:
            winsound.Beep(freq, dur_ms)
        except Exception:
            pass


def record_single_key(key_name: str, port: str, baud: int, duration: float,
                      delay: float, out_dir: str, use_beep: bool = False) -> None:
    import serial

    os.makedirs(out_dir, exist_ok=True)
    raw_bin_path = os.path.join(out_dir, f"key_{key_name}_stream.bin")
    pcm_path = os.path.join(out_dir, f"key_{key_name}.pcm")
    wav_path = os.path.join(out_dir, f"key_{key_name}.wav")
    csv_path = os.path.join(out_dir, f"key_{key_name}_log.csv")
    meta_path = os.path.join(out_dir, f"key_{key_name}_meta.json")

    ser = serial.Serial(
        port=port,
        baudrate=baud,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0.05,
    )
    try:
        ser.set_buffer_size(rx_size=65536, tx_size=4096)
    except Exception:
        pass

    # Wait for user to see the "BAM DI!" cue and play start beep before capturing
    if delay > 0:
        t_wait = time.time()
        while time.time() - t_wait < delay:
            ser.read(4096)
    if use_beep:
        _beep(1200, 220)
        # Flush the beep sound tail (~0.15s) so beep does not enter the mic recording
        t_tail = time.time()
        while time.time() - t_tail < 0.15:
            ser.read(4096)
    ser.reset_input_buffer()

    parser = protocol.PacketParser()
    rx_packets = 0
    prev_ts = None
    prev_lost = 0
    first_seq = None
    last_seq = None
    min_dt = None
    max_dt = None
    pcm_all = bytearray()
    raw_bytes_total = 0

    t_start = time.time()
    print(f"[REC START] Key='{key_name}' | {port} @ {baud} | duration={duration:.1f}s")

    try:
        with (
            open(raw_bin_path, "wb") as rf,
            open(pcm_path, "wb") as pf,
            wave.open(wav_path, "wb") as wf,
            open(csv_path, "w", newline="", encoding="utf-8") as cf,
        ):
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(SAMPLE_RATE)

            writer = csv.writer(cf)
            writer.writerow([
                "pc_elapsed_s", "key", "seq", "timestamp_us", "delta_ts_us",
                "payload_bytes", "lost_this_step", "total_rx", "total_lost",
                "loss_rate_pct", "bad_crc", "dropped_bytes",
            ])

            while (time.time() - t_start) < duration:
                chunk = ser.read(4096)
                if not chunk:
                    continue
                rf.write(chunk)
                raw_bytes_total += len(chunk)

                for seq, ts_us, payload in parser.feed(chunk):
                    if len(payload) == 0 or (len(payload) % SAMPLE_WIDTH != 0):
                        continue

                    lost_step = parser.lost - prev_lost
                    prev_lost = parser.lost

                    dt_us = 0 if prev_ts is None else ((ts_us - prev_ts) & 0xFFFFFFFF)
                    if prev_ts is not None:
                        min_dt = dt_us if min_dt is None else min(min_dt, dt_us)
                        max_dt = dt_us if max_dt is None else max(max_dt, dt_us)
                    prev_ts = ts_us

                    if first_seq is None:
                        first_seq = seq
                    last_seq = seq

                    rx_packets += 1
                    pf.write(payload)
                    wf.writeframes(payload)
                    pcm_all.extend(payload)

                    exp_tot = rx_packets + parser.lost
                    loss_pct = (parser.lost / exp_tot * 100.0) if exp_tot else 0.0
                    writer.writerow([
                        f"{time.time() - t_start:.3f}", key_name, seq, ts_us, dt_us,
                        len(payload), lost_step, rx_packets, parser.lost,
                        f"{loss_pct:.4f}", parser.bad_crc, parser.dropped_bytes,
                    ])
    finally:
        ser.close()
        if use_beep:
            _beep(750, 120)
            time.sleep(0.06)
            _beep(750, 120)

    n_samp, mn, mx, peak, rms = compute_audio_stats(bytes(pcm_all))
    exp_tot = rx_packets + parser.lost
    loss_pct = (parser.lost / exp_tot * 100.0) if exp_tot else 0.0

    meta = {
        "key": key_name,
        "raw_bytes": raw_bytes_total,
        "packets_rx": rx_packets,
        "seq_start": first_seq,
        "seq_end": last_seq,
        "lost": parser.lost,
        "loss_rate_pct": round(loss_pct, 4),
        "bad_crc": parser.bad_crc,
        "dropped_bytes": parser.dropped_bytes,
        "min_dt_us": min_dt,
        "max_dt_us": max_dt,
        "samples": n_samp,
        "duration_s": round(n_samp / SAMPLE_RATE, 3),
        "min_sample": mn,
        "max_sample": mx,
        "peak": peak,
        "rms_ac": round(rms, 2),
    }
    with open(meta_path, "w", encoding="utf-8") as mf:
        json.dump(meta, mf, indent=2)

    print(f"=== KEY '{key_name}' RECORDED ===")
    print(f"  Packets RX   : {rx_packets} (seq {first_seq} -> {last_seq})")
    print(f"  Lost / CRC   : lost={parser.lost} ({loss_pct:.4f}%), bad_crc={parser.bad_crc}, dropB={parser.dropped_bytes}")
    print(f"  Delta ts_us  : min={min_dt}, max={max_dt}")
    print(f"  Audio        : {n_samp / SAMPLE_RATE:.2f}s ({n_samp} samples), min={mn}, max={mx}, peak={peak}, rms={rms:.2f}")
    print(f"  Files        : {raw_bin_path}, {pcm_path}, {wav_path}, {csv_path}")


def merge_keys(out_dir: str, keys=None) -> None:
    keys = keys or KEYS_ORDER
    all_pcm_path = os.path.join(out_dir, "all_keys.pcm")
    all_wav_path = os.path.join(out_dir, "all_keys.wav")
    all_bin_path = os.path.join(out_dir, "all_keys_stream.bin")
    manifest_csv = os.path.join(out_dir, "all_keys_manifest.csv")
    manifest_json = os.path.join(out_dir, "all_keys_manifest.json")

    merged_seq = 0
    merged_ts_us = 0
    sample_cursor = 0
    byte_cursor = 0
    manifest_rows = []
    total_pcm = bytearray()

    with (
        open(all_pcm_path, "wb") as pf_all,
        wave.open(all_wav_path, "wb") as wf_all,
        open(all_bin_path, "wb") as bf_all,
    ):
        wf_all.setnchannels(CHANNELS)
        wf_all.setsampwidth(SAMPLE_WIDTH)
        wf_all.setframerate(SAMPLE_RATE)

        for key_name in keys:
            raw_bin_path = os.path.join(out_dir, f"key_{key_name}_stream.bin")
            if not os.path.exists(raw_bin_path):
                raise FileNotFoundError(f"Missing recorded file for key '{key_name}': {raw_bin_path}")

            with open(raw_bin_path, "rb") as rf:
                raw_data = rf.read()

            parser = protocol.PacketParser()
            packets = parser.feed(raw_data)
            if not packets:
                raise RuntimeError(f"No valid packets found in {raw_bin_path}")

            key_pcm = bytearray()
            seq_start_merged = merged_seq
            sample_start = sample_cursor
            byte_start = byte_cursor

            for orig_seq, orig_ts, payload in packets:
                frame = protocol.build_packet(merged_seq, merged_ts_us, payload)
                bf_all.write(frame)
                pf_all.write(payload)
                wf_all.writeframes(payload)
                key_pcm.extend(payload)
                total_pcm.extend(payload)

                n_samp = len(payload) // SAMPLE_WIDTH
                sample_cursor += n_samp
                byte_cursor += len(payload)
                merged_seq = (merged_seq + 1) & protocol.SEQ_MASK
                merged_ts_us = (merged_ts_us + int(round(n_samp * 1_000_000 / SAMPLE_RATE))) & 0xFFFFFFFF

            seq_end_merged = (merged_seq - 1) & protocol.SEQ_MASK
            n_samp, mn, mx, peak, rms = compute_audio_stats(bytes(key_pcm))

            manifest_rows.append({
                "key": key_name,
                "orig_seq_start": packets[0][0],
                "orig_seq_end": packets[-1][0],
                "orig_lost": parser.lost,
                "orig_bad_crc": parser.bad_crc,
                "merged_seq_start": seq_start_merged,
                "merged_seq_end": seq_end_merged,
                "packet_count": len(packets),
                "sample_start": sample_start,
                "sample_end": sample_cursor,
                "pcm_byte_start": byte_start,
                "pcm_byte_end": byte_cursor,
                "start_s": round(sample_start / SAMPLE_RATE, 3),
                "end_s": round(sample_cursor / SAMPLE_RATE, 3),
                "duration_s": round(n_samp / SAMPLE_RATE, 3),
                "min_sample": mn,
                "max_sample": mx,
                "peak": peak,
                "rms_ac": round(rms, 2),
            })

    with open(manifest_csv, "w", newline="", encoding="utf-8") as cf:
        writer = csv.DictWriter(cf, fieldnames=list(manifest_rows[0].keys()))
        writer.writeheader()
        writer.writerows(manifest_rows)

    with open(manifest_json, "w", encoding="utf-8") as jf:
        json.dump(manifest_rows, jf, indent=2)

    # Independently verify the merged binary stream through D:\protocol.py
    with open(all_bin_path, "rb") as bf:
        verify_parser = protocol.PacketParser()
        verify_pkts = verify_parser.feed(bf.read())

    print("=== MERGE COMPLETE & VERIFIED WITH D:\\protocol.py ===")
    print(f"  Merged keys     : {', '.join(keys)}")
    print(f"  Total packets   : {len(verify_pkts)} (seq {verify_pkts[0][0]} -> {verify_pkts[-1][0]})")
    print(f"  Verify Lost/CRC : lost={verify_parser.lost}, bad_crc={verify_parser.bad_crc}, dropB={verify_parser.dropped_bytes}")
    print(f"  Total duration  : {sample_cursor / SAMPLE_RATE:.2f}s ({sample_cursor} samples, {len(total_pcm)} bytes)")
    print(f"  Output files    :")
    print(f"    - {all_bin_path} ({os.path.getsize(all_bin_path)} bytes)")
    print(f"    - {all_pcm_path} ({os.path.getsize(all_pcm_path)} bytes)")
    print(f"    - {all_wav_path} ({os.path.getsize(all_wav_path)} bytes)")
    print(f"    - {manifest_csv}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Record & merge keystroke PCM dataset (a, k, l, s, space)")
    ap.add_argument("--key", choices=KEYS_ORDER, help="Key to record (a, k, l, s, space)")
    ap.add_argument("--merge", action="store_true", help="Merge all 5 recorded keys into combined files")
    ap.add_argument("--port", default="COM8")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--duration", type=float, default=6.0, help="Recording duration per key in seconds (default: 6.0)")
    ap.add_argument("--delay", type=float, default=1.0, help="Initial settle delay before capture (default: 1.0)")
    ap.add_argument("--beep", action="store_true", help="Play start/stop audible beep cues on PC")
    ap.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    args = ap.parse_args()

    if args.key:
        record_single_key(args.key, args.port, args.baud, args.duration, args.delay, args.out_dir, use_beep=args.beep)
    elif args.merge:
        merge_keys(args.out_dir)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
