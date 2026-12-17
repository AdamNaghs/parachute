"""Hold text on the clipboard just long enough to paste it, then put the user's clipboard back.

Never logs or returns clipboard contents. The written text stays on this Mac (no Universal Clipboard) and is
marked transient/concealed (nspasteboard.org) so clipboard managers skip it.
"""
from contextlib import contextmanager

from AppKit import NSData, NSPasteboard, NSPasteboardContentsCurrentHostOnly, NSPasteboardItem, NSPasteboardTypeString

MARKERS = ("org.nspasteboard.TransientType", "org.nspasteboard.ConcealedType")
restore_failed = False  # set by the last holding(): putting the user's clipboard back raised


def _pasteboard():
    """The only way this module reaches the user's clipboard (tests swap it for a fake)."""
    return NSPasteboard.generalPasteboard()


@contextmanager
def holding(text: str):
    """Put `text` on the clipboard for the block. Afterwards restore what was there, but only if nobody wrote to
    the clipboard meanwhile (never clobber a copy the user made). A restore error sets `restore_failed` and never
    masks the block's own exception. Nothing saved (empty, or the save failed) -> the clipboard is just cleared."""
    global restore_failed
    restore_failed = False
    pb = _pasteboard()
    try:  # best effort: every type of every item, as raw data
        saved = [{str(t): d for t in item.types() if (d := item.dataForType_(t)) is not None}
                 for item in pb.pasteboardItems() or []]
    except Exception:
        saved = []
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
