import asyncio
from types import SimpleNamespace

from PIL import Image

from copilot import main
from copilot.main import SCREENSHOT_PROMPT, OverlayApp


class FakeDispatcher:
    def __init__(self):
        self.asks = []

    async def ask(self, question, images):
        self.asks.append((question, images))


class FakeState:
    def __init__(self):
        self.pressed = 0

    def screenshot_pressed(self):
        self.pressed += 1


def _app(img):
    """An OverlayApp with only the collaborators screenshot() and _place() touch: no Qt, workers or services."""
    app = OverlayApp.__new__(OverlayApp)
    app.dispatcher, app.state = FakeDispatcher(), FakeState()
    app.notices, app.spawned = [], []

    async def grab_hidden():
        return img

    async def place(img=None):
        pass

    def spawn(coro):
        app.spawned.append(coro)
        coro.close()

    app._grab_hidden, app.place, app._spawn = grab_hidden, place, spawn
    app.notice = lambda text, seconds, error=False: app.notices.append(text)
    return app


def test_unavailable_screenshot_still_asks_without_image(monkeypatch):
    monkeypatch.setattr(main.session_log, "current", None)
    monkeypatch.setattr(main, "png_bytes", lambda img: (_ for _ in ()).throw(AssertionError("encoded")))
    app = _app(None)
    asyncio.run(app.screenshot())
    assert app.dispatcher.asks == [(SCREENSHOT_PROMPT, [])]
    assert app.state.pressed == 1
    assert app.spawned == []
    assert app.notices == ["screen unavailable; asking without image"]


def test_normal_screenshot_keeps_its_image(monkeypatch):
    monkeypatch.setattr(main.session_log, "current", None)
    app = _app(Image.new("RGB", (4, 3)))
    asyncio.run(app.screenshot())
    [(question, images)] = app.dispatcher.asks
    assert question == SCREENSHOT_PROMPT
    assert len(images) == 1 and images[0].startswith(b"\x89PNG")
    assert app.state.pressed == 1
    assert len(app.spawned) == 1


def test_unavailable_placement_returns_safely(monkeypatch):
    screen = SimpleNamespace(geometry=lambda: (_ for _ in ()).throw(AssertionError("used the screen")))
    monkeypatch.setattr(main, "QCursor", SimpleNamespace(pos=lambda: SimpleNamespace(x=lambda: 0, y=lambda: 0)))
    monkeypatch.setattr(main, "QGuiApplication", SimpleNamespace(screenAt=lambda p: screen,
                                                                 primaryScreen=lambda: screen))
    monkeypatch.setattr(main, "foreground", lambda: SimpleNamespace(rect=(0, 0, 1, 1), title="", app=""))
    monkeypatch.setattr(main, "draw_grid", lambda img: (_ for _ in ()).throw(AssertionError("drew a grid")))
    app = _app(None)
    asyncio.run(app._place())
    assert app.notices == ["placement skipped: screen unavailable"]
    assert not hasattr(app, "last_grid_png")


class FakePanel:
    def __init__(self):
        self.shown = None

    def set_click_through(self, on):
        pass

    def show(self):
        self.shown = True

    def hide(self):
        self.shown = False


class FakeStoppable:
    def __init__(self):
        self.stopped = 0

    async def stop(self):
        self.stopped += 1


def _run_app(toggle):
    """An OverlayApp with only the collaborators run() touches; toggle_listen awaits `toggle`."""
    app = OverlayApp.__new__(OverlayApp)
    app.cards, app.code = FakePanel(), FakePanel()
    app._status_timer = SimpleNamespace(start=lambda: None)
    app.hotkeys = SimpleNamespace(start=lambda: None, ready=SimpleNamespace(wait=lambda timeout: True),
                                  failed=[], stopped=False)
    app.hotkeys.stop = lambda: setattr(app.hotkeys, "stopped", True)
    app.args = SimpleNamespace(place_once=False, demo=False, stdin=False, listen=True)
    app.listener, app.screen, app.gate = FakeStoppable(), FakeStoppable(), None
    app.workers, app.layout_worker, app.state_worker = [FakeStoppable()], FakeStoppable(), FakeStoppable()
    app._tasks, app.click_through, app.errors, app.toggles = set(), True, [], 0
    app._spawn = lambda coro: coro.close()
    app.error = lambda text, seconds=10: app.errors.append(text)

    async def toggle_listen():
        app.toggles += 1
        await toggle()

    app.toggle_listen = toggle_listen
    return app


async def _run_until_quit(app):
    """Runs app.run() to its wait for quit; returns whether it was still active there, after quitting."""
    app._quit = asyncio.Event()
    task = asyncio.create_task(app.run())
    for _ in range(5):
        await asyncio.sleep(0)
    active = not task.done()
    app._quit.set()
    await task
    return active


