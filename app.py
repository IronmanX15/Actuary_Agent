import argparse
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
MAX_REQUEST_BYTES = 500_000
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/rules.md": ("rules.md", "text/markdown; charset=utf-8"),
}
PROVIDERS = {
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"),
    "openai": ("OpenAI", "https://api.openai.com/v1/chat/completions"),
    "claude": ("Claude", "https://api.anthropic.com/v1/messages"),
}
logger = logging.getLogger(__name__)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def provider_error(exc, name, key):
    detail = ""
    try:
        body = json.loads(exc.read(20_000))
        error = body.get("error", body) if isinstance(body, dict) else {}
        message = error.get("message") if isinstance(error, dict) else error
        if isinstance(message, str):
            detail = " " + message.replace(key, "[key]")[:300]
    except (ValueError, UnicodeError, OSError, AttributeError):
        pass
    return RuntimeError(f"{name} returned HTTP {exc.code}.{detail} Check your model name, API key and account limits.")


def ask_model(data):
    if not isinstance(data, dict):
        raise ValueError("The request must be a JSON object.")
    provider = data.get("provider")
    model = data.get("model")
    rules = data.get("rules")
    messages = data.get("messages")
    if provider not in PROVIDERS:
        raise ValueError("Choose Gemini, OpenAI or Claude.")
    if not isinstance(model, str) or not model.strip() or len(model) > 200:
        raise ValueError("Enter a valid model name.")
    if not isinstance(rules, str) or not rules.strip() or len(rules) > 100_000:
        raise ValueError("Instructions are required and must be under 100,000 characters.")
    if not isinstance(messages, list) or not messages or len(messages) > 100:
        raise ValueError("Conversation must contain between 1 and 100 messages.")
    clean_messages = []
    for message in messages:
        if (
            not isinstance(message, dict)
            or message.get("role") not in ("user", "assistant")
            or not isinstance(message.get("content"), str)
            or not message["content"].strip()
            or len(message["content"]) > 50_000
        ):
            raise ValueError("Conversation contains an invalid message.")
        clean_messages.append({"role": message["role"], "content": message["content"]})
    if clean_messages[-1]["role"] != "user":
        raise ValueError("The last message must be from the user.")

    name, url = PROVIDERS[provider]
    key = data.get("apiKey")
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"Enter your {name} API key.")
    key = key.strip()
    if not key.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in key):
        raise ValueError(f"The {name} API key is invalid.")

    headers = {"Content-Type": "application/json"}
    if provider == "claude":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        body = {"model": model.strip(), "max_tokens": 8192, "system": rules, "messages": clean_messages}
    else:
        headers["Authorization"] = "Bearer " + key
        body = {"model": model.strip(), "messages": [{"role": "system", "content": rules}, *clean_messages]}

    request = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
    try:
        with build_opener(NoRedirect).open(request, timeout=180) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise provider_error(exc, name, key) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Could not reach {name}. Check your internet connection and network access.") from exc
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError(f"{name} returned an invalid response.") from exc
    try:
        if provider == "claude":
            content = "".join(block["text"] for block in result["content"] if block.get("type") == "text")
        else:
            content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"{name} returned an unexpected response.") from exc
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(f"{name} returned an empty response.")
    return content


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def valid_host(self):
        port = self.server.server_address[1]
        local_hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        app_url = os.environ.get("DATABRICKS_APP_URL")
        if app_url:
            expected_host = urlsplit(app_url).netloc
            return self.headers.get("Host", "") in (expected_host, *local_hosts) or self.headers.get("X-Forwarded-Host", "") == expected_host
        return self.headers.get("Host", "") in local_hosts

    def do_GET(self):
        if not self.valid_host():
            self.send_error(403)
            return
        if self.path == "/health":
            self.send_json(200, {"status": "ok"})
            return
        entry = FILES.get(self.path)
        if entry is None:
            self.send_error(404)
            return
        content = (ROOT / entry[0]).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", entry[1])
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if self.path != "/api/chat":
            self.send_json(404, {"error": "Not found."})
            return
        origin = self.headers.get("Origin", "")
        app_url = os.environ.get("DATABRICKS_APP_URL")
        expected_origin = (
            f"{urlsplit(app_url).scheme}://{urlsplit(app_url).netloc}"
            if app_url
            else "http://" + self.headers.get("Host", "")
        )
        if not self.valid_host() or origin != expected_origin:
            self.send_json(403, {"error": "Invalid request origin."})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "Expected JSON."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_REQUEST_BYTES:
                raise ValueError("Request is empty or too large.")
            answer = ask_model(json.loads(self.rfile.read(length)))
        except (ValueError, UnicodeError) as exc:
            self.send_json(400, {"error": str(exc)})
            return
        except RuntimeError as exc:
            self.send_json(502, {"error": str(exc)})
            return
        except Exception:
            logger.exception("Unexpected chat request failure")
            self.send_json(500, {"error": "Unexpected server error. Check the terminal for details."})
            return
        self.send_json(200, {"reply": answer})


def main():
    parser = argparse.ArgumentParser(description="Run the actuarial agent with your own API key.")
    parser.add_argument("--host", default="0.0.0.0" if os.environ.get("DATABRICKS_APP_PORT") else "127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("DATABRICKS_APP_PORT", "8000")))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"App listening on {args.host}:{server.server_address[1]}. Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
