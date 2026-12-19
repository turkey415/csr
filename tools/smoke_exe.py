#!/usr/bin/env python3
"""Start a built CSR with a made-up log and check that the dashboard and the fork's pages load.

    python tools/smoke_exe.py dist/CSR.exe
    python tools/smoke_exe.py python3 sc_stats.py --serve      (from source)
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

PORT = 7899
BASE = f"http://127.0.0.1:{PORT}"
LOG = """<2026-12-01T18:00:00.000Z> Log started on Tue Dec  1 18:00:00 2026
<2026-12-01T18:00:00.100Z> FileVersion: 4.10.191.2121
<2026-12-01T18:00:00.200Z> Branch: sc-alpha-4.10.0
<2026-12-01T18:00:10.000Z> [Notice] <Legacy login response> [CIG-net] User Login Success - Handle[SmokeTest] - Time[1] [Team_GameServices][Login]
<2026-12-01T18:30:00.000Z> [Notice] <SystemQuit> CSystem::Quit invoked
"""


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


def main():
    tmp = tempfile.mkdtemp(prefix="csr-smoke-")
    live = os.path.join(tmp, "StarCitizen", "LIVE")
    os.makedirs(os.path.join(live, "logbackups"))
    for p in (os.path.join(live, "Game.log"), os.path.join(live, "logbackups", "Game Build(1) 01 Dec 26 (18 00 00).log")):
        with open(p, "w", encoding="utf-8") as f:
            f.write(LOG)
    cmd = sys.argv[1:]
    if os.path.isfile(cmd[0]):
        cmd[0] = os.path.abspath(cmd[0])
    proc = subprocess.Popen(cmd + ["--live", os.path.dirname(live), "--port", str(PORT), "--no-browser", "--allow-second"])
    try:
        end = time.time() + 120
        while True:                        # up, and the first scan has written the dashboard
            try:
                page = get("/")
                if "const SCMAP = " in page:
                    break
            except OSError:
                pass
            if proc.poll() is not None:
                raise SystemExit(f"CSR quit with code {proc.returncode}")
            if time.time() > end:
                raise SystemExit("no dashboard after 120 s")
            time.sleep(0.5)
        assert "SmokeTest" in page, "the test log is not in the dashboard"
        assert "const SCMAP = null" not in page, "sc_map.json is missing"
        for path in ("/dossier/view", "/dossier/short", "/dossier/fonts.css", "/overlay", "/api/trade", "/api/status"):
            assert len(get(path)) > 20, path
            print("ok", path)
        tools = json.loads(get("/api/dossier/list"))["tools"]
        assert tools["numpy"], "numpy is not in the build"
        print("ok dossier tools", tools)
    finally:
        try:
            urllib.request.urlopen(urllib.request.Request(BASE + "/api/shutdown", data=b"{}", headers={
                "Content-Type": "application/json"}), timeout=10).read()
            proc.wait(20)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
