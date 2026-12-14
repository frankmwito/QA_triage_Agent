"""Generate a realistic demo: 8 nightly runs of a shop API + UI suite.

Scenarios planted in the data:
  * product bug   - POST /orders starts returning 500 in run 6 (4 tests)
  * flaky         - checkout promo test times out now and then; passes on retry in run 8
  * flaky         - search autocomplete hits StaleElementReference on and off
  * environment   - payments service refuses connections in run 8 (3 tests)
  * test code     - a test calls a client method that was renamed (run 8)
  * UI / locator  - "forgot password" link disappears in run 7
  * test data     - user registration hits 409, email already exists (run 8)
  * slowdown      - search results test goes from ~1.2s to ~4.8s in run 8

Usage:  python examples/make_demo.py demo/
"""
import random
import sys
from pathlib import Path
from xml.sax.saxutils import escape

SUITE = {
    "tests.api.test_orders.TestOrders": ["test_create_order", "test_create_order_with_coupon",
                                         "test_create_order_multiple_items", "test_create_order_guest",
                                         "test_get_order", "test_list_orders", "test_cancel_order"],
    "tests.api.test_users.TestUsers": ["test_register_user", "test_get_user", "test_update_profile",
                                       "test_delete_user", "test_login_token", "test_refresh_token"],
    "tests.api.test_payments.TestPayments": ["test_charge_card", "test_refund", "test_payment_status",
                                             "test_list_payment_methods"],
    "tests.api.test_catalog.TestCatalog": ["test_list_products", "test_get_product", "test_filter_by_category",
                                           "test_sort_by_price", "test_pagination", "test_product_not_found"],
    "tests.ui.test_checkout.TestCheckout": ["test_add_to_cart", "test_apply_promo", "test_checkout_happy_path",
                                            "test_remove_from_cart", "test_cart_badge_count"],
    "tests.ui.test_login.TestLogin": ["test_login_valid", "test_login_invalid_password", "test_logout",
                                      "test_forgot_password_link"],
    "tests.ui.test_search.TestSearch": ["test_search_results", "test_autocomplete", "test_no_results_message",
                                        "test_search_filters"],
}

ORDER_BUG = {"test_create_order", "test_create_order_with_coupon", "test_create_order_multiple_items",
             "test_create_order_guest"}


