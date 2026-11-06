from copilot.main import HOTKEYS as APP_HOTKEYS
from copilot.supervisor import HOTKEYS as SUPERVISOR_HOTKEYS
from copilot.ui.hotkeys import parse
from copilot.ui.mouse_map import ACTIONS, BACK, FORWARD, MIDDLE, Chords


def actions(events) -> list[str]:
    c = Chords()
    out = []
    for kind, arg in events:
        _, action = getattr(c, kind)(arg)
        if action:
            out.append(action)
    return out


def test_taps_fire_on_release():
    assert actions([("down", BACK), ("up", BACK)]) == ["screenshot"]
    assert actions([("down", FORWARD), ("up", FORWARD)]) == ["dismiss"]
    assert actions([("down", MIDDLE), ("up", MIDDLE)]) == ["click_through"]


def test_hold_and_scroll_pages_without_a_tap():
    assert actions([("down", BACK), ("wheel", 120), ("wheel", -120), ("up", BACK)]) == \
        ["code_page_up", "code_page_down"]
    assert actions([("down", FORWARD), ("wheel", -120), ("up", FORWARD)]) == ["cards_down"]


def test_scroll_while_holding_never_reaches_the_window_under_the_cursor():
    for held in (BACK, FORWARD):
        c = Chords()
        c.down(held)
        assert all(c.wheel(d)[0] for d in (120, -120, 1, -1))  # swallowed, including smooth-scroll deltas
        c.up(held)
        assert not c.wheel(120)[0]  # released: plain scrolling works again


def test_hold_and_wheel_click():
    assert actions([("down", BACK), ("down", MIDDLE), ("up", MIDDLE), ("up", BACK)]) == ["place"]
    assert actions([("down", FORWARD), ("down", MIDDLE), ("up", MIDDLE), ("up", FORWARD)]) == ["listen"]


def test_back_and_forward_together_toggle_once():
    assert actions([("down", BACK), ("down", FORWARD), ("up", BACK), ("up", FORWARD)]) == ["toggle"]
    assert actions([("down", FORWARD), ("down", BACK), ("up", FORWARD), ("up", BACK)]) == ["toggle"]


def test_plain_scroll_passes_through():
    swallow, action = Chords().wheel(120)
    assert not swallow and action is None
    assert all(Chords().down(b)[0] for b in (BACK, FORWARD, MIDDLE))  # side buttons never reach apps


def test_release_without_press_is_ignored():
    assert actions([("up", BACK), ("up", FORWARD)]) == []


def test_every_mouse_action_is_a_registered_hotkey():
    app = {parse(s) for specs in APP_HOTKEYS.values() for s in ([specs] if isinstance(specs, str) else specs)}
    for name, spec in ACTIONS.items():
        if spec == "toggle":
            assert "toggle" in SUPERVISOR_HOTKEYS
        else:
            assert parse(spec) in app, name


def test_toggle_only_from_a_clean_press():
    # one button already mid-chord (held for scrolling): touching the other must not kill the app
    assert actions([("down", FORWARD), ("wheel", -120), ("down", BACK), ("up", BACK), ("up", FORWARD)]) == \
        ["cards_down"]
    assert actions([("down", BACK), ("wheel", 120), ("down", FORWARD), ("up", FORWARD), ("up", BACK)]) == \
        ["code_page_up"]
    assert actions([("down", BACK), ("down", MIDDLE), ("down", FORWARD), ("up", FORWARD), ("up", BACK)]) == \
        ["place"]


def test_toggle_does_not_re_arm_while_one_button_stays_held():
    assert actions([("down", BACK), ("down", FORWARD), ("up", FORWARD), ("down", FORWARD), ("up", FORWARD),
                    ("up", BACK)]) == ["toggle"]
    assert actions([("down", FORWARD), ("down", BACK), ("up", BACK), ("down", BACK), ("up", BACK),
                    ("up", FORWARD)]) == ["toggle"]
    # both released: a new deliberate press toggles again
    assert actions([("down", BACK), ("down", FORWARD), ("up", BACK), ("up", FORWARD),
                    ("down", FORWARD), ("down", BACK), ("up", BACK), ("up", FORWARD)]) == ["toggle", "toggle"]


def test_lost_button_up_clears_on_the_next_press_and_is_never_a_kill():
    c = Chords()
    c.down(BACK, now=100.0)
    assert c.wheel(120, now=101.0) == (True, "code_page_up")  # a real hold-and-scroll
    # Back's release never reached the hook (released on the lock screen). A Forward tap much later
    # is not a kill (Back already scrolled, so the pair counts as a used chord and does nothing):
    assert c.down(FORWARD, now=200.0) == (True, None)
    assert c.up(FORWARD, now=200.1) == (True, None)
    # pressing Back again starts it fresh: its tap works and the wheel is free afterwards
    assert c.down(BACK, now=210.0) == (True, None)
    assert c.up(BACK, now=210.1) == (True, "screenshot")
    assert c.wheel(120, now=211.0) == (False, None)


def test_holding_back_to_read_then_scrolling_still_pages_the_code():
    c = Chords()
    c.down(BACK, now=0.0)
    assert c.wheel(-120, now=1.0) == (True, "code_page_down")
    assert c.wheel(-120, now=40.0) == (True, "code_page_down")  # a long read between notches
    assert c.up(BACK, now=41.0) == (True, None)


def test_kill_chord_needs_both_presses_close_together():
    c = Chords()
    c.down(BACK, now=0.0)
    assert c.down(FORWARD, now=0.5) == (True, "toggle")
    c2 = Chords()
    c2.down(FORWARD, now=0.0)
    assert c2.down(BACK, now=3.0) == (True, None)  # a slow second press is two taps
    assert c2.up(BACK, now=3.1) == (True, "screenshot")
    c3 = Chords()
    c3.down(BACK, now=0.0)                          # lost Back-up with no scroll, then a Forward tap
    assert c3.down(FORWARD, now=60.0) == (True, None)
    assert c3.up(FORWARD, now=60.1) == (True, "dismiss")
