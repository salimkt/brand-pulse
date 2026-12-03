"""Files the user uploads from their phone (CV, cover letter, email exports, CSVs).

Held in server memory only, per workspace, and dropped on restart: they are
personal documents, so they are never written to disk.
"""

from __future__ import annotations

import email
import io
import time
from email import policy

MAX_BYTES = 8 * 1024 * 1024
MAX_FILES = 12
TEXT_LIMIT = 12_000


class FileStore:
    def __init__(self):
        self._files: dict[str, dict[str, dict]] = {}

    def put(self, workspace: str, name: str, content: bytes, mime: str) -> dict:
        if len(content) > MAX_BYTES:
            raise ValueError("file is larger than 8 MB")
        bucket = self._files.setdefault(workspace, {})
        if name not in bucket and len(bucket) >= MAX_FILES:
            raise ValueError(f"at most {MAX_FILES} files; delete one first")
        bucket[name] = {"name": name, "mime": mime or "application/octet-stream",
                        "size": len(content), "content": content, "added": time.time()}
        return self.meta(bucket[name])

    @staticmethod
    def meta(f: dict) -> dict:
        return {k: f[k] for k in ("name", "mime", "size", "added")}

    def list(self, workspace: str) -> list[dict]:
        return [self.meta(f) for f in self._files.get(workspace, {}).values()]

    def get(self, workspace: str, name: str) -> dict:
        try:
            return self._files[workspace][name]
        except KeyError:
            raise KeyError(f"no uploaded file named '{name}'") from None

    def delete(self, workspace: str, name: str) -> bool:
        return self._files.get(workspace, {}).pop(name, None) is not None

    def text(self, workspace: str, name: str) -> str:
        f = self.get(workspace, name)
        return extract_text(f["name"], f["content"])[:TEXT_LIMIT]


def extract_text(name: str, content: bytes) -> str:
    low = name.lower()
    if low.endswith(".pdf"):
        from pypdf import PdfReader

        return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(content)).pages)
    if low.endswith(".eml"):
        return _eml(content)
    if low.endswith(".mbox"):
        parts = content.split(b"\nFrom ")
        return "\n\n---\n\n".join(_eml(p if i == 0 else b"From " + p) for i, p in enumerate(parts[:40]))
    if low.endswith(".docx"):
        import re
        import zipfile

        xml = zipfile.ZipFile(io.BytesIO(content)).read("word/document.xml").decode("utf8", "ignore")
        return re.sub(r"<[^>]+>", " ", xml.replace("</w:p>", "\n"))
    return content.decode("utf-8", "replace")


def _eml(raw: bytes) -> str:
    msg = email.message_from_bytes(raw.split(b"\n", 1)[1] if raw.startswith(b"From ") else raw,
                                   policy=policy.default)
    body = msg.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    return f"From: {msg['from']}\nTo: {msg['to']}\nDate: {msg['date']}\nSubject: {msg['subject']}\n\n{text}"
