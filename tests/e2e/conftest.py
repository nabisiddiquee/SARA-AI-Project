"""Isolation for the browser tests.

* Every browser context a test opens is closed when the test ends, pass or fail.
  (Tests close their own contexts on the happy path; a failing assertion used to
  leave its page running - Auto Mic, polling, timers - for the rest of the module.)
* The server's event store (``my_python_project.events``) is one list for the
  whole pytest process, shared by every module's test server, and a page that
  loads replays it. It is cleared before each test so no test sees another's
  events.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_browser_tests(request):
    try:
        from my_python_project import events
    except ImportError:          # pragma: no cover
        events = None
    if events is not None:
        with events._lock:
            events._events.clear()
    yield
    if "browser" not in request.fixturenames:
        return
    browser = request.getfixturevalue("browser")
    leaked = list(browser.contexts)
    for ctx in leaked:
        try:
            ctx.close()
        except Exception:        # noqa: BLE001  (already closed / browser gone)
            pass
    # A passing test must clean up after itself; only failures may leave contexts.
    rep = getattr(request.node, "rep_call", None)
    if leaked and rep is not None and rep.passed:
        pytest.fail(f"{len(leaked)} browser context(s) left open by {request.node.name}", pytrace=False)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call":
        item.rep_call = rep
