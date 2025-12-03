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

HOST = os.environ.get("RECEIVER_HOST", "127.0.0.1")
PORT = int(os.environ.get("RECEIVER_PORT", "5001"))

# TCP Plateau Constants
INITIAL_CWND = 10                # Initial congestion window
INITIAL_SSTHRESH = 64            # Initial slow start threshold
PATIENCE_LIMIT = 50              # ACKs to wait before unfreezing (approx 1-2 RTTs)
MULTIPLICATIVE_DECREASE = 0.7   # Gentler than Reno's 0.5
MIN_CWND = 2                     # Minimum window size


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


class TCPPlateau:
    """
    TCP Plateau - A noise-tolerant variation of TCP Reno.
    
    Standard Reno is manic-depressive: always aggressively growing or crashing.
    TCP Plateau introduces a third state: The Freeze.
    
    On first loss, instead of cutting cwnd, we "freeze" and wait to see if
    traffic continues flowing. Only on a second loss during the freeze do we
    cut the window. This handles random background loss gracefully.
    
    States:
        - Normal: Standard AIMD growth (cwnd += 1/cwnd per ACK)
        - Frozen: Hold cwnd steady, wait for patience_counter ACKs
        - If loss during freeze: Real congestion, cut cwnd
    
    Visual comparison:
        Reno (Sawtooth):    /\    /\    /\
                           /  \  /  \  /  \
        Plateau (Stairs):       ____/
                           ____/
                          /
    """
    
    def __init__(self):
        # Core congestion control state
        self.cwnd: float = INITIAL_CWND           # Congestion window (packets)
        self.ssthresh: float = INITIAL_SSTHRESH   # Slow start threshold
        
        # Plateau-specific state
        self.frozen: bool = False                 # Are we in "wait and see" mode?
        self.patience_counter: int = 0            # ACKs remaining before unfreezing
        
        # Statistics
        self.total_acks: int = 0
        self.total_losses: int = 0
        self.freeze_count: int = 0                # How many times we've frozen
    
    def on_ack(self) -> None:
        """
        Process a successful ACK.
        
        If frozen: Don't grow, just count down patience.
        If not frozen: Standard Reno growth (slow start or congestion avoidance).
        """
        self.total_acks += 1
        
        if self.frozen:
            # We are in the Plateau. Don't grow. Just observe.
            self.patience_counter -= 1
            
            # If we survived the plateau without more loss, unfreeze!
            if self.patience_counter <= 0:
                self.frozen = False
                # Resume normal growth
        else:
            # Standard AIMD growth
            if self.cwnd < self.ssthresh:
                # Slow start: exponential growth
                self.cwnd += 1
            else:
                # Congestion avoidance: linear growth
                self.cwnd += 1.0 / self.cwnd
    
    def on_loss(self) -> None:
        """
        Handle packet loss (triple duplicate ACK).
        
        First loss: Don't panic! Just freeze and wait.
        Second loss (during freeze): Real congestion, cut cwnd.
        """
        self.total_losses += 1
        
        if not self.frozen:
            # FIRST LOSS: Don't panic. Just Freeze.
            self.frozen = True
            self.patience_counter = PATIENCE_LIMIT
            self.freeze_count += 1
            # We treat this window size as the "suspect" limit
            # But we don't cut yet!
        else:
            # SECOND LOSS (While Frozen): It's real congestion. Cut.
            self.ssthresh = max(self.cwnd * MULTIPLICATIVE_DECREASE, MIN_CWND)
            self.cwnd = self.ssthresh
            self.frozen = False
            self.patience_counter = 0
    
    def on_timeout(self) -> None:
        """
        Handle timeout - this is always serious.
        
        Timeout means no ACKs at all, so it's definitely congestion.
        Reset to slow start like standard TCP.
        """
        self.total_losses += 1
        
        # Timeout is always real congestion
        self.ssthresh = max(self.cwnd / 2, MIN_CWND)
        self.cwnd = 1.0  # Back to slow start
        self.frozen = False
        self.patience_counter = 0
    
    def get_cwnd(self) -> int:
        """Return current cwnd as integer packets."""
        return max(1, int(self.cwnd))
    
    def get_stats(self) -> Dict[str, float]:
        """Return current TCP Plateau state for debugging."""
        return {
            "cwnd": self.cwnd,
            "ssthresh": self.ssthresh,
            "frozen": self.frozen,
            "patience": self.patience_counter,
            "acks": self.total_acks,
            "losses": self.total_losses,
            "freezes": self.freeze_count,
        }


