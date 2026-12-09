"""Device bezel for the preview, drawn from the per-model data that ships with Xcode.

CoreSimulator/Profiles/DeviceTypes holds the screen mask (exact notch and corners) and the name
of the bezel; DeviceKit/Chrome holds the bezel parts and buttons. The Dynamic Island is not in
Xcode's data (Simulator draws it itself), so its size is in ISLAND_* below.

The result is a PNG with a transparent screen; the notch or island is its opaque part. Lay it
over the screen image. Models with a Home button have no mask and give None.
"""
import functools
import hashlib
import json
import os
import plistlib
import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

import config


def _first_dir(env_name, *candidates):
    override = os.environ.get(env_name)
    if override:
        return Path(override).expanduser()
    for path in candidates:
        if path and Path(path).is_dir():
            return Path(path)
    return Path(candidates[0])


def _xcode_dir():
    try:
        return subprocess.run(["xcode-select", "-p"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


_XCODE = _xcode_dir()
# Xcode 26+ keeps these in /Library/Developer; older versions inside the Xcode bundle.
DEVICE_TYPES = _first_dir(
    "DEVICEDECK_DEVICE_TYPES", "/Library/Developer/CoreSimulator/Profiles/DeviceTypes",
    _XCODE and f"{_XCODE}/Platforms/iPhoneOS.platform/Library/Developer/CoreSimulator/Profiles/DeviceTypes")
CHROME_DIR = _first_dir(
    "DEVICEDECK_DEVICE_CHROME", "/Library/Developer/DeviceKit/Chrome",
    _XCODE and f"{_XCODE}/Platforms/iPhoneOS.platform/Library/Developer/DeviceKit/Chrome")
SCALE = 3  # px per point, like Super Retina screens
# The bezel's hole is this much smaller than the display shape that clips the screen. Where both
# have soft (anti-aliased) edges on the same pixels, the page background shows through between
# them as a light seam around a dark screen; the glass now overlaps the screen edge instead.
HOLE_INSET = 2


def _inset(alpha):
    """`alpha` shrunk by HOLE_INSET px, also along the image border (padded with nothing)."""
    pad = HOLE_INSET + 1
    padded = Image.new("L", (alpha.width + 2 * pad, alpha.height + 2 * pad), 0)
    padded.paste(alpha, (pad, pad))
    shrunk = padded.filter(ImageFilter.MinFilter(2 * HOLE_INSET + 1))
    return shrunk.crop((pad, pad, pad + alpha.width, pad + alpha.height))
PRODUCT_RE = re.compile(r"^[A-Za-z]+[0-9]+,[0-9]+$")

# Island width and height in points. Not in Xcode's data: known sizes, not measurements.
ISLAND_SIZE = (126, 37.33)
# Distance from the top by screen width in points: iPhone 14 Pro and 15 use 11.33, newer 14.
ISLAND_TOP = {393: 11.33, 430: 11.33}
ISLAND_TOP_DEFAULT = 14


@functools.lru_cache(maxsize=64)
def find_device_type(product_type):
    if not DEVICE_TYPES.is_dir():
        return None
    for bundle in sorted(DEVICE_TYPES.glob("*.simdevicetype")):
        resources = bundle / "Contents/Resources"
        with open(resources / "profile.plist", "rb") as fp:
            profile = plistlib.load(fp)
        if product_type == profile.get("modelIdentifier") or product_type in profile.get(
            "representedModelIdentifiers", []
        ):
            with open(resources / "capabilities.plist", "rb") as fp:
                capabilities = plistlib.load(fp)
            return resources, profile, capabilities.get("capabilities", capabilities)
    return None


def rasterize(pdf, width, height, tmp):
    """sips renders the PDF as vectors at the target size instead of scaling a bitmap."""
    out = Path(tmp) / f"{abs(hash((str(pdf), width, height)))}.png"
    subprocess.run(
        ["sips", "-s", "format", "png", "-z", str(height), str(width), str(pdf), "--out", str(out)],
        check=True, capture_output=True,
    )
    return Image.open(out).convert("RGBA")


def pdf_size(pdf):
    props = subprocess.run(
        ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(pdf)], check=True, capture_output=True, text=True
    ).stdout.split()
    return round(float(props[props.index("pixelWidth:") + 1])), round(float(props[props.index("pixelHeight:") + 1]))


def render(product_type):
    """(PNG image, metadata), or None when there is no bezel for the model."""
    found = find_device_type(product_type)
    if found is None:
        return None
    resources, profile, capabilities = found
    if not profile.get("framebufferMask"):
        return None  # Home-button models use another bezel; the page draws a plain border
    screen = capabilities["ScreenDimensionsCapability"]
    px_scale = screen["main-screen-scale"]
    points_w = screen["main-screen-width"] / px_scale
    points_h = screen["main-screen-height"] / px_scale
    chrome_name = profile["chromeIdentifier"].rsplit(".", 1)[-1]
    chrome_res = CHROME_DIR / f"{chrome_name}.devicechrome/Contents/Resources"
    chrome = json.loads((chrome_res / "chrome.json").read_text())
    images = chrome["images"]
    bezel = images["sizing"]["leftWidth"] - 1
    gutter = images["devicePadding"]["left"]

    sw, sh = round(points_w * SCALE), round(points_h * SCALE)
    b, g = bezel * SCALE, gutter * SCALE
    fw, fh = sw + 2 * b, sh + 2 * b
    canvas = Image.new("RGBA", (fw + 2 * g, fh), (0, 0, 0, 0))

    with tempfile.TemporaryDirectory() as tmp:
        def part(name, width=None, height=None):
            pdf = chrome_res / f"{name}.pdf"
            w, h = pdf_size(pdf)
            return rasterize(pdf, width or w * SCALE, height or h * SCALE, tmp)

        # The buttons sit under the body and show only at the sides.
        for spec in chrome["inputs"]:
            if not spec.get("image"):
                continue
            pdf = chrome_res / f"{spec['image']}.pdf"
            if not pdf.exists():
                continue
            image = part(spec["image"])
            offset = spec["offsets"]["normal"]
            y = round(offset["y"] * SCALE)
            if spec["anchor"] == "left":
                x = g + round(offset["x"] * SCALE) - image.width
            elif spec["anchor"] == "right":
                x = g + fw + round(offset["x"] * SCALE)
            else:
                continue
            canvas.alpha_composite(image, (max(x, 0), y))

        tl = part(images["topLeft"])
        cw, ch = tl.size
        body = Image.new("RGBA", (fw, fh), (0, 0, 0, 0))
        ImageDraw.Draw(body).rounded_rectangle(
            (b // 2, b // 2, fw - b // 2 - 1, fh - b // 2 - 1), radius=cw, fill=(0, 0, 0, 255)
        )
        body.alpha_composite(part(images["top"], fw - 2 * cw, ch), (cw, 0))
        body.alpha_composite(part(images["bottom"], fw - 2 * cw, ch), (cw, fh - ch))
        body.alpha_composite(part(images["left"], cw, fh - 2 * ch), (0, ch))
        body.alpha_composite(part(images["right"], cw, fh - 2 * ch), (fw - cw, ch))
        body.alpha_composite(tl, (0, 0))
        body.alpha_composite(part(images["topRight"]), (fw - cw, 0))
        body.alpha_composite(part(images["bottomLeft"]), (0, fh - ch))
        body.alpha_composite(part(images["bottomRight"]), (fw - cw, fh - ch))

        # Transparent screen. What the mask does not cover stays black: notch and corners.
        hole = Image.new("L", (sw, sh), 255)
        if profile.get("framebufferMask"):
            mask = rasterize(resources / f"{profile['framebufferMask']}.pdf", sw, sh, tmp)
            hole = _inset(mask.getchannel("A"))
        body.paste((0, 0, 0, 0), (b, b), hole)

    island = False
    if capabilities.get("DeviceSupportsDynamicIsland"):
        iw, ih = (v * SCALE for v in ISLAND_SIZE)
        x0 = b + (sw - iw) / 2
        y0 = b + ISLAND_TOP.get(round(points_w), ISLAND_TOP_DEFAULT) * SCALE
        ImageDraw.Draw(body).rounded_rectangle((x0, y0, x0 + iw, y0 + ih), radius=ih / 2, fill=(0, 0, 0, 255))
        island = True

    canvas.alpha_composite(body, (g, 0))
    meta = {
        "product": product_type,
        "name": capabilities["ArtworkTraits"].get("ArtworkDeviceProductDescription", product_type),
        "screen": [sw, sh],
        "frame": list(canvas.size),
        "offset": [g + b, b],
        "island": island,
        "notch": bool(profile.get("framebufferMask")) and not capabilities.get("DeviceSupportsDynamicIsland"),
    }
    return canvas, meta


def render_mask(product_type):
    """The display shape (rounded corners, notch) as a white PNG whose alpha is the visible
    screen, at the screen size `render` uses; None when the model has no mask. The page clips
    the screen image with it, so square screenshot corners do not show past the bezel."""
    found = find_device_type(product_type)
    if found is None or not found[1].get("framebufferMask"):
        return None
    resources, profile, capabilities = found
    screen = capabilities["ScreenDimensionsCapability"]
    px_scale = screen["main-screen-scale"]
    sw = round(screen["main-screen-width"] / px_scale * SCALE)
    sh = round(screen["main-screen-height"] / px_scale * SCALE)
    with tempfile.TemporaryDirectory() as tmp:
        alpha = rasterize(resources / f"{profile['framebufferMask']}.pdf", sw, sh, tmp).getchannel("A")
    mask = Image.new("RGBA", (sw, sh), (255, 255, 255, 0))
    mask.putalpha(alpha)
    return mask


def frame_files(product_type):
    """(PNG path, metadata) of the model's bezel, drawn on first use and then cached; None when
    the model has no bezel. The display mask is cached next to it as <model>.mask.png."""
    if not product_type or not PRODUCT_RE.match(product_type) or product_type in FOLDABLES:
        return None
    cache = config.runtime_dir() / "frames"
    png, info = cache / f"{product_type}.png", cache / f"{product_type}.json"
    mask = cache / f"{product_type}.mask.png"
    if not (png.exists() and info.exists() and mask.exists()):
        rendered = render(product_type)
        if rendered is None:
            return None
        image, meta = rendered
        cache.mkdir(parents=True, exist_ok=True)
        image.save(png, optimize=True)
        shape = render_mask(product_type)
        if shape is not None:
            shape.save(mask, optimize=True)
        meta["mask"] = shape is not None
        info.write_text(json.dumps(meta))
    return png, json.loads(info.read_text())


def mask_file(product_type):
    """Path of the cached display mask PNG, or None."""
    found = frame_files(product_type)
    if found is None:
        return None
    mask = found[0].with_name(f"{product_type}.mask.png")
    return mask if mask.exists() else None


# Models that draw a larger image than their panel and scale it down (iPhone 12 mini and 13 mini
# render 1125x2436 for a 1080x2340 panel). Their iOS 27 video carries that drawn size.
RENDER_SIZE = {"iPhone13,1": [1125, 2436], "iPhone14,4": [1125, 2436]}


# Foldables (iPhone Duo): Xcode has no bezel for them (its chrome is a placeholder), so the bezel
# is drawn here, one per display: the cover display while folded, the inner one while open. The
# display shape (corners) comes from each display's mask in the device profile; the body, hinge,
# buttons and camera are drawn from the measurements below (fractions of the body, in pixels at
# SCALE 3), not from any Apple artwork. Keyed by the display size as shown ("WxH", after the turn
# in display_rotations); the page picks the bezel for the size the stream reports.
FOLDABLES = {
    "iPhone19,4": {
        "1398x2034": {  # folded: cover display, hinge on the left
            "border": 54, "hinge": "left", "camera": (0.898, 0.070),
            "buttons": [("top", 0.45, 0.57), ("top", 0.61, 0.73), ("right", 0.29, 0.44)],
        },
        "2853x2007": {  # open: inner display, the fold runs top to bottom in the middle
            "border": 66, "hinge": "middle", "camera": None,  # iOS draws under it: not cut out
            "buttons": [("top", 0.525, 0.57), ("top", 0.585, 0.63), ("right", 0.22, 0.33)],
        },
    },
}
CAMERA = 108  # punch-hole diameter, px
FRAME_EDGE = 10  # metal band around the black glass, px
FRAME_COLOR = (58, 66, 84, 255)
HINGE_COLOR = (44, 50, 64, 255)
BUTTON_COLOR = (70, 80, 100, 255)
VARIANT_RE = re.compile(r"^[0-9]{2,5}x[0-9]{2,5}$")


def _displays(product_type):
    """{"WxH" as shown: (display dict from the profile, clockwise turn)} for a foldable."""
    found = find_device_type(product_type)
    if found is None:
        return {}
    out = {}
    for display in found[2].get("displays", []):
        if display.get("displayType") != "integrated":
            continue
        turn = (360 - int(display.get("nativeRotation", 0))) % 360
        w, h = display["width"], display["height"]
        out[f"{h}x{w}" if turn in (90, 270) else f"{w}x{h}"] = (display, turn)
    return out


def draw_foldable(product_type, variant):
    """(bezel PNG image, display shape image, metadata) for one display of a foldable."""
    spec = FOLDABLES[product_type][variant]
    display, turn = _displays(product_type)[variant]
    resources = find_device_type(product_type)[0]
    sw, sh = (int(v) for v in variant.split("x"))
    with tempfile.TemporaryDirectory() as tmp:
        shape = rasterize(resources / f"{display['framebufferMaskIdentifier']}.pdf",
                          display["width"], display["height"], tmp).getchannel("A")
    if turn:
        shape = shape.rotate(-turn, expand=True)  # PIL turns counterclockwise
    if spec["camera"]:  # iOS keeps clear of it (the status bar sits below)
        cx, cy = spec["camera"][0] * sw, spec["camera"][1] * sh
        ImageDraw.Draw(shape).ellipse((cx - CAMERA / 2, cy - CAMERA / 2, cx + CAMERA / 2, cy + CAMERA / 2), fill=0)

    b = spec["border"]
    slab = 34 if spec["hinge"] == "left" else 0  # the folded-away half, seen edge on
    pad = 12  # room for the buttons
    ox, oy = pad + slab + b, pad + b
    fw, fh = ox + sw + b + pad, oy + sh + b + pad
    # Corner radii of the body: the display's, plus the border. Drawn at 2x, then scaled down.
    radii = {k: display.get(f"cornerRadius{k}", 55) * SCALE + b for k in ("UL", "UR", "LR", "LL")}
    if turn == 90:  # the corners move with the turn
        radii = {"UL": radii["LL"], "UR": radii["UL"], "LR": radii["UR"], "LL": radii["LR"]}
    k = 2
    big = Image.new("RGBA", (fw * k, fh * k), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)

    def body(x0, y0, x1, y1, color, shrink=0):
        """Rounded box with the four radii (less `shrink`), as the union of four rounded boxes."""
        mask = Image.new("L", big.size, 0)
        mdraw = ImageDraw.Draw(mask)
        for corner, flags in (("UL", (True, False, False, False)), ("UR", (False, True, False, False)),
                              ("LR", (False, False, True, False)), ("LL", (False, False, False, True))):
            part = Image.new("L", big.size, 0)
            ImageDraw.Draw(part).rounded_rectangle((x0 * k, y0 * k, x1 * k, y1 * k),
                                                   radius=max(1, (radii[corner] - shrink) * k), fill=255,
                                                   corners=flags)
            mask = part if corner == "UL" else ImageChops.darker(mask, part)
        big.paste(color, (0, 0), mask)

    bx0, by0, bx1, by1 = ox - b, oy - b, ox + sw + b, oy + sh + b
    for side, start, stop in spec["buttons"]:
        if side == "top":
            x0, x1 = bx0 + start * (bx1 - bx0), bx0 + stop * (bx1 - bx0)
            draw.rounded_rectangle((x0 * k, (by0 - 9) * k, x1 * k, (by0 + 10) * k), radius=6 * k, fill=BUTTON_COLOR)
        else:
            y0, y1 = by0 + start * (by1 - by0), by0 + stop * (by1 - by0)
            draw.rounded_rectangle(((bx1 - 10) * k, y0 * k, (bx1 + 9) * k, y1 * k), radius=6 * k, fill=BUTTON_COLOR)
    if slab:
        draw.rounded_rectangle(((bx0 - slab) * k, (by0 + 30) * k, (bx0 + 20) * k, (by1 - 30) * k),
                               radius=16 * k, fill=HINGE_COLOR)
    body(bx0, by0, bx1, by1, FRAME_COLOR)
    body(bx0 + FRAME_EDGE, by0 + FRAME_EDGE, bx1 - FRAME_EDGE, by1 - FRAME_EDGE, (0, 0, 0, 255), FRAME_EDGE)
    if spec["hinge"] == "middle":  # where the two halves meet, on the metal band
        mid = (bx0 + bx1) / 2
        for y0, y1 in ((by0, by0 + FRAME_EDGE + 2), (by1 - FRAME_EDGE - 2, by1)):
            draw.rectangle(((mid - 3) * k, y0 * k, (mid + 3) * k, y1 * k), fill=HINGE_COLOR)
    image = big.resize((fw, fh), Image.LANCZOS)
    # Cut the display out of the glass.
    image.paste((0, 0, 0, 0), (ox, oy), _inset(shape))
    mask = Image.new("RGBA", (sw, sh), (255, 255, 255, 0))
    mask.putalpha(shape)
    return image, mask, {"screen": [sw, sh], "frame": [fw, fh], "offset": [ox, oy]}


def bezel_variant_files(product_type, variant):
    """(PNG path, mask path, metadata) of one display of a foldable, drawn on first use and cached
    in the runtime dir; None for an unknown model or display."""
    if variant not in FOLDABLES.get(product_type, {}) or variant not in _displays(product_type):
        return None
    cache = config.runtime_dir() / "frames"
    base = f"{product_type}.{variant}"
    png, mask, info = cache / f"{base}.png", cache / f"{base}.mask.png", cache / f"{base}.json"
    if not (png.exists() and mask.exists() and info.exists()):
        image, shape, meta = draw_foldable(product_type, variant)
        cache.mkdir(parents=True, exist_ok=True)
        image.save(png, optimize=True)
        shape.save(mask, optimize=True)
        info.write_text(json.dumps(meta))
    return png, mask, json.loads(info.read_text())


def _rev(*paths):
    """Short hash of the bezel files: the page adds it to their URLs (served with a long cache
    lifetime), so a redrawn bezel is fetched again instead of an old one from the browser cache."""
    digest = hashlib.sha1()
    for path in paths:
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def _variants_meta(product_type):
    variants = {}
    for variant in FOLDABLES[product_type]:
        found = bezel_variant_files(product_type, variant)
        if found is None:
            continue
        meta = found[2]
        variants[variant] = {**meta, "product": product_type, "mask": True, "content": meta["screen"],
                             "variant": variant, "rev": _rev(found[0], found[1])}
    if not variants:
        return None
    first = next(iter(variants.values()))
    found = find_device_type(product_type)
    name = found[2]["ArtworkTraits"].get("ArtworkDeviceProductDescription") if found else None
    return {**first, "product": product_type, "name": name or product_type, "island": False,
            "notch": False, "variants": variants}


def display_rotations(product_type):
    """simcap's turn list ("WxH:deg,...") for displays mounted turned (nativeRotation in the
    device profile), e.g. "2007x2853:90" for iPhone Duo's inner display; "" when none."""
    found = find_device_type(product_type) if product_type else None
    if found is None:
        return ""
    turns = []
    for display in found[2].get("displays", []):
        native = int(display.get("nativeRotation", 0)) % 360
        if native and display.get("displayType") == "integrated":
            turns.append(f"{display['width']}x{display['height']}:{(360 - native) % 360}")
    return ",".join(turns)


def frame_meta(product_type):
    """Bezel geometry for the page (no image), or None. "content" is the size of the image the
    phone draws, which its video stream carries (padded on the right and bottom). A model in
    FOLDABLES also has "variants": the same per display size ("WxH")."""
    if product_type in FOLDABLES:
        return _variants_meta(product_type)
    found = frame_files(product_type)
    if found is None:
        return None
    meta = found[1]
    out = {k: meta[k] for k in ("product", "name", "screen", "frame", "offset", "island", "notch")}
    out["mask"] = bool(meta.get("mask"))
    png = found[0]
    out["rev"] = _rev(*[p for p in (png, png.with_name(f"{product_type}.mask.png")) if p.exists()])
    out["content"] = RENDER_SIZE.get(product_type, out["screen"])
    return out
