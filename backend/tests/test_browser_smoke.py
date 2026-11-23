import os

import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect, sync_playwright  # noqa: E402

BASE = os.environ.get("UI_BASE", "http://localhost:8000")


def login(page, email):
    page.goto(BASE)
    page.get_by_label("Email").fill(email)
    page.get_by_label("Password").fill("chrono123")
    page.get_by_role("button", name="Log in", exact=True).click()
    expect(page.locator("#who")).to_contain_text("(")


def logout(page):
    page.get_by_role("button", name="Log out").click()
    expect(page.get_by_label("Email")).to_be_visible()


def tab(page, name):
    page.get_by_role("tab", name=name).click()


def test_core_journey():
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        # a deliberate 4xx logs a console error for the failed resource; that one is expected
        page.on("console", lambda m: m.type == "error" and "status of 4" not in m.text and errors.append(f"console: {m.text}"))
        page.on("dialog", lambda d: d.accept("-99" if "delta" in d.message else "smoke test"))

        # a. employee logs and submits time
        login(page, "emp14@chronoledger.dev")
        tab(page, "My Time")
        expect(page.locator("#tt option").first).to_be_attached()
        page.get_by_label("Hours").fill("2")
        page.get_by_label("Billable").check()
        before = page.locator("tbody tr").count()
        page.get_by_role("button", name="Save entry").click()
        expect(page.locator("tbody tr")).to_have_count(before + 1)
        row = page.locator("tbody tr").filter(has_text="draft").first  # newest first
        entry_id = row.locator("td").first.inner_text()
        row.get_by_role("button", name="Submit").click()
        row = page.locator("tbody tr").filter(has=page.get_by_text(entry_id, exact=True)).first
        expect(row).to_contain_text("submitted")

        # b. manager approves
        logout(page)
        login(page, "manager3@chronoledger.dev")
        tab(page, "Approvals")
        row = page.locator("tbody tr").filter(has=page.get_by_text(entry_id, exact=True)).first
        expect(row).to_be_visible()
        row.get_by_role("button", name="Approve").click()
        expect(page.locator("#banner")).to_contain_text("ledger block")

        # c. auditor verifies
        logout(page)
        login(page, "auditor@chronoledger.dev")
        tab(page, "Ledger")
        page.get_by_role("button", name="Verify whole chain").click()
        expect(page.get_by_text("OK —")).to_be_visible()
        page.get_by_label("Entry id").fill(entry_id)
        page.get_by_role("button", name="Verify entry").click()
        one = page.get_by_role("heading", name="Single entry").locator("xpath=..")
        expect(one.locator("tbody tr")).to_have_count(1)
        expect(one.locator("tbody")).to_contain_text("true", ignore_case=True)

        # d. rule error: adjusting an approved entry by -99 h must be rejected with the API's detail
        logout(page)
        login(page, "emp14@chronoledger.dev")
        tab(page, "My Time")
        row = page.locator("tbody tr").filter(has=page.get_by_text(entry_id, exact=True)).first
        expect(row).to_contain_text("approved")
        row.get_by_role("button", name="Adjust").click()
        banner = page.locator("#banner > div > span")
        expect(banner).to_be_visible()
        detail = banner.inner_text()
        tok = page.evaluate("sessionStorage.getItem('tok')")
        r = page.request.post(f"{BASE}/api/timesheets/{entry_id}/adjust",
                              data={"hours_delta": -99, "reason": "x"}, headers={"Authorization": "Bearer " + tok})
        assert 400 <= r.status < 500
        d = r.json()["detail"]  # 422s carry a list of {msg}; the UI joins the msgs
        assert detail == (d if isinstance(d, str) else "; ".join(x["msg"] for x in d))
        browser.close()
    assert not errors, errors