def test_startup_listen_failure_reports_and_keeps_running(monkeypatch):
    monkeypatch.setattr(main, "log_event", lambda *a, **k: None)

    async def toggle():
        raise RuntimeError("no loopback device")

    app = _run_app(toggle)
    assert asyncio.run(_run_until_quit(app)) is True
    assert app.toggles == 1
    assert app.errors == ["can't listen: no loopback device"]
    assert (app.listener.stopped, app.screen.stopped) == (1, 1)
    assert all(w.stopped == 1 for w in app.all_workers)
    assert app.hotkeys.stopped and app.cards.shown is False


def test_startup_listen_success_keeps_its_behavior():
    async def toggle():
        pass

    app = _run_app(toggle)
    assert asyncio.run(_run_until_quit(app)) is True
    assert app.toggles == 1
    assert app.errors == []
    assert (app.listener.stopped, app.screen.stopped) == (1, 1)
    assert app.hotkeys.stopped


def test_startup_listen_cancellation_propagates():
    async def toggle():
        raise asyncio.CancelledError

    async def go(app):
        app._quit = asyncio.Event()
        try:
            await app.run()
        except asyncio.CancelledError:
            return True
        return False

    app = _run_app(toggle)
    assert asyncio.run(go(app)) is True
    assert app.errors == []


class FakeDemoDispatcher:
    def __init__(self, ask=None, busy=0):
        self.asked, self._ask, self._busy = [], ask, busy

    @property
    def busy(self):
        self._busy, was = max(0, self._busy - 1), self._busy
        return was > 0

    async def ask(self, question):
        self.asked.append(question)
        if self._ask:
            await self._ask()


