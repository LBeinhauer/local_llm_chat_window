"""Local chat UI for Ollama.

Run:  python app.py
Open: http://127.0.0.1:5000
"""
import base64
import binascii
import html as html_lib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from werkzeug.utils import secure_filename

import requests
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("CHAT_DB", BASE_DIR / "chats.db"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5000"))
TITLE_MODEL = os.environ.get("TITLE_MODEL", "").strip()  # optional: fixed model for chat titles
OLLAMA_SITE = os.environ.get("OLLAMA_SITE", "https://ollama.com").rstrip("/")  # where the downloadable-model list comes from

app = Flask(__name__)
MAX_FILE_BYTES = 30 * 1024 * 1024  # documents added to a chat
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # room for several photos in one message
UPLOAD_DIR = Path(os.environ.get("CHAT_UPLOAD_DIR", BASE_DIR / "uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
ALLOWED_EXTENSIONS = {
    ".pdf", ".txt", ".md", ".py", ".r", ".csv", ".tsv", ".json", ".jsonl",
    ".yaml", ".yml", ".xml", ".html", ".htm", ".log", ".sql", ".js", ".css",
    ".docx", ".xlsx", ".pptx"
}


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:  # commit / rollback
            yield conn
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
                id            TEXT PRIMARY KEY,
                title         TEXT NOT NULL DEFAULT 'New chat',
                model         TEXT,
                system_prompt TEXT NOT NULL DEFAULT '',
                title_auto    INTEGER NOT NULL DEFAULT 1,
                created_at    REAL NOT NULL,
                updated_at    REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id    TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                role       TEXT NOT NULL,
                content    TEXT NOT NULL,
                model      TEXT,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
            CREATE TABLE IF NOT EXISTS message_images (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                mime       TEXT NOT NULL,
                data       BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_images_message ON message_images(message_id);
            CREATE TABLE IF NOT EXISTS chat_files (
                id          TEXT PRIMARY KEY,
                chat_id     TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
                filename    TEXT NOT NULL,
                stored_name TEXT NOT NULL,
                extension   TEXT NOT NULL,
                size_bytes  INTEGER NOT NULL,
                extracted   TEXT NOT NULL DEFAULT '',
                include_context INTEGER NOT NULL DEFAULT 1,
                created_at  REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_chat_files_chat ON chat_files(chat_id, created_at);
            """
        )
        # upgrade databases created by an older version of this app
        def add_column(table, name, decl):
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if name not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

        add_column("chats", "title_auto", "INTEGER NOT NULL DEFAULT 1")
        add_column("chats", "num_ctx", "INTEGER")                      # NULL = automatic
        add_column("chats", "think", "INTEGER NOT NULL DEFAULT 1")     # 1 = let thinking models reason
        add_column("messages", "thinking", "TEXT")                     # the model's reasoning, if any
        add_column("messages", "think_ms", "INTEGER")                  # how long it reasoned



def extract_file_text(path: Path, ext: str) -> str:
    """Extract readable text from supported file formats; keep binary formats out of model prompts."""
    if ext == ".pdf":
        try:
            import fitz  # PyMuPDF
            with fitz.open(path) as doc:
                return "\n\n".join(page.get_text("text") for page in doc)
        except ImportError:
            try:
                from pypdf import PdfReader
                return "\n\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
            except ImportError as e:
                raise ValueError("PDF support needs PyMuPDF (pip install pymupdf) or pypdf") from e
    if ext == ".docx":
        try:
            from docx import Document
        except ImportError as e:
            raise ValueError("DOCX support needs python-docx (pip install python-docx)") from e
        doc = Document(str(path))
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            parts.extend(" | ".join(cell.text.replace("\n", " ") for cell in row.cells) for row in table.rows)
        return "\n".join(parts)
    if ext == ".xlsx":
        try:
            from openpyxl import load_workbook
        except ImportError as e:
            raise ValueError("XLSX support needs openpyxl (pip install openpyxl)") from e
        wb = load_workbook(path, read_only=True, data_only=True)
        lines = []
        for ws in wb.worksheets:
            lines.append(f"[Sheet: {ws.title}]")
            for row in ws.iter_rows(values_only=True):
                vals = [str(v) if v is not None else "" for v in row]
                if any(vals):
                    lines.append(" | ".join(vals))
        wb.close()
        return "\n".join(lines)
    if ext == ".pptx":
        try:
            from pptx import Presentation
        except ImportError as e:
            raise ValueError("PPTX support needs python-pptx (pip install python-pptx)") from e
        prs = Presentation(str(path))
        return "\n\n".join("\n".join(shape.text for shape in slide.shapes if getattr(shape, "has_text_frame", False))
                           for slide in prs.slides)
    # Source/code/data/text formats
    return path.read_text(encoding="utf-8-sig", errors="replace")


def split_text_chunks(text: str, size: int = 1200, overlap: int = 180):
    text = re.sub(r"\n{3,}", "\n\n", (text or "")).strip()
    if not text:
        return []
    chunks, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            # Prefer paragraph or line boundaries without making tiny chunks.
            cut = max(text.rfind("\n\n", start, end), text.rfind("\n", start, end))
            if cut > start + size // 2:
                end = cut
        chunks.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


def relevant_file_context(chat_id: str, query: str, max_chars: int = 9000) -> str:
    """Small lexical retrieval over enabled files; never send every full file by default."""
    with get_db() as conn:
        files = conn.execute(
            "SELECT id, filename, extracted FROM chat_files WHERE chat_id=? AND include_context=1 ORDER BY created_at",
            (chat_id,),
        ).fetchall()
    if not files:
        return ""
    terms = {t.lower() for t in re.findall(r"[A-Za-z0-9_./+-]{2,}", query) if len(t) > 1}
    ranked = []
    broad_request = bool(re.search(r"\b(summarize|summary|overview|read|explain|explaining|describe|analyze|inspect|walk through|what does|what is in|contents of)\b", query, re.I))
    for f in files:
        chunks = split_text_chunks(f["extracted"])
        name = f["filename"]
        for idx, chunk in enumerate(chunks):
            low = chunk.lower()
            score = sum(min(low.count(term), 6) for term in terms)
            if name.lower() in query.lower():
                score += 30
            # Broad requests should include the first chunks of each selected file.
            if broad_request and idx < 3:
                score += 8 - idx
            if score:
                ranked.append((score, f["id"], name, idx, chunk))
    if not ranked and broad_request:
        for f in files:
            for idx, chunk in enumerate(split_text_chunks(f["extracted"])[:2]):
                ranked.append((1, f["id"], f["filename"], idx, chunk))
    ranked.sort(key=lambda x: (-x[0], x[1], x[3]))
    selected, seen, used = [], set(), 0
    for score, fid, name, idx, chunk in ranked:
        key = (fid, idx)
        if key in seen:
            continue
        piece = f"[File: {name} | excerpt {idx + 1}]\n{chunk}"
        if used + len(piece) > max_chars:
            continue
        selected.append(piece)
        seen.add(key)
        used += len(piece)
        if used >= max_chars:
            break
    if not selected:
        return ""
    return ("The user has enabled these chat files. Use the excerpts as source material; "
            "say when the available excerpts do not contain the answer. Do not assume unseen parts.\n\n"
            + "\n\n---\n\n".join(selected))


def like_pattern(q: str) -> str:
    """Escape LIKE wildcards so the search is a plain substring match."""
    q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{q}%"


def error(msg: str, status: int = 400):
    return jsonify({"error": msg}), status


# --------------------------------------------------------------------------
# Context window + reasoning helpers
#
# Ollama's default context window is small, so long chats silently forget their
# beginning. We ask Ollama for an explicit size ("num_ctx") on every request:
#   * "auto":   recommend_ctx() picks one from the model's facts (see below)
#   * or the size you chose in the page (never above what the model supports)
# The same size is used for chat title requests, because a different size would
# make Ollama reload the model every time.
# --------------------------------------------------------------------------
CTX_STEPS = [2048, 4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288, 1048576]
_info_cache = {}


def clean_ctx(v):
    """A context size coming from the page: a sane integer, or None meaning 'automatic'."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if 512 <= n <= 4_194_304 else None


def _kv_bytes_per_token(mi, arch):
    """Rough size of the attention cache per token (fp16 keys + values). None if the model doesn't say."""
    try:
        layers = mi[f"{arch}.block_count"]
        heads = mi[f"{arch}.attention.head_count"]
        kv_heads = mi.get(f"{arch}.attention.head_count_kv", heads)
        max_heads = max(heads) if isinstance(heads, list) else heads
        head_dim = mi.get(f"{arch}.attention.key_length") or mi[f"{arch}.embedding_length"] // max_heads
        total_kv_heads = sum(kv_heads) if isinstance(kv_heads, list) else kv_heads * layers
        return int(2 * 2 * total_kv_heads * head_dim) or None
    except (KeyError, TypeError, ZeroDivisionError):
        return None


def recommend_ctx(max_ctx, kv_per_token, size, thinking, vision=False):
    """The automatic context size for a model.

    Rule: the biggest standard size whose attention cache stays within half the
    size of the model itself, but never below 4k (8k for reasoning and vision models:
    thinking and images eat context), never above 32k, never above what the model supports.
    Without the numbers to do that, 8k (16k for reasoning models).
    """
    if not max_ctx:
        return None
    hi = min(max_ctx, 32768)
    if not (kv_per_token and size):
        return min(16384 if thinking else 8192, hi)
    best = floor = min(8192 if (thinking or vision) else 4096, hi)
    for s in CTX_STEPS:
        if floor < s <= hi and kv_per_token * s <= size * 0.5:
            best = s
    return best


def get_model_info(name):
    """Facts about an installed model (Ollama's /api/show), cached for 5 minutes. None if Ollama has no such model."""
    hit = _info_cache.get(name)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    r = requests.post(f"{OLLAMA_URL}/api/show", json={"model": name, "name": name}, timeout=10)
    if r.status_code != 200:
        return None
    j = r.json()
    mi = j.get("model_info") or {}
    arch = mi.get("general.architecture", "")
    mx = mi.get(f"{arch}.context_length")
    max_ctx = mx if isinstance(mx, int) and mx > 0 else None
    caps = j.get("capabilities")  # missing on old Ollama versions
    thinking = isinstance(caps, list) and "thinking" in caps
    vision = ("vision" in caps) if isinstance(caps, list) else None  # None = unknown (old Ollama)
    size = None
    try:
        tags = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5).json()
        size = next((m.get("size") for m in tags.get("models", []) if m.get("name") == name), None)
    except (requests.RequestException, ValueError):
        pass
    kv = _kv_bytes_per_token(mi, arch)
    steps = []
    if max_ctx:
        steps = [s for s in CTX_STEPS if s <= max_ctx]
        if max_ctx not in steps:
            steps.append(max_ctx)
    info = {
        "name": name, "max_context": max_ctx, "kv_bytes_per_token": kv, "size": size, "thinking": thinking, "vision": vision,
        "recommended_context": recommend_ctx(max_ctx, kv, size, thinking, vision is True), "steps": steps,
    }
    _info_cache[name] = (time.time(), info)
    return info


def safe_model_info(name):
    try:
        return get_model_info(name)
    except (requests.RequestException, ValueError):
        return None


def resolve_ctx(info, wanted):
    """Context size to request: your choice (capped at the model's maximum) or the recommendation.
    None means 'say nothing' and Ollama uses its own default."""
    mx = info and info.get("max_context")
    if wanted:
        return min(wanted, mx) if mx else wanted
    return info.get("recommended_context") if info else None


@app.get("/api/models/info")
def model_info_route():
    name = request.args.get("name", "").strip()
    if not name:
        return error("No model name given")
    try:
        info = get_model_info(name)
    except requests.RequestException as e:
        return unreachable(e)
    if info is None:
        return error("Ollama has no details for this model", 404)
    return jsonify(info)


class ThinkSplitter:
    """Splits a streamed reply into ("th", reasoning) and ("t", answer) pieces for models that put
    <think>...</think> inside the reply text (older Ollama versions). Only active when the reply
    starts with <think>; any other reply passes through untouched."""
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self):
        self.buf, self.mode, self.inside, self.lead = "", None, False, False

    def _add(self, out, piece):
        if not piece:
            return
        if not self.inside and self.lead:  # drop the blank lines between </think> and the answer
            piece = piece.lstrip()
            if not piece:
                return
            self.lead = False
        out.append(("th" if self.inside else "t", piece))

    def feed(self, text):
        if self.mode == "plain":
            return [("t", text)]
        self.buf += text
        if self.mode is None:
            s = self.buf.lstrip()
            if len(s) < len(self.OPEN) and self.OPEN.startswith(s):
                return []  # could still turn out to be "<think>"
            if not s.startswith(self.OPEN):
                self.mode = "plain"
                out, self.buf = [("t", self.buf)], ""
                return out
            self.mode, self.buf = "split", s
        out = []
        while True:
            tag = self.CLOSE if self.inside else self.OPEN
            i = self.buf.find(tag)
            if i >= 0:
                self._add(out, self.buf[:i])
                self.buf = self.buf[i + len(tag):]
                self.inside = not self.inside
                self.lead = not self.inside
                continue
            # hold back a possible half-received tag at the end of the buffer
            keep = next((k for k in range(min(len(tag) - 1, len(self.buf)), 0, -1) if tag.startswith(self.buf[-k:])), 0)
            self._add(out, self.buf[: len(self.buf) - keep])
            self.buf = self.buf[len(self.buf) - keep:]
            return out

    def flush(self):
        rest, self.buf = self.buf, ""
        if self.mode is None:
            return [("t", rest)] if rest else []
        out = []
        self._add(out, rest)
        return out


def open_chat(payload):
    return requests.post(f"{OLLAMA_URL}/api/chat", json=payload, stream=True, timeout=(5, None))  # 5s to connect, then wait as long as the model needs


# --------------------------------------------------------------------------
# Images (vision models)
# The page sends pictures as base64 data URLs together with the message. They
# are stored in the database (so they are still there when you reopen the chat)
# and re-sent with the conversation, because Ollama keeps no state between
# requests. Text-only models never receive them.
# --------------------------------------------------------------------------
MAX_IMAGES = 6
MAX_IMAGE_BYTES = 15 * 1024 * 1024


def sniff_mime(b):
    """Image type from the file's first bytes; None if it isn't a picture we accept."""
    if b.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_images(raw):
    """Pictures from the request -> ([(mime, bytes), ...], None), or (None, error message)."""
    if not raw:
        return [], None
    if not isinstance(raw, list) or len(raw) > MAX_IMAGES:
        return None, f"At most {MAX_IMAGES} images per message"
    out = []
    for item in raw:
        if not isinstance(item, str):
            return None, "Bad image data"
        b64 = item.split(",", 1)[1] if item.startswith("data:") and "," in item else item
        try:
            data = base64.b64decode("".join(b64.split()), validate=True)
        except (binascii.Error, ValueError):
            return None, "Bad image data"
        mime = sniff_mime(data)
        if not mime or len(data) > MAX_IMAGE_BYTES:
            return None, "Unsupported or too large image (use JPEG, PNG, WebP or GIF)"
        out.append((mime, data))
    return out, None


@app.get("/api/images/<int:image_id>")
def get_image(image_id):
    with get_db() as conn:
        row = conn.execute("SELECT mime, data FROM message_images WHERE id = ?", (image_id,)).fetchone()
    if not row:
        return error("Image not found", 404)
    resp = Response(row["data"], mimetype=row["mime"])
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


# --------------------------------------------------------------------------
# Models (proxied from Ollama)
# --------------------------------------------------------------------------
@app.get("/api/models")
def list_models():
    try:
        r = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
        r.raise_for_status()
    except requests.RequestException as e:
        return error(f"Can't reach Ollama at {OLLAMA_URL} ({e.__class__.__name__}). Is it running?", 502)
    names = sorted(m["name"] for m in r.json().get("models", []))
    return jsonify({"models": names})



# --------------------------------------------------------------------------
# Chat files
# --------------------------------------------------------------------------
@app.get("/api/chats/<chat_id>/files")
def list_chat_files(chat_id):
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone():
            return error("Chat not found", 404)
        rows = conn.execute(
            "SELECT id, filename, extension, size_bytes, include_context, created_at, length(extracted) AS text_chars "
            "FROM chat_files WHERE chat_id=? ORDER BY created_at, filename", (chat_id,)
        ).fetchall()
    return jsonify({"files": [dict(r) for r in rows]})


@app.post("/api/chats/<chat_id>/files")
def upload_chat_file(chat_id):
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return error("Choose a file to upload")
    original = secure_filename(upload.filename)
    ext = Path(original).suffix.lower()
    if not original or ext not in ALLOWED_EXTENSIONS:
        return error("Unsupported file type. Supported: PDF, TXT/MD, PY/R/CSV/TSV, JSON/YAML/XML/HTML, DOCX/XLSX/PPTX and common source files.")
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM chats WHERE id=?", (chat_id,)).fetchone():
            return error("Chat not found", 404)
    file_id = uuid.uuid4().hex
    stored_name = f"{file_id}{ext}"
    target = UPLOAD_DIR / stored_name
    try:
        upload.save(target)
        size = target.stat().st_size
        if size > MAX_FILE_BYTES:
            target.unlink(missing_ok=True)
            return error("File exceeds the 30 MB upload limit")
        extracted = extract_file_text(target, ext)
        if not extracted.strip():
            extracted = "(No text could be extracted. This may be a scanned PDF or a file containing only images.)"
        # Keep extracted text manageable in SQLite; chunk retrieval is applied per prompt.
        extracted = extracted[:2_000_000]
    except Exception as e:
        target.unlink(missing_ok=True)
        return error(str(e) or "Could not read this file")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO chat_files (id, chat_id, filename, stored_name, extension, size_bytes, extracted, include_context, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (file_id, chat_id, original, stored_name, ext, size, extracted, 1, time.time()),
        )
    return jsonify({"id": file_id, "filename": original, "extension": ext, "size_bytes": size,
                   "include_context": 1, "text_chars": len(extracted)}), 201


@app.patch("/api/chats/<chat_id>/files/<file_id>")
def update_chat_file(chat_id, file_id):
    data = request.get_json(silent=True) or {}
    if "include_context" not in data:
        return error("Nothing to update")
    enabled = 1 if data["include_context"] else 0
    with get_db() as conn:
        cur = conn.execute("UPDATE chat_files SET include_context=? WHERE id=? AND chat_id=?",
                           (enabled, file_id, chat_id))
        if not cur.rowcount:
            return error("File not found", 404)
    return jsonify({"ok": True, "include_context": enabled})


@app.get("/api/chats/<chat_id>/files/<file_id>/text")
def get_chat_file_text(chat_id, file_id):
    with get_db() as conn:
        row = conn.execute("SELECT filename, extracted FROM chat_files WHERE id=? AND chat_id=?",
                           (file_id, chat_id)).fetchone()
    if not row:
        return error("File not found", 404)
    return jsonify({"filename": row["filename"], "text": row["extracted"]})


@app.delete("/api/chats/<chat_id>/files/<file_id>")
def delete_chat_file(chat_id, file_id):
    with get_db() as conn:
        row = conn.execute("SELECT stored_name FROM chat_files WHERE id=? AND chat_id=?",
                           (file_id, chat_id)).fetchone()
        if not row:
            return error("File not found", 404)
        conn.execute("DELETE FROM chat_files WHERE id=? AND chat_id=?", (file_id, chat_id))
    (UPLOAD_DIR / row["stored_name"]).unlink(missing_ok=True)
    return "", 204


# --------------------------------------------------------------------------
# Chats
# --------------------------------------------------------------------------
@app.get("/api/chats")
def list_chats():
    q = request.args.get("q", "").strip()
    with get_db() as conn:
        if q:
            pat = like_pattern(q)
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.model, c.updated_at,
                       (SELECT substr(m.content, max(instr(lower(m.content), lower(?)) - 40, 1), 140)
                          FROM messages m
                         WHERE m.chat_id = c.id AND m.content LIKE ? ESCAPE '\\'
                         ORDER BY m.id LIMIT 1) AS snippet
                  FROM chats c
                 WHERE c.title LIKE ? ESCAPE '\\'
                    OR EXISTS (SELECT 1 FROM messages m
                                WHERE m.chat_id = c.id AND m.content LIKE ? ESCAPE '\\')
                 ORDER BY c.updated_at DESC
                """,
                (q, pat, pat, pat),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, title, model, updated_at, NULL AS snippet FROM chats ORDER BY updated_at DESC"
            ).fetchall()
    return jsonify({"chats": [dict(r) for r in rows]})


@app.post("/api/chats")
def create_chat():
    data = request.get_json(silent=True) or {}
    now = time.time()
    chat_id = uuid.uuid4().hex
    with get_db() as conn:
        conn.execute(
            "INSERT INTO chats (id, title, model, system_prompt, num_ctx, think, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (chat_id, "New chat", data.get("model"), data.get("system_prompt", ""),
             clean_ctx(data.get("num_ctx")), 0 if data.get("think") in (0, False) else 1, now, now),
        )
    return jsonify({"id": chat_id, "title": "New chat"}), 201


@app.get("/api/chats/<chat_id>")
def get_chat(chat_id):
    with get_db() as conn:
        chat = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
        if not chat:
            return error("Chat not found", 404)
        msgs = conn.execute(
            "SELECT id, role, content, model, thinking, think_ms FROM messages WHERE chat_id = ? ORDER BY id", (chat_id,)
        ).fetchall()
        pics = {}
        for row in conn.execute(
            "SELECT id, message_id FROM message_images WHERE message_id IN"
            " (SELECT id FROM messages WHERE chat_id = ?) ORDER BY id", (chat_id,)
        ):
            pics.setdefault(row["message_id"], []).append(row["id"])
    out = dict(chat)
    out["messages"] = [{**dict(m), "images": pics.get(m["id"], [])} for m in msgs]
    return jsonify(out)


@app.patch("/api/chats/<chat_id>")
def update_chat(chat_id):
    data = request.get_json(silent=True) or {}
    fields = {k: data[k] for k in ("title", "model", "system_prompt", "num_ctx", "think") if k in data}
    if not fields:
        return error("Nothing to update")
    if "title" in fields:
        fields["title"] = (fields["title"] or "").strip()[:200] or "Untitled"
        fields["title_auto"] = 0  # a manual rename is never overwritten by auto-titling
    if "num_ctx" in fields:
        fields["num_ctx"] = clean_ctx(fields["num_ctx"])  # None = automatic
    if "think" in fields:
        fields["think"] = 0 if fields["think"] in (0, False, "0", "false") else 1
    sets = ", ".join(f"{k} = ?" for k in fields)
    with get_db() as conn:
        cur = conn.execute(f"UPDATE chats SET {sets} WHERE id = ?", (*fields.values(), chat_id))
        if cur.rowcount == 0:
            return error("Chat not found", 404)
    return jsonify({"ok": True})


@app.delete("/api/chats/<chat_id>")
def delete_chat(chat_id):
    with get_db() as conn:
        files = conn.execute("SELECT stored_name FROM chat_files WHERE chat_id=?", (chat_id,)).fetchall()
        conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
    for row in files:
        (UPLOAD_DIR / row["stored_name"]).unlink(missing_ok=True)
    return "", 204


# --------------------------------------------------------------------------
# Sending a message: stream Ollama's reply back as newline-delimited JSON
#   {"t": "token text"}   a piece of the reply
#   {"th": "token text"}  a piece of the model's reasoning (thinking models)
#   {"error": "..."}      something went wrong
# The assistant message is saved when the stream ends, including when you
# press Stop (the partial reply is kept).
# --------------------------------------------------------------------------
@app.post("/api/chats/<chat_id>/messages")
def send_message(chat_id):
    data = request.get_json(silent=True) or {}
    content = (data.get("content") or "").strip()
    images, err = decode_images(data.get("images"))
    if err:
        return error(err)
    if not content and not images:
        return error("Empty message")

    now = time.time()
    with get_db() as conn:
        chat = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
        if not chat:
            return error("Chat not found", 404)
        model = data.get("model") or chat["model"]
        if not model:
            return error("No model selected")
        # per-chat settings: what the page sends now wins, and is remembered for next time
        num_ctx = clean_ctx(data["num_ctx"]) if "num_ctx" in data else chat["num_ctx"]
        think = (0 if data["think"] in (0, False) else 1) if "think" in data else chat["think"]

        cur = conn.execute(
            "INSERT INTO messages (chat_id, role, content, created_at) VALUES (?,?,?,?)",
            (chat_id, "user", content, now),
        )
        for mime, blob in images:
            conn.execute("INSERT INTO message_images (message_id, mime, data) VALUES (?,?,?)", (cur.lastrowid, mime, blob))
        title = chat["title"]
        if title == "New chat":
            title = " ".join(content.split())[:50] or ("Image" if images else "New chat")
        conn.execute(
            "UPDATE chats SET model = ?, title = ?, num_ctx = ?, think = ?, updated_at = ? WHERE id = ?",
            (model, title, num_ctx, think, now, chat_id),
        )
        history = conn.execute(  # reasoning is never sent back, and neither are empty (stopped) replies
            "SELECT id, role, content FROM messages WHERE chat_id = ?"
            " AND NOT (role = 'assistant' AND content = '') ORDER BY id", (chat_id,)
        ).fetchall()
        pics = {}  # every earlier picture goes along too, so you can keep talking about it
        for row in conn.execute(
            "SELECT message_id, data FROM message_images WHERE message_id IN"
            " (SELECT id FROM messages WHERE chat_id = ?) ORDER BY id", (chat_id,)
        ):
            pics.setdefault(row["message_id"], []).append(base64.b64encode(row["data"]).decode("ascii"))
        system_prompt = chat["system_prompt"]

    messages = []
    if system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})
    for m in history:
        msg = {"role": m["role"], "content": m["content"]}
        if m["id"] in pics:
            msg["images"] = pics[m["id"]]
        messages.append(msg)
    # Inject retrieved excerpts only into this request. Stored chat history remains clean.
    file_context = relevant_file_context(chat_id, content)
    if file_context and messages and messages[-1]["role"] == "user":
        messages[-1]["content"] += "\n\n[Relevant attached-file context]\n" + file_context

    info = safe_model_info(model)
    if info and info.get("vision") is False:  # a text-only model can't take pictures: leave them out
        for m in messages:
            m.pop("images", None)
    ctx = resolve_ctx(info, num_ctx)
    payload = {"model": model, "messages": messages, "stream": True}
    if ctx:
        payload["options"] = {"num_ctx": ctx}
    if info and info["thinking"]:  # only models that can think accept this flag
        payload["think"] = bool(think)

    def generate():
        parts, thoughts = [], []
        splitter = ThinkSplitter()
        t_think = t_answer = None

        def emit(kind, text):
            nonlocal t_think, t_answer
            if kind == "th":
                t_think = t_think or time.time()
                thoughts.append(text)
            else:
                t_answer = t_answer or time.time()
                parts.append(text)
            return json.dumps({kind: text}) + "\n"

        try:
            r = open_chat(payload)
            if r.status_code == 400 and "think" in payload:  # this model/Ollama can't do 'think': retry plainly
                r.close()
                payload.pop("think")
                r = open_chat(payload)
            with r:
                if r.status_code != 200:
                    try:
                        msg = r.json().get("error", r.text)
                    except ValueError:
                        msg = r.text
                    yield json.dumps({"error": f"Ollama error: {msg}"}) + "\n"
                    return
                for line in r.iter_lines():
                    if not line:
                        continue
                    obj = json.loads(line)
                    if "error" in obj:
                        yield json.dumps({"error": obj["error"]}) + "\n"
                        return
                    msg = obj.get("message") or {}
                    if msg.get("thinking"):  # reasoning, separated by Ollama itself
                        yield emit("th", msg["thinking"])
                    if msg.get("content"):
                        for kind, text in splitter.feed(msg["content"]):  # handles <think> tags inside the text
                            yield emit(kind, text)
                    if obj.get("done"):
                        break
                for kind, text in splitter.flush():
                    yield emit(kind, text)
        except requests.RequestException as e:
            yield json.dumps({"error": f"Lost connection to Ollama ({e.__class__.__name__})"}) + "\n"
        finally:
            text, thought = "".join(parts), "".join(thoughts)
            if text or thought:
                think_ms = int(((t_answer or time.time()) - t_think) * 1000) if t_think else None
                with get_db() as conn:
                    conn.execute(
                        "INSERT INTO messages (chat_id, role, content, model, thinking, think_ms, created_at)"
                        " VALUES (?,?,?,?,?,?,?)",
                        (chat_id, "assistant", text, model, thought or None, think_ms, time.time()),
                    )
                    conn.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (time.time(), chat_id))

    return Response(stream_with_context(generate()), mimetype="application/x-ndjson")


# --------------------------------------------------------------------------
# Auto-generated chat titles
# The page calls this once after the first exchange of a new chat. The model
# writes a short title; it is only applied if you haven't renamed the chat.
# Set TITLE_MODEL to always use one small model for this (otherwise the
# chat's own model is used, which is already loaded in memory).
# --------------------------------------------------------------------------
def clean_title(raw: str) -> str:
    t = re.sub(r"<think>.*?</think>", "", raw or "", flags=re.S | re.I)
    t = re.sub(r"<think>.*", "", t, flags=re.S | re.I).strip()  # unterminated block
    t = t.splitlines()[0] if t else ""
    t = re.sub(r"^(chat\s+)?title\s*[:\-]\s*", "", t.strip(), flags=re.I)
    t = t.strip(" \t\"'`*#").rstrip(".")
    return t[:60]


@app.post("/api/chats/<chat_id>/title")
def generate_title(chat_id):
    with get_db() as conn:
        chat = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
        if not chat:
            return error("Chat not found", 404)
        if not chat["title_auto"]:
            return jsonify({"title": chat["title"], "changed": False})
        msgs = conn.execute(
            "SELECT role, content FROM messages WHERE chat_id = ? AND NOT (role = 'assistant' AND content = '')"
            " ORDER BY id LIMIT 2", (chat_id,)
        ).fetchall()
    if len(msgs) < 2:
        return error("Not enough messages yet", 409)

    model = TITLE_MODEL or chat["model"]
    convo = f"User: {(msgs[0]['content'] or '(sent an image)')[:600]}\n\nAssistant: {msgs[1]['content'][:600]}"
    prompt = [
        {
            "role": "system",
            "content": "You write short titles for chat conversations. Reply with ONLY a title of "
                       "2 to 6 words that captures the topic. No quotes, no trailing punctuation, "
                       "no explanation. Use the same language as the user.",
        },
        {"role": "user", "content": f"Write a title for this conversation:\n\n{convo}"},
    ]

    options = {"temperature": 0.3, "num_predict": 100}
    ctx = resolve_ctx(safe_model_info(model), chat["num_ctx"] if model == chat["model"] else None)
    if ctx:
        options["num_ctx"] = ctx  # must match the chat, otherwise Ollama reloads the model

    def ask(extra):
        return requests.post(
            f"{OLLAMA_URL}/api/chat",
            json={"model": model, "messages": prompt, "stream": False, "options": options, **extra},
            timeout=90,
        )

    try:
        r = ask({"think": False})   # skip "thinking" on reasoning models
        if r.status_code == 400:    # model/Ollama version doesn't know the option
            r = ask({})
        r.raise_for_status()
        raw = r.json().get("message", {}).get("content", "")
    except requests.RequestException as e:
        return error(f"Title generation failed ({e.__class__.__name__})", 502)

    title = clean_title(raw)
    if not title:
        return jsonify({"title": chat["title"], "changed": False})
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE chats SET title = ?, title_auto = 0 WHERE id = ? AND title_auto = 1", (title, chat_id)
        )
    return jsonify({"title": title if cur.rowcount else chat["title"], "changed": bool(cur.rowcount)})


# --------------------------------------------------------------------------
# Model management (thin wrappers around Ollama's own API)
# --------------------------------------------------------------------------
def ollama_msg(r) -> str:
    try:
        return r.json().get("error", r.text)
    except ValueError:
        return r.text


def unreachable(e):
    return error(f"Can't reach Ollama at {OLLAMA_URL} ({e.__class__.__name__}). Is it running?", 502)


@app.get("/api/models/details")
def model_details():
    try:
        tags = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
        tags.raise_for_status()
    except requests.RequestException as e:
        return unreachable(e)
    loaded = set()
    try:  # which models are currently held in memory
        ps = requests.get(f"{OLLAMA_URL}/api/ps", timeout=5)
        if ps.ok:
            loaded = {m.get("name") for m in ps.json().get("models", [])}
    except requests.RequestException:
        pass
    out = []
    for m in tags.json().get("models", []):
        d = m.get("details") or {}
        out.append({
            "name": m["name"],
            "size": m.get("size", 0),
            "parameter_size": d.get("parameter_size", ""),
            "quantization": d.get("quantization_level", ""),
            "family": d.get("family", ""),
            "loaded": m["name"] in loaded,
        })
    out.sort(key=lambda x: x["name"])
    return jsonify({"models": out})


# Download a model. Streams newline-delimited JSON:
#   {"status": "...", "total": n|null, "completed": n|null}   progress
#   {"error": "..."}                                          failure
# Cancelling is safe: Ollama resumes a partial download next time.
@app.post("/api/models/pull")
def pull_model():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not name:
        return error("Enter a model name, e.g. llama3.2")

    def generate():
        try:
            with requests.post(
                f"{OLLAMA_URL}/api/pull",
                json={"model": name, "stream": True},
                stream=True,
                timeout=(5, 300),
            ) as r:
                if r.status_code != 200:
                    yield json.dumps({"error": ollama_msg(r)}) + "\n"
                    return
                for line in r.iter_lines():
                    if not line:
                        continue
                    obj = json.loads(line)
                    if "error" in obj:
                        yield json.dumps({"error": obj["error"]}) + "\n"
                        return
                    yield json.dumps({
                        "status": obj.get("status", ""),
                        "total": obj.get("total"),
                        "completed": obj.get("completed"),
                    }) + "\n"
        except requests.RequestException as e:
            yield json.dumps({"error": f"Lost connection to Ollama ({e.__class__.__name__})"}) + "\n"

    return Response(stream_with_context(generate()), mimetype="application/x-ndjson")


@app.delete("/api/models")
def delete_model():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not name:
        return error("No model name given")
    try:
        # newer Ollama reads "model", older versions read "name"
        r = requests.delete(f"{OLLAMA_URL}/api/delete", json={"model": name, "name": name}, timeout=30)
    except requests.RequestException as e:
        return unreachable(e)
    if r.status_code != 200:
        return error(ollama_msg(r), 502)
    return jsonify({"ok": True})


@app.post("/api/models/unload")
def unload_model():
    name = ((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not name:
        return error("No model name given")
    try:
        r = requests.post(f"{OLLAMA_URL}/api/generate", json={"model": name, "keep_alive": 0}, timeout=30)
    except requests.RequestException as e:
        return unreachable(e)
    if r.status_code != 200:
        return error(ollama_msg(r), 502)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Browse the Ollama library (models you COULD download)
# Ollama has no official API for this, so we read ollama.com's public pages:
#   /library              -> model names, parameter counts (1b, 3b...), capabilities
#   /library/<name>/tags  -> every variant with its download size
# Results are cached for an hour. If the site layout ever changes or you're
# offline, the endpoints return an error and the page falls back to typing a
# model name by hand, which always works.
# --------------------------------------------------------------------------
_site_cache = {}
SITE_TTL = 3600
NAME_RE = r"[A-Za-z0-9][A-Za-z0-9._-]*"
SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB)\b", re.I)


def cached(key, producer):
    hit = _site_cache.get(key)
    if hit and time.time() - hit[0] < SITE_TTL:
        return hit[1]
    value = producer()
    if value:  # never cache an empty/failed parse
        _site_cache[key] = (time.time(), value)
    return value


def fetch_site(path: str) -> str:
    r = requests.get(OLLAMA_SITE + path, timeout=10, headers={"User-Agent": "local-ollama-chat/1.0"})
    r.raise_for_status()
    return r.text


def _text(fragment: str) -> str:
    return html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment)).strip()


def _attr_texts(block: str, attr: str):
    return [_text(x) for x in re.findall(rf"<span[^>]*\b{attr}\b[^>]*>(.*?)</span>", block, re.S)]


def parse_library(page: str):
    models, seen = [], set()
    for block in re.split(r"(?=<li\b[^>]*\bx-test-model\b)", page)[1:]:
        m = re.search(rf'href="/library/({NAME_RE})"', block)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        desc = re.search(r"<p[^>]*max-w-lg[^>]*>(.*?)</p>", block, re.S)
        pulls = _attr_texts(block, "x-test-pull-count")
        models.append({
            "name": m.group(1),
            "sizes": [s for s in _attr_texts(block, "x-test-size") if s],
            "capabilities": [c for c in _attr_texts(block, "x-test-capability") if c],
            "pulls": pulls[0] if pulls else "",
            "description": _text(desc.group(1)) if desc else "",
        })
    if not models:  # markup changed: at least list the names
        for name in re.findall(rf'href="/library/({NAME_RE})"', page):
            if name not in seen:
                seen.add(name)
                models.append({"name": name, "sizes": [], "capabilities": [], "pulls": "", "description": ""})
    return models


def parse_tags(page: str, name: str):
    matches = list(re.finditer(r'href="/library/' + re.escape(name) + r':([^"#?]+)"', page))
    tags, seen, cloud = [], set(), False
    for i, m in enumerate(matches):
        tag = html_lib.unescape(m.group(1))
        if tag in seen:
            continue
        seen.add(tag)
        if "cloud" in tag.lower():  # cloud variants run on Ollama's servers: nothing to download
            cloud = True
            continue
        # the row's text runs until the next DIFFERENT tag (each row's link appears twice in the markup)
        end = next((n.start() for n in matches[i + 1:] if n.group(1) != m.group(1)), len(page))
        s = SIZE_RE.search(_text(page[m.end(): min(end, m.end() + 3000)]))
        tags.append({"tag": tag, "size": f"{s.group(1)} {s.group(2).upper()}" if s else ""})
    if not tags and not cloud:
        return None  # nothing recognisable on the page
    return {"tags": tags, "cloud_only": cloud and not tags}


@app.get("/api/library")
def library():
    try:
        models = cached("library", lambda: parse_library(fetch_site("/library")))
    except requests.RequestException as e:
        return error(f"Can't reach ollama.com ({e.__class__.__name__}). Are you online?", 502)
    if not models:
        return error("Couldn't read the model list from ollama.com (the site layout may have changed).", 502)
    return jsonify({"models": models})


@app.get("/api/library/<name>/tags")
def library_tags(name):
    if not re.fullmatch(NAME_RE, name):
        return error("Bad model name")
    try:
        result = cached("tags:" + name, lambda: parse_tags(fetch_site(f"/library/{name}/tags"), name))
    except requests.RequestException as e:
        return error(f"Can't reach ollama.com ({e.__class__.__name__}). Are you online?", 502)
    if not result:
        return error("Couldn't read the variants for this model.", 502)
    return jsonify(result)


if __name__ == "__main__":
    init_db()
    print(f"Ollama:  {OLLAMA_URL}")
    print(f"Chat UI: http://{HOST}:{PORT}")
    app.run(host=HOST, port=PORT, threaded=True)
