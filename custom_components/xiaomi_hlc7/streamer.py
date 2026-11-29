"""On-demand P2P session manager for one camera.

Opens the MISS/CS2 session when the first consumer (RTSP client, speaker)
needs it, fans media packets out to consumers, and closes the session a
while after the last consumer left. All blocking I/O runs in one worker
thread; consumers are plain callables invoked from that thread.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from .xiaomi_cloud import (
    XiaomiCloud,
    XiaomiCloudError,
    XiaomiNetworkError,
    XiaomiSessionExpired,
)
from .xiaomi_p2p import (
    CODEC_H264,
    CODEC_H265,
    MediaPacket,
    MissClient,
    generate_keypair,
    split_nals,  # noqa: F401  (re-exported for rtsp.py)
)

_LOGGER = logging.getLogger(__name__)

IDLE_CLOSE_S = 30
RETRY_DELAYS_S = (2, 5, 10, 30, 60)
FRAME_BYTES = 320  # 40 ms of 8 kHz A-law
FRAME_S = 0.040

Consumer = Callable[[MediaPacket], None]
MAX_FRAME_STEP_MS = 2000


class MediaClock:
    """Gives video frames strictly increasing timestamps.

    The camera's own millisecond clock is used while it advances normally.
    When a frame repeats or goes back (or jumps), players drop or merge it,
    so the picture would only change at keyframes: those frames get the
    arrival time instead. Audio keeps the same offset, so lip sync holds.
    """

    def __init__(self) -> None:
        self.fixed = 0  # video frames whose camera timestamp was unusable
        self._cam: int | None = None
        self._out = 0
        self._arrival = 0.0
        self._offset = 0

    def video(self, cam_ms: int, now: float) -> int:
        if self._cam is None:
            out = cam_ms
        else:
            step = cam_ms - self._cam
            if 0 < step <= MAX_FRAME_STEP_MS:
                out = self._out + step
            else:
                self.fixed += 1
                out = self._out + max(1, round((now - self._arrival) * 1000))
        self._cam, self._out, self._arrival = cam_ms, out, now
        self._offset = out - cam_ms
        return out

    def audio(self, cam_ms: int) -> int:
        return cam_ms + self._offset if cam_ms else cam_ms
StrCallback = Callable[[str], None]


class CameraStreamer:
    """Owns the P2P session of one camera."""

    def __init__(
        self,
        cloud: XiaomiCloud,
        cloud_lock: threading.Lock,
        region: str,
        did: str,
        host: str,
        quality: int = 2,
        *,
        keep_alive: bool = False,
        on_auth_failed: StrCallback | None = None,
        on_pass_token: StrCallback | None = None,
    ) -> None:
        self._cloud = cloud
        self._cloud_lock = cloud_lock
        self.region = region
        self.did = did
        self.host = host
        self.quality = quality
        self.keep_alive = keep_alive
        self._on_auth_failed = on_auth_failed
        self._on_pass_token = on_pass_token
        # (public, private, vendor answer) of the last session: reusing it
        # skips the cloud round trip (api.io.mi.com) when the camera accepts.
        self._signature: tuple[bytes, bytes, dict] | None = None

        self._lock = threading.Lock()
        self._consumers: dict[int, Consumer] = {}
        self._next_id = 1
        self._holds = 0  # speaker etc. keep the session open without consuming
        self._idle_since: float | None = None
        self._client: MissClient | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._speaker_lock = threading.Lock()

        self.video_codec: int | None = None
        self.params: dict[str, bytes] = {}  # vps/sps/pps for SDP
        self.last_error: str | None = None
        self.protocol: str | None = None
        self.remote: str | None = None
        # Timings of the last session, for the camera entity attributes.
        self.connect_ms: int | None = None
        self.cloud_ms: int | None = None
        self.first_frame_ms: int | None = None
        self.signature_reused: bool | None = None
        # Link quality of the current session (camera attributes).
        self.frames_lost = 0
        self._last_vseq: int | None = None
        self._clock = MediaClock()
        self._session_t0: float | None = None
        # Set when the passToken is dead: no new sessions until a reload
        # (the reauth flow reloads the entry with a fresh login).
        self.auth_failed = False
        self._shut_down = False

    # ----------------------------------------------------------- consumers
    def add_consumer(self, consumer: Consumer) -> int:
        with self._lock:
            cid = self._next_id
            self._next_id += 1
            self._consumers[cid] = consumer
            self._idle_since = None
            client = self._client
        self._ensure_thread()
        if client is not None and self._ready.is_set():
            self._request_keyframe(client)
        return cid

    def _request_keyframe(self, client: MissClient) -> None:
        """Ask for a keyframe now, so a new viewer starts at once.

        A new viewer can only start at a keyframe, and the camera sends one
        every ~3 s. Re-sending the current quality (MISS 0x109, like the app's
        quality switch) makes the camera emit one in ~150 ms (measured on the
        hlc7). Off the pump thread: the command waits for the camera's ACK.
        """
        set_quality = getattr(client, "set_quality", None)
        if set_quality is None:
            return

        def run() -> None:
            try:
                set_quality(self.quality)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Camera %s: keyframe request failed: %s", self.host, err)

        threading.Thread(target=run, daemon=True, name=f"xiaomi_hlc7-kf-{self.did}").start()

    def remove_consumer(self, cid: int) -> None:
        with self._lock:
            self._consumers.pop(cid, None)
            if not self._consumers and not self._holds:
                self._idle_since = time.monotonic()

    def wait_ready(self, timeout: float) -> bool:
        """Block until codec parameters are known (first keyframe).

        Parameters learned in an earlier session are reused, so a new RTSP
        client gets its SDP at once instead of waiting for the P2P session
        (cloud signature + handshake + keyframe), which can exceed the
        5-10 s read timeout of some clients (go2rtc in Frigate).
        """
        self._ensure_thread()
        if self._params_complete():
            return True
        return self._ready.wait(timeout)

    def _params_complete(self) -> bool:
        if self.video_codec == CODEC_H265:
            return all(k in self.params for k in ("vps", "sps", "pps"))
        if self.video_codec == CODEC_H264:
            return all(k in self.params for k in ("sps", "pps"))
        return False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Open the session now (keep-alive mode / warm-up)."""
        self._ensure_thread()

    def shutdown(self) -> None:
        self._shut_down = True
        self._stop.set()
        client = self._client
        if client:
            client.close()

    # -------------------------------------------------------------- worker
    def _ensure_thread(self) -> None:
        # _thread is cleared by the worker itself, under the same lock, right
        # before it exits: a consumer added while the worker is closing either
        # keeps it alive or starts a new one (never left without a session).
        with self._lock:
            if self._thread is not None or self.auth_failed or self._shut_down:
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, daemon=True, name=f"xiaomi_hlc7-{self.did}"
            )
            self._thread.start()

    def _should_close(self) -> bool:
        with self._lock:
            if self.keep_alive or self._consumers or self._holds:
                return False
            if self._idle_since is None:
                self._idle_since = time.monotonic()
            return time.monotonic() - self._idle_since > IDLE_CLOSE_S

    def _get_vendor(self, pub: bytes) -> dict:
        """Cloud signature of our key; renews the Mi session once if refused."""
        with self._cloud_lock:
            try:
                return self._cloud.miss_vendor(self.region, self.did, pub)
            except (XiaomiNetworkError, XiaomiSessionExpired):
                raise
            except XiaomiCloudError as err:
                _LOGGER.info("Camera %s: renewing Xiaomi session (%s)", self.host, err)
                old_token = self._cloud.pass_token
                self._cloud.refresh()
                if self._on_pass_token and self._cloud.pass_token not in (None, old_token):
                    self._on_pass_token(self._cloud.pass_token)
                return self._cloud.miss_vendor(self.region, self.did, pub)

    def _open(self, pub: bytes, priv: bytes, vendor: dict) -> MissClient:
        vid = (vendor.get("vendor") or {}).get("vendor")
        if vid != 4:
            raise RuntimeError(f"unsupported P2P vendor {vid} (only CS2 is implemented)")
        client = MissClient(self.host, pub, priv, vendor["public_key"], vendor["sign"])
        try:
            client.start_media(quality=self.quality, audio=True)
        except Exception:
            client.close()
            raise
        return client

    def _connect(self) -> MissClient:
        t0 = time.monotonic()
        self._session_t0 = t0
        self.first_frame_ms = None
        if self._signature is not None:
            try:
                client = self._open(*self._signature)
            except Exception as err:  # noqa: BLE001
                # Refused, expired or camera unreachable: fall back to a fresh
                # signature right away (costs one cloud round trip).
                _LOGGER.debug("Camera %s: cached P2P signature not used: %s", self.host, err)
                self._signature = None
            else:
                self.signature_reused = True
                self.cloud_ms = 0
                self.connect_ms = int((time.monotonic() - t0) * 1000)
                return client
        pub, priv = generate_keypair()
        vendor = self._get_vendor(pub)
        self.cloud_ms = int((time.monotonic() - t0) * 1000)
        client = self._open(pub, priv, vendor)
        self._signature = (pub, priv, vendor)
        self.signature_reused = False
        self.connect_ms = int((time.monotonic() - t0) * 1000)
        return client

    def _run(self) -> None:
        while True:
            self._run_sessions()
            with self._lock:
                idle = not (self.keep_alive or self._consumers or self._holds)
                if self._stop.is_set() or idle:
                    self._thread = None
                    break
            # A consumer arrived while the session was closing: go on.

    def _run_sessions(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            if self._should_close():
                break
            try:
                self._client = self._connect()
                self.protocol = self._client.protocol
                self.remote = self._client.remote
                self.last_error = None
                attempt = 0
                _LOGGER.debug(
                    "P2P session open (%s %s) in %s ms (cloud %s ms)",
                    self.protocol, self.remote, self.connect_ms, self.cloud_ms,
                )
                self._pump(self._client)
            except XiaomiSessionExpired as err:
                # Retrying would only hammer the login API: ask for a new login.
                self.last_error = str(err)
                self.auth_failed = True
                _LOGGER.warning("Camera %s: %s", self.host, err)
                if self._on_auth_failed:
                    self._on_auth_failed(str(err))
                self._stop.set()
            except Exception as err:  # noqa: BLE001
                if self._stop.is_set():  # shutdown() closed the client
                    break
                self.last_error = str(err)
                _LOGGER.warning("Camera %s P2P session failed: %s", self.host, err)
            finally:
                if self._client:
                    try:
                        self._client.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._client = None
            if self._stop.is_set() or self._should_close():
                break
            delay = RETRY_DELAYS_S[min(attempt, len(RETRY_DELAYS_S) - 1)]
            attempt += 1
            self._stop.wait(delay)
        self._ready.clear()
        _LOGGER.debug("P2P session closed")

    @property
    def link_stats(self) -> dict[str, float | int]:
        client = self._client
        stats = dict(client.stats) if client is not None and hasattr(client, "stats") else {}
        stats["frames_lost"] = self.frames_lost
        stats["ts_fixed"] = self._clock.fixed
        return stats

    def _pump(self, client: MissClient) -> None:
        self.frames_lost = 0
        self._last_vseq = None
        self._clock = clock = MediaClock()
        while not self._stop.is_set():
            if self._should_close():
                return
            pkt = client.read_packet(timeout=10)
            if pkt.codec in (CODEC_H264, CODEC_H265):
                # Frame sequence gaps = frames the camera itself dropped
                # (its send buffer overflowed on a slow link).
                if self._last_vseq is not None and pkt.sequence != (self._last_vseq + 1) & 0xFFFFFFFF:
                    self.frames_lost += 1
                self._last_vseq = pkt.sequence
                pkt.timestamp_ms = clock.video(pkt.timestamp_ms, time.monotonic())
                # Parameter sets only come with keyframes: skip the others.
                if not self._ready.is_set() or pkt.keyframe:
                    self._learn_params(pkt)
            else:
                pkt.timestamp_ms = clock.audio(pkt.timestamp_ms)
            with self._lock:
                consumers = list(self._consumers.values())
            for consumer in consumers:
                try:
                    consumer(pkt)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("consumer failed")

    def _learn_params(self, pkt: MediaPacket) -> None:
        self.video_codec = pkt.codec
        keyframe = False
        for nal in pkt.nals():
            if pkt.codec == CODEC_H265:
                kind = {32: "vps", 33: "sps", 34: "pps"}.get((nal[0] >> 1) & 0x3F)
            else:
                kind = {7: "sps", 8: "pps"}.get(nal[0] & 0x1F)
            if kind:
                self.params[kind] = nal
                keyframe = True
        needed = ("vps", "sps", "pps") if pkt.codec == CODEC_H265 else ("sps", "pps")
        if all(k in self.params for k in needed):
            if keyframe and self.first_frame_ms is None and self._session_t0 is not None:
                self.first_frame_ms = int((time.monotonic() - self._session_t0) * 1000)
            self._ready.set()

    # ------------------------------------------------------------- speaker
    def play_alaw(self, alaw: bytes, timeout: float = 20) -> None:
        """Play 8 kHz A-law audio on the camera speaker (blocking)."""
        with self._lock:
            self._holds += 1
            self._idle_since = None
        try:
            self._ensure_thread()
            deadline = time.monotonic() + timeout
            while self._client is None:
                if time.monotonic() > deadline:
                    raise RuntimeError(self.last_error or "camera did not connect")
                time.sleep(0.1)
            client = self._client
            with self._speaker_lock:
                client.start_speaker()
                time.sleep(1.0)  # camera needs a moment before it plays
                t0 = time.monotonic()
                for n, i in enumerate(range(0, len(alaw), FRAME_BYTES)):
                    client.write_audio(alaw[i : i + FRAME_BYTES])
                    delay = t0 + (n + 1) * FRAME_S - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                time.sleep(0.3)
                client.stop_speaker()
        finally:
            with self._lock:
                self._holds -= 1
                if not self._consumers and not self._holds:
                    self._idle_since = time.monotonic()
