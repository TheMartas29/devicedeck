"""Tests for the simulator stream: the WebSocket helpers in side_panels.py, the screenshot
fallback switch, and the iPhone video padding crop in viewer_patch.py. No device is touched."""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import device_frame  # noqa: E402
import side_panels  # noqa: E402
import viewer_patch  # noqa: E402


class WebSocketTest(unittest.IsolatedAsyncioTestCase):
    def test_accept_matches_rfc_example(self):
        self.assertEqual(side_panels.ws_accept("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")

    def test_frame_lengths(self):
        self.assertEqual(side_panels.ws_frame(b"ab")[:2], b"\x82\x02")
        self.assertEqual(side_panels.ws_frame(b"x" * 200)[:4], b"\x82\x7e\x00\xc8")
        self.assertEqual(side_panels.ws_frame(b"x" * 70000)[:2], b"\x82\x7f")
        self.assertEqual(side_panels.ws_frame(b"x" * 70000)[2:10], (70000).to_bytes(8, "big"))

    async def test_wait_close_skips_masked_frames_until_close(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x89\x82" + b"mask" + b"hi")  # masked ping with 2 bytes
        reader.feed_data(b"\x88\x80" + b"mask")          # masked close
        await asyncio.wait_for(side_panels.ws_wait_close(reader), 1)

    async def test_serve_ends_when_viewer_goes(self):
        async def capture(frames):
            await frames.publish(b"jpeg")
            while not frames.idle():
                await asyncio.sleep(0.01)
        frames = side_panels.Frames(capture)
        sent, gone = [], asyncio.Event()

        async def send(frame):
            sent.append(frame)
            gone.set()
            async with frames.new_frame:
                frames.new_frame.notify_all()
        await asyncio.wait_for(frames.serve(send, gone), 2)
        self.assertEqual(sent, [b"jpeg"])
        self.assertEqual(frames.viewers, 0)
        await frames.close()


class FallbackTest(unittest.IsolatedAsyncioTestCase):
    async def test_env_forces_screenshots(self):
        sims = side_panels.Simulators()
        with mock.patch.object(side_panels.config, "env", return_value="screenshot"):
            self.assertFalse(await sims._ensure_simcap())
        self.assertIn("screenshot", sims.simcap_error)

    async def test_build_failure_falls_back(self):
        sims = side_panels.Simulators()

        async def failing_run(*args, **kw):
            if args[0] == "xcode-select":
                return "/nowhere/Contents/Developer\n"
            raise RuntimeError("swiftc failed")
        with mock.patch.object(side_panels.config, "env", return_value=None), \
                mock.patch.object(side_panels, "run", failing_run), \
                mock.patch.object(side_panels.config, "runtime_dir", return_value=Path("/nonexistent")):
            self.assertFalse(await sims._ensure_simcap())
        self.assertEqual(sims.simcap_error, "swiftc failed")


class ViewerPatchTest(unittest.TestCase):
    def test_draw_frame_crops_to_content(self):
        js = viewer_patch.js()
        self.assertIn(b"deckContent(f.displayWidth, f.displayHeight)", js)
        self.assertNotIn(viewer_patch.DRAW_FRAME_HEAD, js)

    def test_unknown_viewer_left_alone(self):
        self.assertEqual(viewer_patch._crop_padding(b"other"), b"other")

    def test_mini_content_size(self):
        self.assertEqual(device_frame.RENDER_SIZE["iPhone13,1"], [1125, 2436])


if __name__ == "__main__":
    unittest.main()
