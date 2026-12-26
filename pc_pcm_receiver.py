"""
PC Receiver for ESP32-S3 Binary PCM16 Stream + Packet Loss Measurement.
Directly integrates D:\protocol.py (PacketParser, MAGIC=0xAA55, <HHIH + CRC16).

Outputs produced for sharing / verification:
  1. --raw-stream : Exact raw UART binary stream (55 AA + seq + ts + len + PCM16 + CRC16)
                    -> Feed directly into D:\protocol.py PacketParser to verify seqid & rebuild WAV.
  2. --pcm        : Pure raw PCM16 stream (signed 16-bit little-endian, 16 kHz, Mono).
  3. --wav        : Standard WAV audio file (16 kHz, 16-bit, Mono).
  4. --csv        : Per-packet log (seq, timestamp_us, delta_ts_us, lost, bad_crc, loss_rate_pct).

Usage:
    python pc_pcm_receiver.py --port COM8 --baud 921600 --duration 10
    python pc_pcm_receiver.py --verify-raw raw_esp32_stream.bin
    python pc_pcm_receiver.py --self-test
"""

import argparse
import csv
import math
import os
import struct
import sys
import time
import wave

# Load D:\protocol.py directly
PROTOCOL_DIR = r"D:\\"
if PROTOCOL_DIR not in sys.path:
    sys.path.insert(0, PROTOCOL_DIR)

import protocol  # noqa: E402

SAMPLE_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2          # PCM16 = 2 bytes/sample
EXPECTED_PAYLOAD = 2048   # 1024 samples * 2 bytes
EXPECTED_DT_US = 64000    # 1024 / 16000 s = 64 ms


def run_self_test() -> None:
    """Offline test verifying integration with D:\\protocol.py (loss, wrap, CRC, noise)."""
    parser = protocol.PacketParser()
    pcm_silence = b"\x00\x01" * 1024  # 2048 bytes

    stream = bytearray()
    stream += b"\xff\x00noise_before_magic"
    stream += protocol.build_packet(65534, 100000, pcm_silence)
    stream += protocol.build_packet(65535, 164000, pcm_silence)
    bad = bytearray(protocol.build_packet(1, 292000, pcm_silence))
    bad[15] ^= 0xFF
    stream += bad
    stream += protocol.build_packet(2, 356000, pcm_silence)

    got = []
    for i in range(0, len(stream), 317):
        got.extend(parser.feed(bytes(stream[i:i + 317])))

    seqs = [p[0] for p in got]
    assert seqs == [65534, 65535, 2], f"Unexpected seqs: {seqs}"
    assert parser.lost == 2, f"Expected lost=2, got {parser.lost}"
    assert parser.bad_crc >= 1, f"Expected bad_crc>=1, got {parser.bad_crc}"
    assert all(len(p[2]) == EXPECTED_PAYLOAD for p in got)
    print(
        f"[SELF-TEST PASS] Parsed seqs={seqs}, lost={parser.lost}, "
        f"bad_crc={parser.bad_crc}, dropped_bytes={parser.dropped_bytes}"
    )


def verify_raw_stream(raw_path: str, out_wav: str = "") -> None:
    """Replay a saved raw UART binary stream through D:\\protocol.py to verify seqid, CRC, and WAV."""
    with open(raw_path, "rb") as f:
        data = f.read()

    parser = protocol.PacketParser()
    packets = parser.feed(data)
    seqs = [p[0] for p in packets]
    dts = [(packets[i + 1][1] - packets[i][1]) & 0xFFFFFFFF for i in range(len(packets) - 1)]

    pcm_chunks = [p[2] for p in packets]
    pcm_bytes = b"".join(pcm_chunks)
    sample_count = len(pcm_bytes) // SAMPLE_WIDTH

    if out_wav and sample_count > 0:
        with wave.open(out_wav, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm_bytes)

    expected_total = len(packets) + parser.lost
    loss_pct = (parser.lost / expected_total * 100.0) if expected_total else 0.0
    print(f"=== VERIFY RAW STREAM: {os.path.abspath(raw_path)} ===")
    print(f"File size       : {len(data)} bytes")
    print(f"Valid packets   : {len(packets)}")
    if seqs:
        print(f"Seq range       : {seqs[0]} -> {seqs[-1]}")
    if dts:
        print(f"Delta ts_us     : min={min(dts)}, max={max(dts)}")
    print(f"Lost packets    : {parser.lost} ({loss_pct:.4f}%)")
    print(f"Bad CRC         : {parser.bad_crc}")
    print(f"Dropped bytes   : {parser.dropped_bytes}")
    print(f"Audio duration  : {sample_count / SAMPLE_RATE:.2f} s ({sample_count} samples)")
    if out_wav:
        print(f"Rebuilt WAV     : {os.path.abspath(out_wav)}")


