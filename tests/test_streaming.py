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


class FoldableBezelTest(unittest.TestCase):
    """The bezel drawn for a foldable (iPhone Duo), one per display. Needs the iPhone Duo device
    profile from Xcode for the display shapes."""

    def setUp(self):
        if device_frame.find_device_type("iPhone19,4") is None:
            self.skipTest("no iPhone Duo device profile")
        import tempfile
        self.runtime = tempfile.TemporaryDirectory()
        patcher = mock.patch.object(device_frame.config, "RUNTIME_DIR", Path(self.runtime.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.runtime.cleanup)

    def test_a_bezel_per_display(self):
        meta = device_frame.frame_meta("iPhone19,4")
        self.assertEqual(sorted(meta["variants"]), ["1398x2034", "2853x2007"])  # inner one turned
        self.assertEqual(meta["variant"], "1398x2034")
        for variant, info in meta["variants"].items():
            sw, sh = info["screen"]
            fw, fh = info["frame"]
            ox, oy = info["offset"]
            self.assertEqual(f"{sw}x{sh}", variant)
            self.assertTrue(ox + sw < fw and oy + sh < fh)
            self.assertRegex(info["rev"], r"^[0-9a-f]{10}$")  # cache-busting URL suffix
        # Xcode's placeholder chrome is never drawn for it.
        self.assertIsNone(device_frame.frame_files("iPhone19,4"))

    def test_display_shape(self):
        from PIL import Image
        for variant, camera in (("1398x2034", (0.898, 0.070)), ("2853x2007", None)):
            png, mask, meta = device_frame.bezel_variant_files("iPhone19,4", variant)
            shape = Image.open(mask).getchannel("A")
            w, h = shape.size
            self.assertEqual(shape.getpixel((w // 2, h // 2)), 255)  # the screen shows
            self.assertEqual(shape.getpixel((w - 2, 2)), 0)  # rounded corner
            if camera:
                self.assertEqual(shape.getpixel((int(camera[0] * w), int(camera[1] * h))), 0)  # camera
            bezel = Image.open(png).getchannel("A")
            ox, oy = meta["offset"]
            self.assertEqual(bezel.getpixel((ox + w // 2, oy + h // 2)), 0)  # see-through screen
            self.assertEqual(bezel.getpixel((ox - 20, oy + h // 2)), 255)  # opaque border

    def test_unknown_display(self):
        self.assertIsNone(device_frame.bezel_variant_files("iPhone19,4", "100x100"))

    def test_display_rotations(self):
        self.assertEqual(device_frame.display_rotations("iPhone19,4"), "2007x2853:90")

    def test_variant_names(self):
        self.assertTrue(device_frame.VARIANT_RE.match("2853x2007"))
        for bad in ("../x", "2007x", "x2853", "2007x2853.png"):
            self.assertFalse(device_frame.VARIANT_RE.match(bad))


class BezelSeamTest(unittest.TestCase):
    """The glass overlaps the screen edge, so no page background shows between them."""

    def test_hole_smaller_than_display_shape(self):
        if device_frame.find_device_type("iPhone13,2") is None:
            self.skipTest("no iPhone 12 device profile")
        import tempfile
        from PIL import Image
        with tempfile.TemporaryDirectory() as runtime, \
                mock.patch.object(device_frame.config, "RUNTIME_DIR", Path(runtime)):
            png, meta = device_frame.frame_files("iPhone13,2")
            bezel = Image.open(png).getchannel("A")
            shape = Image.open(device_frame.mask_file("iPhone13,2")).getchannel("A")
            ox, oy = meta["offset"]
            w, h = shape.size
            # Wherever the screen is partly hidden by its shape, the bezel is fully opaque.
            for y in range(0, h, 7):
                for x in list(range(0, 40)) + list(range(w - 40, w)):
                    if 0 < shape.getpixel((x, y)) < 255:
                        self.assertEqual(bezel.getpixel((ox + x, oy + y)), 255, (x, y))
