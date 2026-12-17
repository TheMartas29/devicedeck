"""Video of Android devices and booted iOS simulators for the preview page. View only.

Runs inside phoned on its own port (127.0.0.1, preview port + 1, default 7318). preview.py lists
the devices and puts their streams into the page. Capture runs only while a page watches.
Nothing here sends input to any device.

- Android (every device `adb devices` reports ready): `adb exec-out screenrecord` (H.264)
  decoded by ffmpeg into JPEG frames, sent as MJPEG. adb is found like the deck CLI finds it:
  env ADB, then PATH, then $ANDROID_HOME (or $ANDROID_SDK_ROOT, default ~/Library/Android/sdk)
  /platform-tools/adb. ffmpeg must be on PATH.
  Some phones cannot record the screen from adb (OnePlus 13R on OxygenOS 16: screenrecord
  hangs waiting for the hardware encoder, which SELinux keeps from the adb shell). When
  screenrecord sends no data within FIRST_DATA_SECS and logcat shows that wait, the phone
  switches to `adb exec-out screencap` (JPEG with -j, else raw pixels) in a loop for good:
  remembered in the runtime dir per build fingerprint, because every try leaves a screenrecord
  on the phone that the adb shell may not kill. A phone (not an emulator: a busy one is slow,
  not broken) whose screenrecord fails QUICK_EXITS times in a row for another reason uses
  screenshots for SHOTS_RETRY_SECS, then tries screenrecord again.
- Simulators: simcap.swift, built on first use, reads the simulator's framebuffer and sends a
  JPEG whenever the screen changes (up to DEVICEDECK_SIM_FPS, default 30). When it cannot be
  built or run (private API changed with a new Xcode), `simctl io <udid> screenshot` is polled
  instead (~2 fps). DEVICEDECK_SIM_CAPTURE=screenshot forces the fallback.

Each stream is served as MJPEG (stream.mjpg) and as a WebSocket of JPEG messages (frames.ws). The
page uses the WebSocket: a browser opens at most 6 HTTP/1.1 connections per host, so a 7th MJPEG
stream would hang, and a WebSocket lets the page drop frames it has no time to show.
"""
import base64
import hashlib
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import shutil
import struct
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from PIL import Image

import config
import device_frame

logger = logging.getLogger("phoned.panels")

SERIAL = os.environ.get("ANDROID_SERIAL", "")  # set = show only this adb device
RECORD_LIMIT = 180  # screenrecord stops itself after this many seconds, the loop restarts it
IDLE_STOP_SECS = 5.0
RETRY_SECS = 5.0
KEEPALIVE_SECS = 5.0
SIM_INTERVAL = 0.4  # shortest time between two simulator screenshots (one takes ~0.5 s)
SIM_FPS = config.env("DEVICEDECK_SIM_FPS", default="30")
SIM_LONGEST = config.env("DEVICEDECK_SIM_MAX_SIZE", default="1400")  # px, longest side of a frame
SIM_QUALITY = "0.7"
SIMCAP_SRC = Path(__file__).resolve().parent / "simcap.swift"
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
SIM_LIST_TTL = 5.0
ADB_LIST_TTL = 5.0
SERIAL_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")
BOUNDARY = b"frame"
AUD = b"\x00\x00\x00\x01\x09\xf0"  # H.264 access unit delimiter
FIRST_DATA_SECS = 5.0  # screenrecord that sends nothing this long is stuck
QUICK_EXITS = 3  # screenrecord runs that fail this many times in a row: screenshots for a while
SHOTS_RETRY_SECS = 600.0  # then screenrecord is tried again
SHOT_WORKERS = 2  # screencaps in flight at once: one transfers while the next is taken
SHOT_QUALITY = 80
RAW_BPP = {1: 4, 2: 4, 3: 3, 4: 2}  # screencap raw formats: RGBA_8888, RGBX_8888, RGB_888, RGB_565


class ScreenrecordStuck(RuntimeError):
    """screenrecord cannot stream from this device."""


def adb_path() -> Optional[str]:
    """adb as the deck CLI finds it: env ADB, PATH, then the Android SDK's platform-tools."""
    override = os.environ.get("ADB")
    if override:
        return override
    found = shutil.which("adb")
    if found:
        return found
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or str(
        Path.home() / "Library/Android/sdk")
    cand = Path(sdk) / "platform-tools/adb"
    return str(cand) if cand.exists() else None


