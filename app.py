import argparse
import base64
import binascii
import csv
import io
import json
import logging
import os
import posixpath
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent
MAX_REQUEST_BYTES = 25_000_000
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/rules.md": ("rules.md", "text/markdown; charset=utf-8"),
}
PROVIDERS = {
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"),
    "openai": ("OpenAI", "https://api.openai.com/v1/chat/completions"),
    "claude": ("Claude", "https://api.anthropic.com/v1/messages"),
}
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
GEMINI_MODEL = re.compile(r"^[A-Za-z0-9._-]+$")

# Attached documents
MAX_FILE_BYTES = 10_000_000
MAX_TOTAL_FILE_BYTES = 14_000_000
MAX_FILES = 20
MAX_DOC_CHARS = 300_000
MAX_UNZIPPED_BYTES = 60_000_000
PDF = "application/pdf"
TEXT_TYPES = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json"}
SUPPORTED_TYPES = {".pdf", ".docx", ".xlsx", *TEXT_TYPES}
SUPPORTED_LIST = "PDF, Word (.docx), Excel (.xlsx), CSV, TXT, Markdown or JSON"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"

logger = logging.getLogger(__name__)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# ---------- Reading attached documents ----------

def read_zip_xml(archive, name):
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_UNZIPPED_BYTES:
        raise ValueError("is too large to read once unpacked.")
    with archive.open(info) as handle:
        data = handle.read(MAX_UNZIPPED_BYTES + 1)
    if len(data) > MAX_UNZIPPED_BYTES:
        raise ValueError("is too large to read once unpacked.")
    return ET.fromstring(data)


def word_text(element):
    parts = []
    for node in element.iter():
        if node.tag == W + "t":
            parts.append(node.text or "")
        elif node.tag == W + "tab":
            parts.append("\t")
        elif node.tag in (W + "br", W + "cr"):
            parts.append("\n")
    return "".join(parts)


def extract_docx(archive):
    root = read_zip_xml(archive, "word/document.xml")
    body = root.find(W + "body") if root is not None else None
    if body is None:
        raise ValueError("is not a valid Word document.")
    lines = []
    for block in body:
        if block.tag == W + "tbl":
            for row in block.iter(W + "tr"):
                cells = [word_text(cell).replace("\n", " ").strip() for cell in row.findall(W + "tc")]
                lines.append(" | ".join(cells))
            lines.append("")
        else:
            text = word_text(block)
            if text.strip() or block.tag == W + "p":
                lines.append(text)
    return "\n".join(lines)


def column_index(ref):
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return None
    index = 0
    for char in letters.group():
        index = index * 26 + ord(char) - 64
    return index - 1


def cell_value(cell, shared):
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(S + "t"))
    value = cell.findtext(S + "v") or ""
    if kind == "s":
        try:
            return shared[int(value)]
        except (ValueError, IndexError):
            return ""
    if kind == "b":
        return "TRUE" if value == "1" else "FALSE"
    return value


def extract_xlsx(archive):
    shared = []
    strings = read_zip_xml(archive, "xl/sharedStrings.xml")
    if strings is not None:
        for item in strings.findall(S + "si"):
            shared.append("".join(t.text or "" for t in item.iter(S + "t")))
    workbook = read_zip_xml(archive, "xl/workbook.xml")
    rels = read_zip_xml(archive, "xl/_rels/workbook.xml.rels")
    if workbook is None or rels is None:
        raise ValueError("is not a valid Excel workbook.")
    targets = {rel.get("Id"): rel.get("Target", "") for rel in rels.findall(PKG_REL + "Relationship")}
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n")
    for sheet in workbook.iter(S + "sheet"):
        target = targets.get(sheet.get(REL_ID), "")
        path = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
        data = read_zip_xml(archive, path) if target else None
        if data is None:
            continue
        output.write(f"## Sheet: {sheet.get('name', '')}\n")
        for row in data.iter(S + "row"):
            values = []
            for cell in row.findall(S + "c"):
                column = column_index(cell.get("r"))
                if column is not None and column < 1000:
                    values.extend([""] * (column - len(values)))
                values.append(cell_value(cell, shared))
            while values and not values[-1]:
                values.pop()
            if values:
                writer.writerow(values)
            if output.tell() > MAX_DOC_CHARS:
                break
        output.write("\n")
        if output.tell() > MAX_DOC_CHARS:
            break
    return output.getvalue()


