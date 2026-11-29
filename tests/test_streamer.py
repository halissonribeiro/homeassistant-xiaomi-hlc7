"""CameraStreamer session logic, without a camera (MissClient is faked)."""

import threading
import time

import pytest

from custom_components.xiaomi_hlc7 import streamer as st
from custom_components.xiaomi_hlc7.xiaomi_cloud import (
    XiaomiCloudError,
    XiaomiSessionExpired,
)
from custom_components.xiaomi_hlc7.xiaomi_p2p import P2PAuthError, P2PError

VENDOR = {"vendor": {"vendor": 4}, "public_key": "00" * 32, "sign": "s"}


class FakeCloud:
    def __init__(self, fail_first=0, refresh_error=None):
        self.vendor_calls = 0
        self.refresh_calls = 0
        self.fail_first = fail_first
        self.refresh_error = refresh_error
        self.pass_token = "PT1"

    def miss_vendor(self, region, did, pub):
        self.vendor_calls += 1
        if self.vendor_calls <= self.fail_first:
            raise XiaomiCloudError("/v2/device/miss_get_vendor: auth err")
        return VENDOR

    def refresh(self):
        self.refresh_calls += 1
        if self.refresh_error:
            raise self.refresh_error
        self.pass_token = "PT2"


class FakeClient:
    instances = []
    refuse_keys: set = set()

    def __init__(self, host, pub, priv, dev_pub, sign):
        if pub in FakeClient.refuse_keys:
            raise P2PAuthError("camera refused auth")
        self.pub = pub
        self.protocol = "cs2+udp"
        self.remote = f"{host}:12000"
        self.closed = threading.Event()
        FakeClient.instances.append(self)

    def start_media(self, quality, audio):
        pass

    def read_packet(self, timeout):
        if self.closed.wait(0.01):
            raise P2PError("closed")
        return st.MediaPacket(1027, 0, 0, 0, b"\xd5" * 320)

    def close(self):
        self.closed.set()


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    FakeClient.instances = []
    FakeClient.refuse_keys = set()
    monkeypatch.setattr(st, "MissClient", FakeClient)
    monkeypatch.setattr(st, "IDLE_CLOSE_S", 0.05)
    monkeypatch.setattr(st, "RETRY_DELAYS_S", (0.01,))


def make(cloud, **kw):
    return st.CameraStreamer(cloud, threading.Lock(), "cn", "1", "192.168.80.60", **kw)


def wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_signature_reused_on_next_session():
    cloud = FakeCloud()
    s = make(cloud)
    cid = s.add_consumer(lambda p: None)
    assert wait(lambda: s._client is not None)
    assert s.signature_reused is False and cloud.vendor_calls == 1
    s.remove_consumer(cid)
    assert wait(lambda: s._thread is None)
    s.add_consumer(lambda p: None)
    assert wait(lambda: s._client is not None)
    assert s.signature_reused is True
    assert s.cloud_ms == 0
    assert cloud.vendor_calls == 1  # no cloud round trip the second time
    s.shutdown()


def test_refused_signature_falls_back_to_cloud():
    cloud = FakeCloud()
    s = make(cloud)
    cid = s.add_consumer(lambda p: None)
    assert wait(lambda: s._client is not None)
    FakeClient.refuse_keys.add(s._client.pub)
    s.remove_consumer(cid)
    assert wait(lambda: s._thread is None)
    s.add_consumer(lambda p: None)
    assert wait(lambda: s._client is not None and s.signature_reused is False)
    assert cloud.vendor_calls == 2
    s.shutdown()


def test_cloud_error_renews_session_and_saves_token():
    cloud = FakeCloud(fail_first=1)
    tokens = []
    s = make(cloud, on_pass_token=tokens.append)
    s.add_consumer(lambda p: None)
    assert wait(lambda: s._client is not None)
    assert cloud.refresh_calls == 1
    assert tokens == ["PT2"]
    s.shutdown()


def test_dead_pass_token_asks_reauth_once_and_stops():
    cloud = FakeCloud(fail_first=99, refresh_error=XiaomiSessionExpired("expired"))
    reasons = []
    s = make(cloud, on_auth_failed=reasons.append)
    s.add_consumer(lambda p: None)
    assert wait(lambda: s._thread is None)
    assert reasons == ["expired"] and s.auth_failed
    s.add_consumer(lambda p: None)  # no new login attempts until reload
    time.sleep(0.1)
    assert cloud.refresh_calls == 1 and s._thread is None


def test_keep_alive_never_closes():
    s = make(FakeCloud(), keep_alive=True)
    s.start()
    assert wait(lambda: s._client is not None)
    time.sleep(0.2)  # well past IDLE_CLOSE_S
    assert s._client is not None and s.running
    s.shutdown()
    assert wait(lambda: s._thread is None)


def test_consumer_added_while_closing_gets_a_session(monkeypatch):
    s = make(FakeCloud())
    gate = threading.Event()
    real = s._run_sessions

    def slow_exit():
        real()
        gate.wait(1)  # worker is past its last idle check, not yet gone

    monkeypatch.setattr(s, "_run_sessions", slow_exit)
    cid = s.add_consumer(lambda p: None)
    assert wait(lambda: s._client is not None)
    s.remove_consumer(cid)
    assert wait(lambda: s._client is None)
    got = []
    s.add_consumer(got.append)
    gate.set()
    assert wait(lambda: len(got) > 0), "consumer was left without a session"
    s.shutdown()


def test_new_viewer_on_running_session_requests_keyframe():
    calls = []
    FakeClient.set_quality = lambda self, q: calls.append(q)
    try:
        s = make(FakeCloud(), keep_alive=True, quality=2)
        s.start()
        assert wait(lambda: s._client is not None)
        s._ready.set()
        s.add_consumer(lambda p: None)
        assert wait(lambda: calls == [2])
        s.shutdown()
    finally:
        del FakeClient.set_quality


def test_media_clock_keeps_good_camera_time():
    c = st.MediaClock()
    assert [c.video(t, t / 1000) for t in (1000, 1050, 1100)] == [1000, 1050, 1100]
    assert c.fixed == 0 and c.audio(1100) == 1100


def test_media_clock_repairs_repeated_timestamps():
    # P-frames carrying the keyframe's timestamp would only show keyframes.
    c = st.MediaClock()
    outs = [c.video(5000, 10.00), c.video(5000, 10.05), c.video(5000, 10.10), c.video(8000, 10.15)]
    assert outs == [5000, 5050, 5100, 5150]
    assert c.fixed == 3
    assert c.audio(8000) == 5150  # audio follows the same shift
