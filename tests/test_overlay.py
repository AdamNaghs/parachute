"""The live transcript box: placement, text cutting, timing with fake timers, and the panel's flags on a panel that
is built but never shown. Nothing here orders a window on screen."""
import inspect
import re
from types import SimpleNamespace

import AppKit
import pytest

from parachute import overlay

PRIMARY = ((0.0, 0.0, 1440.0, 900.0), (0.0, 0.0, 1440.0, 875.0))  # (frame, visibleFrame): menu bar 25 pt
ABOVE_LEFT = ((-1920.0, 900.0, 1920.0, 1080.0), (-1920.0, 900.0, 1920.0, 1055.0))  # a second screen, up and left


def test_ax_frames_turn_into_cocoa_frames_from_the_primary_screens_top():
    assert overlay.ax_to_cocoa((100, 50, 400, 60), 900) == (100, 790, 400, 60)
    assert overlay.ax_to_cocoa((-1000, -860, 400, 60), 900) == (-1000, 1700, 400, 60)  # above the primary screen


def test_the_box_sits_centred_8_pt_under_skydive():
    assert overlay.place((300, 50), (520, 40, 400, 60), [PRIMARY], PRIMARY, 900) == (570, 742)


def test_the_box_stays_on_skydives_screen():
    screens = [PRIMARY, ABOVE_LEFT]
    assert overlay.place((300, 50), (520, 40, 400, 60), screens, PRIMARY, 900) == (570, 742)
    # Skydive on the upper-left screen: AX y is negative there
    assert overlay.place((300, 50), (-1000, -860, 400, 60), screens, PRIMARY, 900) == (-950, 1642)
    assert overlay.place((600, 50), (-1920, -860, 400, 60), screens, PRIMARY, 900) == (-1920, 1642)  # clamped left


def test_the_box_is_clamped_to_the_visible_frame():
    assert overlay.place((300, 50), (1300, 40, 400, 60), [PRIMARY], PRIMARY, 900) == (1140, 742)  # right edge
    assert overlay.place((300, 50), (-200, 40, 400, 60), [PRIMARY], PRIMARY, 900) == (0, 742)  # left edge
    assert overlay.place((300, 50), (520, 860, 400, 30), [PRIMARY], PRIMARY, 900) == (570, 0)  # above the Dock line
    off = (5000, 5000, 400, 60)  # on no screen: the main screen's visible frame
    x, y = overlay.place((300, 50), off, [PRIMARY], PRIMARY, 900)
    assert 0 <= x <= 1140 and 0 <= y <= 825


def test_without_skydive_the_box_goes_top_centre_under_the_menu_bar():
    assert overlay.place((300, 50), None, [PRIMARY, ABOVE_LEFT], PRIMARY, 900) == (570, 817)


def test_long_text_is_cut_from_the_start():
    def fits(a, b):
        return len(a + b) <= 24
    assert overlay.newest("open Safari", " and go", fits) == ("open Safari", " and go")
    assert overlay.newest("open Safari", "and go", fits) == ("open Safari", " and go")
    assert overlay.newest("open Safari and go to", "the developer site", fits) == ("… to", " the developer site")
    assert overlay.newest("open Safari and go to", "the developer site", lambda a, b: len(a + b) <= 20) == (
        "… ", "the developer site")  # every confirmed word cut: the draft follows the "…"
    assert overlay.newest("one two three four five six", "", fits) == ("… three four five six", "")
    assert overlay.newest("", "supercalifragilisticexpialidocious", fits) == ("", "supercalifragilisticexpialidocious")
    assert overlay.newest("", "", fits) == ("", "")


# ---- timing, with a fake panel and fake timers ----

class Recorder:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, a))

    def names(self):
        return [n for n, _ in self.calls]


class Clock:
    def __init__(self):
        self.timers, self.fades = [], []

    def later(self, delay, fn):
        t = SimpleNamespace(delay=delay, fn=fn, live=True)
        t.invalidate = lambda: setattr(t, "live", False)
        self.timers.append(t)
        return t

    def fire(self, t):
        if t.live:  # an invalidated NSTimer never fires
            t.live = False
            t.fn()


@pytest.fixture
def box(monkeypatch):
    panel, clock = Recorder(), Clock()
    monkeypatch.setattr(overlay, "_panel", panel)
    monkeypatch.setattr(overlay, "_layout", lambda final, draft: (300.0, 50.0))
    monkeypatch.setattr(overlay, "_screens", lambda: ([PRIMARY], PRIMARY, 900.0))
    monkeypatch.setattr(overlay, "_later", clock.later)
    monkeypatch.setattr(overlay, "_animate", lambda p, done: clock.fades.append(done))
    monkeypatch.setattr(overlay, "_last_anchor", None)
    monkeypatch.setattr(overlay, "_timer", None)
    return panel, clock


def test_show_puts_the_box_up_without_focus_or_activation(box):
    panel, _ = box
    overlay.show("open", " Safari", (520, 40, 400, 60))
    assert panel.names() == ["setFrame_display_", "setAlphaValue_", "orderFrontRegardless"]
    assert tuple(panel.calls[0][1][0].origin) == (570, 742)


