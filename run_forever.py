"""Keep the Reel worker running 24/7.

Started by the Windows task "Daily Viral Reels Pipeline" when you log in (and again
before each posting time, which also wakes the PC from sleep). If the worker ever
stops - crash, lost internet, Windows update - it is started again 30 seconds later.
Everything it prints is shown in this window and also saved to WORKER_LOG.
"""

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCK = ROOT / "media" / "worker.lock"


def log_path() -> Path:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    path = Path(os.getenv("WORKER_LOG", "D:/reel-automation/logs/worker.log"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def already_running() -> bool:
    """Only one worker at a time: the wake-up triggers must not start a second one."""
    try:
        pid = int(LOCK.read_text().strip())
    except (OSError, ValueError):
        return False
    result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True)
    return str(pid) in result.stdout


def main() -> None:
    if already_running():
        return
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()))
    log = log_path()
    while True:
        with log.open("a", encoding="utf-8") as out:
            out.write(f"\n=== worker started {datetime.now():%Y-%m-%d %H:%M:%S} ===\n")
        process = subprocess.Popen([sys.executable, "-u", str(ROOT / "pipeline.py"), "run"], cwd=str(ROOT),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding="utf-8", errors="replace")
        for line in process.stdout:
            print(line, end="", flush=True)
            with log.open("a", encoding="utf-8") as out:
                out.write(f"{datetime.now():%m-%d %H:%M:%S} {line}")
        code = process.wait()
        with log.open("a", encoding="utf-8") as out:
            out.write(f"=== worker stopped (code {code}); restarting in 30 s ===\n")
        time.sleep(30)


if __name__ == "__main__":
    main()