async def stop_process(proc: asyncio.subprocess.Process) -> None:
    """Kill a child and reap it, also while the calling task is being cancelled."""
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 2.0)


async def run_bytes(*args: str, timeout: float = 10.0, merge_stderr: bool = False) -> bytes:
    """Stdout of a command; raises with its output when it fails or takes too long."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        await stop_process(proc)
        raise RuntimeError(f"{args[0]} timed out") from None
    except BaseException:
        await stop_process(proc)
        raise
    if proc.returncode:
        text = (out if merge_stderr else err or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(text or f"{args[0]} exited {proc.returncode}")
    return out


async def run(*args: str, timeout: float = 10.0) -> str:
    return (await run_bytes(*args, timeout=timeout, merge_stderr=True)).decode("utf-8", "replace")


def shot_to_jpeg(data: bytes) -> bytes:
    """A screencap (JPEG from -j, or raw: width, height, format, [colour space], pixels) as a
    JPEG at half the screen size, like the screenrecord stream."""
    if data[:2] == b"\xff\xd8":
        image = Image.open(io.BytesIO(data))
        full = image.size
        image.draft("RGB", (full[0] // 2, full[1] // 2))  # JPEG decodes at half size
        image = image.convert("RGB")
    else:
        if len(data) < 12:
            raise RuntimeError("screencap returned no image")
        width, height, fmt = struct.unpack_from("<III", data)
        bpp = RAW_BPP.get(fmt)
        if bpp is None:
            raise RuntimeError(f"screencap pixel format {fmt} is not supported")
        head = len(data) - width * height * bpp
        if head not in (12, 16):  # Android 9+ adds a colour space field
            raise RuntimeError("screencap raw size does not match its header")
        pixels = data[head:]
        if fmt == 4:
            image = Image.frombuffer("RGB", (width, height), pixels, "raw", "BGR;16", 0, 1)
        elif fmt == 3:
            image = Image.frombuffer("RGB", (width, height), pixels, "raw", "RGB", 0, 1)
        else:
            image = Image.frombuffer("RGBA", (width, height), pixels, "raw", "RGBA", 0, 1).convert("RGB")
        full = image.size
    size = (max(2, full[0] // 2), max(2, full[1] // 2))
    if image.size != size:
        image = image.resize(size, Image.BILINEAR)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=SHOT_QUALITY)
    return out.getvalue()


def first_line(e: Exception) -> str:
    return str(e).splitlines()[0] if str(e) else type(e).__name__


class Frames:
    """Latest JPEG of one device plus a capture task that runs only while someone watches."""

    def __init__(self, capture: Callable[["Frames"], Awaitable[None]]) -> None:
        self.frame: Optional[bytes] = None
        self.frame_no = 0
        self.new_frame = asyncio.Condition()
        self.viewers = 0
        self.error: Optional[str] = None
        self.closed = False
        self._capture = capture
        self._task: Optional[asyncio.Task[None]] = None

    def idle(self) -> bool:
        return self.viewers == 0

    async def publish(self, jpeg: bytes) -> None:
        async with self.new_frame:
            self.frame = jpeg
            self.frame_no += 1
            self.new_frame.notify_all()

    def _ensure_capture(self) -> None:
        if self.closed:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_capture())

    async def _run_capture(self) -> None:
        """The capture function returns when nobody watches any more (or its run ended)."""
        while True:
            try:
                await self._capture(self)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.error = first_line(e)
                logger.warning("capture: %s", self.error)
                await asyncio.sleep(RETRY_SECS)
            if self.idle():
                return

    async def stream(self, writer: asyncio.StreamWriter, head: bytes) -> None:
        """MJPEG to one viewer until it goes away or close() is called."""
        if self.closed:
            return
        writer.write(head + b"\r\n--" + BOUNDARY + b"\r\n")

        async def send(frame: bytes) -> None:
            # The closing boundary goes out right after the frame: Chrome shows a part only
            # once the next boundary arrives, and a still screen sends no next frame.
            writer.write(b"Content-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() +
                         b"\r\n\r\n" + frame + b"\r\n--" + BOUNDARY + b"\r\n")
            await writer.drain()

        await self.serve(send)

    async def serve(self, send: Callable[[bytes], Awaitable[None]],
                    gone: Optional[asyncio.Event] = None) -> None:
        """Hand the newest frame to `send` whenever there is a new one, until `gone` is set or
        close() is called. A slow viewer skips frames instead of falling behind."""
        if self.closed:
            return
        self.viewers += 1
        self._ensure_capture()
        sent = -1
        try:
            while gone is None or not gone.is_set():
                async with self.new_frame:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(
                            self.new_frame.wait_for(lambda: self.frame_no != sent or self.closed or
                                                    (gone is not None and gone.is_set())),
                            KEEPALIVE_SECS)
                    frame, sent = self.frame, self.frame_no
                if self.closed or (gone is not None and gone.is_set()):
                    return
                self._ensure_capture()  # in case it was just stopping when this viewer came
                if frame is None:
                    continue  # a still screen repeats its frame every KEEPALIVE_SECS
                await send(frame)
        finally:
            self.viewers -= 1

    async def close(self) -> None:
        """Stop capturing for good and end every viewer's stream."""
        self.closed = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        async with self.new_frame:
            self.new_frame.notify_all()


