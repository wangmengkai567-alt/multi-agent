"""Fetch one approved public page in the contained worker."""

import ipaddress
import re
import socket
from email.message import Message
from urllib.parse import urljoin, urlsplit, urlunsplit

import certifi
import urllib3
from lxml import html

MAX_BYTES = 4 * 1024 * 1024
MAX_CHARS = 200_000


class ResourceTooLarge(ValueError):
    """Stop the page operation when a response exceeds its byte allowance."""


def public_target(url):
    target = urlsplit(url)
    host = target.hostname or ""
    if (
        target.scheme not in ("https", "http")
        or target.username is not None
        or target.password is not None
        or target.port not in (None, 80, 443)
        or "\\" in target.netloc
    ):
        raise ValueError("只允许读取公开 HTTP(S) 网页")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if "." in host and not host.rstrip(".").endswith((".local", ".localhost", ".internal")):
            return target
    raise ValueError("只允许读取公开域名")


def public_address(host, port):
    # 使用本次校验过的地址建立连接，TLS 仍校验原域名。
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for _, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast:
            raise PermissionError("网页域名解析到非公网地址")
    return addresses[0][4][0]


def download(target, timeout, progress, *, resource, limit):
    host = target.hostname.encode("idna").decode("ascii")
    https = target.scheme == "https"
    port = target.port or (443 if https else 80)
    ip = public_address(host, port)
    authority = f"{host}:{port}" if target.port else host
    accept = "text/html, application/xhtml+xml, text/plain, text/markdown" if resource == "document" else "*/*"
    headers = {"Host": authority, "Accept": accept, "Accept-Encoding": "identity"}
    path = urlunsplit(("", "", target.path or "/", target.query, ""))
    pool = (
        urllib3.HTTPSConnectionPool(ip, port, server_hostname=host, assert_hostname=host, ca_certs=certifi.where())
        if https
        else urllib3.HTTPConnectionPool(ip, port)
    )
    with pool:
        progress("transport", resource=resource)
        with pool.urlopen(
            "GET", path, headers=headers, timeout=timeout, retries=False, redirect=False, preload_content=False
        ) as response:
            if response.status in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                return response.status, response.headers, b""
            if not 200 <= response.status < 300:
                error = RuntimeError(f"网页读取失败 HTTP {response.status}")
                error.status_code, error.headers = response.status, response.headers
                raise error
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ResourceTooLarge(f"网页资源超过剩余读取上限 {limit} 字节")
            return response.status, response.headers, raw


def page_type(headers):
    metadata = Message()
    metadata["content-type"] = headers.get("content-type", "")
    mime = metadata.get_content_type()
    if mime not in {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"}:
        raise ValueError(f"网页读取不支持 {mime}")
    return mime, metadata.get_content_charset() or "utf-8"


def html_markdown(raw, encoding, url):
    parser = html.HTMLParser(encoding=encoding, no_network=True, remove_comments=True)
    root = html.document_fromstring(raw, parser=parser)
    title = root.findtext(".//title") or ""
    for node in root.xpath(
        "//head|//script|//style|//template|//noscript|//svg|//iframe|//nav|//form|//*[@hidden or @aria-hidden='true']"
    ):
        node.drop_tree()
    output = []

    def append(text):
        if text:
            output.append(re.sub(r"\s+", " ", text))

    def render(node):
        tag = node.tag
        if tag == "pre":
            output.extend(("\n```\n", node.text_content(), "\n```\n"))
            return
        block = tag in {"p", "div", "section", "article", "li", "br", "tr", "blockquote", "main", "dt", "dd"}
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            output.append("\n" + "#" * int(tag[1]) + " ")
            block = True
        elif block:
            output.append("\n")
        if tag == "li":
            output.append("- ")
        if tag in {"td", "th"}:
            output.append("| ")
        href = node.get("href") if tag == "a" else None
        link = urljoin(url, href) if href and not href.startswith("#") else ""
        if not link.startswith(("https://", "http://")):
            link = ""
        if link:
            output.append("[")
        append(node.text)
        for child in node:
            render(child)
            append(child.tail)
        if link:
            output.append(f"]({link})")
        if tag in {"td", "th"}:
            output.append(" ")
        if block:
            output.append("\n")

    main = root.xpath("//main|//*[@role='main']")
    content = main[0] if len(main) == 1 else root
    # 动态列表未加载时，导航和页脚可能是唯一非空内容。
    visible = " ".join(content.xpath(".//text()[not(ancestor::a or ancestor::header or ancestor::footer)]")).strip()
    if re.fullmatch(r"(?:loading|please wait|加载中|正在加载|请稍候|please enable javascript)[\s.。…]*", visible, re.I):
        return title.strip(), ""
    render(content)
    return title.strip(), re.sub(r"\n(?:[ \t]*\n)+", "\n\n", "".join(output)).strip()


def fetch_page(url, timeout, progress):
    try:
        status, headers, raw = download(urlsplit(url), timeout, progress, resource="document", limit=MAX_BYTES)
        if status >= 300:
            raise ValueError(f"HTTP {status}，静态读取不跟随重定向")
        mime, encoding = page_type(headers)
    except urllib3.exceptions.TimeoutError as exc:
        raise TimeoutError("网页请求超时") from exc
    if mime in {"text/html", "application/xhtml+xml"}:
        title, text = html_markdown(raw, encoding, url)
    else:
        title, text = "", raw.decode(encoding)
    return dict(url=url, title=title, content=text[:MAX_CHARS], truncated=len(text) > MAX_CHARS, mode="http")