def _demo_app(monkeypatch, dispatcher, snapshot=None, save=None):
    """An OverlayApp with only the collaborators _demo() touches, playing a two-line script without waiting."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main, "SCRIPT", [(0.0, "first?"), (0.0, "second?")])
    monkeypatch.setattr(asyncio, "sleep", lambda delay: real_sleep(0))
    app = OverlayApp.__new__(OverlayApp)
    app.dispatcher, app.args, app.saved = dispatcher, SimpleNamespace(snapshot=snapshot), []
    app._save_snapshots = save or app.saved.append
    return app


async def _demo_run(app):
    app._quit = asyncio.Event()
    await app._demo()


def test_demo_completion_without_snapshots_sets_quit(monkeypatch):
    app = _demo_app(monkeypatch, FakeDemoDispatcher(busy=2))
    asyncio.run(_demo_run(app))
    assert app.dispatcher.asked == ["first?", "second?"]
    assert app.dispatcher.busy is False
    assert app.saved == []
    assert app._quit.is_set()


def test_demo_completion_with_snapshots_sets_quit(monkeypatch, tmp_path):
    app = _demo_app(monkeypatch, FakeDemoDispatcher(), snapshot=str(tmp_path))
    asyncio.run(_demo_run(app))
    assert app.dispatcher.asked == ["first?", "second?"]
    assert app.saved == [tmp_path]
    assert app._quit.is_set()


def test_demo_dispatcher_failure_sets_quit_and_propagates(monkeypatch):
    async def ask():
        raise RuntimeError("worker died")

    app = _demo_app(monkeypatch, FakeDemoDispatcher(ask=ask), snapshot="out")
    try:
        asyncio.run(_demo_run(app))
    except RuntimeError as e:
        assert str(e) == "worker died"
    else:
        raise AssertionError("dispatcher failure swallowed")
    assert app.dispatcher.asked == ["first?"]
    assert app.saved == []
    assert app._quit.is_set()


def test_demo_snapshot_failure_sets_quit_and_propagates(monkeypatch, tmp_path):
    def save(out):
        raise OSError("disk full")

    app = _demo_app(monkeypatch, FakeDemoDispatcher(), snapshot=str(tmp_path), save=save)
    try:
        asyncio.run(_demo_run(app))
    except OSError as e:
        assert str(e) == "disk full"
    else:
        raise AssertionError("snapshot failure swallowed")
    assert app._quit.is_set()


def test_demo_cancellation_sets_quit_and_propagates(monkeypatch):
    async def go():
        asking = asyncio.Event()

        async def ask():
            asking.set()
            await asyncio.Event().wait()

        app = _demo_app(monkeypatch, FakeDemoDispatcher(ask=ask))
        app._quit = asyncio.Event()
        task = asyncio.create_task(app._demo())
        await asking.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return app
        raise AssertionError("cancellation swallowed")

    app = asyncio.run(go())
    assert app.dispatcher.asked == ["first?"]
    assert app._quit.is_set()


class GrabPanel:
    """A panel for _grab_hidden(): logs every visibility decision and change into the shared log."""

    def __init__(self, name, log, excluded=False, visible=True):
        self.name, self.log, self.excluded, self.visible = name, log, excluded, visible

    def isVisible(self):
        return self.visible

    def capture_excluded(self):
        self.log.append(("decide", self.name, self.visible))
        return self.excluded

    def hide(self):
        self.visible = False
        self.log.append(("hide", self.name))

    def show(self):
        self.visible = True
        self.log.append(("show", self.name))


def _grab_app(monkeypatch, excluded=False, code_visible=True, hold_delay=False):
    """An OverlayApp with only what _grab_hidden() touches. Each capture waits on its future in
    app.captures; with hold_delay the hide delay waits until cancelled."""
    app = OverlayApp.__new__(OverlayApp)
    app._grabbing = asyncio.Lock()
    app.log, app.captures, app.active = [], [], 0
    app.cards = GrabPanel("cards", app.log, excluded)
    app.code = GrabPanel("code", app.log, excluded, code_visible)
    real_sleep = asyncio.sleep

    async def sleep(delay):
        app.log.append(("delay",))
        await (asyncio.get_running_loop().create_future() if hold_delay else real_sleep(0))

    async def to_thread(fn, *args):
        assert fn is main.grab_monitor_image and app.active == 0  # captures never overlap
        app.active += 1
        app.log.append(("capture", app.cards.visible, app.code.visible))
        future = asyncio.get_running_loop().create_future()
        app.captures.append(future)
        try:
            return await future
        finally:
            app.active -= 1

    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    monkeypatch.setattr(main.asyncio, "to_thread", to_thread)
    app.settle = real_sleep
    return app


async def _settle(app):
    for _ in range(10):
        await app.settle(0)


async def _cancelled(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    raise AssertionError("cancellation swallowed")


def test_grab_hidden_overlapping_calls_wait_and_never_overlap(monkeypatch):
    app = _grab_app(monkeypatch)
    first_img, second_img = object(), object()

    async def go():
        first = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        assert app.log == [("decide", "cards", True), ("hide", "cards"), ("hide", "code"), ("delay",),
                           ("capture", False, False)]
        second = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        assert len(app.log) == 5 and not second.done()  # waits: no decision while panels are hidden
        app.captures[0].set_result(first_img)
        await _settle(app)
        assert app.log[5:] == [("show", "cards"), ("show", "code"), ("decide", "cards", True), ("hide", "cards"),
                               ("hide", "code"), ("delay",), ("capture", False, False)]
        app.captures[1].set_result(second_img)
        return await first, await second

    assert asyncio.run(go()) == (first_img, second_img)
    assert app.log[-2:] == [("show", "cards"), ("show", "code")]
    assert not app._grabbing.locked()


def test_grab_hidden_excluded_fast_path_is_serialized(monkeypatch):
    app = _grab_app(monkeypatch, excluded=True)

    async def go():
        first = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        second = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        assert app.log == [("decide", "cards", True), ("decide", "code", True), ("capture", True, True)]
        app.captures[0].set_result("one")
        await _settle(app)
        app.captures[1].set_result("two")
        return await first, await second

    assert asyncio.run(go()) == ("one", "two")
    assert not any(entry[0] in ("hide", "show", "delay") for entry in app.log)
    assert app.cards.visible and app.code.visible


def test_grab_hidden_capture_failure_restores_and_releases(monkeypatch):
    app = _grab_app(monkeypatch)

    async def go():
        first = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        second = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        app.captures[0].set_exception(OSError("capture failed"))
        try:
            await first
        except OSError:
            pass
        else:
            raise AssertionError("capture error swallowed")
        assert app.log[5:7] == [("show", "cards"), ("show", "code")]
        await _settle(app)
        app.captures[1].set_result("two")
        return await second

    assert asyncio.run(go()) == "two"
    assert app.cards.visible and app.code.visible
    assert not app._grabbing.locked()


def test_grab_hidden_cancel_during_delay_restores_and_releases(monkeypatch):
    app = _grab_app(monkeypatch, code_visible=False, hold_delay=True)

    async def go():
        task = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        assert app.log[-1] == ("delay",) and not app.cards.visible
        await _cancelled(task)

    asyncio.run(go())
    assert app.log[-1] == ("show", "cards")  # restored; code was hidden before and stays hidden
    assert app.cards.visible and not app.code.visible
    assert app.captures == [] and not app._grabbing.locked()


def test_grab_hidden_cancel_while_waiting_leaves_panels(monkeypatch):
    app = _grab_app(monkeypatch)

    async def go():
        first = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        second = asyncio.create_task(app._grab_hidden())
        await _settle(app)
        before = list(app.log)
        await _cancelled(second)
        assert app.log == before and not app.cards.visible and not app.code.visible
        app.captures[0].set_result("one")
        return await first

    assert asyncio.run(go()) == "one"
    assert app.log[-2:] == [("show", "cards"), ("show", "code")]
    assert len(app.captures) == 1 and not app._grabbing.locked()


def test_listen_status_says_when_speaker_stt_stopped():  # CASE-02-04
    from copilot.listening import ListenController
    app = OverlayApp.__new__(OverlayApp)
    app.listener = ListenController(lambda t, d: None)
    app.listening = False
    assert app._listen_status() == "○ not listening"
    app.listening = True
    assert app._listen_status() == "● listening"            # an stt_drop reconnect ends no task
    app.listener.ended.append("user speech-to-text")
    assert app._listen_status() == "● listening (user speech-to-text stopped)"
    app.listener.ended.append("speaker speech-to-text")       # stt_fatal: the speaker task returned
    assert app._listen_status() == "○ listening off (user speech-to-text, speaker speech-to-text stopped)"
