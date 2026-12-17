"""Tests for side_panels.py: child processes die with their task, a closed Frames stays closed,
and adb is found like the deck CLI finds it. No device is touched."""
import asyncio
import io
import os
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import side_panels  # noqa: E402
from PIL import Image  # noqa: E402


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Spawned:
    """Records every process side_panels starts."""

    def __init__(self) -> None:
        self.procs: list[asyncio.subprocess.Process] = []
        self._real = asyncio.create_subprocess_exec

    async def __call__(self, *args, **kw):
        proc = await self._real(*args, **kw)
        self.procs.append(proc)
        return proc


class FakeWriter:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_kills_child(self):
        spawned = Spawned()
        with mock.patch.object(side_panels.asyncio, "create_subprocess_exec", spawned):
            task = asyncio.create_task(side_panels.run("sleep", "30", timeout=60))
            while not spawned.procs:
                await asyncio.sleep(0.01)
            pid = spawned.procs[0].pid
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNotNone(spawned.procs[0].returncode)
        self.assertFalse(alive(pid))

    async def test_timeout_kills_child(self):
        spawned = Spawned()
        with mock.patch.object(side_panels.asyncio, "create_subprocess_exec", spawned):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await side_panels.run("sleep", "30", timeout=0.2)
        self.assertIsNotNone(spawned.procs[0].returncode)
        self.assertFalse(alive(spawned.procs[0].pid))

    async def test_output_and_failure(self):
        self.assertEqual(await side_panels.run("echo", "hi"), "hi\n")
        with self.assertRaises(RuntimeError):
            await side_panels.run("false")


class FramesTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_kills_capture_and_ends_stream(self):
        spawned = Spawned()

        async def capture(frames):
            await frames.publish(b"\xff\xd8x\xff\xd9")
            await side_panels.run("sleep", "30", timeout=60)

        with mock.patch.object(side_panels.asyncio, "create_subprocess_exec", spawned):
            frames = side_panels.Frames(capture)
            writer = FakeWriter()
            viewer = asyncio.create_task(frames.stream(writer, b"HTTP/1.1 200 OK\r\n"))
            while not spawned.procs:
                await asyncio.sleep(0.01)
            await frames.close()
            await asyncio.wait_for(viewer, 2.0)
        self.assertTrue(frames.closed)
        self.assertFalse(alive(spawned.procs[0].pid))
        self.assertEqual(frames.viewers, 0)
        frames._ensure_capture()
        self.assertTrue(frames._task is None or frames._task.done())
        late = FakeWriter()
        await asyncio.wait_for(frames.stream(late, b"HTTP/1.1 200 OK\r\n"), 1.0)
        self.assertEqual(late.data, b"")
        self.assertEqual(len(spawned.procs), 1)


class SimulatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_removes_screenshot(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(config, "RUNTIME_DIR", Path(tmp)):
            path = Path(tmp) / "sim-UDID.jpeg"
            started = asyncio.Event()

            async def fake_run(*args, timeout=10.0):
                Path(args[-1]).write_bytes(b"partial")
                started.set()
                await asyncio.sleep(30)

            sims = side_panels.Simulators()
            frames = side_panels.Frames(lambda f: sims._capture_shots("UDID", f))
            frames.viewers = 1
            with mock.patch.object(side_panels, "run", fake_run):
                frames._ensure_capture()
                await asyncio.wait_for(started.wait(), 2.0)
                self.assertTrue(path.exists())
                await frames.close()
            self.assertFalse(path.exists())


class AllowlistTests(unittest.TestCase):
    def panels(self, bind: str) -> side_panels.SidePanels:
        with mock.patch.object(side_panels, "adb_path", return_value=None), \
                mock.patch.object(side_panels.shutil, "which", return_value=None):
            return side_panels.SidePanels(bind, 7318, 7317)

    def test_default_bind(self):
        p = self.panels("127.0.0.1")
        self.assertEqual(p.hosts, {"127.0.0.1:7318", "localhost:7318"})
        self.assertEqual(p.page_origins, {"http://127.0.0.1:7317", "http://localhost:7317"})

    def test_ipv6_bind(self):
        p = self.panels("::1")
        self.assertIn("[::1]:7318", p.hosts)
        self.assertIn("http://[::1]:7317", p.page_origins)
        self.assertIn("127.0.0.1:7318", p.hosts)


class AdbPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.empty_path = Path(self.tmp.name) / "bin"
        self.empty_path.mkdir()

    def env(self, **kw):
        base = {"PATH": str(self.empty_path), "HOME": str(self.home)}
        base.update(kw)
        return mock.patch.dict(os.environ, base, clear=True)

    def make_adb(self, root: Path) -> Path:
        adb = root / "platform-tools" / "adb"
        adb.parent.mkdir(parents=True)
        adb.write_text("#!/bin/sh\n")
        adb.chmod(adb.stat().st_mode | stat.S_IXUSR)
        return adb

    def test_env_override_first(self):
        on_path = self.empty_path / "adb"
        on_path.write_text("#!/bin/sh\n")
        on_path.chmod(0o755)
        with self.env(ADB="/custom/adb"):
            self.assertEqual(side_panels.adb_path(), "/custom/adb")
        with self.env():
            self.assertEqual(side_panels.adb_path(), str(on_path))

    def test_android_home_then_sdk_root_then_default(self):
        home_adb = self.make_adb(Path(self.tmp.name) / "sdk1")
        root_adb = self.make_adb(Path(self.tmp.name) / "sdk2")
        default_adb = self.make_adb(self.home / "Library/Android/sdk")
        with self.env(ANDROID_HOME=str(home_adb.parent.parent), ANDROID_SDK_ROOT=str(root_adb.parent.parent)):
            self.assertEqual(side_panels.adb_path(), str(home_adb))
        with self.env(ANDROID_SDK_ROOT=str(root_adb.parent.parent)):
            self.assertEqual(side_panels.adb_path(), str(root_adb))
        with self.env():
            self.assertEqual(side_panels.adb_path(), str(default_adb))

    def test_missing(self):
        with self.env():
            self.assertIsNone(side_panels.adb_path())


def jpeg(color, size=(40, 80)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


class ShotToJpegTests(unittest.TestCase):
    def check(self, data: bytes, rgb):
        img = Image.open(io.BytesIO(side_panels.shot_to_jpeg(data)))
        self.assertEqual(img.format, "JPEG")
        self.assertEqual(img.size, (20, 40))
        for got, want in zip(img.convert("RGB").getpixel((10, 20)), rgb):
            self.assertAlmostEqual(got, want, delta=12)

    def test_jpeg_from_screencap_j(self):
        self.check(jpeg((200, 30, 30)), (200, 30, 30))

    def test_raw_rgba_with_and_without_colour_space(self):
        pixels = bytes([10, 200, 30, 255]) * (40 * 80)
        self.check(struct.pack("<III", 40, 80, 1) + pixels, (10, 200, 30))
        self.check(struct.pack("<IIII", 40, 80, 1, 1) + pixels, (10, 200, 30))

    def test_raw_rgb565(self):
        red = struct.pack("<H", 0xF800) * (40 * 80)
        self.check(struct.pack("<IIII", 40, 80, 4, 1) + red, (255, 0, 0))

    def test_bad_raw(self):
        with self.assertRaises(RuntimeError):
            side_panels.shot_to_jpeg(struct.pack("<III", 40, 80, 1) + b"short")
        with self.assertRaises(RuntimeError):
            side_panels.shot_to_jpeg(struct.pack("<III", 1, 1, 99) + b"xxxx")
        with self.assertRaises(RuntimeError):
            side_panels.shot_to_jpeg(b"")


def fake_adb(root: Path, screenrecord: str, screencap: str, logcat: str = "") -> str:
    """An adb that answers detect() and logcat, and runs the given snippets for screenrecord and
    screencap."""
    adb = root / "adb"
    adb.write_text(f"""#!/bin/sh
shift 2
echo "$@" >> "{root}/calls"
case "$*" in
  "shell wm size") echo "Physical size: 40x80" ;;
  shell\\ getprop*) printf '16\\n36\\n\\nCPH2645\\nfp/1\\n' ;;
  "exec-out screenrecord"*) {screenrecord} ;;
  "exec-out screencap"*) {screencap} ;;
  "shell logcat"*) echo "{logcat}" ;;
  *) ;;
esac
""")
    adb.chmod(0o755)
    return str(adb)


BLOCKED = ("W screenrecord: Waited for hwservicemanager.ready for a second, waiting another...")


class AndroidFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "shot.jpg").write_bytes(jpeg((0, 0, 255)))
        patches = [mock.patch.object(config, "RUNTIME_DIR", self.root),
                   mock.patch.object(side_panels, "FIRST_DATA_SECS", 2.0),
                   mock.patch.object(side_panels, "RETRY_SECS", 0.05)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def watch(self, device, count=1, timeout=30.0):
        device.frames.viewers = 1
        device.frames._ensure_capture()
        try:
            async with device.frames.new_frame:
                await asyncio.wait_for(device.frames.new_frame.wait_for(
                    lambda: device.frames.frame_no >= count), timeout)
        finally:
            device.frames.viewers = 0
            await device.frames.close()

    async def test_blocked_encoder_switches_to_screenshots_for_good(self):
        shot = f'cat "{self.root}/shot.jpg"'
        adb = fake_adb(self.root, "exec sleep 30", shot, logcat=BLOCKED)
        device = side_panels.Android("f8d878ea", adb)
        await self.watch(device)
        self.assertTrue(device.screenshots)
        self.assertTrue(device.shot_jpeg)
        self.assertIn("screenshots", device.info()["meta"])
        self.assertTrue(device.info()["live"])
        calls = (self.root / "calls").read_text()
        self.assertEqual(calls.count("exec-out screenrecord"), 1)
        self.assertNotIn("pkill", calls)  # it would also end an Appium screen recording
        self.assertEqual((self.root / "android-screenshots-f8d878ea").read_text().strip(), "fp/1")
        # The next session skips screenrecord on the same build.
        again = side_panels.Android("f8d878ea", adb)
        await self.watch(again, count=1)
        self.assertEqual((self.root / "calls").read_text().count("exec-out screenrecord"), 1)

    async def test_raw_when_screencap_j_fails(self):
        raw = self.root / "shot.raw"
        raw.write_bytes(struct.pack("<IIII", 40, 80, 1, 1) + bytes([0, 255, 0, 255]) * 3200)
        shot = f'if [ "$3" = "-j" ]; then echo "usage: screencap" >&2; exit 1; fi; cat "{raw}"'
        device = side_panels.Android("dev1", fake_adb(self.root, "exec sleep 30", shot, logcat=BLOCKED))
        await self.watch(device)
        self.assertIs(device.shot_jpeg, False)
        self.assertEqual(Image.open(io.BytesIO(device.frames.frame)).size, (20, 40))

    async def test_quick_exits_switch_to_screenshots_for_a_while(self):
        device = side_panels.Android("dev2", fake_adb(self.root, "exit 1", f'cat "{self.root}/shot.jpg"'))
        with mock.patch.object(side_panels, "FIRST_DATA_SECS", 30.0):
            await self.watch(device, count=1)
        self.assertFalse(device.screenshots)
        self.assertGreater(device.shots_until, side_panels.time.monotonic())
        self.assertFalse((self.root / "android-screenshots-dev2").exists())
        # A run slowed down by a busy machine does not count as quick, so there can be more.
        self.assertGreaterEqual((self.root / "calls").read_text().count("exec-out screenrecord"),
                                side_panels.QUICK_EXITS)

    async def test_stuck_without_blocked_encoder_is_retried(self):
        """A busy phone whose screenrecord is slow is not switched for good."""
        device = side_panels.Android("dev5", fake_adb(self.root, "exec sleep 30", f'cat "{self.root}/shot.jpg"'))
        with mock.patch.object(side_panels, "FIRST_DATA_SECS", 0.5):
            await self.watch(device, count=1)
        self.assertFalse(device.screenshots)
        self.assertGreater(device.shots_until, side_panels.time.monotonic())
        self.assertGreaterEqual((self.root / "calls").read_text().count("exec-out screenrecord"),
                                side_panels.QUICK_EXITS)
        self.assertFalse((self.root / "android-screenshots-dev5").exists())

    async def test_marker_of_other_build_is_ignored(self):
        (self.root / "android-screenshots-dev3").write_text("fp/0\n")
        device = side_panels.Android("dev3", fake_adb(self.root, "exit 1", "exit 1"))
        await device.detect()
        self.assertFalse(device.screenshots)

    async def test_emulator_never_switches(self):
        device = side_panels.Android("emulator-5554", fake_adb(self.root, "exec sleep 30", "exit 1"))
        device.frames.viewers = 1
        device.frames._ensure_capture()
        await asyncio.sleep(5.0)  # longer than FIRST_DATA_SECS
        device.frames.viewers = 0
        await device.frames.close()
        self.assertFalse(device.screenshots)
        self.assertNotIn("screencap", (self.root / "calls").read_text())

    async def test_working_screenrecord_is_kept(self):
        device = side_panels.Android("dev4", fake_adb(self.root, "exit 1", "exit 1"))
        await device.detect()

        async def record_once(frames):
            await frames.publish(b"\xff\xd8x\xff\xd9")
            await asyncio.sleep(30)

        with mock.patch.object(device, "_record_once", record_once):
            await self.watch(device, count=1)
        self.assertFalse(device.screenshots)
        self.assertNotIn("screenshots", device.info()["meta"])


if __name__ == "__main__":
    unittest.main()
