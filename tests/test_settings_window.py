"""The Settings window: TABS, values() and helpers, then its layout, built offscreen and never shown."""
import json
from types import SimpleNamespace

import pytest

from parachute import ledger, menubar, settings
from parachute import settings_window as sw
from parachute.config import Config
from parachute.setup import LOGIN_ENABLED


@pytest.fixture(autouse=True)
def tmp_settings(tmp_path, monkeypatch):
    """Tests never read or write the real ~/.parachute/settings.json."""
    monkeypatch.setattr(settings, "PATH", tmp_path / "settings.json")


def test_tests_never_use_the_real_settings_file(tmp_path):
    assert tmp_path in settings.PATH.parents


NOW = 1_000_000.0
PARAKEET, WHISPER = "mlx-community/parakeet-tdt-0.6b-v3", "mlx-community/whisper-large-v3-turbo"


def fake_setup(**kw):
    s = SimpleNamespace(**{"login": LOGIN_ENABLED, "team": "ABCDE12345", "job": None, "waiting": False,
                           "approved": False, "helper": False, **kw})
    s.view = lambda: {"install": "Install keyboard helper…" if s.helper is False and not s.job else None,
                      "uninstall": "Uninstall keyboard helper…" if s.helper and not s.job else None}
    return s


def report(tmp_path, events=()):
    path = tmp_path / "l.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return ledger.report(str(path), NOW)


def test_five_tabs_in_the_mockups_order():
    assert [t[0] for t in sw.TABS] == ["General", "Wake Word", "Speech", "Skydive", "Advanced"]


def test_every_setting_control_writes_a_whitelisted_key_with_the_values_it_offers():
    for kind, key, _, _ in sw.rows():
        if kind in ("switch", "popup", "segment", "models", "text", "tokens") and "." in key:
            assert key in settings.VALID, key
        if kind in ("popup", "segment"):
            assert all(settings.VALID[key](value) for value, _ in sw.OPTIONS[key]), key
    for key, values in settings.TIMINGS.items():  # timing popups offer exactly settings.TIMINGS
        assert [v for v, _ in sw.OPTIONS[key]] == list(values)
    assert [label for _, label in sw.OPTIONS["capture.end_silence_s"]] == ["0.5 s", "0.8 s", "1.2 s", "1.6 s"]
    assert ("switch", "log.debug", "Debug logging (records what you say)", None) in sw.rows()
    assert ("switch", "stt.live_transcript", "Show what you say",  # V1
            "A box below Skydive shows your words as you speak. Typed mode always shows it.") in sw.rows()


def test_values_for_the_defaults(tmp_path):
    v = sw.values(Config(), {"state": "idle"}, fake_setup(), report(tmp_path))
    assert (v["disabled"], v["helper_button"]) == (set(), "install")
    assert {k: v[k] for k in ("login", "paused", "skydive.delivery", "stt.model", "stt.language", "stt.app_vocab",
                              "skydive.mic_while_busy", "skydive.busy_wake", "skydive.prewarm", "guard.enabled",
                              "log.debug", "capture.end_silence_s", "capture.followup_wait_s",
                              "skydive.done_grace_s", "skydive.reply_linger_s", "wake.word")} == {
        "login": True, "paused": False, "skydive.delivery": 0, "stt.model": 0, "stt.language": 0,
        "stt.app_vocab": False, "skydive.mic_while_busy": False, "skydive.busy_wake": 0, "skydive.prewarm": False,
        "guard.enabled": True, "log.debug": False, "capture.end_silence_s": 1, "capture.followup_wait_s": 1,
        "skydive.done_grace_s": 1, "skydive.reply_linger_s": 2, "wake.word": "computah"}
    assert v["wake.aliases"] == Config().wake.aliases and v["wake.stop_phrases"] == Config().wake.stop_phrases
    assert v["stt.initial_prompt"] == ["Skydive", "Safari", "Brave", "Finder", "Slack", "Gmail"]
    assert v["stt.live_transcript"] is False
    assert v["delivery_note"].startswith("Say “Computah”, wait for the chime, then speak:")
    assert (v["language_note"], v["helper"]) == ("", "Not installed")


