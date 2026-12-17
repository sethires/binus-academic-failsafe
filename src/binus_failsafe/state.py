"""Private, per-Windows-user authentication state. Never serialize browser storage."""

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import json
import msvcrt
import os
import re
from tempfile import NamedTemporaryFile

from .settings import PORTALS, secure_host
from .materials import guarded


class BusyError(Exception):
    pass


def write_private_json(directory, name, value):
    guarded(directory.parent, directory.name)
    directory.mkdir(parents=True, exist_ok=True)
    path = guarded(directory, name)
    temp = None
    try:
        with NamedTemporaryFile(dir=directory, mode="w", encoding="utf8", delete=False) as stream:
            temp = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return path


def private_root() -> Path:
    return Path(os.environ["LOCALAPPDATA"]) / "BinusAcademicFailSafe"


def safe_dir(path: Path) -> Path:
    if path.is_symlink() or path.is_junction():
        raise ValueError("Unexpected link in private storage.")
    path.mkdir(exist_ok=True)
    return path


@contextmanager
def execution_lock(directory: Path):
    safe_dir(directory)
    with (directory / "session.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BusyError from exc
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


@dataclass(frozen=True)
class Landmark:
    entry: str
    host: str
    digest: str

    def __post_init__(self):
        if (self.host not in PORTALS or secure_host(self.entry) not in PORTALS
                or not re.fullmatch(r"[0-9a-f]{64}", self.digest)):
            raise ValueError("Invalid session marker.")

    def save(self, directory: Path):
        write_private_json(directory,"landmark.json",vars(self))

    @classmethod
    def load(cls, directory: Path):
        path = directory / "landmark.json"
        if not path.exists():
            return None
        return cls(**json.loads(path.read_text(encoding="utf-8")))
