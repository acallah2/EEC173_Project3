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
INITIAL_SSTHRESH = 64  # Initial slow start threshold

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

    avg_delay = sum(rtt_samples) / len(rtt_samples) if rtt_samples else 0.001

    avg_jitter = (
        sum(abs(rtt_samples[i] - rtt_samples[i - 1]) for i in range(1, len(rtt_samples)))
        / (len(rtt_samples) - 1)
    ) if len(rtt_samples) > 1 else 0.001
    
    score = (throughput / 2000) + (15 / avg_delay) + (35 / avg_jitter)

    print("\nDemo transfer complete!")
    print(f"duration={duration:.3f}s \nthroughput={throughput:.2f} bytes/sec")
    print(f"avg_delay={avg_delay:.6f}s \navg_jitter={avg_jitter:.6f}s\n")
    print(f"{throughput:.7f},{avg_delay:.7f},{avg_jitter:.7f},{score:.7f}")


def main() -> None:
    """Run TCP Reno congestion control sender."""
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

    # TCP Reno state variables
    cwnd: float = 1.0                    # Congestion window (in packets)
    ssthresh: float = INITIAL_SSTHRESH   # Slow start threshold
    window_base: int = 0                 # Index of oldest unacked packet
    next_seq_num: int = 0                # Index of next packet to send
    send_times: Dict[int, float] = {}    # Send time for RTT calculation
    acked: Dict[int, bool] = {}          # Track acknowledged packets
    retry_counts: Dict[int, int] = {}    # Track retries per packet
    
    # Duplicate ACK tracking
    last_ack_id: int = -1
    dup_ack_count: int = 0
    
    # TCP Reno Fast Recovery state
    in_fast_recovery: bool = False

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(ACK_TIMEOUT)
        addr = (HOST, PORT)

        while window_base < len(transfers):
            # Send packets within the congestion window
            while next_seq_num < len(transfers) and next_seq_num < window_base + int(cwnd):
                seq_id, payload = transfers[next_seq_num]
                pkt = make_packet(seq_id, payload)
                sock.sendto(pkt, addr)
                send_times[next_seq_num] = time.time()
                acked[next_seq_num] = False
                retry_counts.setdefault(next_seq_num, 0)
                next_seq_num += 1

            # Wait for ACKs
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
                    # Check for duplicate ACK
                    if ack_id == last_ack_id:
                        dup_ack_count += 1
                        
                        if dup_ack_count == 3 and not in_fast_recovery:
                            # Triple duplicate ACK - Fast Retransmit & enter Fast Recovery
                            print(f"Triple duplicate ACK for seq={ack_id}. Fast retransmit!")
                            
                            # TCP Reno: set ssthresh = cwnd/2, cwnd = ssthresh + 3
                            ssthresh = max(cwnd / 2, 2)
                            cwnd = ssthresh + 3  # +3 for the 3 duplicate ACKs
                            in_fast_recovery = True
                            
                            # Retransmit the lost packet (first unacked)
                            if window_base < len(transfers):
                                r_seq_id, r_payload = transfers[window_base]
                                pkt = make_packet(r_seq_id, r_payload)
                                sock.sendto(pkt, addr)
                                send_times[window_base] = time.time()
                                retry_counts[window_base] = retry_counts.get(window_base, 0) + 1
                        
                        elif dup_ack_count > 3 and in_fast_recovery:
                            # Fast Recovery: inflate cwnd for each additional duplicate ACK
                            cwnd += 1
                    else:
                        # New ACK received
                        if in_fast_recovery:
                            # Exit Fast Recovery - "deflate" cwnd
                            cwnd = ssthresh
                            in_fast_recovery = False
                            print(f"Exiting fast recovery, cwnd={cwnd:.2f}")
                        
                        dup_ack_count = 0
                        last_ack_id = ack_id
                        
                        # Mark packets as acknowledged
                        old_window_base = window_base
                        for idx in range(window_base, next_seq_num):
                            t_seq_id, t_pkt_payload = transfers[idx]
                            expected_ack = t_seq_id + len(t_pkt_payload)
                            if ack_id >= expected_ack:
                                if not acked.get(idx, True):
                                    acked[idx] = True
                                    # Record RTT only for non-retransmitted packets
                                    if t_pkt_payload and retry_counts.get(idx, 0) == 0:
                                        rtt = time.time() - send_times[idx]
                                        rtt_samples.append(rtt)

                        # Slide window forward
                        while window_base < len(transfers) and acked.get(window_base, False):
                            send_times.pop(window_base, None)
                            retry_counts.pop(window_base, None)
                            acked.pop(window_base, None)
                            window_base += 1
                        
                        # Update cwnd based on phase (only if not in fast recovery)
                        if not in_fast_recovery:
                            packets_acked = window_base - old_window_base
                            for _ in range(packets_acked):
                                if cwnd < ssthresh:
                                    # Slow start: exponential growth
                                    cwnd += 1
                                else:
                                    # Congestion avoidance: linear growth
                                    cwnd += 1.0 / cwnd

            except socket.timeout:
                # Timeout - packet loss detected
                print(f"Timeout! cwnd={cwnd:.2f}, ssthresh={ssthresh:.2f}")
                
                # TCP Reno on timeout: set ssthresh = cwnd/2, cwnd = 1 (same as Tahoe)
                ssthresh = max(cwnd / 2, 2)
                cwnd = 1.0
                
                # Exit fast recovery if in it
                in_fast_recovery = False
                
                # Retransmit all unacked packets starting from window_base
                if window_base < len(transfers):
                    retry_counts[window_base] = retry_counts.get(window_base, 0) + 1
                    
                    if retry_counts[window_base] > MAX_TIMEOUTS:
                        raise RuntimeError(
                            f"Receiver did not respond for seq={transfers[window_base][0]} "
                            f"(max retries exceeded)"
                        )
                    
                    # Reset next_seq_num to retransmit from window_base (Go-Back-N style)
                    next_seq_num = window_base
                    
                    print(f"Retransmitting from seq={transfers[window_base][0]} "
                          f"({retry_counts[window_base]}/{MAX_TIMEOUTS})")
                
                # Reset duplicate ACK counter
                dup_ack_count = 0
                last_ack_id = -1

        # Wait for final FIN
        sock.settimeout(ACK_TIMEOUT)
        while True:
            try:
                ack_pkt, _ = sock.recvfrom(PACKET_SIZE)
                ack_id, msg = parse_ack(ack_pkt)
                if msg.startswith("fin"):
                    fin_ack = make_packet(ack_id, b"FIN/ACK")
                    sock.sendto(fin_ack, addr)
                    duration = max(time.time() - start, 1e-6)
                    print_metrics(total_bytes, duration, rtt_samples)
                    return
            except socket.timeout:
                break


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
