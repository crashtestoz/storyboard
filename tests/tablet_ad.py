"""Run with Python Playwright and WebKit installed. All requests stay in the test."""
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def serve(route):
    path = urlsplit(route.request.url).path
    if path.startswith("/api/"):
        # Exercise the real UI without opening a project or contacting an AD.
        return route.fulfill(json={"backend": {"label": "h3.c", "healthy": True}}
                             if path == "/api/info" else {"boards": []})
    file = ROOT / (path.lstrip("/") or "index.html")
    if file.is_file() and ROOT in file.resolve().parents:
        return route.fulfill(path=file)
    route.abort()


def viewport(page, height, top):
    # Docked keyboard movement leaves the layout viewport unchanged on iPadOS.
    page.evaluate("""([height, top]) => {
      for (const [key, value] of Object.entries({height, offsetTop: top})) {
        Object.defineProperty(visualViewport, key, {configurable: true, value});
        visualViewport.dispatchEvent(new Event(key === 'height' ? 'resize' : 'scroll'));
      }
    }""", [height, top])


def reachable(page, selector):
    assert page.eval_on_selector(selector, """el => {
      const r = el.getBoundingClientRect(), v = visualViewport;
      return r.left >= 0 && r.right <= v.width && r.top >= v.offsetTop &&
        r.bottom <= v.offsetTop + v.height && r.height >= 44 &&
        document.elementFromPoint(r.x + r.width/2, r.y + r.height/2) === el;
    }"""), selector


def check(browser):
    page = browser.new_page(is_mobile=True, has_touch=True, viewport={"width": 820, "height": 1180})
    page.route("**/*", serve)
    page.set_default_timeout(2500)
    page.goto("http://storyboard.test/")
    page.evaluate("""() => {
      document.querySelector('.strip-wrap').style.height = '267px';
      document.querySelector('#bladeModel').textContent = 'Model'.repeat(100);
      document.querySelector('#bladeContext').textContent = 'Title'.repeat(100);
      window.sent = 0;
      document.querySelector('#bladeComposer').addEventListener('submit', e => {
        e.preventDefault(); e.stopImmediatePropagation(); window.sent++;
      }, true);
    }""")
    page.tap("#bladeHandle")
    page.wait_for_timeout(300)
    assert not page.locator("#bladeInput").evaluate("el => el === document.activeElement")
    page.evaluate("""() => {
      document.querySelector('#bladeMessages').innerHTML =
        '<div class="chat-message">' + 'Message '.repeat(1000) + '</div>';
    }""")
    sizes = [(820, 1180, 740), (1180, 820, 350), (1024, 768, 280),
             (768, 1024, 560), (1366, 1024, 520), (1024, 1366, 800)]
    for width, height, keyboard_height in sizes:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(100)
        assert page.evaluate("document.querySelector('.header').offsetWidth <= innerWidth")
        page.tap("#bladeInput")
        page.fill("#bladeInput", "Review this shot")
        viewport(page, keyboard_height, 95)
        page.evaluate("document.querySelector('#adNotesPanel').open = true")
        reachable(page, "#bladeSend")
        page.tap("#bladeSend")
        page.evaluate("""() => {
          document.querySelector('#bladeSend').disabled = true;
          document.querySelector('#bladeStop').hidden = false;
        }""")
        reachable(page, "#bladeStop")
        page.evaluate("""() => {
          document.querySelector('#bladeSend').disabled = false;
          document.querySelector('#bladeStop').hidden = true;
          document.querySelector('#adNotesPanel').open = false;
        }""")
        page.evaluate("""() => {
          delete visualViewport.height;
          delete visualViewport.offsetTop;
          visualViewport.dispatchEvent(new Event("resize"));
        }""")
        reachable(page, "#bladeSend")
    assert page.evaluate("window.sent") == len(sizes)
    page.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        with pw.webkit.launch() as browser:
            check(browser)
    print("Tablet AD layout passed")
