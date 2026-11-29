"""RTSP server end to end with a fake streamer (no camera, no ffmpeg)."""

import asyncio
import os
import struct
import threading
import time

from custom_components.xiaomi_hlc7 import rtsp as rt
from custom_components.xiaomi_hlc7 import xiaomi_p2p as p2p

VPS = b"\x40\x01" + b"v" * 20
SPS = b"\x42\x01" + b"s" * 30
PPS = b"\x44\x01" + b"p" * 6


def annexb(*nals):
    return b"".join(b"\x00\x00\x00\x01" + n for n in nals)


class FakeStreamer:
    def __init__(self):
        self.video_codec = p2p.CODEC_H265
        self.params = {"vps": VPS, "sps": SPS, "pps": PPS}
        self.last_error = None
        self.consumers = {}

    def wait_ready(self, timeout):
        return True

    def add_consumer(self, fn):
        self.consumers[1] = fn
        threading.Thread(target=self._feed, daemon=True).start()
        return 1

    def remove_consumer(self, cid):
        self.consumers.pop(cid, None)

    def _feed(self):
        idr = b"\x26\x01" + os.urandom(5000)
        frames = [annexb(VPS, SPS, PPS, idr)] + [annexb(b"\x02\x01" + os.urandom(900)) for _ in range(9)]
        for i, f in enumerate(frames):
            fn = self.consumers.get(1)
            if not fn:
                return
            fn(p2p.MediaPacket(p2p.CODEC_H265, i, 0, 1000 + i * 50, f))
            fn(p2p.MediaPacket(p2p.CODEC_PCMA, i, 0, 1000 + i * 50, b"\xd5" * 400))
            time.sleep(0.01)


async def _session(url):
    host, port = url.split("//")[1].split("/")[0].split(":")
    r, w = await asyncio.open_connection(host, int(port))

    async def req(method, uri, extra=""):
        w.write(f"{method} {uri} RTSP/1.0\r\nCSeq: 1\r\n{extra}\r\n".encode())
        head = (await r.readuntil(b"\r\n\r\n")).decode()
        n = int(next((x.split(":")[1] for x in head.split("\r\n") if x.lower().startswith("content-length")), 0))
        body = (await r.readexactly(n)).decode() if n else ""
        return head, body

    _, sdp = await req("DESCRIBE", url)
    assert "H265/90000" in sdp and "PCMA/8000" in sdp
    await req("SETUP", url + "/trackID=0", "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
    await req("SETUP", url + "/trackID=1", "Transport: RTP/AVP/TCP;unicast;interleaved=2-3\r\n")
    await req("PLAY", url)
    video, audio, fu = [], [], b""
    while len(video) < 10:
        hdr = await asyncio.wait_for(r.readexactly(4), 3)
        assert hdr[:1] == b"$"
        pkt = await r.readexactly(struct.unpack(">H", hdr[2:])[0])
        if hdr[1] == 2:
            audio.append(struct.unpack(">I", pkt[4:8])[0])
        if hdr[1] != 0:
            continue
        marker, ts, payload = pkt[1] & 0x80, struct.unpack(">I", pkt[4:8])[0], pkt[12:]
        if (payload[0] >> 1) & 0x3F == 49:  # FU: rebuild the NAL
            if payload[2] & 0x80:
                fu = bytes([(payload[0] & 0x81) | ((payload[2] & 0x3F) << 1), payload[1]])
            fu += payload[3:]
        if marker:
            video.append(ts)
    w.close()
    return video, audio, fu


def test_rtsp_plays_video_and_audio_with_camera_clock():
    async def main():
        srv = rt.RtspServer(FakeStreamer())
        await srv.start()
        try:
            return await _session(srv.url)
        finally:
            await srv.stop()

    video, audio, idr = asyncio.run(main())
    assert len(idr) == 5002 and idr[:2] == b"\x26\x01"  # keyframe reassembled
    steps = {(b - a) & 0xFFFFFFFF for a, b in zip(video, video[1:])}
    assert steps == {50 * 90}  # 50 ms per frame at 90 kHz
    # audio timestamps follow the same camera clock (8 kHz, 400 B per packet)
    assert {(b - a) & 0xFFFFFFFF for a, b in zip(audio, audio[1:])} == {400}
