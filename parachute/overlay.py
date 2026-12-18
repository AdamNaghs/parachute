"""T1: the live transcript box, just below Skydive, while Parachute transcribes a command it will type.
show/finish/hide may be called from any thread; the panel itself lives on the main thread. The panel never takes
focus (typed delivery needs Skydive's text field to stay key), never activates Parachute, ignores the mouse and is
left out of screen sharing (sharingType none). No text is ever logged here, debug or not: only event names.
place() and newest() are pure and tested; the panel is built on first use, never in tests."""
from AppKit import (NSAnimationContext, NSAttributedString, NSBackingStoreBuffered, NSColor, NSFont,
                    NSFontAttributeName, NSForegroundColorAttributeName, NSMakeRect, NSMutableAttributedString,
                    NSPanel, NSScreen, NSStatusWindowLevel, NSTextField, NSVisualEffectBlendingModeBehindWindow,
                    NSVisualEffectMaterialHUDWindow, NSVisualEffectStateActive, NSVisualEffectView,
                    NSWindowCollectionBehaviorCanJoinAllSpaces, NSWindowCollectionBehaviorFullScreenAuxiliary,
                    NSWindowCollectionBehaviorIgnoresCycle, NSWindowCollectionBehaviorStationary,
                    NSWindowSharingNone, NSWindowStyleMaskBorderless, NSWindowStyleMaskNonactivatingPanel)
from Foundation import NSObject, NSRunLoop, NSRunLoopCommonModes, NSThread, NSTimer

GAP = 8.0  # points between Skydive's window (or the menu bar) and the box
WIDTH, PAD_X, PAD_Y, LINES, FONT = 460.0, 16.0, 10.0, 3, 15.0  # the widest box, its padding, at most 3 lines
FADE_S = 0.3
FLAGS = {  # every panel setting that keeps it out of the way; tested one by one
    "styleMask": NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
    "ignoresMouseEvents": True,
    "hidesOnDeactivate": False,
    "becomesKeyOnlyIfNeeded": True,
    "collectionBehavior": (NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary
                           | NSWindowCollectionBehaviorStationary | NSWindowCollectionBehaviorIgnoresCycle),
    # above normal and floating windows (other apps' palettes can't cover it), below menus and alerts
    "level": NSStatusWindowLevel,
    "sharingType": NSWindowSharingNone,  # left out of screen sharing and other apps' window captures
}


def ax_to_cocoa(rect, primary_h: float):
    """An AX frame (x, y, w, h), top-left origin on the primary screen, in Cocoa's bottom-left coordinates."""
    x, y, w, h = rect
    return x, primary_h - y - h, w, h


def _inside(px, py, rect) -> bool:
    x, y, w, h = rect
    return x <= px < x + w and y <= py < y + h


def place(size, anchor, screens, main, primary_h: float):
    """The box's Cocoa origin: centred GAP below anchor (Skydive's AX frame), on the screen holding the anchor's
    centre (else main), clamped to that screen's visible frame. No anchor: top centre of main, under the menu bar.
    screens: [(frame, visibleFrame)]; main: (frame, visibleFrame); rects are (x, y, w, h)."""
    w, h = size
    if anchor is None:
        vx, vy, vw, vh = main[1]
        x, y = vx + (vw - w) / 2, vy + vh - GAP - h
    else:
        ax, ay, aw, ah = ax_to_cocoa(anchor, primary_h)
        cx, cy = ax + aw / 2, ay + ah / 2
        vx, vy, vw, vh = next((vis for frame, vis in screens if _inside(cx, cy, frame)), main[1])
        x, y = cx - w / 2, ay - GAP - h
    return min(max(x, vx), vx + vw - w), min(max(y, vy), vy + vh - h)


def newest(final: str, draft: str, fits) -> tuple[str, str]:
    """What the box shows: (confirmed, provisional tail), cut from the start, a word at a time, until fits(a, b);
    "…" marks the cut. The draft keeps its leading space so the two read as one line of text."""
    f, d = final.split(), draft.split()
    for cut in range(len(f) + len(d)):
        shown_f, shown_d = f[cut:], d[max(0, cut - len(f)):]
        a = ("… " if cut else "") + " ".join(shown_f)
        b = (" " if shown_f and shown_d else "") + " ".join(shown_d)
        if fits(a, b) or len(shown_f) + len(shown_d) <= 1:
            return a, b
    return "", ""


# ---- AppKit glue: main thread only ----

class _Panel(NSPanel):
    def canBecomeKeyWindow(self):
        return False

    def canBecomeMainWindow(self):
        return False


class _Main(NSObject):
    def call_(self, fn):
        _safe(fn)

    def fire_(self, timer):
        _safe(timer.userInfo())


def _safe(fn) -> None:
    try:
        fn()
    except Exception as e:  # never into AppKit; the type only: a message could hold what was said
        print(f"overlay: {type(e).__name__}", flush=True)


_main_target = None
_panel = _text = None
_last_anchor = None  # Skydive's frame the last time it was known, this run only
_gen = 0  # bumped by every show/finish/hide: an older timer or fade finds it changed and does nothing
_timer = None


def _on_main(fn) -> None:
    global _main_target
    if NSThread.isMainThread():
        _safe(fn)
        return
    if _main_target is None:
        _main_target = _Main.alloc().init()
    _main_target.performSelectorOnMainThread_withObject_waitUntilDone_("call:", fn, False)


def _later(delay: float, fn):
    """A one-shot main-run-loop timer; returns something with invalidate()."""
    global _main_target
    if _main_target is None:
        _main_target = _Main.alloc().init()
    timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(delay, _main_target, "fire:", fn, False)
    NSRunLoop.currentRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)  # fires with a menu open too
    return timer


