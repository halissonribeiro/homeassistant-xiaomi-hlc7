"""CS2 link layer against a fake camera on loopback (lossy, reordering UDP)."""

import random
import socket
import struct
import threading
import time

from custom_components.xiaomi_hlc7 import xiaomi_p2p as p2p


def _old_split_nals(annexb: bytes) -> list[bytes]:
    nals, i, n, start = [], 0, len(annexb), -1
    while i + 3 <= n:
        if annexb[i] == 0 and annexb[i + 1] == 0 and (
            annexb[i + 2] == 1 or (i + 4 <= n and annexb[i + 2] == 0 and annexb[i + 3] == 1)
        ):
            sc = 3 if annexb[i + 2] == 1 else 4
            if start >= 0:
                nals.append(annexb[start:i])
            start = i + sc
            i += sc
            continue
        i += 1
    if start >= 0 and start < n:
        nals.append(annexb[start:])
    return [nal.rstrip(b"\x00") or nal for nal in nals if nal]


def test_split_nals_matches_reference():
    rnd = random.Random(1)
    for _ in range(200):
        parts = []
        for _ in range(rnd.randint(1, 6)):
            body = bytes(rnd.choice((0, 0, 1, 2, 3, 0x40, 0x26)) for _ in range(rnd.randint(2, 40)))
            parts.append(rnd.choice((b"\x00\x00\x01", b"\x00\x00\x00\x01")) + b"\x26" + body.lstrip(b"\x00"))
        buf = b"".join(parts)
        ref = _old_split_nals(buf)
        if any(not nal.strip(b"\x00") for nal in ref):
            continue  # all-zero "NAL" (zeros between start codes): not real data
        assert p2p.split_nals(buf) == ref, buf


def test_keyframe_detection():
    key = p2p.MediaPacket(p2p.CODEC_H265, 1, 0, 0, b"\x00\x00\x00\x01\x40\x01xx\x00\x00\x00\x01\x26\x01yy")
    p = p2p.MediaPacket(p2p.CODEC_H265, 2, 0, 0, b"\x00\x00\x00\x01\x02\x01zz")
    assert key.keyframe and not p.keyframe
    assert key.nals() is key.nals()  # parsed once


def _records(*payloads: bytes) -> bytes:
    return b"".join(struct.pack(">I", len(x)) + x for x in payloads)


def test_channel_small_record_is_released_at_once():
    ch = p2p._Channel(0, 10)
    ch.push(_records(b"\x01\x02\x03\x04"))  # old code waited for more data
    assert ch.q.get_nowait() == b"\x01\x02\x03\x04"


def test_channel_reorders_and_acks_duplicates():
    ch = p2p._Channel(16, 100)
    data = _records(*(bytes([i]) * 10 for i in range(5)))
    chunks = [data[i : i + 7] for i in range(0, len(data), 7)]
    assert ch.push_seq(1, chunks[1]) == 0  # parked
    assert ch.push_seq(1, chunks[1]) == 0  # duplicate, still ACKed
    assert ch.push_seq(0, chunks[0]) == 2
    assert ch.push_seq(0, chunks[0]) == 0  # late retransmission
    for i, c in enumerate(chunks[2:], 2):
        ch.push_seq(i, c)
    assert [ch.q.get_nowait() for _ in range(5)] == [bytes([i]) * 10 for i in range(5)]


def test_media_channel_drops_instead_of_failing():
    ch = p2p._Channel(0, 2, drop_when_full=True)
    ch.push(_records(b"a", b"b", b"c"))
    assert ch.dropped == 1 and ch.q.qsize() == 2


