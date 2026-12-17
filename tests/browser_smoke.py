import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def check_frontier(page):
    from agent_swarm.regimes import Objective, Regimes

    spec = Regimes(
        objectives=(
            Objective(field="cost", direction="min", unit="credits", label="Cost"),
            Objective(field="output", direction="max", label="Output"),
            Objective(field="quality", direction="max", label="Quality"),
        )
    )
    frontier = spec.frontier(
        {
            "portable": dict(cost=3, output=8, quality=10),
            "standard": dict(cost=7, output=16, quality=10),
            "compact": dict(cost=5, output=6, quality=10),
            "extended": dict(cost=9, output=22, quality=10),
        }
    )
    page.evaluate(
        """frontier => {
        stream.close()
        const tasks = frontier.points.map(({key}) => ({
            key, title:key, description:'Test regime', metric:'Output', baseline:'0', current:'1',
            constraints:[{name:'Cost',op:'<=',limit:12,unit:'credits'}]
        }))
        Object.assign(s, {demo:false, problems:{}, assignments:{}, report:{...s.report,tasks,frontier}})
        page='Overview'
        render()
    }""",
        frontier.model_dump(mode="json"),
    )
    expect(page.locator(".frontier .pill")).to_have_text("3 of 4 regimes")
    expect(page.locator(".constraints").first).to_contain_text("Cost ≤ 12 credits")
    page.locator('[data-regime="compact"]').click()
    expect(page.locator(".regimeDetail")).to_contain_text("Dominated by portable")
    page.locator("#frontierX").select_option("2")
    page.locator("#frontierY").select_option("2")
    expect(page.locator("#frontierX")).to_have_value("1")
    expect(page.locator("#regime")).to_have_value("compact")
    assert "NaN" not in page.locator(".frontier svg").inner_html()
    assert page.locator("body").evaluate("el=>el.scrollWidth") <= 390
    page.set_viewport_size({"width": 1440, "height": 975})
    expect(page.locator(".frontier circle")).to_have_count(4)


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
        check_frontier(page)
        page.evaluate("""() => {
            s.research={prior:240, searches:[], notes:[{
             note_id:1,revision:1,kind:'mathematics',author:'Atlas',
             title:'<img onerror=alert(1)>',summary:'Check assumptions',trials:[],
             evidence:{id:3,category:'lemma',statement:{lemma:'False → True'}},
             reviews:[{id:2,mode:'challenge',status:'pending',question:'Already known?'}]
            }]}
            render()
        }""")
        page.locator("[data-page=Research]").click()
        page.locator(".research summary").click()
        expect(page.locator(".research img")).to_have_count(0)
        expect(page.locator(".research pre")).to_contain_text("False → True")
        expect(page.locator("#view")).to_contain_text("240 inherited trials")
        expect(page.locator("#view")).to_contain_text("Already known?")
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