def _animate(panel, done) -> None:
    def fade(ctx):
        ctx.setDuration_(FADE_S)
        panel.animator().setAlphaValue_(0.0)
    NSAnimationContext.runAnimationGroup_completionHandler_(fade, done)


def _build():
    panel = _Panel.alloc().initWithContentRect_styleMask_backing_defer_(
        NSMakeRect(0, 0, WIDTH, 44), FLAGS["styleMask"], NSBackingStoreBuffered, True)
    panel.setIgnoresMouseEvents_(FLAGS["ignoresMouseEvents"])
    panel.setHidesOnDeactivate_(FLAGS["hidesOnDeactivate"])
    panel.setBecomesKeyOnlyIfNeeded_(FLAGS["becomesKeyOnlyIfNeeded"])
    panel.setCollectionBehavior_(FLAGS["collectionBehavior"])
    panel.setLevel_(FLAGS["level"])
    panel.setSharingType_(FLAGS["sharingType"])
    panel.setReleasedWhenClosed_(False)
    panel.setOpaque_(False)
    panel.setBackgroundColor_(NSColor.clearColor())
    panel.setHasShadow_(True)
    hud = NSVisualEffectView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 44))
    hud.setMaterial_(NSVisualEffectMaterialHUDWindow)
    hud.setState_(NSVisualEffectStateActive)  # vibrant even though Parachute is never the active app
    hud.setBlendingMode_(NSVisualEffectBlendingModeBehindWindow)
    hud.setWantsLayer_(True)
    hud.layer().setCornerRadius_(12.0)
    hud.layer().setMasksToBounds_(True)
    text = NSTextField.wrappingLabelWithString_("")
    text.setFont_(NSFont.systemFontOfSize_(FONT))
    hud.addSubview_(text)
    panel.setContentView_(hud)
    return panel, text


def _attributed(a: str, b: str):
    font = NSFont.systemFontOfSize_(FONT)
    s = NSMutableAttributedString.alloc().initWithString_attributes_(
        a, {NSFontAttributeName: font, NSForegroundColorAttributeName: NSColor.labelColor()})
    s.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(
        b, {NSFontAttributeName: font, NSForegroundColorAttributeName: NSColor.secondaryLabelColor()}))
    return s


def _height(text, s, width: float) -> float:
    text.setAttributedStringValue_(s)
    return text.cell().cellSizeForBounds_(((0, 0), (width, 10_000))).height


def _layout(final: str, draft: str):
    """Fill the panel with the newest text that fits LINES lines and size it; returns the panel's size."""
    global _panel, _text
    if _panel is None:
        _panel, _text = _build()
    inner = WIDTH - 2 * PAD_X
    line = _height(_text, _attributed("X", ""), inner)
    s = _attributed(*newest(final, draft, lambda a, b: _height(_text, _attributed(a, b), inner) <= line * LINES + 1))
    h = _height(_text, s, inner)
    w = min(inner, _text.cell().cellSizeForBounds_(((0, 0), (10_000, 10_000))).width)  # short: a narrower box
    _text.setFrame_(NSMakeRect(PAD_X, PAD_Y, w, h))
    return w + 2 * PAD_X, h + 2 * PAD_Y


def _screens():
    rects = [(tuple(map(float, (*s.frame().origin, *s.frame().size))),
              tuple(map(float, (*s.visibleFrame().origin, *s.visibleFrame().size)))) for s in NSScreen.screens()]
    m = NSScreen.mainScreen() or NSScreen.screens()[0]
    main = (tuple(map(float, (*m.frame().origin, *m.frame().size))),
            tuple(map(float, (*m.visibleFrame().origin, *m.visibleFrame().size))))
    return rects, main, rects[0][0][3]  # the primary screen (index 0) is AX's origin


def _bump() -> int:
    global _gen, _timer
    _gen += 1
    if _timer is not None:
        _timer.invalidate()
        _timer = None
    return _gen


def _show(final: str, draft: str, anchor) -> None:
    global _last_anchor
    _bump()
    if anchor is not None:
        _last_anchor = tuple(map(float, anchor))
    size = _layout(final, draft)
    screens, main, primary_h = _screens()
    x, y = place(size, _last_anchor, screens, main, primary_h)
    _panel.setFrame_display_(NSMakeRect(x, y, *size), True)
    _panel.setAlphaValue_(1.0)
    _panel.orderFrontRegardless()  # never makeKey/activate: Skydive's text field must stay key


def _finish(text: str, linger_s: float) -> None:
    global _timer
    _show(text, "", None)
    gen = _gen
    _timer = _later(linger_s, lambda: _fade(gen))


def _fade(gen: int) -> None:
    global _timer
    _timer = None
    if gen == _gen:
        _animate(_panel, lambda: _gen == gen and _panel.orderOut_(None))


def _hide() -> None:
    _bump()
    if _panel is not None:
        _panel.orderOut_(None)


def show(final: str, draft: str, anchor) -> None:
    """Show what Parachute hears: final (confirmed) then draft (provisional). anchor: Skydive's window frame
    (x, y, w, h) in AX coordinates, or None for the last one seen this run."""
    _on_main(lambda: _show(final, draft, anchor))


def finish(text: str, linger_s: float = 2.0) -> None:
    """The command as typed: shown for linger_s, then faded out (FADE_S). A later show() or hide() cancels it."""
    _on_main(lambda: _finish(text, linger_s))


def hide() -> None:
    """Gone now (a bare wake, a stop phrase, an error), cancelling any linger or fade."""
    _on_main(_hide)
