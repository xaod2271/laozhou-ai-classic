"""Serve the classic avatar and its offline lip-sync preview on loopback."""
import argparse
import mimetypes
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
ASSETS = {
    "/": "frontend/classic-preview.html",
    "/device-mouth.js": "frontend/js/device-mouth.js",
    "/zhou/poster.jpg": "assets/avatar/poster.jpg",
    "/zhou/idle.mp4": "device/avatar/idle.mp4",
    "/device/avatar/mouth.png": "device/avatar/mouth.png",
    "/device/avatar/track.json": "device/avatar/track.json",
}


def byte_range(header, size):
    """Resolve a single HTTP byte range, including suffix and open-ended requests."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not match or size == 0:
        raise ValueError("Invalid byte range")
    start, end = match.groups()
    if start:
        first = int(start)
        last = min(int(end), size - 1) if end else size - 1
        if first > last:
            raise ValueError("Range outside file")
        return first, last
    if not end or int(end) == 0:
        raise ValueError("Empty range")
    return max(0, size - int(end)), size - 1


class PreviewHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.serve_asset(body=True)

    def do_HEAD(self):
        self.serve_asset(body=False)

    def serve_asset(self, *, body):
        relative = ASSETS.get(urlsplit(self.path).path)
        if relative is None:
            self.send_error(404)
            return
        path = ROOT / relative
        try:
            stream = path.open("rb")
        except OSError:
            self.send_error(404)
            return
        with stream:
            size = stream.seek(0, 2)
            header = self.headers.get("Range")
            if header is None:
                first, last = 0, size - 1
            else:
                try:
                    first, last = byte_range(header, size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(206 if header is not None else 200)
            if header is not None:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", mimetypes.guess_type(relative)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if not body:
                return
            stream.seek(first)
            remaining = last - first + 1
            try:
                while remaining:
                    chunk = stream.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass  # Browsers cancel old range requests when seeking.


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=18770)
    with ThreadingHTTPServer(("127.0.0.1", cli.parse_args().port), PreviewHandler) as server:
        print(f"在浏览器打开 http://127.0.0.1:{server.server_port}/  ·  Ctrl+C 退出", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
