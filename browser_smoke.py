"""Optional real-browser smoke test using Playwright and an isolated local DB."""

import os
from pathlib import Path
import site
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

from playwright.sync_api import sync_playwright


def main():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory() as td, sync_playwright() as playwright:
        env = {
            **os.environ,
            "DATABASE_URL": "sqlite:///" + (Path(td) / "demo.db").as_posix(),
            "PYTHONPATH": os.pathsep.join(site.getsitepackages()),
        }

        def boot():
            server = subprocess.Popen(
                [sys._base_executable, "-m", "uvicorn", "app:app", "--port", str(port)],
                env=env,
            )
            for _ in range(150):
                if server.poll() is not None:
                    raise RuntimeError("API exited")
                try:
                    with urlopen(base + "/readyz", timeout=1):
                        return server
                except OSError:
                    time.sleep(0.1)
            server.terminate()
            server.wait()
            raise RuntimeError("API startup timed out")

        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        server = boot()
        try:

            def capture(page, name):
                if folder := os.getenv("LAB_DEMO_FRAMES"):
                    page.screenshot(path=str(Path(folder) / (name + ".png")))

            def sign(name):
                tab = browser.new_page()
                tab.goto(base)
                if name == "student":
                    capture(tab,"01-login")
                tab.locator("#username").fill(name)
                tab.locator("#password").fill(name + "-demo")
                tab.locator("#login button").click()
                tab.locator("#desk").wait_for()
                return tab

            a = sign("student")
            a.locator("#phrase").fill("Camera tomorrow from 10:00 to 12:00")
            a.get_by_text("Prepare draft").click()
            a.get_by_text("Review the draft dates", exact=False).wait_for()
            a.get_by_text("Check availability").click()
            a.get_by_text("Camera kit available for this slot.").wait_for()
            capture(a,"02-draft")
            a.get_by_text("Request kit").click()
            a.get_by_text("approval required", exact=True).wait_for()
            server.terminate()
            server.wait()
            server = boot()
            s = sign("staff")
            capture(s,"03-review")
            s.get_by_role("button", name="Approve", exact=True).click()
            s.get_by_text("approved", exact=True).wait_for()
            a.locator("#refresh").click()
            a.get_by_text("Recheck and confirm").click()
            receipt = a.locator("code").inner_text()
            server.terminate()
            server.wait()
            server = boot()
            a.reload()
            a.locator("code").wait_for()
            assert a.locator("code").inner_text() == receipt
            a.locator("article.confirmed").scroll_into_view_if_needed()
            capture(a,"04-receipt")
            a.set_viewport_size({"width":390,"height":844})
            assert a.evaluate("document.documentElement.scrollWidth <= innerWidth")
            print("PASS: Chromium booking and receipt across two application restarts.")
        finally:
            browser.close()
            server.terminate()
            server.wait()


if __name__ == "__main__":
    main()
