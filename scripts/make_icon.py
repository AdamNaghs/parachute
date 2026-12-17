"""Make parachute/assets/parachute.icns (the app icon) from the menu bar glyph parachute.svg: a dark glyph on a light
rounded square, every size macOS wants. Run on macOS: uv run python scripts/make_icon.py (AppKit draws, iconutil packs).
"""
import subprocess
import tempfile
from pathlib import Path

from AppKit import (NSBezierPath, NSBitmapImageRep, NSColor, NSDeviceRGBColorSpace, NSGraphicsContext, NSImage,
                    NSMakeRect, NSPNGFileType)

ASSETS = Path(__file__).resolve().parent.parent / "parachute" / "assets"


def render(glyph: NSImage, px: int) -> bytes:
    """One PNG, px square. Apple's icon grid on a 1024 canvas: an 824 square, 185 corners, 100 margin."""
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
        None, px, px, 8, 4, True, False, NSDeviceRGBColorSpace, 0, 0)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
    s = px / 1024
    NSColor.colorWithWhite_alpha_(0.96, 1.0).set()
    NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(NSMakeRect(100 * s, 100 * s, 824 * s, 824 * s),
                                                           185 * s, 185 * s).fill()
    glyph.drawInRect_(NSMakeRect(232 * s, 232 * s, 560 * s, 560 * s))  # the SVG's currentColor strokes draw black
    NSGraphicsContext.restoreGraphicsState()
    return bytes(rep.representationUsingType_properties_(NSPNGFileType, {}))


def main() -> None:
    glyph = NSImage.alloc().initWithContentsOfFile_(str(ASSETS / "parachute.svg"))
    assert glyph is not None, "AppKit couldn't load parachute.svg"
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "parachute.iconset"
        iconset.mkdir()
        for pt in (16, 32, 128, 256, 512):
            for scale, suffix in ((1, ""), (2, "@2x")):
                (iconset / f"icon_{pt}x{pt}{suffix}.png").write_bytes(render(glyph, pt * scale))
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(ASSETS / "parachute.icns")], check=True)
    print(ASSETS / "parachute.icns")


if __name__ == "__main__":
    main()