def test_finish_lingers_then_fades_then_goes(box):
    panel, clock = box
    overlay.finish("open Safari")
    (timer,) = clock.timers
    assert timer.delay == 2.0 and "orderOut_" not in panel.names()
    clock.fire(timer)
    (done,) = clock.fades
    assert "orderOut_" not in panel.names()  # fading
    done()
    assert panel.names()[-1] == "orderOut_"
    overlay.finish("x", linger_s=0.5)
    assert clock.timers[-1].delay == 0.5


def test_a_new_command_cancels_the_last_ones_linger(box):
    panel, clock = box
    overlay.finish("open Safari")
    overlay.show("close", "", None)  # the next command starts before the 2 s are up
    clock.fire(clock.timers[0])
    assert clock.fades == [] and "orderOut_" not in panel.names() and not clock.timers[0].live


def test_a_new_command_during_the_fade_keeps_the_box(box):
    panel, clock = box
    overlay.finish("open Safari")
    clock.fire(clock.timers[0])
    overlay.show("close", "", None)  # mid-fade
    clock.fades[0]()  # the old fade's completion
    assert "orderOut_" not in panel.names() and panel.names()[-1] == "orderFrontRegardless"


def test_hide_is_immediate_and_cancels_a_linger(box):
    panel, clock = box
    overlay.finish("open Safari")
    overlay.hide()
    assert panel.names()[-1] == "orderOut_" and not clock.timers[0].live
    clock.fire(clock.timers[0])
    assert clock.fades == []


def test_the_last_anchor_is_kept_for_this_run(box):
    panel, _ = box
    overlay.show("open", "", (520, 40, 400, 60))
    overlay.finish("open Safari")  # no anchor: the last one
    frames = [tuple(a[0].origin) for n, a in panel.calls if n == "setFrame_display_"]
    assert frames == [(570, 742), (570, 742)]


def test_calls_from_other_threads_go_to_the_main_thread(monkeypatch):
    sent, ran = [], []
    monkeypatch.setattr(overlay, "NSThread", SimpleNamespace(isMainThread=lambda: False))
    monkeypatch.setattr(overlay, "_main_target", SimpleNamespace(
        performSelectorOnMainThread_withObject_waitUntilDone_=lambda sel, fn, wait: sent.append((sel, wait))))
    monkeypatch.setattr(overlay, "_hide", lambda: ran.append("hide"))
    overlay.hide()
    assert sent == [("call:", False)] and ran == []  # queued for the main thread, not run here


def test_an_error_on_the_main_thread_never_escapes_and_logs_no_text(capsys):
    overlay._safe(lambda: {}["what you said"])
    assert capsys.readouterr().out == "overlay: KeyError\n"


# ---- the real panel: built, never shown ----

def test_the_panel_never_takes_focus_or_the_mouse():
    AppKit.NSApplication.sharedApplication()
    panel, _ = overlay._build()
    f = overlay.FLAGS
    assert panel.styleMask() == f["styleMask"] == AppKit.NSWindowStyleMaskBorderless | \
        AppKit.NSWindowStyleMaskNonactivatingPanel
    assert not panel.canBecomeKeyWindow() and not panel.canBecomeMainWindow()
    assert panel.ignoresMouseEvents() and not panel.hidesOnDeactivate() and panel.becomesKeyOnlyIfNeeded()
    assert panel.collectionBehavior() == (
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
        | AppKit.NSWindowCollectionBehaviorStationary | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
    assert panel.level() == f["level"] == overlay.LEVEL
    assert not panel.isVisible()


def test_the_box_sits_just_above_skydives_answer_layer():
    assert overlay.FLAGS["level"] == overlay.LEVEL == 107 and overlay.LEVEL > 106  # Skydive's highest layer: 106
    assert AppKit.NSPopUpMenuWindowLevel < overlay.LEVEL < AppKit.NSScreenSaverWindowLevel


def test_nothing_activates_parachute(box, monkeypatch):
    called = []
    app = SimpleNamespace(**{name: (lambda *a, n=name: called.append(n)) for name in (
        "activateIgnoringOtherApps_", "activate", "activateWithOptions_")})
    monkeypatch.setattr(AppKit, "NSApp", app, raising=False)
    monkeypatch.setattr(AppKit, "NSApplication", SimpleNamespace(sharedApplication=lambda: app))
    monkeypatch.setattr(AppKit, "NSRunningApplication", SimpleNamespace(currentApplication=lambda: app))
    panel, clock = box
    overlay.show("open", " Safari", (520, 40, 400, 60))
    overlay.finish("open Safari")
    clock.fire(clock.timers[0])
    clock.fades[0]()
    overlay.hide()
    assert called == []
    assert not {"makeKeyAndOrderFront_", "makeKeyWindow", "orderFront_", "display"} & set(panel.names())
    assert not re.search(r"\.(activate\w*|makeKey\w*)\(", inspect.getsource(overlay))  # no activate call at all
