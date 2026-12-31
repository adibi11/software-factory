"""Container entry point. Fixed Responses API route for a single isolated task."""
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import socket


def upstream_route():
    if token := os.environ.get("FACTORY_CODEX_ACCESS_TOKEN"):
        return "chatgpt.com", "/backend-api/codex/responses", {
            "Authorization": "Bearer " + token,
            "ChatGPT-Account-ID": os.environ["FACTORY_CODEX_ACCOUNT_ID"],
            "originator": "codex_cli_rs",
        }
    return "api.openai.com", "/v1/responses", {"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 16_000_000:
            self.send_error(413)
            return
        host, path, auth_headers = upstream_route()
        upstream = HTTPSConnection(host, timeout=300)
        try:
            headers = {
                **auth_headers,
                "Content-Type": "application/json", "Accept": "text/event-stream",
            }
            if self.headers.get("Content-Encoding"):
                headers["Content-Encoding"] = self.headers["Content-Encoding"]
            upstream.request("POST", path, self.rfile.read(size), headers)
            response = upstream.getresponse()
            self.send_response(response.status)
            self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
        finally:
            upstream.close()


if __name__ == "__main__":
    ThreadingHTTPServer((socket.gethostbyname("inference"), 8080), Handler).serve_forever()
