"""Guest browser task: persist cookies/localStorage and capture real Chromium screenshots."""
import json
from pathlib import Path
import sys

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).parent


def run(phase, hold=False):
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            str(ROOT / "browser-profile"), headless=False,
            args=["--no-sandbox", "--disable-dev-shm-usage"], viewport={"width": 1280, "height": 900})
        try:
            page = next((p for p in context.pages if p.url.startswith("http://127.0.0.1:8080")), None)
            if page is None:
                page = context.new_page()
                page.goto("http://127.0.0.1:8080", wait_until="networkidle")
            page.bring_to_front()
            if phase == "seed" or (phase == "open" and not any(c["name"] == "demo_session" for c in context.cookies())):
                context.add_cookies([{"name": "demo_session", "value": "persistent-demo-value",
                                     "url": "http://127.0.0.1:8080", "expires": 2000000000}])
                page.evaluate("localStorage.setItem('preference', 'compact')")
            cookies = {c["name"]: c["value"] for c in context.cookies()}
            assert cookies.get("demo_session") == "persistent-demo-value", "Browser cookie was lost"
            assert page.evaluate("localStorage.getItem('preference')") == "compact", "localStorage was lost"
            # Operational wake must not append demo notes or reset the user's page.
            if phase in ("seed", "resume"):
                page.locator("#note").fill(f"Browser takeover: {phase}")
                page.locator("#save").click()
                page.get_by_text("Saved", exact=True).wait_for()
                page.get_by_text(f"Browser takeover: {phase}", exact=True).wait_for()
            page.screenshot(path=str(ROOT / f"browser-{phase}.png"), full_page=True)
            result = {"phase": phase, "cookie_retained": True, "local_storage_retained": True,
                      "browser_ui_write": True, "title": page.title()}
            (ROOT / f"browser-{phase}.json").write_text(json.dumps(result))
            print(json.dumps(result), flush=True)
            while hold and not (ROOT / "browser-close").exists():
                status = ROOT / "browser-live.tmp"
                status.write_text(json.dumps({"url": page.url}))
                status.replace(ROOT / "browser-live.json")
                page.wait_for_timeout(200)
        finally:
            context.close()
            (ROOT / "browser-closed").write_text("closed")


if __name__ == "__main__":
    try:
        run(sys.argv[1], "--hold" in sys.argv)
    except Exception as exc:
        (ROOT / f"browser-{sys.argv[1]}.json").write_text(json.dumps({"error": str(exc)}))
        raise
