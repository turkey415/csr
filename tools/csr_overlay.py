#!/usr/bin/env python3
"""Floating, click-through overlay over Star Citizen (fork addition, Linux/KDE).

Shows CSR's /overlay page (trade advice + auto-load timer) in a transparent window that
stays on top of the game and lets every click through. Needs the CSR server running
(sc_stats.py --serve) and the game in borderless windowed mode.

Screen reading (optional, needs `tesseract` and KDE's `spectacle`): after an auto-loaded
purchase shows up in the log, the overlay hides for a moment, takes a screenshot of the
monitor, and looks for the load time ("12:34", "20 min", ...) next to words like LOAD or
ETA. If it finds one, the timer switches from the 20-minute estimate to that time.
Screenshots + what was read are kept in <CSR folder>/ocr_shots/ (last 20) for tuning.
It only reads pixels already on your screen; it never touches the game.

  python3 tools/csr_overlay.py                 # primary monitor
  python3 tools/csr_overlay.py --list          # monitors
  python3 tools/csr_overlay.py --screen DP-6 --no-ocr
  python3 tools/csr_overlay.py --test-ocr shot.png   # what the reader finds in an image
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

os.environ.setdefault("QT_QPA_PLATFORM", "xcb")   # XWayland: keep-on-top + click-through work there

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.path.join(HERE, "ocr_shots")
KEEP = 20
TRIES_AT = (2.5, 6, 11)   # seconds after the purchase to look at the screen

TIME_RE = [
    (re.compile(r"\b(\d{1,2}):([0-5]\d):([0-5]\d)\b"), lambda m: int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])),
    (re.compile(r"\b(\d{1,3}):([0-5]\d)\b"), lambda m: int(m[1]) * 60 + int(m[2])),
    (re.compile(r"\b(\d{1,3})\s*m(?:in)?\s*(\d{1,2})\s*s(?:ec)?\b", re.I), lambda m: int(m[1]) * 60 + int(m[2])),
    (re.compile(r"\b(\d{1,3})\s*(?:min|mins|minutes)\b", re.I), lambda m: int(m[1]) * 60),
]
KEYWORDS = re.compile(r"LOAD|ETA|ESTIMAT|TIME|REMAIN|DELIVER", re.I)


def find_load_time(text):
    """(seconds, line) for the most likely load time in OCR text, or (None, None)."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    best = None
    for i, line in enumerate(lines):
        near = " ".join(lines[max(0, i - 1):i + 2])   # the label can sit on the line above
        if not KEYWORDS.search(near):
            continue
        for rx, conv in TIME_RE:
            m = rx.search(line)
            if m:
                secs = conv(m)
                if 30 <= secs <= 2 * 3600:
                    score = (bool(KEYWORDS.search(line)), -i)
                    if not best or score > best[0]:
                        best = (score, secs, line)
                break
    return (best[1], best[2]) if best else (None, None)


def ocr_image(path):
    """Text from a screenshot: light game text on dark -> inverted greyscale for tesseract."""
    from PySide6.QtGui import QImage
    img = QImage(path)
    if img.isNull():
        return ""
    img = img.convertToFormat(QImage.Format.Format_Grayscale8)
    img.invertPixels()
    text = _tesseract(img)
    if find_load_time(text)[0] is None:
        # Dim text (terminal greyed out behind a pop-up): stretch the contrast and try again.
        try:
            import numpy as np
            from PySide6.QtGui import QImage as QI
            a = np.frombuffer(img.constBits(), np.uint8).reshape(img.height(), img.bytesPerLine())[:, :img.width()]
            a = 255 - a.astype(np.int16)                  # back to light-on-dark
            lo, hi = np.percentile(a, 50), np.percentile(a, 99.5)
            b = np.ascontiguousarray(255 - np.clip((a - lo) * 255 / max(1, hi - lo), 0, 255).astype(np.uint8))
            text += "\n" + _tesseract(QI(b.data, b.shape[1], b.shape[0], b.shape[1], QI.Format.Format_Grayscale8))
        except ImportError:
            pass
    return text


def _tesseract(img):
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        tmp = f.name
    try:
        img.save(tmp)
        r = subprocess.run(["tesseract", tmp, "stdout", "--psm", "11"], capture_output=True, text=True, timeout=60)
        return r.stdout
    finally:
        os.unlink(tmp)


