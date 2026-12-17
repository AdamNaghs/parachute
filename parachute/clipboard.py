"""Hold text on the clipboard just long enough to paste it, then put the user's clipboard back.

Never logs or returns clipboard contents. The written text stays on this Mac (no Universal Clipboard) and is
marked transient/concealed (nspasteboard.org) so clipboard managers skip it.
"""
from contextlib import contextmanager

from AppKit import NSData, NSPasteboard, NSPasteboardContentsCurrentHostOnly, NSPasteboardItem, NSPasteboardTypeString

MARKERS = ("org.nspasteboard.TransientType", "org.nspasteboard.ConcealedType")
restore_failed = False  # set by the last holding(): putting the user's clipboard back raised


class Unreadable(Exception):
    """Part of the user's clipboard can't be read back (e.g. promised data), so it couldn't be restored.
    Raised by holding() before anything is written: the clipboard is untouched."""


def _pasteboard():
    """The only way this module reaches the user's clipboard (tests swap it for a fake)."""
    return NSPasteboard.generalPasteboard()


@contextmanager
def holding(text: str):
    """Put `text` on the clipboard for the block. Afterwards restore what was there, but only if nobody wrote to
    the clipboard meanwhile (never clobber a copy the user made). A restore error sets `restore_failed` and never
    masks the block's own exception. An empty clipboard is just cleared afterwards. Raises Unreadable, before
    writing anything, if any type on it can't be read back: never lose the user's clipboard data."""
    global restore_failed
    restore_failed = False
    pb = _pasteboard()
    try:  # every type of every item, as raw data
        saved = [{str(t): item.dataForType_(t) for t in item.types()} for item in pb.pasteboardItems() or []]
    except Exception:
        raise Unreadable() from None
    if any(d is None for item in saved for d in item.values()):
        raise Unreadable()
    ours = None
    try:
        pb.prepareForNewContentsWithOptions_(NSPasteboardContentsCurrentHostOnly)  # also clears it
        pb.setString_forType_(text, NSPasteboardTypeString)
        for marker in MARKERS:
            pb.setData_forType_(NSData.data(), marker)
        ours = pb.changeCount()
        yield
    finally:
        try:
            if ours is None or pb.changeCount() == ours:  # None: our write failed partway, so it's still ours
                pb.clearContents()
                if saved:
                    pb.writeObjects_([_item(d) for d in saved])
        except Exception:
            restore_failed = True


def _item(data_by_type: dict):
    item = NSPasteboardItem.alloc().init()
    for t, d in data_by_type.items():
        item.setData_forType_(d, t)
    return item