def run_receiver(
    port: str,
    baud: int,
    duration: float,
    wav_path: str,
    pcm_path: str,
    raw_stream_path: str,
    csv_path: str,
    fill_loss_silence: bool,
    reset_board: bool,
) -> None:
    import serial

    print(f"Opening {port} @ {baud} baud...")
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

    if reset_board:
        ser.dtr = False
        ser.rts = True
        time.sleep(0.1)
        ser.rts = False
        # Wait briefly for ROM boot (~0.3s) and flush ROM bytes
        time.sleep(0.35)

    ser.reset_input_buffer()

    parser = protocol.PacketParser()
    rx_packets = 0
    total_samples = 0
    raw_bytes_total = 0
    prev_ts = None
    prev_lost_total = 0
    first_seq = None
    last_seq = None
    min_dt = None
    max_dt = None
    sample_min = None
    sample_max = None
    sample_sum = 0.0
    sample_sq_sum = 0.0

    t_start = time.time()
    last_report = t_start

    print(f"Streaming PCM16 from {port} (Ctrl+C to stop)...")
    if duration > 0:
        print(f"Auto-stop after {duration:.1f}s")

    try:
        with (
            wave.open(wav_path, "wb") as wf,
            open(pcm_path, "wb") as pf,
            open(raw_stream_path, "wb") as rf,
            open(csv_path, "w", newline="", encoding="utf-8") as cf,
        ):
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(SAMPLE_RATE)

            writer = csv.writer(cf)
            writer.writerow([
                "pc_elapsed_s",
                "seq",
                "timestamp_us",
                "delta_ts_us",
                "payload_bytes",
                "lost_this_step",
                "total_rx",
                "total_lost",
                "loss_rate_pct",
                "bad_crc",
                "dropped_bytes",
            ])

            while True:
                now = time.time()
                if duration > 0 and (now - t_start) >= duration:
                    break

                chunk = ser.read(4096)
                if chunk:
                    rf.write(chunk)
                    raw_bytes_total += len(chunk)

                    packets = parser.feed(chunk)
                    for seq, ts_us, payload in packets:
                        if len(payload) == 0 or (len(payload) % SAMPLE_WIDTH != 0):
                            continue

                        lost_this_step = parser.lost - prev_lost_total
                        prev_lost_total = parser.lost

                        dt_us = 0 if prev_ts is None else ((ts_us - prev_ts) & 0xFFFFFFFF)
                        if prev_ts is not None:
                            min_dt = dt_us if min_dt is None else min(min_dt, dt_us)
                            max_dt = dt_us if max_dt is None else max(max_dt, dt_us)
                        prev_ts = ts_us

                        if first_seq is None:
                            first_seq = seq
                        last_seq = seq

                        rx_packets += 1
                        n_samp = len(payload) // SAMPLE_WIDTH
                        total_samples += n_samp

                        # Audio stats
                        samples = struct.unpack(f"<{n_samp}h", payload)
                        mn = min(samples)
                        mx = max(samples)
                        sample_min = mn if sample_min is None else min(sample_min, mn)
                        sample_max = mx if sample_max is None else max(sample_max, mx)
                        sample_sum += sum(samples)
                        sample_sq_sum += sum(s * s for s in samples)

                        if fill_loss_silence and lost_this_step > 0:
                            pad = b"\x00" * (lost_this_step * len(payload))
                            wf.writeframes(pad)
                            pf.write(pad)
                        wf.writeframes(payload)
                        pf.write(payload)

                        expected_total = rx_packets + parser.lost
                        loss_pct = (parser.lost / expected_total * 100.0) if expected_total else 0.0

                        writer.writerow([
                            f"{time.time() - t_start:.3f}",
                            seq,
                            ts_us,
                            dt_us,
                            len(payload),
                            lost_this_step,
                            rx_packets,
                            parser.lost,
                            f"{loss_pct:.4f}",
                            parser.bad_crc,
                            parser.dropped_bytes,
                        ])

                        if lost_this_step > 0:
                            print(
                                f"  [LOSS] seq={seq}, lost={lost_this_step}, "
                                f"dt_us={dt_us} (expected {(lost_this_step + 1) * EXPECTED_DT_US}), "
                                f"bad_crc={parser.bad_crc}"
                            )

                if now - last_report >= 1.0:
                    last_report = now
                    expected_total = rx_packets + parser.lost
                    loss_pct = (parser.lost / expected_total * 100.0) if expected_total else 0.0
                    print(
                        f"[{now - t_start:5.1f}s] RX={rx_packets} | Seq={first_seq}..{last_seq} | "
                        f"Lost={parser.lost} ({loss_pct:.3f}%) | BadCRC={parser.bad_crc} | "
                        f"DropB={parser.dropped_bytes}"
                    )
    except KeyboardInterrupt:
        print("\nStopped by user.")
    finally:
        ser.close()

    elapsed = time.time() - t_start
    expected_total = rx_packets + parser.lost
    loss_pct = (parser.lost / expected_total * 100.0) if expected_total else 0.0
    mean = (sample_sum / total_samples) if total_samples else 0.0
    var = max(0.0, (sample_sq_sum / total_samples) - mean * mean) if total_samples else 0.0
    rms_ac = math.sqrt(var)

    print("\n================ SUMMARY ================")
    print(f"Elapsed time    : {elapsed:.2f} s")
    print(f"Raw UART bytes  : {raw_bytes_total} bytes")
    print(f"Packets RX OK   : {rx_packets} (seq {first_seq} -> {last_seq})")
    print(f"Packets Lost    : {parser.lost} ({loss_pct:.4f}%)")
    print(f"Bad CRC         : {parser.bad_crc}")
    print(f"Dropped bytes   : {parser.dropped_bytes}")
    print(f"Delta ts_us     : min={min_dt}, max={max_dt}")
    print(f"Audio stats     : min={sample_min}, max={sample_max}, mean={mean:.2f}, rms_ac={rms_ac:.2f}")
    print(f"Audio duration  : {total_samples / SAMPLE_RATE:.2f} s ({total_samples} samples)")
    print(f"Raw stream (.bin): {os.path.abspath(raw_stream_path)}")
    print(f"Raw PCM (.pcm)  : {os.path.abspath(pcm_path)}")
    print(f"WAV file (.wav) : {os.path.abspath(wav_path)}")
    print(f"CSV log (.csv)  : {os.path.abspath(csv_path)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="ESP32-S3 Binary PCM Receiver + Packet Loss Monitor")
    ap.add_argument("--port", default="COM8", help="Serial port (default: COM8)")
    ap.add_argument("--baud", type=int, default=921600, help="Baudrate (default: 921600)")
    ap.add_argument("--duration", type=float, default=10.0, help="Seconds to record (0 = until Ctrl+C)")
    ap.add_argument("--wav", default="pcm_capture.wav", help="Output WAV file")
    ap.add_argument("--pcm", default="pcm_raw_16k_mono_s16le.pcm", help="Output raw PCM16 file")
    ap.add_argument("--raw-stream", default="raw_esp32_stream.bin", help="Output raw framed UART stream (.bin)")
    ap.add_argument("--csv", default="packet_loss_log.csv", help="Output CSV metrics file")
    ap.add_argument("--no-fill-silence", action="store_true", help="Do not pad silence on lost packets")
    ap.add_argument("--reset", action="store_true", help="Reset ESP32 via RTS before starting capture")
    ap.add_argument("--verify-raw", default="", help="Verify a saved raw_esp32_stream.bin with D:\\protocol.py")
    ap.add_argument("--rebuild-wav", default="", help="Optional WAV output when using --verify-raw")
    ap.add_argument("--self-test", action="store_true", help="Run offline protocol integration test")
    args = ap.parse_args()

    if args.self_test:
        run_self_test()
    elif args.verify_raw:
        verify_raw_stream(args.verify_raw, out_wav=args.rebuild_wav)
    else:
        run_receiver(
            port=args.port,
            baud=args.baud,
            duration=args.duration,
            wav_path=args.wav,
            pcm_path=args.pcm,
            raw_stream_path=args.raw_stream,
            csv_path=args.csv,
            fill_loss_silence=not args.no_fill_silence,
            reset_board=args.reset,
        )


if __name__ == "__main__":
    main()