def test_no_settings_text_names_a_wake_word_but_the_running_one(tmp_path):
    cfg = Config()
    cfg.wake.word = "jarvis"
    v = sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path), supports_language=False)
    assert v["delivery_note"].startswith("Say “Jarvis”, wait for the chime")
    texts = [*sw.DELIVERY_NOTE.values(), *sw.RESET, *sw.RESET_RESTART, *(label for o in sw.OPTIONS.values() for _, label in o),
             *(t for tab, _, groups in sw.TABS for title, rows in groups for t in (tab, title) if t),
             *(t for _, key, label, note in sw.rows() for t in (label, note) if t),
             *(t for _, key, _, _ in sw.rows() if not isinstance(key, str) for _, t in key),
             *(str(t) for model in menubar.MODELS.values() for t in model.values() if t),
             *(t for x in v.values() for t in (x if isinstance(x, list) else [x]) if isinstance(t, str))]
    assert not [t for t in texts if "computah" in t.casefold()]


VOICE = ("Say “Jarvis”, wait for the chime, then speak: Skydive hears you, and Parachute mutes it the moment you "
         "stop. Say it in one breath (“Jarvis, open Safari”) and Parachute types it instead, if the keyboard helper "
         "is installed.")
TYPED = ("Parachute hears your command, transcribes it on your Mac and types it into Skydive, so Skydive never listens "
         "and bills a few seconds less. Commands are sent as one line of plain text. Needs the keyboard helper.")
BUSY_ON = " While Skydive works, its microphone stays on, so just talk to add to the task."
LISTEN = " If you want Skydive to hear you during the task, repeat the wake word and Parachute will unmute Skydive."
QUEUE = " If you say the wake word during a task, Parachute sends your command when the task is done."


@pytest.mark.parametrize("delivery, mic, busy_wake, note", [
    ("voice", "on", "listen", VOICE + BUSY_ON), ("voice", "off", "listen", VOICE + LISTEN),
    ("voice", "off", "queue", VOICE + QUEUE), ("text", "on", "queue", TYPED + BUSY_ON),
    ("text", "off", "listen", TYPED + LISTEN), ("text", "off", "queue", TYPED + QUEUE)])
def test_the_delivery_note_follows_the_mode_and_what_happens_while_skydive_works(tmp_path, delivery, mic, busy_wake,
                                                                                note):
    cfg = Config()
    cfg.wake.word, cfg.skydive.delivery, cfg.skydive.mic_while_busy, cfg.skydive.busy_wake = (
        "jarvis", delivery, mic, busy_wake)
    assert sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path))["delivery_note"] == note


def test_values_follow_the_settings_and_grey_out_what_doesnt_apply(tmp_path):
    cfg = Config()
    cfg.skydive.mic_while_busy, cfg.skydive.delivery, cfg.stt.model = "on", "text", PARAKEET
    cfg.capture.end_silence_s, cfg.wake.word = 1.0, "hey mac"  # 1.0: a config.toml value the popup doesn't offer
    v = sw.values(cfg, {"state": "paused"}, fake_setup(login=None, team=None, helper=True), report(tmp_path),
                  supports_language=False)
    assert (v["skydive.mic_while_busy"], v["skydive.delivery"], v["stt.model"], v["paused"]) == (True, 1, 0, True)
    assert v["capture.end_silence_s"] == -1 and v["login"] is False
    assert v["stt.language"] == 1
    assert v["language_note"] == "Parakeet picks the language by itself (English and 24 European languages)"
    assert v["disabled"] == {"login", "stt.language", "skydive.busy_wake", "skydive.delivery=text",
                             "skydive.start_while_talking", "stt.live_transcript"}  # Typed
    assert v["stt.live_transcript"] is True
    assert v["delivery_note"] == TYPED + BUSY_ON and v["helper"] == "Installed"  # Typed, mic on while busy


@pytest.mark.parametrize("state, text", [
    ({"job": "install"}, "Installing…"), ({"job": "uninstall"}, "Uninstalling…"),
    ({"waiting": True}, "Waiting for you to approve the driver"),
    ({"waiting": True, "approved": True}, "Driver approved: Install… finishes it"),
    ({"helper": True}, "Installed"), ({"helper": None}, "Not checked"), ({}, "Not installed"),
    ({"team": None}, "Not installed (needs a signed build)"),
])
def test_keyboard_helper_status(state, text):
    assert sw.helper_status(fake_setup(**{"helper": False, **state})) == text


def test_a_token_field_is_one_to_five_lines_tall():
    assert [sw.token_height(n) for n in (0, 1, 2, 5, 6, 30)] == [21, 21, 37, 85, 85, 85]


def test_a_text_change_measures_the_token_field_again_then_fits_the_window():
    calls = []
    field = SimpleNamespace(invalidateIntrinsicContentSize=lambda: calls.append("measure"))
    sw.regrow(field, lambda: calls.append("fit"))
    assert calls == ["measure", "fit"]