class FakeCamera:
    """Answers the CS2 handshake and streams DRW records on channel 2."""

    def __init__(self, records, loss=0.1, reorder=0.1, seed=7):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.records = records
        self.rnd = random.Random(seed)
        self.loss, self.reorder = loss, reorder
        self.acked: set[int] = set()
        self.ack_datagrams = 0
        self.sent = 0
        self.peer = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        threading.Thread(target=self._rx, daemon=True).start()

    def _rx(self):
        self.sock.settimeout(0.05)
        while not self.stop.is_set():
            try:
                buf, addr = self.sock.recvfrom(2048)
            except TimeoutError:
                continue
            kind = buf[1]
            if kind == p2p.MSG_LAN_SEARCH:
                self.sock.sendto(bytes([0xF1, p2p.MSG_PUNCH]) + bytes(18), addr)
            elif kind == p2p.MSG_PUNCH:
                self.sock.sendto(bytes([0xF1, p2p.MSG_RDY_UDP]) + bytes(18), addr)
                self.peer = addr
                threading.Thread(target=self._tx, daemon=True).start()
            elif kind == p2p.MSG_DRW_ACK and buf[5] == 2:
                n = struct.unpack(">H", buf[6:8])[0]
                assert struct.unpack(">H", buf[2:4])[0] == 4 + 2 * n
                with self.lock:
                    self.acked.update(struct.unpack(f">{n}H", buf[8 : 8 + 2 * n]))
                self.ack_datagrams += 1

    def _drw(self, seq, chunk):
        return bytes([0xF1, p2p.MSG_DRW]) + struct.pack(">H", 4 + len(chunk)) + bytes([0xD1, 2]) + struct.pack(">H", seq) + chunk

    def _tx(self):
        stream = _records(*self.records)
        chunks = [stream[i : i + 1024] for i in range(0, len(stream), 1024)]
        held = None
        for seq, chunk in enumerate(chunks):
            pkt = self._drw(seq, chunk)
            self.sent += 1
            if self.rnd.random() < self.loss:
                continue
            if held is None and self.rnd.random() < self.reorder:
                held = pkt
                continue
            self.sock.sendto(pkt, self.peer)
            if held:
                self.sock.sendto(held, self.peer)
                held = None
        if held:
            self.sock.sendto(held, self.peer)
        # Retransmit whatever is still unacked, like the camera does.
        while not self.stop.is_set():
            with self.lock:
                missing = [s for s in range(len(chunks)) if s not in self.acked]
            if not missing:
                return
            for s in missing[:64]:
                self.sock.sendto(self._drw(s, chunks[s]), self.peer)
            time.sleep(0.03)


def test_lossy_udp_stream_arrives_complete_and_in_order(monkeypatch):
    rnd = random.Random(3)
    records = [bytes(rnd.getrandbits(8) for _ in range(rnd.randint(500, 30000))) for _ in range(60)]
    cam = FakeCamera(records)
    monkeypatch.setattr(p2p, "CS2_PORT", cam.port)
    conn = p2p.Cs2Conn("127.0.0.1", timeout=3)
    try:
        got = [conn.channels[2].q.get(timeout=5) for _ in range(len(records))]
        assert got == records
        assert conn.stats.out_of_order > 0  # loss happened and was repaired
        assert cam.ack_datagrams < conn.stats.drw  # ACKs were batched
        assert wait_for(lambda: len(cam.acked) == cam.sent)
    finally:
        cam.stop.set()
        conn.close()


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_tcp_session_survives_idle_and_pings(monkeypatch):
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    port = udp.getsockname()[1]
    srv = socket.socket()
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    pings = []

    def camera():
        for reply in (p2p.MSG_PUNCH, p2p.MSG_RDY_TCP):
            _, addr = udp.recvfrom(2048)
            udp.sendto(bytes([0xF1, reply]) + bytes(18), addr)
        conn, _ = srv.accept()
        conn.settimeout(0.1)
        rec = _records(b"hello")
        drw = bytes([0xF1, p2p.MSG_DRW]) + struct.pack(">H", 4 + len(rec)) + bytes([0xD1, 2, 0, 0]) + rec
        framed = struct.pack(">H", len(drw)) + b"\x68" + bytes(5) + drw
        time.sleep(1.5)  # idle for longer than the socket timeout
        conn.sendall(framed[:11])
        time.sleep(1.2)  # a frame split across segments, stalled mid-body
        conn.sendall(framed[11:])
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            try:
                data = conn.recv(256)
            except TimeoutError:
                continue
            if bytes([0xF1, p2p.MSG_PING]) in data:
                pings.append(1)
        conn.close()

    threading.Thread(target=camera, daemon=True).start()
    monkeypatch.setattr(p2p, "CS2_PORT", port)
    conn = p2p.Cs2Conn("127.0.0.1", timeout=3)
    try:
        assert conn.protocol == "cs2+tcp"
        assert conn.channels[2].q.get(timeout=5) == b"hello"
        assert conn.err is None
        assert wait_for(lambda: pings, 3), "no keepalive ping"
    finally:
        conn.close()
        srv.close()
        udp.close()