def main() -> None:
    """Run TCP Plateau congestion control sender."""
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
    print("Using TCP Plateau - Noise-tolerant AIMD with Freeze state")

    start = time.time()
    rtt_samples: List[float] = []

    # TCP Plateau controller
    plateau = TCPPlateau()
    
    # Sliding window state
    window_base: int = 0                 # Index of oldest unacked packet
    next_seq_num: int = 0                # Index of next packet to send
    send_times: Dict[int, float] = {}    # Send time for RTT calculation
    acked: Dict[int, bool] = {}          # Track acknowledged packets
    retry_counts: Dict[int, int] = {}    # Track retries per packet
    
    # Duplicate ACK tracking
    last_ack_id: int = -1
    dup_ack_count: int = 0

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(ACK_TIMEOUT)
        addr = (HOST, PORT)

        while window_base < len(transfers):
            cwnd = plateau.get_cwnd()
            
            # Send packets within the congestion window
            while next_seq_num < len(transfers) and next_seq_num < window_base + cwnd:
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
                    stats = plateau.get_stats()
                    print(f"\nTCP Plateau Final: cwnd={stats['cwnd']:.1f}, "
                          f"freezes={stats['freezes']}, losses={stats['losses']}")
                    print_metrics(total_bytes, duration, rtt_samples)
                    return

                if msg.startswith("ack"):
                    # Check for duplicate ACK
                    if ack_id == last_ack_id:
                        dup_ack_count += 1
                        
                        if dup_ack_count == 3:
                            # Triple duplicate ACK - loss detected
                            stats = plateau.get_stats()
                            if plateau.frozen:
                                print(f"Loss while frozen! Real congestion. Cutting cwnd.")
                            else:
                                print(f"Loss detected. Freezing at cwnd={stats['cwnd']:.1f}")
                            
                            plateau.on_loss()
                            
                            # Retransmit the lost packet
                            if window_base < len(transfers):
                                r_seq_id, r_payload = transfers[window_base]
                                pkt = make_packet(r_seq_id, r_payload)
                                sock.sendto(pkt, addr)
                                send_times[window_base] = time.time()
                                retry_counts[window_base] = retry_counts.get(window_base, 0) + 1
                            
                            dup_ack_count = 0
                    else:
                        # New ACK received
                        dup_ack_count = 0
                        last_ack_id = ack_id
                        
                        # Mark packets as acknowledged and calculate RTT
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
                        packets_acked = 0
                        while window_base < len(transfers) and acked.get(window_base, False):
                            send_times.pop(window_base, None)
                            retry_counts.pop(window_base, None)
                            acked.pop(window_base, None)
                            window_base += 1
                            packets_acked += 1
                        
                        # Update TCP Plateau state for each ACK
                        for _ in range(packets_acked):
                            plateau.on_ack()

            except socket.timeout:
                # Timeout - always serious
                stats = plateau.get_stats()
                print(f"Timeout! cwnd={stats['cwnd']:.1f}, frozen={stats['frozen']}")
                
                plateau.on_timeout()
                
                # Retransmit from window_base
                if window_base < len(transfers):
                    retry_counts[window_base] = retry_counts.get(window_base, 0) + 1
                    
                    if retry_counts[window_base] > MAX_TIMEOUTS:
                        raise RuntimeError(
                            f"Receiver did not respond for seq={transfers[window_base][0]} "
                            f"(max retries exceeded)"
                        )
                    
                    # Reset next_seq_num to retransmit from window_base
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
                    stats = plateau.get_stats()
                    print(f"\nTCP Plateau Final: cwnd={stats['cwnd']:.1f}, "
                          f"freezes={stats['freezes']}, losses={stats['losses']}")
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
