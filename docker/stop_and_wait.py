from __future__ import annotations

import os
import socket
import sys
import time
from typing import List, Tuple

PACKET_SIZE = 1024
SEQ_ID_SIZE = 4
MSS = PACKET_SIZE - SEQ_ID_SIZE
ACK_TIMEOUT = 1.0
MAX_TIMEOUTS = 5

HOST = os.environ.get("RECEIVER_HOST", "127.0.0.1")
PORT = int(os.environ.get("RECEIVER_PORT", "5001"))

def verify_transfer() -> bool:
    """Verify the received file matches the original."""
    # Get original file path
    original_file = (
        os.environ.get("TEST_FILE") or os.environ.get("PAYLOAD_FILE") or "/hdd/file.zip"
    )

    basename = os.path.basename(original_file)
    if "." in basename:
        name, ext = basename.rsplit(".", 1)
        received_basename = f"{name}_received.{ext}"
    else:
        received_basename = f"{basename}_received"

    received_file = f"/hdd/{received_basename}"

    if not os.path.exists(received_file):
        print(f"✗ Received file not found: {received_file}")
        return False

    original_size = os.path.getsize(original_file)
    received_size = os.path.getsize(received_file)

    if original_size != received_size:
        print(
            f"✗ Size mismatch: original={original_size:,}, received={received_size:,}"
        )
        return False

    with open(original_file, "rb") as f1, open(received_file, "rb") as f2:
        if f1.read() == f2.read():
            print(f"✓ Transfer verified! {original_size:,} bytes sent successfully.")
            return True
        else:
            print("✗ Content mismatch")
            return False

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
    """Run the stop-and-wait sender."""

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

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(ACK_TIMEOUT)
        addr = (HOST, PORT)

        for seq_id, payload in transfers:
            pkt = make_packet(seq_id, payload)
            #print(f"Sending seq={seq_id}, bytes={len(payload)}")

            retries = 0
            while True:
                send_time = time.time()
                sock.sendto(pkt, addr)

                try:
                    ack_pkt, _ = sock.recvfrom(PACKET_SIZE)
                except socket.timeout:
                    retries += 1
                    if retries > MAX_TIMEOUTS:
                        raise RuntimeError(
                            f"Receiver did not respond for seq={seq_id} (max retries exceeded)")
                    print(f"Timeout waiting for ACK (seq={seq_id}). Retrying ({retries}/{MAX_TIMEOUTS})...")
                    continue

                ack_id, msg = parse_ack(ack_pkt)
                #print(f"Received {msg.strip()} for ack_id={ack_id}")

                if msg.startswith("fin"):
                    fin_ack = make_packet(ack_id, b"FIN/ACK")
                    sock.sendto(fin_ack, addr)
                    duration = max(time.time() - start, 1e-6)
                    #print_metrics(total_bytes, duration, rtt_samples)
                    return

                if msg.startswith("ack") and ack_id >= seq_id + len(payload):
                    if payload:
                        rtt = time.time() - send_time
                        rtt_samples.append(rtt)
                    break
                else:
                    print(f"Unexpected ACK (ack_id={ack_id}) for seq={seq_id}.")

        while True:
            ack_pkt, _ = sock.recvfrom(PACKET_SIZE)
            ack_id, msg = parse_ack(ack_pkt)
            if msg.startswith("fin"):
                fin_ack = make_packet(ack_id, b"FIN/ACK")
                sock.sendto(fin_ack, addr)
                duration = max(time.time() - start, 1e-6)
                print_metrics(total_bytes, duration, rtt_samples)
                verify_transfer()
                return


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
