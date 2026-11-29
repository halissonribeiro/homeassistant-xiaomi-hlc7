"""Simulate camera -> CameraStreamer -> RtspServer -> PyAV demux (like HA stream).

Counts video packets that HA's TimestampValidator would keep (dts strictly
increasing), for camera timestamps that are good or repeated within a GOP.
Usage: python ha_pipeline_sim.py <repo> <mode: good|jitter|dup_gop|dup_pairs|capture.bin>
A capture.bin from `hlc7_test.py --record` replays a real camera (its own
timestamps and arrival spacing) instead of the synthetic stream.
"""
import asyncio, os, sys, threading, time, types, fractions
import av, numpy as np  # noqa

repo = sys.argv[1]; mode = sys.argv[2]
root = os.path.join(repo, "custom_components")
cc = types.ModuleType("custom_components"); cc.__path__ = [root]
pkg = types.ModuleType("custom_components.xiaomi_hlc7"); pkg.__path__ = [os.path.join(root, "xiaomi_hlc7")]
sys.modules.update({"custom_components": cc, "custom_components.xiaomi_hlc7": pkg})
from custom_components.xiaomi_hlc7 import streamer as st, rtsp as rt, xiaomi_p2p as p2p

FPS, GOP, SECS = 20, 58, 8

def encode():
    enc = av.CodecContext.create("libx265", "w")
    enc.width, enc.height, enc.pix_fmt = 640, 360, "yuv420p"
    enc.time_base = fractions.Fraction(1, FPS); enc.framerate = FPS
    enc.options = {"x265-params": f"keyint={GOP}:min-keyint={GOP}:bframes=0:repeat-headers=1:log-level=error"}
    out = []
    for i in range(FPS * SECS):
        img = np.zeros((360, 640, 3), np.uint8); img[:, (i * 8) % 640:(i * 8) % 640 + 40] = 255
        f = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p"); f.pts = i
        out += [bytes(p) for p in enc.encode(f)]
    out += [bytes(p) for p in enc.encode(None)]
    return out

CAPTURE = []
if mode.endswith(".bin"):
    import struct
    raw = open(os.path.expanduser(mode), "rb").read(); off = 0
    while off < len(raw):
        t, codec, seq, flags, ts, n = struct.unpack_from("<dIIIQI", raw, off); off += 32
        CAPTURE.append((t, p2p.MediaPacket(codec, seq, flags, ts, raw[off:off + n]))); off += n
    FRAMES = [1]
else:
    FRAMES = encode()

class FakeClient:
    protocol = "fake"; remote = "x"
    def __init__(self): self.i = 0; self.t0 = time.monotonic()
    def read_packet(self, timeout):
        i = self.i; self.i += 1
        if CAPTURE:
            if i >= len(CAPTURE): time.sleep(30)
            t, pkt = CAPTURE[i]
            time.sleep(max(0, self.t0 + (t - CAPTURE[0][0]) - time.monotonic()))
            return p2p.MediaPacket(pkt.codec, pkt.sequence, pkt.flags, pkt.timestamp_ms, pkt.payload)
        due = self.t0 + i / FPS
        if mode == "jitter":  # Wi-Fi/TCP bursts: in order, up to 400 ms late
            import random
            self.late = max(getattr(self, "late", 0) - 0.05, 0) if random.random() > 0.08 else random.uniform(0.2, 0.4)
            due += self.late
        time.sleep(max(0, due - time.monotonic()))
        ts = 1_700_000_000_000 + i * 50
        if mode == "dup_gop": ts = 1_700_000_000_000 + (i // GOP) * GOP * 50
        if mode == "dup_pairs": ts = 1_700_000_000_000 + (i // 2) * 100
        return p2p.MediaPacket(p2p.CODEC_H265, i, 0, ts, FRAMES[i % len(FRAMES)])
    def close(self): pass

class S(st.CameraStreamer):
    def _connect(self): return FakeClient()

s = S(None, threading.Lock(), "cn", "1", "x", keep_alive=True)
s.start()

async def main():
    srv = rt.RtspServer(s); await srv.start()
    def demux():
        c = av.open(srv.url, options={"rtsp_transport": "tcp"}, timeout=15)
        v = c.streams.video[0]; kept = total = 0; last = None; keys = 0
        end = time.monotonic() + 6
        for pkt in c.demux(v):
            if pkt.dts is None: continue
            total += 1
            if last is None or pkt.dts > last: kept += 1; last = pkt.dts
            elif os.environ.get("DBG"): print("drop", pkt.dts, last, pkt.pts)
            keys += pkt.is_keyframe
            if time.monotonic() > end: break
        c.close(); return total, kept, keys
    total, kept, keys = await asyncio.get_running_loop().run_in_executor(None, demux)
    print(f"{mode}: packets {total}, kept by HA validator {kept} ({100*kept//max(total,1)}%), keyframes {keys}, ts_fixed {s.link_stats.get('ts_fixed')}")
    await srv.stop(); s.shutdown()
asyncio.run(main())
