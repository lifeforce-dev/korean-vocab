"""Shared browser response controls for real HTTP race tests."""

import asyncio

from playwright.async_api import Page, Route

__all__ = ["LATE_CANCELLED_RESPONSES", "hold_reader_responses"]

LATE_CANCELLED_RESPONSES = """
window.readerLoads = [];
const open = XMLHttpRequest.prototype.open;
const abort = XMLHttpRequest.prototype.abort;
const cancelled = new WeakSet();
XMLHttpRequest.prototype.open = function(method, url, ...args) {
  this.addEventListener('loadend', () => window.readerLoads.push(url));
  return open.call(this, method, url, ...args);
};
// Notify cancellation while allowing the real HTTP reply to arrive afterward.
XMLHttpRequest.prototype.abort = function() {
  if (this.readyState > 0 && this.readyState < 4) {
    if (!cancelled.has(this)) {
      cancelled.add(this);
      this.onabort?.(new ProgressEvent('abort'));
    }
  } else abort.call(this);
};
"""


async def hold_reader_responses(
    page: Page, base_url: str
) -> asyncio.Queue[asyncio.Event]:
    """Hold real HX responses until each queued event is set."""
    arrived: asyncio.Queue[asyncio.Event] = asyncio.Queue()

    async def hold_response(route: Route) -> None:
        if route.request.headers.get("hx-request") != "true":
            await route.continue_()
            return
        response = await route.fetch()
        release = asyncio.Event()
        await arrived.put(release)
        await asyncio.wait_for(release.wait(), timeout=10)
        await route.fulfill(response=response)

    await page.route(f"{base_url}/**", hold_response)
    return arrived