@pytest.mark.parametrize("shown, button", [
    ({"install": "Install keyboard helper…", "uninstall": None}, "install"),
    ({"install": "Finish installing keyboard helper…", "uninstall": None}, "install"),
    ({"install": None, "uninstall": "Uninstall keyboard helper…"}, "uninstall"),
    ({"install": None, "uninstall": None, "unsigned": "Install needs a signed build"}, None),
    ({"install": None, "uninstall": None, "installing": "Installing keyboard helper…"}, None),
    ({"install": "Install keyboard helper…", "uninstall": None, "uninstalling": "Uninstalling…"}, None),
])
def test_the_keyboard_helper_row_shows_only_the_button_setup_offers(shown, button):
    assert sw.helper_button(shown) == button


def test_this_week_bars_come_from_the_ledger_on_one_scale(tmp_path):
    rep = report(tmp_path, [{"ts": NOW - 1, "event": "command"}] * 23 + [
        {"ts": NOW - 2 * 86400, "event": "session_end", "open_s": 2820, "skydive_mic_s": 0, "billed_s": 360}])
    assert sw.week_bars(rep) == [("Saved", 1.0, "41 min", "green"), ("Billed", 6 / 41, "6 min", "orange"),
                                 ("Commands", 23 / 41, "23", "blue")]
    assert [f for _, f, _, _ in sw.week_bars(report(tmp_path))] == [0, 0, 0]  # an empty week: no division by zero


def test_skydive_allowance_bar_turns_orange_then_red_as_it_runs_out(tmp_path):
    usage = {"window": "daily", "used_pct": 85, "resets": None, "seen_at": NOW}
    assert sw.allowance(None, NOW) == (
        "Parachute reads this when Skydive shows its usage notice during a command. It never opens Skydive just to "
        "check.", None, "Not seen yet", None)  # no reading yet: the row shows anyway, without a bar
    assert menubar.usage_line(None, NOW) is None  # the menu row stays hidden
    assert sw.allowance(usage, NOW) == ("Skydive: 15% of daily limit left", 0.85, "85% used", "orange")
    assert [sw.allowance({**usage, "used_pct": p}, NOW)[3] for p in (0, 74, 75, 89, 90, 95, 100)] == [
        "green", "green", "orange", "orange", "red", "red", "red"]
    v = sw.values(Config(), {"state": "idle", "usage": usage}, fake_setup(), report(tmp_path), now=NOW)
    assert v["usage"][0] == "Skydive: 15% of daily limit left"  # the menu's text
    assert sw.values(Config(), {"state": "idle"}, fake_setup(), report(tmp_path), now=NOW)["usage"] == sw.NOT_SEEN


def test_words_to_recognize_round_trip():
    words = sw.prompt_words("Computah. Skydive, Safari; Brave.")
    assert words == ["Computah", "Skydive", "Safari", "Brave"]
    assert sw.words_prompt(words) == "Computah, Skydive, Safari, Brave"
    assert sw.prompt_words(sw.words_prompt(words)) == words and sw.prompt_words("") == []


def test_mic_while_busy_switch_writes_on_or_off_and_others_write_booleans():
    assert (sw.switch_value("skydive.mic_while_busy", True), sw.switch_value("skydive.mic_while_busy", False)) == (
        "on", "off")
    assert sw.switch_value("guard.enabled", False) is False
    for kind, key, _, _ in sw.rows():
        if kind == "switch" and "." in key:
            assert settings.VALID[key](sw.switch_value(key, True)) and settings.VALID[key](sw.switch_value(key, False))


def test_the_selected_model_card_follows_the_effective_config(tmp_path):
    assert list(menubar.MODELS) == [PARAKEET, WHISPER]  # cards in this order, Parakeet's with the Default badge
    for i, model in enumerate(menubar.MODELS):
        cfg = Config()
        cfg.stt.model = model
        assert sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path))["stt.model"] == i


# ---- the layout: the real window, built offscreen (never ordered front) ----

@pytest.fixture
def window(tmp_path):
    from AppKit import NSApplication
    NSApplication.sharedApplication()
    cfg = Config()
    cfg.log.ledger = str(tmp_path / "ledger.jsonl")  # never the user's ledger
    ctl = SimpleNamespace(cfg=cfg, status=lambda: {"state": "idle"}, stt=SimpleNamespace(supports_language=False),
                          restart=lambda: None)
    w = sw._Window(ctl, fake_setup(helper=True), str(tmp_path / "config.toml"), lambda: None)
    w.sync(sw.TEXTS)
    assert not w.window.isVisible()
    return w


