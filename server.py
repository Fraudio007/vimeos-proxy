#!/usr/bin/env python3
import os
import re
import subprocess
import tempfile
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8095"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"


def fetch_with_playback_post(target: str) -> bytes:
    with tempfile.NamedTemporaryFile() as ck:
        res = subprocess.run(
            ["curl", "-sL", "--max-time", "15", "-c", ck.name, "-b", ck.name, "-A", UA, target],
            capture_output=True,
            timeout=18,
        )
        body = res.stdout
        text = body.decode("utf-8", errors="ignore")
        if 'id="playback"' in text and 'method="post"' in text:
            fields = re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', text)
            if fields:
                action_m = re.search(r'<form[^>]*action="([^"]+)"', text)
                post_url = urllib.parse.urljoin(target, action_m.group(1)) if action_m else target
                post_data = urllib.parse.urlencode(fields)
                res2 = subprocess.run(
                    [
                        "curl", "-sL", "--max-time", "15",
                        "-c", ck.name, "-b", ck.name,
                        "-A", UA, "-e", target,
                        "-d", post_data, post_url,
                    ],
                    capture_output=True,
                    timeout=18,
                )
                if res2.stdout:
                    body = res2.stdout
        return body


class ProxyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            return

        if parsed.path != "/fetch":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not Found")
            return

        qs = urllib.parse.parse_qs(parsed.query)
        target = qs.get("url", [""])[0]
        if not target.startswith("http"):
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Missing or invalid url")
            return

        try:
            body = fetch_with_playback_post(target)
            self.send_response(200 if body else 502)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            msg = str(e).encode("utf-8", errors="ignore")
            self.send_response(502)
            self.end_headers()
            self.wfile.write(msg)

    def log_message(self, fmt, *args):
        print(f"[proxy] {self.address_string()} - {fmt % args}", flush=True)


if __name__ == "__main__":
    print(f"Vimeos Proxy escuchando en 0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), ProxyHandler).serve_forever()
