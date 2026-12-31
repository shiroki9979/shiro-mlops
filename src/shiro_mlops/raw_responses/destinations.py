"""Where raw-response objects are written, once each; the local directory implementation."""

import json
import os
import tempfile
from pathlib import Path
from typing import Protocol

from shiro_mlops.raw_responses.objects import ObjectMetadata, RawResponseObject

METADATA_SUFFIX = ".metadata.json"


class ObjectExistsError(Exception):
    """An object already exists under the key; it was left as it was."""

    def __init__(self, key: str) -> None:
        super().__init__(f"an object already exists at {key}; it was not overwritten")
        self.key = key


class Destination(Protocol):
    """Writes each key at most once and raises ``ObjectExistsError`` for a key already taken."""

    def put(self, obj: RawResponseObject) -> None:
        """Store the object's body and metadata under its key."""
        ...


class LocalDirectoryDestination:
    """Objects as files at their key under ``directory``, each with a JSON metadata sidecar.

    The sidecar is published before the object, both by exclusive hard links of fully written
    temporary files, so an object that exists always has complete metadata beside it.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def put(self, obj: RawResponseObject) -> None:
        """Write the sidecar, then the object; either one existing fails the write."""
        path = self._path(obj.key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise ObjectExistsError(obj.key)
        sidecar = json.dumps(obj.metadata.to_mapping(), indent=2, sort_keys=True) + "\n"
        _create_exclusively(Path(f"{path}{METADATA_SUFFIX}"), sidecar.encode("ascii"), obj.key)
        _create_exclusively(path, obj.body, obj.key)

    def read_metadata(self, key: str) -> ObjectMetadata:
        """The metadata written beside the object at ``key``."""
        sidecar = Path(f"{self._path(key)}{METADATA_SUFFIX}")
        return ObjectMetadata.from_mapping(json.loads(sidecar.read_text(encoding="ascii")))

    def _path(self, key: str) -> Path:
        directory = self.directory.resolve()
        path = (directory / key).resolve()
        if not path.is_relative_to(directory) or path == directory:
            raise ValueError(f"object key {key!r} leaves the destination directory")
        return path


def _create_exclusively(path: Path, content: bytes, key: str) -> None:
    """Publish ``content`` at ``path`` complete or not at all, failing if ``path`` exists."""
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".partial-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise ObjectExistsError(key) from None
    finally:
        os.unlink(temporary)
