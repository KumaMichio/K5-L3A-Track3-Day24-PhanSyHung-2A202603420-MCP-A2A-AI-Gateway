"""Drive the AG-UI demo in Edge (Playwright) and save screenshots for the report.

Needs: mock-server --fault-rate 0.05 on :8001 and agui_server.py on :8003.
Investigates cases until one shows a retried tool call, then asks three follow-up questions.
"""

from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "http://127.0.0.1:8003"
OUT = Path(__file__).with_name("screenshots")
CASES = [f"L3A_MOCK_{n:03d}" for n in (21, 13, 47, 63, 5, 92, 30, 8, 2, 46, 15, 22, 39, 71, 94)]


def main() -> None:
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge")
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        retried = None
        for case_id in CASES:
            page.goto(URL)  # fresh thread per attempt, so the screenshots show one case
            page.wait_for_function("document.querySelectorAll('#caseSelect option').length > 0")
            page.select_option("#caseSelect", case_id)
            page.click("#runBtn")
            page.wait_for_function(
                "['done','error'].includes(document.getElementById('status').textContent)",
                timeout=60000)
            retries = int(page.inner_text("#sRetry"))
            if retries == 0 and case_id != CASES[-1]:
                continue
            print(case_id, page.inner_text("#status"), "retries", retries, file=sys.stderr)
            retried = case_id
            break
        page.screenshot(path=str(OUT / "agui-timeline-retry.png"), full_page=True)
        for question in ("Hoàn bao nhiêu?", "Ai chịu trách nhiệm?", "Bằng chứng nào?"):
            before = page.locator(".msg.assistant").count()
            page.fill("#question", question)
            page.click("#askBtn")
            page.wait_for_function(
                f"document.querySelectorAll('.msg.assistant').length > {before} && "
                "!document.getElementById('askBtn').disabled")
        page.screenshot(path=str(OUT / "agui-chat.png"), full_page=True)
        print("retried case:", retried, file=sys.stderr)
        browser.close()


if __name__ == "__main__":
    main()