def show_tab(w, i):
    w.window.contentViewController().setSelectedTabViewItemIndex_(i)
    w.window.contentView().superview().layoutSubtreeIfNeeded()


def test_every_group_spans_the_tab_and_titles_sit_left(window):
    for i in range(len(sw.TABS)):
        show_tab(window, i)
    assert len(window.groups) == 13 and len(window.titles) == 11
    assert {g.frame().size.width for g in window.groups} == {sw.WIDTH - 40}
    assert {g.frame().origin.x for g in window.groups} == {0}  # inside the tab's 20 pt margins
    for title in window.titles:
        assert title.alignment() in (0, 4)  # NSTextAlignmentLeft, NSTextAlignmentNatural
        edge = title.alignmentRectForFrame_(title.frame())  # a label's frame has 2 pt of padding each side
        assert (edge.origin.x, edge.size.width) == (0, sw.WIDTH - 40)


def test_each_tab_sizes_the_window_to_fit_all_of_it(window):
    heights = []
    for i, view in enumerate(window.views):
        show_tab(window, i)
        fit, content = view.fittingSize(), view.subviews()[0].fittingSize()  # the tab, and its stack of groups
        assert fit.height >= content.height + 40 and fit.width == sw.WIDTH
        assert tuple(window.window.contentView().frame().size) == tuple(fit)  # nothing under the toolbar
        heights.append(fit.height)
    assert len(set(heights)) > 1  # each tab its own height


def test_notes_wrap_without_truncation(window):
    for i in range(len(sw.TABS)):
        show_tab(window, i)
    lines = {}
    for note in window.notes:
        if note.isHiddenOrHasHiddenAncestor() or not note.stringValue():
            continue
        width, height = note.frame().size
        needed = note.cell().cellSizeForBounds_(((0, 0), (width, 10_000))).height
        assert height >= needed - 0.5, note.stringValue()
        lines[note.stringValue()] = round(height / note.font().boundingRectForFont().size.height)
    assert lines[next(text for text in lines if text.startswith("Say “"))] >= 2  # Delivery's note
    assert lines["Parakeet picks the language by itself (English and 24 European languages)"] == 1


def test_the_helper_row_and_reset_in_advanced(window):
    show_tab(window, 4)
    c = window.controls
    assert c["helper"].stringValue() == "Keyboard helper — Installed"
    assert (c["install"].isHidden(), c["uninstall"].isHidden()) == (True, False)
    window.setup.job = "uninstall"
    window.sync()
    assert c["install"].isHidden() and c["uninstall"].isHidden()
    reset = c["reset"]
    assert reset.superview() not in window.groups and reset.window() is window.window


TOKENS = ("wake.aliases", "wake.stop_phrases", "stt.initial_prompt")


def test_token_fields_sit_under_their_label_at_full_width(window):
    for i in (1, 2):
        show_tab(window, i)
    for key in TOKENS:
        field = window.controls[key]
        texts, last = field.superview().arrangedSubviews()  # (label and note), then the field
        assert last is field and field.frame().size.width == sw.WIDTH - 64
        f, label = (v.convertRect_toView_(v.bounds(), None) for v in (field, texts.arrangedSubviews()[0]))
        assert f.origin.y + f.size.height <= label.origin.y  # below it (window coordinates grow upwards)


def test_typing_tokens_grows_the_window_down_and_keeps_its_top(window):
    from AppKit import NSNotification
    show_tab(window, 2)
    tabs, field = window.window.contentViewController(), window.controls["stt.initial_prompt"]

    def type_(words):
        field.setObjectValue_(words)
        tabs.controlTextDidChange_(NSNotification.notificationWithName_object_("NSControlTextDidChangeNotification",
                                                                               field))
        window.window.contentView().superview().layoutSubtreeIfNeeded()
        frame = window.window.frame()
        return frame.origin.y + frame.size.height, frame.size.height, field.frame().size.height

    top, height, one = type_(["Computah"])
    assert one == sw.token_height(1)
    nine = "Computah Skydive Safari Brave Finder Slack Gmail Xcode Nimbalyst".split()
    assert type_(nine) == (top, height + 16, sw.token_height(2))  # a second line: 16 pt more, the top stays
    assert type_(nine + ["Arc"]) == (top, height + 16, sw.token_height(2))  # same line: nothing moves
    assert type_(nine * 4) == (top, height + 64, sw.token_height(5))  # five lines at most