def failure_for(cls, name, run):
    """Return (kind, message, type, trace, stdout) or None for a pass."""
    mod = cls.rsplit(".", 1)[0].replace(".", "/") + ".py"
    if name in ORDER_BUG and run >= 6:
        rid = random.randint(100000, 999999)
        return ("failure", "assert 500 == 201\n +  where 500 = <Response [500]>.status_code", "AssertionError",
                f"""self = <{cls}>
    def {name}(self, api, cart):
        resp = api.post("/api/v1/orders", json=cart.payload())
>       assert resp.status_code == 201
E       assert 500 == 201
E        +  where 500 = <Response [500]>.status_code

{mod}:{random.randint(20, 80)}: AssertionError""",
                f'POST https://staging.shop.test/api/v1/orders\nrequest-id: {rid}\nAuthorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJxYSJ9.c2lnbmF0dXJlLWhlcmU\n'
                '{"error":"Internal Server Error","detail":"NullReferenceException in DiscountService.apply"}')
    if name == "test_apply_promo" and run in (2, 3, 5, 7, 8):
        return ("failure", "selenium.common.exceptions.TimeoutException: Message: \n", "selenium.common.exceptions.TimeoutException",
                f"""    def test_apply_promo(self, checkout_page):
        checkout_page.apply_promo("SAVE10")
>       WebDriverWait(self.driver, 10).until(EC.visibility_of_element_located(PROMO_BANNER))
E       selenium.common.exceptions.TimeoutException: Message:

/usr/lib/python3.11/site-packages/selenium/webdriver/support/wait.py:105: TimeoutException
{mod}:41: TimeoutException""", "")
    if name == "test_autocomplete" and run in (1, 4, 6, 8):
        return ("failure", "selenium.common.exceptions.StaleElementReferenceException: Message: stale element reference: stale element not found",
                "selenium.common.exceptions.StaleElementReferenceException",
                f"""    def test_autocomplete(self, search_page):
        items = search_page.suggestions()
>       assert items[0].text.startswith("lap")
E       selenium.common.exceptions.StaleElementReferenceException: Message: stale element reference: stale element not found
{mod}:27: StaleElementReferenceException""", "")
    if cls.endswith("TestPayments") and run == 8 and name != "test_list_payment_methods":
        port = 8443
        return ("failure",
                f"requests.exceptions.ConnectionError: HTTPConnectionPool(host='payments.staging.shop.test', port={port}): Max retries exceeded with url: /v2/charges (Caused by NewConnectionError('<urllib3.connection.HTTPConnection object at 0x7f{random.randint(1000,9999)}ab>: Failed to establish a new connection: [Errno 111] Connection refused'))",
                "requests.exceptions.ConnectionError",
                f"""/usr/lib/python3.11/site-packages/requests/adapters.py:519: ConnectionError
{mod}:33: ConnectionError""", "")
    if name == "test_update_profile" and run == 8:
        return ("failure", "AttributeError: 'UserClient' object has no attribute 'patch_user'", "AttributeError",
                f"""    def test_update_profile(self, users):
>       resp = users.patch_user(42, {{"display_name": "QA Bot"}})
E       AttributeError: 'UserClient' object has no attribute 'patch_user'

{mod}:58: AttributeError""", "")
    if name == "test_forgot_password_link" and run >= 7:
        return ("failure", 'selenium.common.exceptions.NoSuchElementException: Message: no such element: Unable to locate element: {"method":"css selector","selector":"a#forgot-password"}',
                "selenium.common.exceptions.NoSuchElementException",
                f"""    def test_forgot_password_link(self, login_page):
>       login_page.driver.find_element(By.CSS_SELECTOR, "a#forgot-password").click()
E       selenium.common.exceptions.NoSuchElementException: Message: no such element: Unable to locate element: {{"method":"css selector","selector":"a#forgot-password"}}
{mod}:64: NoSuchElementException""", "")
    if name == "test_register_user" and run == 8:
        return ("failure", "assert 409 == 201\n +  where 409 = <Response [409]>.status_code", "AssertionError",
                f"""    def test_register_user(self, api):
        resp = api.post("/api/v1/users", json={{"email": "qa.bot@shop.test", "password": "password=Secr3t!"}})
>       assert resp.status_code == 201
E       assert 409 == 201
{mod}:18: AssertionError""",
                'POST https://staging.shop.test/api/v1/users\n{"error":"Conflict","detail":"email already exists"}')
    return None


def write_run(folder: Path, run: int, rerun_only=None):
    cases = []
    fails = 0
    for cls, names in SUITE.items():
        for name in names:
            if rerun_only is not None and (cls, name) not in rerun_only:
                continue
            dur = random.uniform(0.15, 0.9) if ".api." in cls else random.uniform(1.0, 3.5)
            if name == "test_search_results":
                dur = 4.8 if run == 8 else random.uniform(1.1, 1.3)
            f = None if rerun_only is not None else failure_for(cls, name, run)
            if f:
                fails += 1
                kind, msg, typ, trace, out = f
                body = (f'<{kind} message="{escape(msg, {chr(34): "&quot;"})}" type="{typ}">{escape(trace)}</{kind}>'
                        + (f"<system-out>{escape(out)}</system-out>" if out else ""))
            else:
                body = ""
            cases.append(f'<testcase classname="{cls}" name="{name}" time="{dur:.3f}">{body}</testcase>')
    xml = (f'<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest" tests="{len(cases)}" '
           f'failures="{fails}" errors="0" skipped="0">' + "".join(cases) + "</testsuite></testsuites>")
    folder.mkdir(parents=True, exist_ok=True)
    name = f"run{run:02d}-rerun.xml" if rerun_only is not None else f"run{run:02d}.xml"
    (folder / name).write_text(xml, encoding="utf-8")


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "demo")
    random.seed(7)
    for run in range(1, 9):
        write_run(out, run)
    # run 8 also has a rerun of the flaky promo test, which passed the second time
    write_run(out, 8, rerun_only={("tests.ui.test_checkout.TestCheckout", "test_apply_promo")})
    print(f"wrote demo runs to {out}/")


if __name__ == "__main__":
    main()
