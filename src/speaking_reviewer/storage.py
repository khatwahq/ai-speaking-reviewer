"""Audio storage on the service's own disk. Paths are built from UUIDs only; nothing user-supplied reaches the path."""

import hashlib
import uuid
from pathlib import Path

from speaking_reviewer.config import get_settings


class AudioStorage:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    def _resolve(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("path escapes the audio root")
        return path

    def save(self, tenant_id: uuid.UUID, assessment_id: uuid.UUID, data: bytes, ext: str = "bin") -> tuple[str, str]:
        """Write the recording; returns (relative path, sha256)."""
        relative = f"{tenant_id}/{assessment_id}.{ext}"
        path = self._resolve(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        return relative, hashlib.sha256(data).hexdigest()

    def path(self, relative: str) -> Path:
        """Absolute path of a stored recording (raises ValueError if it would leave the audio root)."""
        return self._resolve(relative)

    def read(self, relative: str) -> bytes:
        return self._resolve(relative).read_bytes()

    def delete(self, relative: str) -> None:
        self._resolve(relative).unlink(missing_ok=True)


def get_storage() -> AudioStorage:
    return AudioStorage(get_settings().audio_dir)
