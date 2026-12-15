"""Runs inside the gVisor (runsc) Playwright container in CI: proves Chromium starts and renders a page."""
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto("data:text/html,<title>openmodal-runsc</title><h1>ok</h1>")
    assert page.title() == "openmodal-runsc"
    assert page.locator("h1").inner_text() == "ok"
    browser.close()
print("Verified live runsc Playwright Chromium execution")
