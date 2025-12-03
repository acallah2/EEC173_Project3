from __future__ import annotations

import os
import socket
import sys
import time
from typing import Dict, List, Tuple

PACKET_SIZE = 1024
SEQ_ID_SIZE = 4
MSS = PACKET_SIZE - SEQ_ID_SIZE
ACK_TIMEOUT = 1.0
MAX_TIMEOUTS = 5
WINDOW_SIZE = 100

HOST = os.environ.get("RECEIVER_HOST", "127.0.0.1")
PORT = int(os.environ.get("RECEIVER_PORT", "5001"))


def load_payload_chunks() -> List[bytes]:
    """Identify the payload file and break it into MSS-sized chunks."""
    candidates = [
        os.environ.get("TEST_FILE"),
        os.environ.get("PAYLOAD_FILE"),
        "/hdd/file.zip",
        "file.zip",
    ]

    for path in candidates:
        if not path:
            continue
        expanded = os.path.expanduser(path)
        if os.path.exists(expanded):
            with open(expanded, "rb") as f:
                data = f.read()
            break
    else:
        print(
            "Could not find payload file (tried TEST_FILE, PAYLOAD_FILE, file.zip)",
            file=sys.stderr,
        )
        sys.exit(1)

    if not data:
        data = b"Fallback payload.\n"
    
    chunks: List[bytes] = []
    for offset in range(0, len(data), MSS):
        chunks.append(data[offset : offset + MSS])

    return chunks or [b""]


def make_packet(seq_id: int, payload: bytes) -> bytes:
    """Serialize `seq_id` and payload into the on-the-wire packet format."""
    return int.to_bytes(seq_id, SEQ_ID_SIZE, byteorder="big", signed=True) + payload


def parse_ack(packet: bytes) -> Tuple[int, str]:
    """Extract the ACK's sequence number and human-readable status string."""
    seq = int.from_bytes(packet[:SEQ_ID_SIZE], byteorder="big", signed=True)
    msg = packet[SEQ_ID_SIZE:].decode(errors="ignore")
    return seq, msg


def print_metrics(total_bytes: int, duration: float, rtt_samples: List[float]) -> None:
    """Report throughput, delay, jitter, and score to match grading scripts."""
    throughput = total_bytes / duration

    avg_delay = sum(rtt_samples) / len(rtt_samples)

    avg_jitter = (sum(abs(rtt_samples[i] - rtt_samples[i - 1]) for i in range(1, len(rtt_samples))) / (len(rtt_samples) - 1))
    
    score = (throughput / 2000) + (15 / avg_delay) + (35 / avg_jitter)

    print("\nDemo transfer complete!")
    print(f"duration={duration:.3f}s \nthroughput={throughput:.2f} bytes/sec")
    print(
        f"avg_delay={avg_delay:.6f}s \navg_jitter={avg_jitter:.6f}s\n"
    )
    print(f"{throughput:.7f},{avg_delay:.7f},{avg_jitter:.7f},{score:.7f}")


def main() -> None:
    """Run the fixed sliding window sender."""
    payload_chunks = load_payload_chunks()
    transfers: List[Tuple[int, bytes]] = []

    seq = 0
    for chunk in payload_chunks:
        transfers.append((seq, chunk))
        seq += len(chunk)

    # EOF marker (zero-length payload signals receiver shutdown)
    transfers.append((seq, b""))
    total_bytes = sum(len(chunk) for chunk in payload_chunks)

    print(f"Connecting to receiver at {HOST}:{PORT}")
    print(f"Sending {total_bytes} bytes across {len(payload_chunks)} packets (+EOF).")

    start = time.time()
    rtt_samples: List[float] = []

    window_base: int = 0  # Index of the oldest unacknowledged packet
    next_seq_num: int = 0  # Index of the next packet to send
    send_times: Dict[int, float] = {}  # Track send time for each packet in window
    acked: Dict[int, bool] = {}  # Track which packets have been acknowledged
    retry_counts: Dict[int, int] = {}  # Track retries per packet

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(ACK_TIMEOUT)
        addr = (HOST, PORT)

        while window_base < len(transfers):
            while next_seq_num < len(transfers) and next_seq_num < window_base + WINDOW_SIZE:
                seq_id, payload = transfers[next_seq_num]
                pkt = make_packet(seq_id, payload)
                send_time = time.time()
                sock.sendto(pkt, addr)
                send_times[next_seq_num] = send_time  # Use index as key
                acked[next_seq_num] = False           # Use index as key
                retry_counts[next_seq_num] = 0        # Use index as key
                next_seq_num += 1

                try:
                    ack_pkt, _ = sock.recvfrom(PACKET_SIZE)
                    ack_id, msg = parse_ack(ack_pkt)

                    if msg.startswith("fin"):
                        fin_ack = make_packet(ack_id, b"FIN/ACK")
                        sock.sendto(fin_ack, addr)
                        duration = max(time.time() - start, 1e-6)
                        print_metrics(total_bytes, duration, rtt_samples)
                        return
                    
                    if msg.startswith("ack"):
                        for idx in range(window_base, next_seq_num):
                            t_seq_id, t_pkt_payload = transfers[idx]
                            if ack_id >= t_seq_id + len(t_pkt_payload):
                                if not acked.get(idx, True):  # Only record RTT once
                                    acked[idx] = True
                                    if t_pkt_payload and retry_counts.get(idx, 0) == 0:
                                        rtt = time.time() - send_times[idx]
                                        rtt_samples.append(rtt)

                        while window_base < len(transfers) and acked.get(window_base, False):
                            if window_base in send_times:
                                del send_times[window_base]
                            if window_base in retry_counts:
                                del retry_counts[window_base]
                            if window_base in acked:
                                del acked[window_base]
                            window_base += 1
                
                except socket.timeout:
                    pass
                
                current_time = time.time()
                for idx in range(window_base, next_seq_num):
                    if not acked.get(idx, False):
                        if current_time - send_times.get(idx, current_time) >= ACK_TIMEOUT:
                            retry_counts[idx] = retry_counts.get(idx, 0) + 1
                            if retry_counts[idx] > MAX_TIMEOUTS:
                                raise RuntimeError(f"Receiver did not respond for seq={transfers[idx][0]} (max retries exceeded)")
                            
                            r_seq_id, r_payload = transfers[idx]
                            pkt = make_packet(r_seq_id, r_payload)
                            sock.sendto(pkt, addr)
                            send_times[idx] = current_time
                            print(f"Timeout waiting for ACK (seq={r_seq_id}). Retrying ({retry_counts[idx]}/{MAX_TIMEOUTS})...")
        sock.settimeout(ACK_TIMEOUT)

        while True:
            ack_pkt, _ = sock.recvfrom(PACKET_SIZE)
            ack_id, msg = parse_ack(ack_pkt)
            if msg.startswith("fin"):
                fin_ack = make_packet(ack_id, b"FIN/ACK")
                sock.sendto(fin_ack, addr)
                duration = max(time.time() - start, 1e-6)
                print_metrics(total_bytes, duration, rtt_samples)
                return


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
