"""웹 페이지를 직접 열어 본문을 꺼내고, 인용문이 실제로 있는지 확인한다.

시험용 대역: 환경변수 IDEA_RESEARCHER_WEB 에 {주소: HTML 또는 상태 코드} JSON 파일을 넣으면 인터넷 대신 그것을 쓴다.
"""
import html
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from array import array
from functools import lru_cache
from html.parser import HTMLParser

AGENT = "Mozilla/5.0 (compatible; IdeaResearcher/1.0)"
MAX_BYTES = 4_000_000
MAX_TEXT = 120_000


class CannotOpen(Exception):
    pass


def normalize(url):
    """같은 페이지를 두 번 열지 않도록 주소를 다듬는다. http(s)가 아니면 None."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            return None
        host = parts.hostname.encode("idna").decode() if not parts.hostname.isascii() else parts.hostname
        port = f":{parts.port}" if parts.port else ""
    except (ValueError, UnicodeError):
        return None
    query = "&".join(p for p in parts.query.split("&") if p and not re.match(r"(utm_|fbclid|gclid)", p))
    path = urllib.parse.quote(parts.path.rstrip("/") or "/", safe="/%:@!$&'()*+,;=~-._")
    return urllib.parse.urlunsplit((parts.scheme, host.lower() + port, path,
                                    urllib.parse.quote(query, safe="=&%/:@!$'()*+,;~?-._[]"), ""))


def _public(host, port):
    """이름을 풀어 모두 공개 주소일 때만 돌려준다."""
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise CannotOpen("존재하지 않는 주소")
    if not found or not all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found):
        raise CannotOpen("공개된 인터넷 주소가 아님")
    return [a[4][:2] for a in found]


def _guard(url):
    """검색 결과가 내 컴퓨터나 집 안 네트워크를 가리키게 하지 못한다."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CannotOpen("열 수 없는 주소")
    _public(parts.hostname, parts.port or 443)


def _connect(address, *args):
    """socket.create_connection 대신 쓴다. 검사한 IP로 바로 접속해, 검사 뒤에 DNS 답을 바꿔도 내부망에 닿지 않는다."""
    error = None
    for target in _public(*address):
        try:
            return socket.create_connection(target, *args)
        except OSError as failed:
            error = failed
    raise error


def _pinned(base, req):
    # 프록시를 거치면 이름 풀이와 접속을 프록시가 하므로 여기서 고정할 수 없다.
    if req.has_proxy() or req._tunnel_host:
        return base

    class Pinned(base):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._create_connection = _connect  # HTTPS의 인증서와 SNI 확인은 그대로 원래 이름으로 한다
    return Pinned


class _HTTP(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_pinned(http.client.HTTPConnection, req), req)


class _HTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_pinned(http.client.HTTPSConnection, req), req, context=self._context)


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _guard(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url, accept="text/html,application/xhtml+xml,*/*;q=0.8"):
    fake = os.environ.get("IDEA_RESEARCHER_WEB")
    if fake:
        with open(fake, encoding="utf-8") as f:
            page = json.load(f).get(url)
        if page is None:
            raise CannotOpen("존재하지 않는 페이지 (404)")
        if isinstance(page, int):
            raise CannotOpen(_status(page))
        return page.encode(), "text/html; charset=utf-8", url
    opener = urllib.request.build_opener(_HTTP, _HTTPS, _Redirect, urllib.request.HTTPCookieProcessor())
    req = urllib.request.Request(url, headers={
        "User-Agent": AGENT, "Accept": accept, "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate"})
    for attempt in (1, 2):
        try:
            _guard(url)
            with opener.open(req, timeout=20) as res:
                body = res.read(MAX_BYTES)
                encoding = (res.headers.get("Content-Encoding") or "").lower()
                if encoding == "gzip":
                    body = zlib.decompressobj(31).decompress(body, MAX_BYTES * 4)
                elif encoding == "deflate":
                    body = zlib.decompressobj().decompress(body, MAX_BYTES * 4)
                return body, res.headers.get("Content-Type") or "", res.geturl()
        except CannotOpen as error:
            if attempt == 1 and str(error) == "존재하지 않는 주소":
                time.sleep(0.4)
                continue
            raise
        except urllib.error.HTTPError as error:
            raise CannotOpen(_status(error.code))
        except ssl.SSLError:
            raise CannotOpen("보안 연결 실패")
        except (OSError, http.client.HTTPException, zlib.error, ValueError) as error:
            if attempt == 2:
                slow = isinstance(error, TimeoutError) or "timed out" in str(error)
                raise CannotOpen("응답이 없음" if slow else "연결 실패")
            time.sleep(0.4)