def _prune():
    files = sorted(os.listdir(SHOTS))
    stems = sorted({f.rsplit(".", 1)[0] for f in files})
    for stem in stems[:-KEEP]:
        for f in files:
            if f.startswith(stem + "."):
                os.unlink(os.path.join(SHOTS, f))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--server", default="http://127.0.0.1:7878")
    ap.add_argument("--screen", help="monitor name or number (default: primary)")
    ap.add_argument("--list", action="store_true", help="list monitors and exit")
    ap.add_argument("--no-ocr", action="store_true", help="don't read the load time off the screen")
    ap.add_argument("--show", action="store_true", help="keep the panels visible (to check placement)")
    ap.add_argument("--test-ocr", metavar="IMAGE", help="print what the reader finds in an image and exit")
    a = ap.parse_args()

    if a.test_ocr:
        text = ocr_image(a.test_ocr)
        print(text)
        secs, line = find_load_time(text)
        print("---\nload time:", f"{secs // 60}:{secs % 60:02d} from '{line}'" if secs else "not found")
        return

    from PySide6.QtCore import Qt, QTimer, QUrl, Signal, QObject
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication
    from PySide6.QtWebEngineWidgets import QWebEngineView

    app = QApplication(sys.argv)
    screens = app.screens()
    if a.list:
        for i, s in enumerate(screens):
            g = s.geometry()
            print(f"{i}: {s.name()} {g.width()}x{g.height()} at {g.x()},{g.y()}"
                  f"{' (primary)' if s == app.primaryScreen() else ''}")
        return
    scr = app.primaryScreen()
    if a.screen:
        scr = next((s for i, s in enumerate(screens) if a.screen in (s.name(), str(i))), None)
        if not scr:
            sys.exit(f"No monitor '{a.screen}'. Try --list.")

    view = QWebEngineView()
    view.setWindowTitle("CSR overlay")
    view.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint |
                        Qt.WindowType.Tool | Qt.WindowType.WindowTransparentForInput |
                        Qt.WindowType.X11BypassWindowManagerHint |   # unmanaged: drawn above fullscreen games
                        Qt.WindowType.WindowDoesNotAcceptFocus)
    view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    view.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    view.page().setBackgroundColor(QColor(0, 0, 0, 0))
    view.setGeometry(scr.geometry())
    view.load(QUrl(a.server + "/overlay?bare=1" + ("&show=1&term=1" if a.show else "")))
    view.show()
    print(f"Overlay on {scr.name()} ({scr.geometry().width()}x{scr.geometry().height()}). Ctrl+C here to close.")

    ocr = not a.no_ocr and shutil.which("tesseract") and shutil.which("spectacle")
    if not a.no_ocr and not ocr:
        print("Screen reading off: install it with  sudo dnf install tesseract tesseract-langpack-eng"
              if not shutil.which("tesseract") else "Screen reading off: spectacle not found.")
    if ocr:
        os.makedirs(SHOTS, exist_ok=True)

    class Bus(QObject):
        shot_done = Signal()
    bus = Bus()
    bus.shot_done.connect(view.show)
    st = {"seen": None, "found": set(), "busy": False}

    def post(buy_t, secs, text):
        body = json.dumps({"buy_t": buy_t, "seconds": secs, "text": text}).encode()
        req = urllib.request.Request(a.server + "/api/overlay/ocr", body, {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()

    def capture(buy_t, n):
        """Runs in a thread. The window is already hidden."""
        stem = os.path.join(SHOTS, f"{buy_t.replace(':', '-')}-{n}")
        try:
            subprocess.run(["spectacle", "-b", "-n", "-m", "-o", stem + ".png"], timeout=15,
                           capture_output=True)
        finally:
            bus.shot_done.emit()          # show the overlay again
        if n == 1:                        # one shot WITH the overlay, to check where it sits
            time.sleep(1.0)
            subprocess.run(["spectacle", "-b", "-n", "-m", "-o", stem + "-view.png"], timeout=15,
                           capture_output=True)
        try:
            text = ocr_image(stem + ".png")
            secs, line = find_load_time(text)
            with open(stem + ".txt", "w", encoding="utf-8") as f:
                f.write(text + f"\n---\nfound: {secs} from {line!r}\n")
            if secs and buy_t not in st["found"]:
                # the screen shows time left at the moment of the screenshot
                st["found"].add(buy_t)
                post(buy_t, secs, line)
                print(f"{time.strftime('%H:%M:%S')} load time read from screen: {secs // 60}:{secs % 60:02d} ({line})")
            elif not secs:
                print(f"{time.strftime('%H:%M:%S')} try {n}: no load time on screen (see {stem}.txt)")
            _prune()
        except Exception as e:
            print("screen reading failed:", e)
        finally:
            st["busy"] = False

    def try_shot(buy_t, n):
        if buy_t in st["found"] or st["busy"]:
            return
        st["busy"] = True
        view.hide()
        QTimer.singleShot(150, lambda: threading.Thread(target=capture, args=(buy_t, n), daemon=True).start())

    def check():
        def work():
            try:
                with urllib.request.urlopen(a.server + "/api/overlay", timeout=5) as r:
                    d = json.loads(r.read())
            except Exception:
                return
            t = d.get("timer")
            if t and t["buy_t"] != st["seen"] and t["source"] == "estimate" and d["now"] - t["start"] < 30:
                st["seen"] = t["buy_t"]
                for i, delay in enumerate(TRIES_AT, 1):
                    wait = max(0.0, t["start"] + delay - d["now"])
                    bus.schedule.emit(t["buy_t"], i, int(wait * 1000))
        threading.Thread(target=work, daemon=True).start()

    if ocr:
        class Sched(QObject):
            schedule = Signal(str, int, int)
        sched = Sched()
        sched.schedule.connect(lambda b, n, ms: QTimer.singleShot(ms, lambda: try_shot(b, n)))
        bus.schedule = sched.schedule
        poll = QTimer()
        poll.timeout.connect(check)
        poll.start(1000)
        print("Screen reading on: the overlay blinks off for about a second while it looks.")

    import signal
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    keep = QTimer()                      # lets Python see Ctrl+C
    keep.timeout.connect(lambda: None)
    keep.start(300)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
