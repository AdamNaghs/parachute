"""Make the app icon "Sky" from the menu bar glyph parachute.svg: a white chute on a blue gradient rounded square.
Writes parachute/assets/parachute.icns (every size macOS wants), docs/assets/icon.png (512 px, for the README) and
docs/assets/social-preview.png (1280x640, GitHub's social preview). Run on macOS: uv run python scripts/make_icon.py
(AppKit draws offscreen, iconutil packs). The menu bar keeps the plain parachute.svg, which macOS tints.
"""
import subprocess
import tempfile
from pathlib import Path

from AppKit import (NSAttributedString, NSBezierPath, NSBitmapImageRep, NSColor, NSDeviceRGBColorSpace, NSFont,
                    NSFontAttributeName, NSForegroundColorAttributeName, NSGradient, NSGraphicsContext, NSImage,
                    NSMakeRect, NSPNGFileType)

ROOT = Path(__file__).resolve().parent.parent
ASSETS, DOCS = ROOT / "parachute" / "assets", ROOT / "docs" / "assets"
CANOPY = 'd="M224,120a96,96,0,0,0-192,0Z" fill="none"'
GLYPH = 824 * 84 / 128  # the mockup's 84 px glyph on its 128 px icon (~66% of the square)


def rgb(hex_: str, alpha: float = 1.0) -> NSColor:
    r, g, b = (int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, alpha)


def white_glyph() -> NSImage:
    """parachute.svg in white, its canopy also filled white at 22% (the mockup's #chute-fill)."""
    svg = (ASSETS / "parachute.svg").read_text()
    assert CANOPY in svg, "parachute.svg's canopy path changed"
    svg = svg.replace(CANOPY, CANOPY.replace('fill="none"', 'fill="white" fill-opacity=".22"'))
    glyph = NSImage.alloc().initWithData_(svg.replace("currentColor", "white").encode())
    assert glyph is not None, "AppKit couldn't load parachute.svg"
    return glyph


def png(w: int, h: int, draw) -> bytes:
    """draw() into a w x h transparent bitmap, offscreen; the PNG's bytes."""
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
        None, w, h, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
    draw()
    NSGraphicsContext.restoreGraphicsState()
    return bytes(rep.representationUsingType_properties_(NSPNGFileType, {}))


def render(glyph: NSImage, px: int) -> bytes:
    """One icon PNG, px square. Apple's icon grid on a 1024 canvas: an 824 square, 185 corners, 100 margin."""
    def draw():
        s = px / 1024
        square = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(100 * s, 100 * s, 824 * s, 824 * s),
                                                                         185 * s, 185 * s)
        NSGradient.alloc().initWithStartingColor_endingColor_(rgb("#0a84ff"), rgb("#5ac8fa")).drawInBezierPath_angle_(
            square, 90)  # bottom to top: #5ac8fa at the top
        NSGraphicsContext.saveGraphicsState()
        square.addClip()
        rgb("#ffffff", 0.16).set()  # the mockup's .i-b::after: 120% wide, from 30% below the bottom to 25% above it
        NSBezierPath.bezierPathWithOvalInRect_(NSMakeRect(17.6 * s, -147.2 * s, 988.8 * s, 453.2 * s)).fill()
        NSGraphicsContext.restoreGraphicsState()
        o = 512 - GLYPH / 2
        glyph.drawInRect_(NSMakeRect(o * s, o * s, GLYPH * s, GLYPH * s))
    return png(px, px, draw)


def social_preview(icon: bytes) -> bytes:
    """1280x640 on #f5f5f7: the icon on the left, "Parachute" and the tagline to its right."""
    def draw():
        rgb("#f5f5f7").set()
        NSBezierPath.fillRect_(NSMakeRect(0, 0, 1280, 640))
        NSImage.alloc().initWithData_(icon).drawInRect_(NSMakeRect(80, 100, 440, 440))
        for text, font, color, y in (("Parachute", NSFont.boldSystemFontOfSize_(120), "#1d1d1f", 318),
                                     ("Wake word gate for OpenAI Skydive", NSFont.systemFontOfSize_(42), "#6e6e73", 246)):
            NSAttributedString.alloc().initWithString_attributes_(
                text, {NSFontAttributeName: font, NSForegroundColorAttributeName: rgb(color)}).drawAtPoint_((540, y))
    return png(1280, 640, draw)


def main() -> None:
    glyph = white_glyph()
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "parachute.iconset"
        iconset.mkdir()
        for pt in (16, 32, 128, 256, 512):
            for scale, suffix in ((1, ""), (2, "@2x")):
                (iconset / f"icon_{pt}x{pt}{suffix}.png").write_bytes(render(glyph, pt * scale))
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(ASSETS / "parachute.icns")], check=True)
    DOCS.mkdir(parents=True, exist_ok=True)
    (DOCS / "icon.png").write_bytes(render(glyph, 512))
    (DOCS / "social-preview.png").write_bytes(social_preview(render(glyph, 1024)))
    for path in (ASSETS / "parachute.icns", DOCS / "icon.png", DOCS / "social-preview.png"):
        print(path)


if __name__ == "__main__":
    main()
