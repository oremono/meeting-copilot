"""Check that overlay panels stay out of screen capture.

Shows a magenta Panel and a real CardsWindow, grabs the panel's area with mss
(BitBlt, like the app's screenshots) and counts magenta pixels: with capture
exclusion off (control), on, and on after a click-through toggle recreates the
native window. --hold keeps both windows up so a Teams or Meet share can be
checked by eye.

Run: .venv\\Scripts\\python -u spikes\\capture_probe.py [--hold 60]
"""

import argparse
import sys
from pathlib import Path

import mss
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QLabel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot.cards import Card, Section, TextBlock  # noqa: E402
from copilot.ui import panel as panel_mod  # noqa: E402
from copilot.ui.overlay import CardsWindow  # noqa: E402
from copilot.ui.panel import Panel  # noqa: E402

RECT = (200, 200, 420, 220)  # x, y, w, h


def pump(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def magenta_share() -> float:
    x, y, w, h = RECT
    with mss.MSS() as sct:
        shot = sct.grab({"left": x + 20, "top": y + 20, "width": w - 40, "height": h - 40})
    rgb = shot.rgb
    hits = sum(1 for i in range(0, len(rgb), 3) if rgb[i] > 220 and rgb[i + 1] < 40 and rgb[i + 2] > 220)
    return hits / (len(rgb) // 3)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hold", type=int, default=0, help="seconds to keep the windows up afterwards")
    args = ap.parse_args()
    app = QApplication.instance() or QApplication([])

    probe = Panel()
    probe.frame.setStyleSheet("QFrame#panel { background: #ff00ff; border-radius: 0; }")
    probe.body.addWidget(QLabel("capture probe"))
    probe.setGeometry(*RECT)
    probe.show()

    cards = CardsWindow()
    card = Card(question="probe", title="Capture probe card", state="done")
    card.sections = [Section("Capture probe", blocks=[TextBlock("If you can read this in the share, exclusion failed.")])]
    cards.add_card(card)
    cards.setGeometry(RECT[0] + RECT[2] + 40, RECT[1], 420, 160)
    cards.show()
    pump(600)

    hwnd = int(probe.winId())
    results = {}
    panel_mod._user32.SetWindowDisplayAffinity(hwnd, 0)  # WDA_NONE: control, should be captured
    pump(400)
    results["exclusion off"] = (probe.capture_excluded(), magenta_share())
    probe.exclude_from_capture()
    pump(400)
    results["exclusion on"] = (probe.capture_excluded(), magenta_share())
    probe.set_click_through(True)  # recreates the native window
    pump(600)
    results["after click-through"] = (probe.capture_excluded(), magenta_share())
    results["cards window"] = (cards.capture_excluded(), None)

    for name, (excluded, share) in results.items():
        share_txt = "" if share is None else f"  magenta in grab {share:.1%}"
        print(f"{name:20} affinity set={excluded}{share_txt}")
    # control > 50%: the label covers part of the grab
    ok = (results["exclusion off"][1] > 0.5 and results["exclusion on"][1] < 0.01
          and results["after click-through"][0] and results["after click-through"][1] < 0.01
          and results["cards window"][0])
    print("PASS" if ok else "FAIL")

    if args.hold:
        print(f"holding windows for {args.hold}s")
        pump(args.hold * 1000)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