class Android:
    """One adb device or emulator."""

    def __init__(self, serial: str, adb: str = "adb") -> None:
        self.serial = serial
        self.adb_exe = adb
        self.size: Optional[tuple[int, int]] = None
        self.name: Optional[str] = None
        self.meta = ""
        self.fingerprint = ""
        self.emulator = serial.startswith("emulator-")
        self.screenshots = False  # screenrecord does not work here: screencap in a loop
        self.shot_jpeg: Optional[bool] = None  # screencap -j works (None: not tried yet)
        self.failed_runs = 0  # screenrecord runs in a row that exited right away or sent nothing
        self.shots_until = 0.0  # screenrecord failed for another reason: screenshots until then
        self.frames = Frames(self._capture)

    async def adb(self, *args: str, timeout: float = 10.0) -> str:
        return await run(self.adb_exe, "-s", self.serial, *args, timeout=timeout)

    async def detect(self) -> None:
        sizes = re.findall(r"(\d+)x(\d+)", await self.adb("shell", "wm", "size"))
        if not sizes:
            raise RuntimeError("cannot read the screen size (adb shell wm size)")
        width, height = sizes[-1]  # an "Override size" line comes last and wins
        self.size = (int(width), int(height))
        if self.name is None:
            await self._describe()

    async def _describe(self) -> None:
        props = await self.adb("shell", "getprop ro.build.version.release; getprop ro.build.version.sdk; "
                                        "getprop ro.kernel.qemu; getprop ro.product.model; "
                                        "getprop ro.build.fingerprint")
        release, sdk, qemu, model, fingerprint = (props.splitlines() + [""] * 5)[:5]
        self.fingerprint = fingerprint.strip()
        self.emulator = self.serial.startswith("emulator-") or qemu.strip() == "1"
        if not self.screenshots and not self.emulator and self._marker().exists():
            self.screenshots = self._marker().read_text().strip() == self.fingerprint
        name = model.strip()
        if self.emulator:
            with contextlib.suppress(Exception):
                name = (await self.adb("emu", "avd", "name")).splitlines()[0].strip() or name
        self.meta = " · ".join([f"Android {release.strip()} (API {sdk.strip()})",
                                "emulator" if self.emulator else "physical"])
        self.name = name or self.serial

    def _marker(self) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", self.serial)
        return config.runtime_dir() / f"android-screenshots-{safe}"

    async def _capture(self, frames: Frames) -> None:
        await self.detect()
        if self.screenshots or time.monotonic() < self.shots_until:
            return await self._capture_shots(frames)
        frames.error = None
        started = time.monotonic()
        try:
            got_frame = await self._record_once(frames)
        except ScreenrecordStuck as e:
            if await self._encoder_blocked():
                self._use_screenshots(f"{e}, the adb shell may not use the video encoder", for_good=True)
                return await self._capture_shots(frames)
            failed = str(e)
        else:
            if got_frame:
                self.failed_runs = 0
            if time.monotonic() - started >= 2.0:
                return
            failed = "screenrecord exited right away"
        self.failed_runs += 1
        if self.failed_runs >= QUICK_EXITS and not self.emulator:
            self.failed_runs = 0
            self._use_screenshots(f"{failed} ({QUICK_EXITS} times)", for_good=False)
            return await self._capture_shots(frames)
        raise RuntimeError(failed)

    async def _encoder_blocked(self) -> bool:
        """screenrecord logs this when SELinux keeps the adb shell from the hardware encoder."""
        try:
            log = await self.adb("shell", "logcat -d -s screenrecord:W", timeout=10.0)
        except Exception:
            return False
        return "hwservicemanager.ready" in log

    def _use_screenshots(self, why: str, for_good: bool) -> None:
        """Switch to screencap: for good (remembered per build) when the phone cannot record,
        else for SHOTS_RETRY_SECS. The stuck screenrecord is not killed: the adb shell may not
        signal it there, and `pkill screenrecord` would also end an Appium screen recording."""
        logger.warning("%s: %s; using screenshots%s", self.serial, why,
                       "" if for_good else f" for {SHOTS_RETRY_SECS:.0f} s")
        if not for_good:
            self.shots_until = time.monotonic() + SHOTS_RETRY_SECS
            return
        self.screenshots = True
        with contextlib.suppress(OSError):
            self._marker().write_text(self.fingerprint + "\n")

    async def _screenshot(self) -> bytes:
        """One screencap as a half-size JPEG; -j (JPEG on the phone, Android 16) when it works,
        since it is about twice as fast over adb as raw pixels."""
        worked = self.shot_jpeg
        if worked is not False:
            try:
                data = await run_bytes(self.adb_exe, "-s", self.serial, "exec-out", "screencap", "-j",
                                       timeout=15.0)
            except RuntimeError:
                data = b""
            if data[:2] == b"\xff\xd8":
                self.shot_jpeg = True
                return await asyncio.to_thread(shot_to_jpeg, data)
            if worked:
                raise RuntimeError("screencap -j returned no JPEG")
            self.shot_jpeg = False
        data = await run_bytes(self.adb_exe, "-s", self.serial, "exec-out", "screencap", timeout=15.0)
        return await asyncio.to_thread(shot_to_jpeg, data)

    async def _capture_shots(self, frames: Frames) -> None:
        """Screenshots while someone watches, SHOT_WORKERS at once; a late one is dropped."""
        newest = 0
        seq = 0

        async def worker() -> None:
            nonlocal newest, seq
            while not frames.idle() and not frames.closed:
                seq += 1
                mine = seq
                jpeg = await self._screenshot()
                frames.error = None
                if mine > newest:
                    newest = mine
                    if jpeg != frames.frame:
                        await frames.publish(jpeg)

        workers = [asyncio.create_task(worker()) for _ in range(SHOT_WORKERS)]
        try:
            await asyncio.gather(*workers)
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _record_once(self, frames: Frames) -> bool:
        """One screenrecord run, until its time limit, an error, or nobody watches any more.
        Returns whether a frame came. Raises ScreenrecordStuck when screenrecord sends no data
        at all within FIRST_DATA_SECS (a still or dark screen still sends the stream header)."""
        assert self.size is not None
        width, height = self.size
        out_w, out_h = width // 2 & ~1, height // 2 & ~1  # half size is plenty for the panel
        procs: list[asyncio.subprocess.Process] = []
        pump: Optional[asyncio.Task[None]] = None
        got_frame = False
        received = [0]  # bytes from screenrecord, counted by _pump
        started = time.monotonic()
        try:
            record = await asyncio.create_subprocess_exec(
                self.adb_exe, "-s", self.serial, "exec-out", "screenrecord", "--output-format=h264",
                f"--size={out_w}x{out_h}", "--bit-rate=6000000", f"--time-limit={RECORD_LIMIT}", "-",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            procs.append(record)
            # No -fflags nobuffer: it drops the first key frame and screenrecord sends few of them.
            # -threads 1 on the encoder too, a threaded mjpeg encoder holds frames back.
            decode = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-flags", "low_delay", "-threads", "1",
                "-use_wallclock_as_timestamps", "1", "-probesize", "32", "-analyzeduration", "0",
                "-f", "h264", "-i", "-", "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "5", "-threads", "1",
                "-flush_packets", "1", "-fps_mode", "passthrough", "-",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            procs.append(decode)
            pump = asyncio.create_task(self._pump(record, decode, received))
            assert decode.stdout is not None
            buf = b""
            idle_since: Optional[float] = None
            while True:
                try:
                    chunk = await asyncio.wait_for(decode.stdout.read(1 << 16), 1.0)
                except asyncio.TimeoutError:
                    chunk = None
                if chunk == b"":
                    return got_frame  # time limit reached or adb went away; Frames starts it again
                if chunk:
                    buf += chunk
                    while (end := buf.find(b"\xff\xd9")) >= 0:
                        start = buf.find(b"\xff\xd8")
                        if 0 <= start < end:
                            await frames.publish(buf[start:end + 2])
                            got_frame = True
                        buf = buf[end + 2:]
                if not frames.idle():
                    idle_since = None
                elif idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since > IDLE_STOP_SECS:
                    return got_frame
                if not self.emulator and not received[0] and record.returncode is None and \
                        time.monotonic() - started > FIRST_DATA_SECS:
                    raise ScreenrecordStuck(f"screenrecord sent nothing in {FIRST_DATA_SECS:.0f} s")
        finally:
            if pump is not None:
                pump.cancel()
            for proc in procs:
                await stop_process(proc)

    @staticmethod
    async def _pump(record: asyncio.subprocess.Process, decode: asyncio.subprocess.Process,
                    received: Optional[list[int]] = None) -> None:
        """Copy H.264 from adb to ffmpeg. ffmpeg only knows a frame is complete when the next
        one starts, and a still screen sends no next frame; so after every burst of data an
        access unit delimiter goes in, which closes the frame right away."""
        assert record.stdout is not None and decode.stdin is not None
        pending: Optional[asyncio.Future[bytes]] = None
        dirty = False
        try:
            while True:
                if pending is None:
                    pending = asyncio.ensure_future(record.stdout.read(1 << 16))
                done, _ = await asyncio.wait({pending}, timeout=0.03 if dirty else None)
                if not done:
                    decode.stdin.write(AUD)
                    dirty = False
                else:
                    data, pending = pending.result(), None
                    if not data:
                        return
                    if received is not None:
                        received[0] += len(data)
                    decode.stdin.write(data)
                    dirty = True
                await decode.stdin.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            if pending is not None:
                pending.cancel()
            with contextlib.suppress(Exception):
                decode.stdin.close()

    def info(self) -> dict[str, Any]:
        meta = " · ".join(p for p in (self.meta, "screenshots" if self.screenshots else "") if p)
        return {"id": self.serial, "kind": "android", "name": self.name or self.serial, "meta": meta,
                "size": list(self.size) if self.size else None, "frame": None,
                "error": self.frames.error, "live": self.frames.frame is not None and self.frames.error is None,
                "stream": f"/android/{self.serial}/stream.mjpg"}


class Androids:
    """Every ready adb device (or only ANDROID_SERIAL), listed on demand."""

    def __init__(self, adb: str = "adb") -> None:
        self.adb = adb
        self.devices: dict[str, Android] = {}
        self._listed_at = 0.0
        self._lock = asyncio.Lock()

    async def refresh(self) -> None:
        async with self._lock:
            if time.monotonic() - self._listed_at < ADB_LIST_TTL:
                return
            self._listed_at = time.monotonic()
            lines = (await run(self.adb, "devices")).splitlines()[1:]
            ready = [line.split()[0] for line in lines if line.endswith("\tdevice")]
            ready = [s for s in ready if SERIAL_RE.match(s) and (not SERIAL or s == SERIAL)]
            for serial in list(self.devices):
                if serial not in ready:
                    await self.devices.pop(serial).frames.close()
            for serial in ready:
                device = self.devices.setdefault(serial, Android(serial, self.adb))
                if device.name is None:
                    try:
                        await device.detect()
                    except Exception as e:
                        device.frames.error = first_line(e)

    def info(self) -> list[dict[str, Any]]:
        return [d.info() for d in self.devices.values()]


class LiveCaptureError(RuntimeError):
    """simcap failed: the private framebuffer API is not usable with this Xcode or simulator."""


class Simulators:
    """Booted iOS simulators, each with its own capture (simcap, or a screenshot loop)."""

    def __init__(self) -> None:
        self.simcap: Optional[str] = None  # path of the built helper
        self.simcap_error: Optional[str] = None  # why it cannot be used; set once, for good
        self._simcap_lock = asyncio.Lock()
        self._developer_dir: Optional[str] = None
        self.devices: dict[str, dict[str, Any]] = {}
        self.frames: dict[str, Frames] = {}
        self._listed_at = 0.0
        self._lock = asyncio.Lock()
        self._names: dict[str, str] = {}
        self._models: dict[str, str] = {}  # device type -> model identifier, e.g. iPhone18,3
        self.frames_meta: dict[str, Optional[dict[str, Any]]] = {}  # model identifier -> bezel

    async def refresh(self) -> None:
        async with self._lock:
            if time.monotonic() - self._listed_at < SIM_LIST_TTL:
                return
            self._listed_at = time.monotonic()
            await self._refresh()

    async def _refresh(self) -> None:
        if not self._names:
            for kind in ("devicetypes", "runtimes"):
                for item in json.loads(await run("xcrun", "simctl", "list", kind, "-j"))[kind]:
                    self._names[item["identifier"]] = item["name"]
                    if item.get("modelIdentifier"):
                        self._models[item["identifier"]] = item["modelIdentifier"]
        booted = json.loads(await run("xcrun", "simctl", "list", "devices", "booted", "-j"))["devices"]
        devices = {}
        for runtime, items in booted.items():
            for sim in items:
                udid = sim["udid"]
                model = self._names.get(sim.get("deviceTypeIdentifier", ""), "")
                model_id = self._models.get(sim.get("deviceTypeIdentifier", ""))
                if model_id and model_id not in self.frames_meta:
                    self.frames_meta[model_id] = await self._frame(model_id)
                os_name = self._names.get(runtime, runtime.rsplit(".", 1)[-1])
                old = self.devices.get(udid, {})
                devices[udid] = {"id": udid, "kind": "simulator", "name": sim["name"],
                                 "meta": " · ".join(p for p in (model, f"{os_name} simulator") if p),
                                 "frame": self.frames_meta.get(model_id or ""), "size": old.get("size"),
                                 "stream": f"/sim/{udid}/stream.mjpg"}
                if udid not in self.frames:
                    self.frames[udid] = Frames(lambda frames, udid=udid: self._capture(udid, frames))
        for udid in list(self.frames):
            if udid not in devices:
                await self.frames.pop(udid).close()
                self._shot_path(udid).unlink(missing_ok=True)
        self.devices = devices

    @staticmethod
    def _shot_path(udid: str) -> Path:
        return config.runtime_dir() / f"sim-{udid}.jpeg"

    async def _frame(self, model_id: str) -> Optional[dict[str, Any]]:
        try:
            return await asyncio.to_thread(device_frame.frame_meta, model_id)
        except Exception as e:
            logger.warning("frame for %s: %s", model_id, first_line(e))
            return None

    async def _capture(self, udid: str, frames: Frames) -> None:
        if await self._ensure_simcap():
            try:
                return await self._capture_live(udid, frames)
            except LiveCaptureError as e:
                if not frames.frame_no:  # never worked for this simulator: use screenshots for good
                    self.simcap_error = str(e)
                    logger.warning("simcap: %s; simulators fall back to screenshots", e)
                raise
        await self._capture_shots(udid, frames)

    async def _ensure_simcap(self) -> bool:
        """Build simcap.swift once (into the runtime dir, keyed by its source and the Xcode)."""
        if self.simcap or self.simcap_error:
            return self.simcap is not None
        async with self._simcap_lock:
            if self.simcap or self.simcap_error:
                return self.simcap is not None
            if config.env("DEVICEDECK_SIM_CAPTURE") == "screenshot":
                self.simcap_error = "DEVICEDECK_SIM_CAPTURE=screenshot"
                return False
            try:
                self._developer_dir = (await run("xcode-select", "-p")).strip()
                key = hashlib.sha256(SIMCAP_SRC.read_bytes() + self._developer_dir.encode()).hexdigest()[:12]
                binary = config.runtime_dir() / f"simcap-{key}"
                if not binary.exists():
                    tmp = binary.with_suffix(".tmp")
                    logger.info("building simcap (once per Xcode)")
                    await run("xcrun", "swiftc", "-O", "-o", str(tmp), str(SIMCAP_SRC), timeout=600.0)
                    tmp.replace(binary)
                self.simcap = str(binary)
            except Exception as e:
                self.simcap_error = first_line(e)
                logger.warning("simcap unavailable, simulators use screenshots: %s", self.simcap_error)
        return self.simcap is not None

    async def _capture_live(self, udid: str, frames: Frames) -> None:
        """Frames from simcap while someone watches. Raises LiveCaptureError when it fails."""
        assert self.simcap and self._developer_dir
        product = (self.devices.get(udid, {}).get("frame") or {}).get("product")
        turns = await asyncio.to_thread(device_frame.display_rotations, product) if product else ""
        proc = await asyncio.create_subprocess_exec(
            self.simcap, udid, self._developer_dir, SIM_FPS, SIM_LONGEST, SIM_QUALITY, *([turns] if turns else []),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024)
        assert proc.stdout is not None and proc.stderr is not None

        async def read_frames() -> None:
            assert proc.stdout is not None
            while True:
                head = await proc.stdout.readexactly(8)
                length = int.from_bytes(head[:4], "big")
                size = [int.from_bytes(head[4:6], "big"), int.from_bytes(head[6:8], "big")]
                jpeg = await proc.stdout.readexactly(length)
                frames.error = None
                if udid in self.devices:
                    self.devices[udid]["size"] = size  # changes when a foldable folds or opens
                await frames.publish(jpeg)

        reader = asyncio.create_task(read_frames())
        ended = False  # simcap stopped by itself
        try:
            while not frames.idle() and not frames.closed and not reader.done():
                await asyncio.wait({reader}, timeout=0.5)
            ended = reader.done()
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
            await stop_process(proc)
        if not ended:
            return
        err = (await proc.stderr.read()).decode("utf-8", "replace").strip()
        raise LiveCaptureError(err.splitlines()[-1] if err else f"simcap exited {proc.returncode}")

    async def _capture_shots(self, udid: str, frames: Frames) -> None:
        path = self._shot_path(udid)
        try:
            while not frames.idle() and not frames.closed:
                started = time.monotonic()
                await run("xcrun", "simctl", "io", udid, "screenshot", "--type=jpeg", str(path), timeout=15.0)
                jpeg = path.read_bytes()
                frames.error = None
                if jpeg != frames.frame:
                    if udid in self.devices and not self.devices[udid].get("size"):
                        self.devices[udid]["size"] = list(Image.open(io.BytesIO(jpeg)).size)
                    await frames.publish(jpeg)
                await asyncio.sleep(max(0.1, SIM_INTERVAL - (time.monotonic() - started)))
        finally:
            path.unlink(missing_ok=True)

    def info(self) -> list[dict[str, Any]]:
        out = []
        for udid, device in self.devices.items():
            frames = self.frames[udid]
            out.append({**device, "error": frames.error,
                        "live": frames.frame is not None and frames.error is None})
        return out


def ws_accept(key: str) -> str:
    """Sec-WebSocket-Accept for a client's Sec-WebSocket-Key (RFC 6455 section 4.2.2)."""
    return base64.b64encode(hashlib.sha1(key.encode() + WS_GUID).digest()).decode()


def ws_frame(payload: bytes, opcode: int = 0x2) -> bytes:
    """One unmasked, final server frame (binary by default)."""
    n = len(payload)
    if n < 126:
        head = bytes([0x80 | opcode, n])
    elif n < 1 << 16:
        head = bytes([0x80 | opcode, 126]) + n.to_bytes(2, "big")
    else:
        head = bytes([0x80 | opcode, 127]) + n.to_bytes(8, "big")
    return head + payload


async def ws_wait_close(reader: asyncio.StreamReader) -> None:
    """Read the client's frames until it closes or goes away. The page sends nothing else."""
    while True:
        head = await reader.readexactly(2)
        n = head[1] & 0x7F
        if n == 126:
            n = int.from_bytes(await reader.readexactly(2), "big")
        elif n == 127:
            n = int.from_bytes(await reader.readexactly(8), "big")
        await reader.readexactly(n + (4 if head[1] & 0x80 else 0))
        if head[0] & 0x0F == 0x8:
            return


async def serve_websocket(frames: Frames, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                          key: str) -> None:
    """Each frame as one binary message, newest first, until the page closes the socket."""
    writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 b"Sec-WebSocket-Accept: " + ws_accept(key).encode() + b"\r\n\r\n")
    gone = asyncio.Event()

    async def watch() -> None:
        with contextlib.suppress(Exception):
            await ws_wait_close(reader)
        gone.set()
        async with frames.new_frame:  # wake serve() now rather than at its next keepalive
            frames.new_frame.notify_all()

    async def send(frame: bytes) -> None:
        writer.write(ws_frame(frame))
        await writer.drain()

    watcher = asyncio.create_task(watch())
    try:
        await frames.serve(send, gone)
        with contextlib.suppress(Exception):
            writer.write(ws_frame(b"", 0x8))
            await writer.drain()
    finally:
        watcher.cancel()


