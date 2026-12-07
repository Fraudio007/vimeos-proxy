#!/usr/bin/env python3
import os
import queue
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from playwright.sync_api import sync_playwright

PORT = int(os.environ.get("PORT", "8095"))
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://vimeos-proxy.onrender.com").rstrip("/")
M3U8_CACHE = {}
PW_QUEUE = queue.Queue()
URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def guess_mime(target_url: str, body: bytes) -> str:
    if body.lstrip().startswith(b"#EXTM3U"):
        return "application/vnd.apple.mpegurl"
    path = urllib.parse.urlparse(target_url).path.lower()
    if path.endswith(".m3u8"):
        return "application/vnd.apple.mpegurl"
    if path.endswith(".ts"):
        return "video/mp2t"
    if path.endswith(".m4s"):
        return "video/iso.segment"
    if path.endswith(".mp4"):
        return "video/mp4"
    if path.endswith(".m4a"):
        return "audio/mp4"
    if path.endswith(".aac"):
        return "audio/aac"
    if path.endswith(".vtt"):
        return "text/vtt; charset=utf-8"
    if path.endswith(".key"):
        return "application/octet-stream"
    return "application/octet-stream"


def rewrite_m3u8(text: str, base_url: str, public_base: str) -> bytes:
    playlist_proxy = f"{public_base}/hls/playlist.m3u8?url="
    seg_proxy = f"{public_base}/hls/seg?url="

    def make_proxy_url(raw_uri: str, force_playlist: bool = False) -> str:
        abs_u = urllib.parse.urljoin(base_url, raw_uri)
        path = urllib.parse.urlparse(abs_u).path.lower()
        prefix = playlist_proxy if (force_playlist or path.endswith(".m3u8")) else seg_proxy
        return prefix + urllib.parse.quote(abs_u, safe="")

    lines = []
    expect_variant_playlist = False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            lines.append(line)
            continue
        if s.startswith("#"):
            if s.startswith("#EXT-X-STREAM-INF:"):
                expect_variant_playlist = True
            if 'URI="' in s:
                force_pl = s.startswith("#EXT-X-MEDIA:") or s.startswith("#EXT-X-I-FRAME-STREAM-INF:")
                line = URI_ATTR_RE.sub(
                    lambda m: f'URI="{make_proxy_url(m.group(1), force_pl)}"',
                    line,
                )
            lines.append(line)
        else:
            lines.append(make_proxy_url(s, force_playlist=expect_variant_playlist))
            expect_variant_playlist = False
    return "\n".join(lines).encode("utf-8")


def pw_worker():
    pw = sync_playwright().start()
    browser = pw.chromium.launch(headless=False, args=["--disable-blink-features=AutomationControlled"])
    ctx = browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        extra_http_headers={"Referer": "https://lamovie.org/"},
    )
    while True:
        kind, target, res_q = PW_QUEUE.get()
        try:
            if kind == "resolve":
                page = ctx.new_page()
                found = {"url": None, "is_master": False}

                def on_response(resp):
                    try:
                        u = resp.url
                        if ".m3u8" not in u or resp.status != 200:
                            return
                        body = resp.body()
                        if not body or not body.lstrip().startswith(b"#EXTM3U"):
                            return
                        is_master = b"#EXT-X-STREAM-INF" in body
                        M3U8_CACHE[u] = body
                        if found["url"] is None or (is_master and not found["is_master"]):
                            found["url"] = u
                            found["is_master"] = is_master
                    except Exception:
                        pass

                page.on("response", on_response)
                try:
                    page.goto(target, wait_until="domcontentloaded", timeout=20000)
                    for step_i in range(25):
                        if found["url"] and b"#EXTINF" in M3U8_CACHE.get(found["url"], b""):
                            break
                        if step_i == 6:
                            try:
                                page.mouse.click(640, 360)
                            except Exception:
                                pass
                        page.wait_for_timeout(400)
                    html = page.content()
                    title_s = page.title()
                finally:
                    page.close()

                print(f"[pw-resolve] title={title_s!r} found={found['url']}", flush=True)
                if found["url"]:
                    u = found["url"]
                    res_q.put((True, f'<html><script>var file="{u}";</script></html>'.encode("utf-8")))
                else:
                    res_q.put((True, html.encode("utf-8", errors="ignore")))
            elif kind == "fetch":
                if target in M3U8_CACHE:
                    res_q.put((True, M3U8_CACHE[target]))
                else:
                    r = ctx.request.get(target, headers={"Referer": "https://vimeos.net/"}, timeout=20000)
                    if r.status == 200:
                        res_q.put((True, r.body()))
                    else:
                        r2 = ctx.request.get(target, timeout=20000)
                        res_q.put((r2.status == 200, r2.body() if r2.status == 200 else b""))
        except Exception as e:
            res_q.put((False, str(e).encode("utf-8", errors="ignore")))


def pw_call(kind: str, target: str):
    q = queue.Queue()
    PW_QUEUE.put((kind, target, q))
    return q.get(timeout=30)


class ProxyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            return

        if parsed.path.startswith("/hls"):
            qs = urllib.parse.parse_qs(parsed.query)
            target = qs.get("url", [""])[0]
            if not target.startswith("http"):
                self.send_response(400)
                self.end_headers()
                return
            try:
                ok, body = pw_call("fetch", target)
                if not ok or not body:
                    self.send_response(502)
                    self.end_headers()
                    return
                if body.lstrip().startswith(b"#EXTM3U"):
                    text = body.decode("utf-8", errors="ignore")
                    out = rewrite_m3u8(text, target, PUBLIC_BASE_URL)
                    print(f"[proxy-hls] OK bytes={len(out)}", flush=True)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                else:
                    mime = guess_mime(target, body)
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            except Exception as e:
                self.send_response(502)
                self.end_headers()
                self.wfile.write(str(e).encode("utf-8", errors="ignore"))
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
            ok, body = pw_call("resolve", target)
            self.send_response(200 if (ok and body) else 502)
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
    threading.Thread(target=pw_worker, daemon=True).start()
    print(f"Vimeos Proxy (Playwright) escuchando en 0.0.0.0:{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), ProxyHandler).serve_forever()
