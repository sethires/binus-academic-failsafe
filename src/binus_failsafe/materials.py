"""Material metadata types and managed-path helpers (the download library was removed in Phase G1)."""

from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.request import HTTPRedirectHandler

BLOB_HOST = "stbm7resourcesprod.blob.core.windows.net"
OFFICE = {".docx": "word/document.xml", ".pptx": "ppt/presentation.xml", ".xlsx": "xl/workbook.xml"}
EXTENSIONS = {*OFFICE, ".pdf", ".png", ".jpg", ".jpeg"}


class MaterialError(Exception):
    """Safe to display without URL parameters."""


def guarded(root, *parts):
    """Reject path escape and pre-existing reparse points, including dangling links."""
    path = root
    for part in (None, *parts):
        if part is not None:
            if not part or Path(part).name != part or part in (".", "..") or ":" in part:
                raise MaterialError("Unsafe managed path.")
            path = path / part
        if path.is_symlink() or path.is_junction():
            raise MaterialError("Linked managed path.")
    return path


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Material:
    class_id: str
    session_id: str
    lms_id: str
    title: str
    category: str
    url: str = field(repr=False)
    expected_size: int | None = None
    assignment_pk: int | None = None
    catalog_modified: str | None = None


def managed_size(root):
    total, seen = 0, set()
    for base, dirs, files in os.walk(root):
        folder = Path(base)
        dirs[:] = [n for n in dirs if not (folder/n).is_symlink() and not (folder/n).is_junction()]
        for name in files:
            path = folder / name
            if not path.is_symlink():
                try:
                    st = path.stat()
                except FileNotFoundError:
                    continue  # Another worker finished with a temporary file during measurement.
                key = (st.st_dev, st.st_ino)
                if key not in seen:
                    total += st.st_size
                    seen.add(key)
    return total
