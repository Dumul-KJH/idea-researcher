"""페이지를 여는 길의 방어 시험. 실제 네트워크에 나가지 않는다."""
import http.client
import http.server
import os
import socket
import sys
import threading
import unittest
import urllib.request
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from idea_researcher import pipeline, store, web

def answers(*ips):
    """DNS가 부를 때마다 다음 주소를 답한다. 마지막 주소는 계속 답한다."""
    left = list(ips)

    def fake(host, port, *args, **kwargs):
        ip = left.pop(0) if len(left) > 1 else left[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
    return mock.patch("socket.getaddrinfo", fake)


class Page(http.server.BaseHTTPRequestHandler):
    body = b"<title>t</title><p>ok</p>"

    def do_GET(self):
        self.send_response(200)
        if self.path == "/big":
            body = zlib.compress(b"a" * (web.MAX_BYTES * 8))
            self.send_header("Content-Encoding", "deflate")
        else:
            body = self.body
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Fetch(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.dialled = []
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in list(os.environ):
            if name == "IDEA_RESEARCHER_WEB" or name.lower().endswith("_proxy"):
                del os.environ[name]

    def dial(self, address, *args):
        """공개 주소로 건 접속을 시험용 서버로 돌리고, 어디로 걸었는지 적는다."""
        self.dialled.append(address[0])
        sock = socket.socket()  # create_connection은 가짜 DNS를 다시 타므로 직접 건다
        sock.settimeout(5)
        sock.connect(("127.0.0.1", self.server.server_port))
        return sock

    def test_connects_to_the_address_that_was_checked(self):
        with answers("93.184.215.14"), mock.patch("socket.create_connection", self.dial):
            body, _, _ = web._download("http://pinned.example/")
        self.assertEqual(body, Page.body)
        self.assertEqual(self.dialled, ["93.184.215.14"], "이름이 아니라 검사한 IP로 접속한다")

    def test_rebinding_after_the_check_is_refused(self):
        for scheme in ("http", "https"):
            with answers("93.184.215.14", "127.0.0.1"), mock.patch("socket.create_connection", self.dial):
                with self.assertRaisesRegex(web.CannotOpen, "공개된 인터넷 주소가 아님"):
                    web._download(f"{scheme}://rebind.example/")
        self.assertEqual(self.dialled, [])

    def test_private_addresses_are_refused(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1"):
            with answers(ip), mock.patch("socket.create_connection", self.dial):
                with self.assertRaises(web.CannotOpen):
                    web._download("http://inside.example/")
        self.assertEqual(self.dialled, [])

    def test_proxy_connection_is_not_pinned(self):
        for scheme, base in (("http", http.client.HTTPConnection), ("https", http.client.HTTPSConnection)):
            req = urllib.request.Request(f"{scheme}://site.example/")
            req.set_proxy("127.0.0.1:3128", scheme)
            self.assertIs(web._pinned(base, req), base, "내 컴퓨터의 프록시로 가는 접속까지 막지 않는다")

    def test_deflate_is_capped(self):
        with answers("93.184.215.14"), mock.patch("socket.create_connection", self.dial):
            body, _, _ = web._download("http://big.example/big")
        self.assertEqual(len(body), web.MAX_BYTES * 4)


class Quote(unittest.TestCase):
    def check(self, found, rows):
        for quote, page in rows:
            with self.subTest(quote=quote, page=page):
                self.assertEqual(web.find_quote(quote, page) >= 0, found)

    def test_changed_numbers_are_refused(self):
        self.check(False, [
            ("plans start at 15 dollars", "Our plans start at 1.5 dollars."),
            ("plans start at 1.5 dollars", "Our plans start at 15 dollars."),
            ("growth was 5 percent", "growth was -5 percent"),
            ("growth was 5 percent", "growth was −5 percent"),
            ("growth was -5 percent", "growth was 5 percent"),
            ("5 percent of users", "1.5 percent of users"),
            ("5 percent of users", "15 percent of users"),
            ("the rate is .5 units", "the rate is 5 units"),
            ("$15 per month", "a change of -$15 per month"),
            ("pricing starts at 15", "pricing starts at 150 dollars"),
            ("pricing starts at 15", "pricing starts at 15.5 dollars"),
            ("adoption reached 40", "adoption reached 40% last year"),
            ("adoption reached 40%", "adoption reached 40 teams"),
            ("team of 10", "a team of 10-20 people"),
            ("20 people joined", "a team of 10-20 people joined"),
            ("shipped 3 4 units", "shipped 3.4 units"),
            ("월 9,900원부터", "월 99,900원부터"),
            ("costs 15 dollars", "costs €15 dollars"),
        ])

    def test_omissions_are_refused(self):
        page = "The core is free. The hosted edition requires a paid licence for commercial use."
        self.check(False, [("is free ... for commercial use", page), ("is free … for commercial use", page),
                           ("The core is free.\nfor commercial use", page)])

    def test_faithful_quotes_still_match(self):
        self.check(True, [
            ("plans start at 1.5 dollars", "Our plans start at 1.5 dollars."),
            ("growth was -5 percent", "Last year growth was −5 percent."),
            ("9900원부터 시작합니다", "월 9,900원부터 시작합니다"),
            ("over 1,200,000 users", "over 1200000 users"),
            ("supports GPT 4 and COVID 19 data", "supports GPT-4 and COVID-19 data"),
            ("version 2 0 1 is out", "version 2 0 1 is out"),
            ("a team of 10–20 people", "a team of 10-20 people"),
            ("in 2026, 300 users signed up", "in 2026, 300 users signed up"),
            ("receive up to $50.", "receive up to $50.³ The program"),
            ("plans start at 15", "plans start at 15. 20 teams joined"),
            ("released under the MIT License...", "Released under the MIT License, see LICENSE."),
            ("is free. The hosted", "The core is free. The hosted edition"),
        ])

    def test_later_occurrence_is_found(self):
        page = "Old price 1.5 dollars. New price 5 dollars today."
        self.assertEqual(web.find_quote("5 dollars", page), page.index("5 dollars today"))

    def test_rejected_quote_keeps_later_fact_numbers(self):
        page = "It costs 1.5 dollars. It runs on your own server."
        point = lambda quote: {"page": "P1", "quote": quote, "text": quote, "topic": "price"}
        state = {"id": "x", "pages": {"P1": {"ok": True, "url": "https://a.example/", "title": "a"}},
                 "steps": {"extract:1": {"items": [], "facts": [point("costs 15 dollars"), point("runs on your own server")]}}}
        with mock.patch.object(store, "load_page", return_value={"text": page}):
            facts = pipeline.findings(state)["facts"]
        self.assertEqual([f["id"] for f in facts], ["F2"], "저장된 보고서의 F2는 계속 같은 근거를 가리킨다")


if __name__ == "__main__":
    unittest.main()