def _status(code):
    return {401: "로그인 필요 (401)", 402: "유료 (402)", 403: "자동 열람을 막음 (403)", 404: "존재하지 않는 페이지 (404)",
            410: "삭제된 페이지 (410)", 429: "접속 제한 (429)"}.get(code, f"열리지 않음 ({code})")


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "iframe", "select"}
    BLOCK = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table",
             "ul", "ol", "dt", "dd", "header", "footer", "blockquote", "pre", "main", "aside", "nav", "button"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.title, self.meta, self.data = [], "", [], []
        self.skip, self.in_title, self.in_data = 0, False, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and (attrs.get("type") or "").lower().split(";")[0].strip() == "application/ld+json":
            self.in_data = True
        elif tag in self.SKIP:
            self.skip += 1
        elif tag == "title" and not self.title and not self.skip:
            self.in_title = True
        elif tag == "meta" and (attrs.get("name") or attrs.get("property")) in ("description", "og:description"):
            if attrs.get("content") and attrs["content"] not in self.meta:
                self.meta.append(attrs["content"])
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th", "span", "a"):
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag == "script" and self.in_data:
            self.in_data = False
        elif tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "title":
            self.in_title = False
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self.in_data:
            self.data.append(data)
        elif self.in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def _decode(body, content_type):
    names = re.findall(r"charset=[\"']?([\w-]+)", content_type)
    names += [m.decode() for m in re.findall(rb"charset=[\"']?([\w-]+)", body[:3000])]
    for name in names + ["utf-8", "cp949"]:
        try:
            return body.decode("cp949" if name.lower() in ("euc-kr", "ks_c_5601-1987") else name)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", "replace")


