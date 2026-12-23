"""Run against a local dashboard to verify replay and capture desktop/mobile evidence."""

import argparse
import json
import re
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

OBSERVE = """
window.racepulseShifts = [];
new PerformanceObserver(list => {
  for (const entry of list.getEntries()) {
    window.racepulseShifts.push({
      time: Math.round(entry.startTime),
      value: entry.value,
      input: entry.hadRecentInput,
      sources: (entry.sources || []).map(source => ({
        node: source.node?.nodeName || "unknown",
        component: source.node?.closest?.("[data-testid]")?.getAttribute("data-testid"),
        previous: source.previousRect.toJSON(),
        current: source.currentRect.toJSON(),
      })),
    });
  }
}).observe({type: "layout-shift", buffered: true});
"""


def layout_score(entries):
    score = session_total = 0
    session_start = previous = -10_000
    for entry in entries:
        if entry["input"]:
            continue
        time = entry["time"]
        if time - previous >= 1000 or time - session_start > 5000:
            session_start, session_total = time, 0
        session_total += entry["value"]
        score = max(score, session_total)
        previous = time
    return round(score, 4)


def check(width, browser, url, output, slow, load_only):
    height = 900 if width == 1440 else 844
    context = browser.new_context(
        viewport={"width": width, "height": height}, has_touch=width < 500, reduced_motion="reduce"
    )
    try:
        page = context.new_page()
        page.add_init_script(OBSERVE)
        session = context.new_cdp_session(page)
        session.send("Network.enable")
        session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        if slow:
            session.send(
                "Network.emulateNetworkConditions",
                {
                    "offline": False,
                    "latency": 562.5,
                    "downloadThroughput": 1_600_000 * 0.9 / 8,
                    "uploadThroughput": 750_000 * 0.9 / 8,
                },
            )
        if width == 390:
            session.send("Emulation.setCPUThrottlingRate", {"rate": 4})
        page.goto(url, wait_until="domcontentloaded", timeout=90_000)
        heading = page.get_by_role("heading", name="Bahrain Grand Prix")
        expect(heading).to_be_visible(timeout=90_000)
        expect(page.get_by_role("heading", name="Running order")).to_be_visible(timeout=90_000)
        expect(page.locator(".rp-time strong")).to_have_text("00:30:00")
        expect(page.locator(".rp-metric").last.locator("small")).to_contain_text("–")
        expect(page.locator(".js-plotly-plot").first).to_be_visible(timeout=90_000)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(
            path=str(output / f"racepulse-{width}.png"), full_page=True, animations="disabled"
        )
        load_shifts = page.evaluate("window.racepulseShifts")
        (output / f"layout-load-{width}.json").write_text(
            json.dumps({"initial_cls": layout_score(load_shifts), "shifts": load_shifts}, indent=2),
            encoding="utf-8",
        )
        if load_only:
            return {
                "width": width,
                "initial_cls": layout_score(load_shifts),
                "load_shifts": load_shifts,
            }
        page.get_by_role("button", name="+30 s", exact=True).click()
        expect(page.locator(".rp-time strong")).to_have_text("00:30:30")
        page.get_by_role("button", name="Play", exact=True).click()
        expect(page.get_by_role("button", name="Pause", exact=True)).to_be_visible()
        expect(page.locator(".rp-time strong")).not_to_have_text("00:30:30", timeout=15_000)
        page.get_by_role("button", name="Pause", exact=True).click()
        expect(page.get_by_role("button", name="Play", exact=True)).to_be_visible()
        for name, heading_name in (
            ("Driver analysis", "Driver telemetry"),
            ("Strategy", "Strategy assessment"),
            ("Weather & pits", "Pit activity"),
            ("Overview", "Running order"),
        ):
            page.get_by_text(name, exact=True).first.click()
            expect(page.get_by_role("heading", name=heading_name)).to_be_visible(timeout=45_000)
        previous = page.get_by_role("button", name="−30 s", exact=True)
        before = page.locator(".rp-time strong").inner_text()
        previous.click()
        expect(page.locator(".rp-time strong")).not_to_have_text(before)
        settings = page.get_by_role("button", name="Settings", exact=True)
        settings.click()
        expect(page.get_by_text("Playback speed", exact=True)).to_be_visible()
        expect(page.get_by_text("Tyre age alert (laps)", exact=True)).to_be_visible()
        settings.click()
        page.locator(".st-key-rp_context").get_by_role("combobox").nth(1).click()
        page.get_by_role("option", name=re.compile("Max Verstappen")).click()
        expect(page.locator(".rp-metric").last).to_contain_text("VER next lap")
        shifts = page.evaluate("window.racepulseShifts")
        return {
            "width": width,
            "initial_cls": layout_score(load_shifts),
            "load_shifts": load_shifts,
            "all_shifts": shifts,
        }
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8501")
    parser.add_argument("--slow", action="store_true")
    parser.add_argument("--load-only", action="store_true")
    parser.add_argument("--out", type=Path, default=Path("artifacts/browser"))
    options = parser.parse_args()
    options.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        reports = [
            check(width, browser, options.url, options.out, options.slow, options.load_only)
            for width in (1440, 390)
        ]
    report_path = options.out / "layout-shifts.json"
    report_path.write_text(json.dumps(reports, indent=2), encoding="utf-8")
    print(f"Desktop and mobile browser checks passed. Evidence: {report_path}")


if __name__ == "__main__":
    main()
