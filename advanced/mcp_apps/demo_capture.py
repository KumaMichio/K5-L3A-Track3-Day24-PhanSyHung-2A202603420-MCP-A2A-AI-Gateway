"""Drive the ext-apps ``basic-host`` against case-review (Playwright + Edge) and save screenshots.

Needs: ``case_review.py --port 3001 --allow-origin http://localhost:8080`` and the ext-apps
basic-host on :8080 (see README). Reviews 3 cases, flags the last one from inside the app iframe.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HOST = "http://localhost:8080"
OUT = Path(__file__).with_name("screenshots")
CASES = ["L3A_MOCK_007", "L3A_MOCK_021", "L3A_MOCK_005"]
FLAG = "NEEDS_HUMAN_APPROVAL"


def main() -> None:
    OUT.mkdir(exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge")
        page = browser.new_page(viewport={"width": 1300, "height": 1500})
        page.on("console",
                lambda m: m.type == "error" and print("console:", m.text, file=sys.stderr))
        for index, case_id in enumerate(CASES, start=1):
            page.goto(HOST)
            page.wait_for_selector("textarea")
            page.locator("select").nth(1).select_option("review_case")
            page.fill("textarea", json.dumps({"case_id": case_id}))
            page.get_by_role("button", name="Call Tool").click()
            app = page.frame_locator("iframe").last.frame_locator("iframe")
            app.locator("#title").filter(has_text=case_id).wait_for(timeout=30000)
            app.locator("#flagBtn:not([disabled])").wait_for()
            page.wait_for_timeout(800)  # let size-changed settle the iframe height
            if case_id == CASES[-1]:
                app.locator("#reason").select_option(FLAG)
                app.locator("#flagBtn").click()
                app.locator("#flags").filter(has_text=FLAG).wait_for(timeout=30000)
                print("status:", app.locator("#status").inner_text(), file=sys.stderr)
                page.wait_for_timeout(500)
            page.screenshot(path=str(OUT / f"mcp-apps-{index}-{case_id}.png"), full_page=True)
            print("reviewed", case_id, "unlinked:", app.locator("#unlinkedCount").inner_text(),
                  file=sys.stderr)
        browser.close()


if __name__ == "__main__":
    main()
