"""parachute.clipboard against a fake pasteboard (conftest). Nothing here touches the user's clipboard."""
import AppKit
import pytest

from parachute import clipboard

STR = "public.utf8-plain-text"


def test_tests_never_reach_the_real_pasteboard(fake_pasteboard):
    """The general pasteboard is the user's clipboard: reading it would expose it, writing would destroy it."""
    pb = clipboard._pasteboard()
    assert pb is fake_pasteboard and not isinstance(pb, AppKit.NSPasteboard)
    assert clipboard.NSPasteboard is None


def test_holding_writes_marked_this_mac_only_then_restores(fake_pasteboard):
    fake_pasteboard.seed({STR: b"user's copy", "public.rtf": b"{\\rtf1 x}"}, {STR: b"second item"})
    with clipboard.holding("pen Safari"):
        assert fake_pasteboard.text() == "pen Safari"
        assert set(fake_pasteboard.items[0].data) == {STR, *clipboard.MARKERS}
        assert fake_pasteboard.options == [AppKit.NSPasteboardContentsCurrentHostOnly]
    assert [i.data for i in fake_pasteboard.items] == [{STR: b"user's copy", "public.rtf": b"{\\rtf1 x}"},
                                                       {STR: b"second item"}]
    assert fake_pasteboard.log == ["clipboard_write", "clipboard_clear", "clipboard_restore"]
    assert not clipboard.restore_failed


def test_holding_restores_on_error_and_never_masks_it(fake_pasteboard):
    fake_pasteboard.seed({STR: b"user's copy"})
    with pytest.raises(RuntimeError, match="helper timed out"), clipboard.holding("x"):
        raise RuntimeError("helper timed out")
    assert fake_pasteboard.text() == "user's copy" and not clipboard.restore_failed

    def broken(objs):
        raise OSError("pasteboard server went away")
    fake_pasteboard.writeObjects_ = broken
    with pytest.raises(RuntimeError, match="helper timed out"), clipboard.holding("x"):
        raise RuntimeError("helper timed out")
    assert clipboard.restore_failed


def test_holding_never_clobbers_a_copy_made_meanwhile(fake_pasteboard):
    fake_pasteboard.seed({STR: b"old"})
    with clipboard.holding("x"):
        fake_pasteboard.clearContents()
        fake_pasteboard.setString_forType_("the user's new copy", STR)
    assert fake_pasteboard.text() == "the user's new copy" and "clipboard_restore" not in fake_pasteboard.log


def test_holding_clears_when_nothing_was_saved(fake_pasteboard):
    with clipboard.holding("x"):
        pass
    assert fake_pasteboard.items == [] and fake_pasteboard.log[-1] == "clipboard_clear"


@pytest.mark.parametrize("unreadable", ["promised_type", "save_raises"])
def test_holding_refuses_an_unreadable_clipboard_before_any_write(fake_pasteboard, unreadable):
    fake_pasteboard.seed({STR: b"user's copy", "com.example.promised": None})  # dataForType_ -> None
    if unreadable == "save_raises":
        fake_pasteboard.seed({STR: b"user's copy"})
        fake_pasteboard.pasteboardItems = lambda: 1 / 0
    before = (fake_pasteboard.changeCount(), [dict(i.data) for i in fake_pasteboard.items])
    with pytest.raises(clipboard.Unreadable), clipboard.holding("x"):
        pytest.fail("the block must not run")
    assert (fake_pasteboard.changeCount(), [dict(i.data) for i in fake_pasteboard.items]) == before
    assert fake_pasteboard.log == [] and fake_pasteboard.options == []  # no prepare, write, clear or restore