class SidePanels:
    """The stream server. GET only: /android/<serial>/ and /sim/<udid>/ followed by stream.mjpg
    (MJPEG while the client stays), frames.ws (the same frames as WebSocket messages) or
    frame.jpg (the latest frame, 404 before the first one)."""

    def __init__(self, bind: str, port: int, page_port: int) -> None:
        self.bind, self.port = bind, port
        host = (f"[{bind}]" if ":" in bind else bind).lower()
        names = {"127.0.0.1", "localhost", host}
        self.page_origins = {f"http://{name}:{page_port}" for name in names}
        self.hosts = {f"{name}:{port}" for name in names}
        adb = adb_path()
        self.androids: Optional[Androids] = Androids(adb) if adb and shutil.which("ffmpeg") else None
        self.sims: Optional[Simulators] = Simulators() if shutil.which("xcrun") else None
        self._server: Optional[asyncio.Server] = None
        self._refreshing: dict[int, asyncio.Task[None]] = {}
        self._listed: dict[int, bool] = {}

    async def start(self) -> None:
        if self.androids is None:
            logger.warning("android panels disabled: adb not found (ADB, PATH, ANDROID_HOME) or ffmpeg not on PATH")
        self._server = await asyncio.start_server(self._client, self.bind, self.port)
        logger.info("android and simulator streams at http://%s:%s/", self.bind, self.port)

    async def devices(self) -> list[dict[str, Any]]:
        """Detected simulators and Android devices. Listing them takes a second or two, so after
        the first time it runs in the background and this answers with the last result."""
        out: list[dict[str, Any]] = []
        for source in (self.sims, self.androids):
            if source is None:
                continue
            task = self._refreshing.get(id(source))
            if task is None or task.done():
                task = asyncio.create_task(self._refresh(source))
                self._refreshing[id(source)] = task
            if not self._listed.get(id(source)):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(task), 30.0)
            out += source.info()
        return out

    async def _refresh(self, source: Any) -> None:
        try:
            await source.refresh()
        except Exception as e:
            logger.warning("%s list: %s", type(source).__name__, first_line(e))
        self._listed[id(source)] = True

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in self._refreshing.values():
            task.cancel()
        all_frames = [d.frames for d in self.androids.devices.values()] if self.androids else []
        all_frames += list(self.sims.frames.values()) if self.sims else []
        for frames in all_frames:
            await frames.close()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception:
            logger.exception("stream request failed")
        finally:
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        parts = (await reader.readline()).decode("latin-1").split()
        headers: dict[str, str] = {}
        while (line := await reader.readline()) not in (b"\r\n", b"\n", b""):
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.strip().lower()] = value.strip()
        if len(parts) < 2:
            return
        method, path = parts[0], parts[1].split("?", 1)[0]
        origin = headers.get("origin")
        # Only the preview page may use this; also stops DNS-rebinding pages.
        if headers.get("host", "").lower() not in self.hosts or (
                origin not in (None, "null") and origin not in self.page_origins):
            return self._reply(writer, 403, b"forbidden")
        cors = origin if origin in self.page_origins else None
        if method != "GET":
            return self._reply(writer, 405, b"method not allowed", cors=cors)
        kind, _, rest = path.lstrip("/").partition("/")
        dev_id, _, leaf = rest.partition("/")
        if kind == "android" and self.androids is not None and dev_id in self.androids.devices:
            frames = self.androids.devices[dev_id].frames
        elif kind == "sim" and self.sims is not None and dev_id in self.sims.devices:
            frames = self.sims.frames[dev_id]
        else:
            return self._reply(writer, 404, b"not found", cors=cors)
        if leaf == "stream.mjpg":
            return await frames.stream(writer, self._stream_head(cors))
        if leaf == "frames.ws":
            key = headers.get("sec-websocket-key", "")
            if "websocket" not in headers.get("upgrade", "").lower() or not key:
                return self._reply(writer, 400, b"websocket only", cors=cors)
            return await serve_websocket(frames, reader, writer, key)
        if leaf == "frame.jpg" and frames.frame is not None:
            return self._reply(writer, 200, frames.frame, b"image/jpeg", cors)
        return self._reply(writer, 404, b"not found", cors=cors)

    @staticmethod
    def _stream_head(cors: Optional[str]) -> bytes:
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=" + BOUNDARY +
                b"\r\nCache-Control: no-store\r\nConnection: close\r\n")
        if cors:
            head += b"Access-Control-Allow-Origin: " + cors.encode() + b"\r\n"
        return head

    @staticmethod
    def _reply(writer: asyncio.StreamWriter, status: int, body: bytes,
               content_type: bytes = b"text/plain", cors: Optional[str] = None) -> None:
        head = (f"HTTP/1.1 {status} X\r\nContent-Type: {content_type.decode()}\r\n"
                f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n")
        if cors:
            head += f"Access-Control-Allow-Origin: {cors}\r\n"
        writer.write(head.encode() + b"\r\n" + body)