def _tidy(text):
    lines = (re.sub(r"[^\S\n]+", " ", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def _ld_text(chunks):
    """구조화 데이터 속 설명과 가격. 화면이 스크립트로만 그려지는 페이지에서 도움이 된다."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("description", "articleBody", "price", "priceCurrency", "datePublished", "dateModified", "name") \
                        and isinstance(value, (str, int, float)):
                    found.append(f"{key}: {value}")
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for chunk in chunks:
        try:
            walk(json.loads(chunk))
        except (ValueError, RecursionError):
            continue
    return html.unescape("\n".join(dict.fromkeys(found)))[:5000]


def _github(url):
    """GitHub 저장소는 공개 API로 라이선스와 최근 관리 상태를 정확히 읽는다."""
    match = re.fullmatch(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", url)
    if not match or match[1] in ("topics", "orgs", "sponsors", "features", "marketplace", "collections", "about"):
        return None
    api = f"https://api.github.com/repos/{match[1]}/{match[2]}"

    def get(address):
        try:
            return json.loads(_download(address, "application/vnd.github+json")[0])
        except (CannotOpen, ValueError):
            return None
    repo = get(api)
    if not repo or "full_name" not in repo:
        return None
    release = get(api + "/releases/latest") or {}
    licence = (repo.get("license") or {})
    rows = [f"GitHub 저장소 {repo['full_name']}", repo.get("description") or "",
            f"라이선스: {licence.get('name') or 'GitHub가 확인한 라이선스 없음'}"
            + (f" ({licence['spdx_id']})" if licence.get("spdx_id") not in (None, "NOASSERTION") else ""),
            f"마지막 코드 변경: {(repo.get('pushed_at') or '')[:10]}",
            f"보관 처리(더 이상 관리 안 함): {'예' if repo.get('archived') else '아니오'}",
            f"별: {repo.get('stargazers_count')}, 열린 이슈: {repo.get('open_issues_count')}"]
    if release.get("tag_name"):
        rows.append(f"최신 릴리스: {release['tag_name']} ({(release.get('published_at') or '')[:10]})")
    try:
        body, _, _ = _download(f"https://raw.githubusercontent.com/{match[1]}/{match[2]}/HEAD/README.md")
        parser = _Text()
        parser.feed(_decode(body, ""))
        rows.append("README:\n" + "".join(parser.out))
    except CannotOpen:
        pass
    return {"url": url, "title": repo["full_name"], "text": _tidy("\n".join(rows))[:MAX_TEXT]}


def open_page(url):
    """페이지를 열어 {url, title, text}를 돌려준다. 못 열면 이유를 담은 CannotOpen."""
    repo = _github(url)
    if repo:
        return repo
    url = re.sub(r"^(https?://arxiv\.org)/pdf/([\w.]+?)(?:\.pdf)?$", r"\1/abs/\2", url)
    body, kind, final = _download(url)
    if body[:5] == b"%PDF-":
        return _pdf(body, final)
    if not re.search(r"html|xml|text|json", kind or "text", re.I):
        raise CannotOpen("글이 아닌 파일")
    source = _decode(body, kind)
    if "<" not in source[:2000]:
        return {"url": final, "title": final, "text": _tidy(source)[:MAX_TEXT]}
    parser = _Text()
    parser.feed(source)
    text = _tidy("\n".join(parser.meta + ["".join(parser.out), _ld_text(parser.data)]))
    title = _tidy(parser.title).replace("\n", " ") or final
    if len(text) < 400 and re.search(r"captcha|just a moment|access denied|로봇이 아닙니다|verify you are human", text + title, re.I):
        raise CannotOpen("자동 열람을 막음")
    if len(text) < 120:
        raise CannotOpen("본문을 읽을 수 없음 (로그인이나 스크립트가 필요한 화면)")
    return {"url": final, "title": title[:200], "text": text[:MAX_TEXT]}


def _pdf(body, url):
    if not shutil.which("pdftotext"):
        raise CannotOpen("PDF 문서라 읽지 못함")
    try:
        out = subprocess.run(["pdftotext", "-", "-"], input=body, capture_output=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        out = b""
    text = _tidy(out.decode("utf-8", "replace"))
    if len(text) < 120:
        raise CannotOpen("PDF 문서라 읽지 못함")
    return {"url": url, "title": text.split("\n")[0][:200], "text": text[:MAX_TEXT]}


USEFUL = ["가격", "요금", "무료", "유료", "라이선스", "만원", "억원", "종료", "중단", "투자", "이용자", "허가", "규제",
          "price", "pricing", "free", "license", "$", "₩", "€", "per month", "/mo", "shut down", "discontinued",
          "users", "customers", "funding", "regulation", "released", "updated"]


def focus(text, terms, limit):
    """긴 본문에서 앞부분과, 찾는 말이 많이 나오는 문단만 원래 순서대로 고른다."""
    if len(text) <= limit:
        return text
    lines = [line[i:i + 600] for line in text.split("\n") for i in range(0, len(line), 600)]
    words = {w.lower() for t in terms for w in re.findall(r"[\w$₩]{2,}", t)}
    chosen, size = set(), 0
    for i, line in enumerate(lines):
        if size > limit * 0.3:
            break
        chosen.add(i)
        size += len(line) + 1

    def score(i):
        low = lines[i].lower()
        hits = sum(1 for w in words if w in low) + 1.5 * sum(1 for w in USEFUL if w in low)
        return hits / (1 + len(low) / 400)
    for i in sorted(range(len(lines)), key=lambda i: -score(i)):
        if size >= limit or score(i) <= 0:
            break
        if i not in chosen and size + len(lines[i]) <= limit:
            chosen.add(i)
            size += len(lines[i]) + 1
    out, previous = [], -1
    for i in sorted(chosen):
        if i != previous + 1:
            out.append("…")
        out.append(lines[i])
        previous = i
    return "\n".join(out)


DASHES = str.maketrans(dict.fromkeys("‐‑‒–—−－", "-"))


@lru_cache(maxsize=200)
def _plain(text):
    """비교용으로 글자와 숫자만 남기되, 수의 뜻을 바꾸는 기호는 남긴다. 원래 위치도 함께 돌려준다.

    남기는 것: 숫자 사이의 구분(1.5, 10-20, 1/2), 음수 부호, 앞의 소수점(.5), %, 통화 기호. 세 자리 쉼표는 뺀다."""
    signs = text.translate(DASHES)  # 글자 수가 같아 위치가 그대로다
    chars, where = [], array("I")

    def keep(c, i):
        chars.append(c)
        where.append(i)
    digit = -1  # 마지막으로 남긴 것이 숫자일 때 그 위치
    for i, c in enumerate(signs):
        if c.isalnum():
            if c.isdecimal() and 0 <= digit < i - 1:
                gap = re.sub(r"\s+", " ", signs[digit + 1:i])
                if not (gap == "," and re.match(r"\d{3}(?!\d)", signs[i:i + 4])):
                    for g in gap:
                        keep(g, i)
            for low in c.lower():
                keep(low, i)
            digit = i if c.isdecimal() else -1  # 각주 ³ 같은 윗첨자는 수의 일부로 치지 않는다
            continue
        before = signs[i - 1] if i else " "
        if c in "%％":
            keep("%", i)
        elif unicodedata.category(c) == "Sc":
            keep(c, i)
        elif c == "-" and re.match(r"[$€£¥₩]?\.?\d", signs[i + 1:i + 4]) and not (before.isascii() and before.isalnum()):
            keep("-", i)  # GPT-4처럼 영문·숫자 뒤의 것은 음수 부호가 아니다
        elif c == "." and signs[i + 1:i + 2].isdigit() and not before.isalnum():
            keep(".", i)
        else:
            continue
        digit = -1
    return "".join(chars), where


def _cuts_number(body, start, end):
    """body[start:end]가 수의 중간에서 잘렸는지. 1.5에서 5만, -5에서 5만, 150에서 15만 떼면 뜻이 달라진다."""
    head, before = body[start], body[start - 1] if start else ""
    if head.isdecimal() and before:
        if before.isdecimal() or before in ".,-~/:":
            return True
        if unicodedata.category(before) == "Sc" and body[start - 2:start - 1] == "-":
            return True
    elif before == "-" and (head == "." or unicodedata.category(head) == "Sc"):
        return True
    after = body[end:end + 1]
    if body[end - 1].isdecimal() and after:
        return after.isdecimal() or after == "%" or (after in ".,-~/:" and body[end + 1:end + 2].isdecimal())
    return False


def find_quote(quote, text):
    """인용문이 본문에 이어진 그대로 있으면 시작 위치, 없으면 -1. 띄어쓰기와 문장부호 차이는 무시한다.

    중간을 줄인 인용(...)과 수의 일부만 떼어 낸 인용은 뜻이 달라질 수 있어 받지 않는다."""
    body, where = _plain(text)
    part = _plain(quote)[0]
    if sum(c.isalnum() for c in part) < 4:
        return -1
    at = body.find(part)
    while at >= 0:
        if not _cuts_number(body, at, at + len(part)):
            return where[at]
        at = body.find(part, at + 1)
    return -1


@lru_cache(maxsize=200)
def _letters(text):
    return "".join(low for c in text if c.isalnum() for low in c.lower())


def loose_quote(quote, text):
    """예전의 느슨한 대조. 저장된 보고서가 가리키는 근거 번호를 그대로 두는 데에만 쓰고, 근거 인정에는 쓰지 않는다."""
    body, position = _letters(text), 0
    parts = [p for p in (_letters(p) for p in re.split(r"\.{3}|…|\n", quote)) if p]
    if sum(map(len, parts)) < 4:
        return False
    for part in parts:
        at = body.find(part, position)
        if at < 0:
            return False
        position = at + len(part)
    return True


def around(quote, text, width=450):
    at = find_quote(quote, text)
    return "" if at < 0 else text[max(0, at - width):at + len(quote) + width]
