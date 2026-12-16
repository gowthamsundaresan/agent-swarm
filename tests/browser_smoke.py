"""Run explicitly with an installed Chrome. Uses a fresh, CPU-only demo."""

import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def smoke(url):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 975})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url)
        expect(page.locator(".lane")).to_have_count(8)
        page.locator(".agent").first.click()
        expect(page.locator("#detail")).to_be_visible()
        page.keyboard.press("Escape")
        page.locator('[data-team="Atlas"]').click()
        page.locator("#spawnMember").click()
        page.locator("#extend .primary").click()
        expect(page.locator("#spawn")).not_to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator(".lane")).to_have_count(9)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.locator("body").evaluate("el=>el.scrollWidth") <= 390
        page.locator("#pause").click()
        expect(page.locator("#pause")).to_contain_text("Resume")
        page.locator("#pause").click()
        expect(page.locator("#pause")).to_contain_text("Pause swarm")
        page.locator("#new").click()
        page.fill("input[name=name]", "Helix")
        page.fill("input[name=focus]", "Test allocation")
        page.locator(".full").click()
        expect(page.locator("#toast")).to_have_text("Team created")
        page.locator("[data-page=Board]").click()
        page.fill("input[name=text]", "Testing messaging")
        page.locator("#send button").click()
        expect(page.locator("#posts")).to_contain_text("Testing messaging")
        page.locator("#posts [data-reply]").first.click()
        page.fill("input[name=text]", "A threaded reply")
        page.locator("#send button").click()
        expect(page.locator("#posts .response").first).to_contain_text(
            "A threaded reply"
        )
        page.locator("[data-page=Decisions]").click()
        expect(page.locator("#view")).to_contain_text("Orchestrator decisions")
        page.locator("[data-page=Resources]").click()
        expect(page.locator("#view")).to_contain_text("Session usage")
        expect(page.locator("#view")).to_contain_text("Evaluations queued")
        expect(page.locator("#view")).not_to_contain_text("NaN")
        page.locator("[data-page=Experiments]").click()
        expect(page.locator("#view")).to_contain_text("Solution history")
        expect(page.locator(".mergeLog")).to_contain_text("Merge log")
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}/"
    with tempfile.TemporaryDirectory() as state:
        process = subprocess.Popen(
            [
                str(Path(sys.executable).parent / "swarm"),
                "demo",
                "examples/demo.yaml",
                "--port",
                str(port),
                "--state",
                state,
            ]
        )
        try:
            for _ in range(60):
                try:
                    with urlopen(url, timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            smoke(url)
        finally:
            process.terminate()
            process.wait(timeout=10)