def decode_text(raw):
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def load_attachment(item):
    if not isinstance(item, dict):
        raise ValueError("An attachment is invalid.")
    name, data = item.get("name"), item.get("data")
    if not isinstance(name, str) or not name.strip() or len(name) > 255 or not isinstance(data, str):
        raise ValueError("An attachment is invalid.")
    name = name.strip()
    ext = os.path.splitext(name)[1].lower()
    if ext not in SUPPORTED_TYPES:
        raise ValueError(f'"{name}" is not a supported file type. Use {SUPPORTED_LIST}.')
    if len(data) > MAX_FILE_BYTES * 4 // 3 + 8:
        raise ValueError(f'"{name}" is larger than 10 MB.')
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f'"{name}" could not be read.') from None
    if not raw:
        raise ValueError(f'"{name}" is empty.')
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError(f'"{name}" is larger than 10 MB.')

    if ext == ".pdf":
        if b"%PDF" not in raw[:1024]:
            raise ValueError(f'"{name}" is not a valid PDF.')
        return {"name": name, "kind": "pdf", "data": base64.b64encode(raw).decode("ascii"), "size": len(raw)}

    try:
        if ext in (".docx", ".xlsx"):
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                text = extract_docx(archive) if ext == ".docx" else extract_xlsx(archive)
        else:
            text = decode_text(raw)
    except ValueError as exc:
        raise ValueError(f'"{name}" {exc}') from None
    except (zipfile.BadZipFile, ET.ParseError, KeyError, RuntimeError, EOFError, OSError, NotImplementedError):
        raise ValueError(f'"{name}" could not be read. Make sure it is a valid file and not password-protected.') from None
    text = text.strip()
    if not text:
        raise ValueError(f'"{name}" has no readable text.')
    if len(text) > MAX_DOC_CHARS:
        text = text[:MAX_DOC_CHARS] + "\n[Document truncated: only the first part was included.]"
    if ext == ".xlsx":
        text = "(Extracted from an Excel workbook as CSV; dates may appear as Excel serial numbers.)\n" + text
    return {"name": name, "kind": "text", "text": text, "size": len(raw)}


def document_text(doc):
    name = doc["name"].replace('"', "'")
    return f'<document name="{name}">\n{doc["text"]}\n</document>'


# ---------- Building provider requests ----------

def gemini_body(rules, messages):
    contents = []
    for message in messages:
        parts = []
        for doc in message["docs"]:
            if doc["kind"] == "pdf":
                parts.append({"text": f'Attached PDF: {doc["name"]}'})
                parts.append({"inline_data": {"mime_type": PDF, "data": doc["data"]}})
            else:
                parts.append({"text": document_text(doc)})
        parts.append({"text": message["content"]})
        contents.append({"role": "model" if message["role"] == "assistant" else "user", "parts": parts})
    return {"system_instruction": {"parts": [{"text": rules}]}, "contents": contents}


def openai_message(message):
    if not message["docs"]:
        return {"role": message["role"], "content": message["content"]}
    content = []
    for doc in message["docs"]:
        if doc["kind"] == "pdf":
            content.append({"type": "file", "file": {"filename": doc["name"], "file_data": f"data:{PDF};base64,{doc['data']}"}})
        else:
            content.append({"type": "text", "text": document_text(doc)})
    content.append({"type": "text", "text": message["content"]})
    return {"role": message["role"], "content": content}


def claude_message(message):
    if not message["docs"]:
        return {"role": message["role"], "content": message["content"]}
    content = []
    for doc in message["docs"]:
        if doc["kind"] == "pdf":
            content.append({"type": "document", "title": doc["name"], "source": {"type": "base64", "media_type": PDF, "data": doc["data"]}})
        else:
            content.append({"type": "text", "text": document_text(doc)})
    content.append({"type": "text", "text": message["content"]})
    return {"role": message["role"], "content": content}


def gemini_reply(result):
    candidates = result.get("candidates") or []
    if not candidates:
        reason = (result.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"Gemini did not answer{f' ({reason})' if reason else ''}. Try rephrasing your question or removing the document.")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts if isinstance(part, dict) and not part.get("thought"))
    if not text.strip():
        reason = candidates[0].get("finishReason")
        raise RuntimeError(f"Gemini returned an empty response{f' (reason: {reason})' if reason else ''}.")
    return text