def test_the_allowance_row_says_not_seen_yet_then_shows_the_bar(window):
    show_tab(window, 0)
    row, bar, used, text = window.controls["usage"]
    assert not row.isHidden() and not window.above["usage"].isHidden() and bar.isHidden()
    assert (used.stringValue(), text.stringValue()) == ("Not seen yet", sw.NOT_SEEN[0])
    assert row.subviews()[0].arrangedSubviews()[0].arrangedSubviews()[0].stringValue() == "Skydive allowance"
    window.ctl.status = lambda: {"state": "idle", "usage": {"window": "weekly", "used_pct": 92, "resets": None,
                                                              "seen_at": 0.0}}
    window.sync()
    assert not bar.isHidden() and (bar.doubleValue(), used.stringValue()) == (0.92, "92% used")
    assert text.stringValue().startswith("Skydive: 8% of weekly limit left (as of ")


START = ("switch", "skydive.start_while_talking", "Let Skydive start while you're talking",
         "For commands said in one breath in Voice mode, Skydive starts listening right after the wake word, and "
         "Parachute types the first words it missed. Skydive may start on those words before it hears the rest. "
         "Needs the keyboard helper and Parakeet.")


def test_start_while_talking_is_off_by_default_and_only_for_voice(tmp_path):
    assert START in sw.rows() and "skydive.start_while_talking" in settings.VALID
    v = sw.values(Config(), {"state": "idle"}, fake_setup(), report(tmp_path))
    assert v["skydive.start_while_talking"] is False and "skydive.start_while_talking" not in v["disabled"]
    cfg = Config()
    cfg.skydive.delivery = "text"
    assert "skydive.start_while_talking" in sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path))[
        "disabled"]


def test_the_start_while_talking_switch_writes_the_setting_and_greys_out_live_for_typed(window):
    window.ctl.apply_settings = lambda: settings.apply_overrides(window.ctl.cfg)
    show_tab(window, 0)
    switch = window.controls["skydive.start_while_talking"]
    assert switch.isEnabled() and not switch.state()
    window._switch("skydive.start_while_talking", True)
    assert settings.load()["skydive.start_while_talking"] is True and switch.state()
    window._choose("skydive.delivery", 1)  # Typed: greyed at once, still on
    assert not switch.isEnabled() and switch.state() and settings.load()["skydive.start_while_talking"] is True
    window._choose("skydive.delivery", 0)  # back to Voice
    assert switch.isEnabled() and switch.state()


def test_live_transcript_is_off_in_voice_and_on_disabled_in_typed(tmp_path):
    cfg = Config()
    assert cfg.stt.live_transcript is False
    v = sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path))
    assert v["stt.live_transcript"] is False and "stt.live_transcript" not in v["disabled"]
    cfg.skydive.delivery = "text"
    v = sw.values(cfg, {"state": "idle"}, fake_setup(), report(tmp_path))
    assert v["stt.live_transcript"] is True and "stt.live_transcript" in v["disabled"]
    assert cfg.stt.live_transcript is False  # stored value untouched


def test_live_transcript_switch_refreshes_live_across_delivery_changes_without_saving(window, monkeypatch):
    window.ctl.apply_settings = lambda: settings.apply_overrides(window.ctl.cfg)
    saved = []
    real_save = settings.save
    monkeypatch.setattr(settings, "save", lambda key, value: (saved.append((key, value)), real_save(key, value))[1])
    show_tab(window, 0)
    switch = window.controls["stt.live_transcript"]
    assert switch.isEnabled() and not switch.state()
    window._choose("skydive.delivery", 1)  # Typed: forced on and greyed, never saved
    assert not switch.isEnabled() and switch.state()
    assert "stt.live_transcript" not in settings.load() and window.ctl.cfg.stt.live_transcript is False
    assert saved == [("skydive.delivery", "text")]
    window._choose("skydive.delivery", 0)  # back to Voice: shows stored False again
    assert switch.isEnabled() and not switch.state()
    saved.clear()
    window._switch("stt.live_transcript", True)  # user turns it on for Voice
    assert switch.isEnabled() and switch.state() and settings.load()["stt.live_transcript"] is True
    saved.clear()
    window._choose("skydive.delivery", 1)  # Typed: greyed and on; delivery only is saved
    assert not switch.isEnabled() and switch.state()
    assert saved == [("skydive.delivery", "text")]
    window._choose("skydive.delivery", 0)  # back to Voice: stored True stays
    assert switch.isEnabled() and switch.state() and settings.load()["stt.live_transcript"] is True
