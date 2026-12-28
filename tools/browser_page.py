"""Render public HTML offline. Only the worker's bounded HTTP client opens connections."""

from time import monotonic
from urllib.parse import urljoin

import urllib3
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

from tools.web_page import MAX_BYTES, MAX_CHARS, ResourceTooLarge, download, html_markdown, page_type, public_target

RESOURCE_TYPES = {"script", "stylesheet", "xhr", "fetch"}
RESPONSE_HEADERS = {
    "content-type",
    "content-security-policy",
    "access-control-allow-origin",
    "cross-origin-resource-policy",
    "x-content-type-options",
}


class PageResources:
    def __init__(self, domains, request_limit, byte_limit, timeout, progress):
        self.domains = set(domains)
        self.request_limit = request_limit
        self.byte_limit = byte_limit
        self.deadline = monotonic() + timeout
        self.progress = progress
        self.requests = self.size = self.blocked = self.failed = 0
        self.limit_error = None
        self.document = None

    def remaining(self):
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError("网页渲染超时")
        return seconds

    def authorize(self, kind, *, resource):
        self.progress(kind, resource=resource)
        self.requests += 1

    def get(self, url, resource):
        for _ in range(4):
            target = public_target(url)
            if target.hostname not in self.domains:
                raise PermissionError("页面或数据请求超出本分工允许的域名")
            if self.requests >= self.request_limit or self.size >= self.byte_limit:
                raise ResourceTooLarge("浏览器请求次数或流量额度已用完")
            limit = min(MAX_BYTES, self.byte_limit - self.size)
            status, headers, raw = download(target, self.remaining(), self.authorize, resource=resource, limit=limit)
            self.size += len(raw)
            if status < 300:
                return url, dict(
                    status=status,
                    body=raw,
                    headers={k.lower(): v for k, v in headers.items() if k.lower() in RESPONSE_HEADERS},
                )
            url = urljoin(url, headers["Location"])
        raise ValueError("网页重定向超过 3 次")

    def intercept(self, route):
        request = route.request
        kind = request.resource_type
        # 首次导航只交付已校验的主文档，后续导航及子框架均不放行。
        if kind == "document" and self.document is not None:
            document, self.document = self.document, None
            route.fulfill(**document)
            return
        if self.limit_error or request.method != "GET" or kind not in RESOURCE_TYPES:
            self.blocked += 1
            route.abort()
            return
        try:
            _, response = self.get(request.url, kind)
        except ResourceTooLarge as exc:
            self.limit_error = exc
            route.abort()
        except PermissionError:
            self.blocked += 1
            route.abort()
        except (OSError, ValueError, RuntimeError, urllib3.exceptions.HTTPError):
            self.failed += 1
            route.abort()
        else:
            route.fulfill(**response)


# 观察实际可见正文，页面持续联网时也能结束。只把正文稳定的时间计入等待窗口。
VISIBLE_BODY = r"""
() => {
    const root = document.querySelector('main,[role="main"]') || document.body;
    if (!root) return '';
    const text = root.innerText.trim();
    if (/^(loading|please wait|加载中|正在加载|请稍候)[\s.。…]*$/i.test(text)) return '';
    return text.slice(0, 200000);
}
"""


def wait_for_body(page, resources):
    previous, stable_since = None, monotonic()
    while True:
        resources.remaining()
        if resources.limit_error:
            raise resources.limit_error
        text = page.evaluate(VISIBLE_BODY)
        if text != previous:
            previous, stable_since = text, monotonic()
        elif text and monotonic() - stable_since >= 0.65:
            return text
        page.wait_for_timeout(120)


def snapshot(page, resources, scroll_limit):
    text = wait_for_body(page, resources)
    scrolls = 0
    for _ in range(scroll_limit):
        scrolled = page.evaluate("""() => {
            const root = document.scrollingElement;
            if (root.scrollHeight <= root.clientHeight + root.scrollTop + 1) return false;
            root.scrollTop = root.scrollHeight;
            return true;
        }""")
        if not scrolled:
            break
        scrolls += 1
        current = wait_for_body(page, resources)
        if current == text:
            break
        text = current
    markup = page.evaluate("""() => {
        const clone = document.documentElement.cloneNode(true);
        const original = document.querySelectorAll('body *');
        const nodes = clone.querySelectorAll('body *');
        for (let i = 0; i < original.length; i++) {
            const style = getComputedStyle(original[i]);
            if (style.display === 'none' || style.visibility === 'hidden') nodes[i].remove();
        }
        return clone.outerHTML;
    }""")
    if resources.limit_error:
        raise resources.limit_error
    return markup, scrolls


def render_page(url, domains, request_limit, byte_limit, scroll_limit, timeout, progress):
    resources = PageResources(domains, request_limit, byte_limit, timeout, progress)
    final_url, resources.document = resources.get(url, "document")
    mime, _ = page_type(resources.document["headers"])
    if mime not in {"text/html", "application/xhtml+xml"}:
        raise ValueError("浏览器渲染仅支持 HTML")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            chromium_sandbox=True,
            timeout=resources.remaining() * 1000,
            args=["--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        )
        try:
            context = browser.new_context(offline=True, service_workers="block", accept_downloads=False)
            context.route("**/*", resources.intercept)
            context.route_web_socket("**/*", lambda websocket: websocket.close())
            page = context.new_page()
            page.goto(final_url, wait_until="domcontentloaded", timeout=resources.remaining() * 1000)
            markup, scrolls = snapshot(page, resources, scroll_limit)
        except PlaywrightTimeout as exc:
            raise TimeoutError("等待网页渲染超时") from exc
        finally:
            browser.close()
    title, text = html_markdown(markup.encode("utf-8"), "utf-8", final_url)
    return dict(
        url=final_url,
        title=title,
        content=text[:MAX_CHARS],
        truncated=len(text) > MAX_CHARS,
        mode="browser",
        render=dict(
            requests=resources.requests,
            bytes=resources.size,
            scrolls=scrolls,
            blocked=resources.blocked,
            failed=resources.failed,
            scope="当前渲染的正文，未保证覆盖整站或全部滚动内容",
        ),
    )