def provider_error(exc, name, key):
    detail = ""
    try:
        body = json.loads(exc.read(20_000))
        if isinstance(body, list) and body:
            body = body[0]  # Some Gemini endpoints wrap errors in a list.
        error = body.get("error", body) if isinstance(body, dict) else {}
        message = error.get("message") if isinstance(error, dict) else error
        if isinstance(message, str):
            detail = " " + message.replace(key, "[key]")[:300]
    except (ValueError, UnicodeError, OSError, AttributeError):
        pass
    if exc.code == 429:
        advice = "You have hit your rate or usage limit. Wait a minute and try again, or check your limits in your provider's dashboard."
    elif exc.code >= 500:
        lighter = " such as gemini-3.5-flash-lite" if name == "Gemini" else ""
        advice = f"{name} is busy or temporarily unavailable. Wait a minute and try again, or try another model{lighter}."
    elif exc.code in (401, 403):
        advice = "Check your API key."
    elif exc.code in (400, 404):
        advice = "Check your model name and API key."
    else:
        advice = "Check your model name, API key and account limits."
    return RuntimeError(f"{name} returned HTTP {exc.code}.{detail} {advice}")


def retry_delay(exc, attempt):
    try:
        wait = float(exc.headers.get("Retry-After", ""))
    except (AttributeError, TypeError, ValueError):
        wait = 2 ** (attempt + 1)
    return min(max(wait, 1), 10)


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
    model = model.strip()
    if provider == "gemini":
        model = model.removeprefix("models/")
        if not GEMINI_MODEL.match(model):
            raise ValueError("Enter a valid Gemini model name, such as gemini-4-hydrogen.")
    if not isinstance(rules, str) or not rules.strip() or len(rules) > 100_000:
        raise ValueError("Instructions are required and must be under 100,000 characters.")
    if not isinstance(messages, list) or not messages or len(messages) > 100:
        raise ValueError("Conversation must contain between 1 and 100 messages.")
    clean_messages = []
    file_count = 0
    file_bytes = 0
    for message in messages:
        if (
            not isinstance(message, dict)
            or message.get("role") not in ("user", "assistant")
            or not isinstance(message.get("content"), str)
            or not message["content"].strip()
            or len(message["content"]) > 50_000
        ):
            raise ValueError("Conversation contains an invalid message.")
        attachments = message.get("attachments") or []
        if not isinstance(attachments, list) or (attachments and message["role"] != "user"):
            raise ValueError("Conversation contains an invalid attachment.")
        file_count += len(attachments)
        if file_count > MAX_FILES:
            raise ValueError(f"You can attach up to {MAX_FILES} documents per chat. Start a new chat to attach more.")
        docs = [load_attachment(item) for item in attachments]
        file_bytes += sum(doc["size"] for doc in docs)
        if file_bytes > MAX_TOTAL_FILE_BYTES:
            raise ValueError("Attached documents are over the 14 MB limit for one chat. Start a new chat to attach more.")
        clean_messages.append({"role": message["role"], "content": message["content"], "docs": docs})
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
    if provider == "gemini":
        url = url.format(model=quote(model, safe=""))
        headers["x-goog-api-key"] = key
        body = gemini_body(rules, clean_messages)
    elif provider == "claude":
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        body = {"model": model, "max_tokens": 8192, "system": rules, "messages": [claude_message(m) for m in clean_messages]}
    else:
        headers["Authorization"] = "Bearer " + key
        body = {"model": model, "messages": [{"role": "system", "content": rules}, *(openai_message(m) for m in clean_messages)]}

    payload = json.dumps(body).encode("utf-8")
    for attempt in range(MAX_ATTEMPTS):
        request = Request(url, data=payload, headers=headers)
        try:
            with build_opener(NoRedirect).open(request, timeout=180) as response:
                result = json.load(response)
            break
        except HTTPError as exc:
            if exc.code in RETRY_STATUSES and attempt < MAX_ATTEMPTS - 1:
                delay = retry_delay(exc, attempt)
                logger.warning("%s returned HTTP %s; retrying in %.0f s (attempt %d of %d)", name, exc.code, delay, attempt + 2, MAX_ATTEMPTS)
                exc.close()
                time.sleep(delay)
                continue
            raise provider_error(exc, name, key) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Could not reach {name}. Check your internet connection and network access.") from exc
        except (ValueError, UnicodeError) as exc:
            raise RuntimeError(f"{name} returned an invalid response.") from exc
    try:
        if provider == "gemini":
            content = gemini_reply(result)
        elif provider == "claude":
            content = "".join(block["text"] for block in result["content"] if block.get("type") == "text")
        else:
            content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise RuntimeError(f"{name} returned an unexpected response.") from exc
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError(f"{name} returned an empty response.")
    return content


# ---------- Web server ----------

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
                raise ValueError("Request is empty or too large. Attached documents can total up to 14 MB per chat.")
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
