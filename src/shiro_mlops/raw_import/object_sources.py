"""Where an import lists and reads raw-response objects, and the local copy it keeps of them.

``LocalDirectory`` holds objects as ``shiro_mlops.raw_responses`` lays them out: each file at its
key, its metadata beside it. It is the original on a stack without S3, and the mirror (本機鏡像)
on one with it. No implementation here or in ``s3`` writes to or deletes from the original.
"""

import gzip
import hashlib
import json
import logging
import os
import uuid
import zlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from shiro_mlops.raw_responses.destinations import METADATA_SUFFIX
from shiro_mlops.raw_responses.sources import Source

logger = logging.getLogger(__name__)

# SYNC(src/shiro_mlops/raw_responses/objects.py): CONTENT_SHA256_FIELD, the metadata field of the
# content's SHA-256. Restated, not shared: naming it there would change the fetch Lambda's zip.
CONTENT_SHA256_FIELD = "content-sha256"
_UNFINISHED_PREFIX = ".partial-"


@dataclass(frozen=True)
class ListedObject:
    """One object a listing names; ``etag`` is unquoted and equals the MD5 of the file's bytes."""

    key: str
    etag: str
    size: int


@dataclass(frozen=True)
class StoredObject:
    """An object's bytes and its metadata as stored, which may be missing or malformed."""

    body: bytes
    metadata: Mapping[str, str]


class SourceUnreachableError(Exception):
    """The objects could not be listed or read; the message holds no key, account or URL."""


class ListingFailedError(SourceUnreachableError):
    """The objects of a source could not be listed."""


class ReadFailedError(SourceUnreachableError):
    """A listed object could not be read."""


class UnverifiedObjectError(Exception):
    """The mirror's copy fails its checksum and offline there is no original to replace it."""


class DamagedContentError(Exception):
    """An object's bytes are not the content its metadata records; the message says how."""


class MirrorWriteError(RuntimeError):
    """A downloaded object could not be kept in the mirror, so its source stops there."""


class ObjectSource(Protocol):
    """Lists and reads the objects of the source list's sources, and nothing else."""

    @property
    def offline(self) -> bool:
        """Whether the original is out of reach by request, so no listing can verify anything."""
        ...

    def list_objects(self, source: Source, after: str | None) -> Iterator[ListedObject]:
        """The objects of ``source`` whose key sorts after ``after``, or all, in key order."""
        ...

    def read(self, listed: ListedObject) -> StoredObject:
        """The object's bytes and metadata."""
        ...


# SYNC(src/shiro_mlops/raw_responses/objects.py): object_prefix, how object_key starts. Restated,
# not shared: splitting it out there would change the fetch Lambda's zip.
def object_prefix(source: Source) -> str:
    """The prefix holding exactly the objects of ``source``."""
    return f"source={source.id}/"


class LocalDirectory:
    """Raw responses under ``directory``, read as the original."""

    offline = False

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._ownership_warned = False

    def list_objects(self, source: Source, after: str | None) -> Iterator[ListedObject]:
        """List the files under the source's prefix; a missing ``directory`` is unreachable."""
        if not self.directory.is_dir():
            raise ListingFailedError(f"{self.directory} is not a directory")
        try:
            for key in sorted(self._keys(source)):
                if after is None or key > after:
                    body = self._path(key).read_bytes()
                    yield ListedObject(key, _md5(body), len(body))
        except OSError as error:
            raise ListingFailedError(
                f"cannot list {self.directory}: {type(error).__name__}"
            ) from error

    def read(self, listed: ListedObject) -> StoredObject:
        """Read the file and its sidecar; an absent or malformed sidecar gives empty metadata."""
        stored = self.stored(listed.key)
        if stored is None:
            raise ReadFailedError(f"cannot read {listed.key} in {self.directory}")
        return stored

    def stored(self, key: str) -> StoredObject | None:
        """The object at ``key``, or ``None`` when its file is absent or either file unreadable."""
        path = self._path(key)
        try:
            return StoredObject(path.read_bytes(), _sidecar(path))
        except OSError:
            return None

    def keep(self, key: str, stored: StoredObject) -> None:
        """Store the object at ``key``, replacing a different copy and leaving an equal one alone.

        The sidecar goes first: stopping in between leaves a copy that fails its checksum and is
        downloaded again, never a file that lacks its metadata.

        What root adds here, folders included, goes to the owner of the folder it is added to.
        The Dagster container imports as root, and the host's user, who owns ``DATA_DIR``, keeps
        objects in the same mirror when freezing. Where the owner cannot be set, the object is
        kept all the same and one warning says so.
        """
        path = self._path(key)
        sidecar = json.dumps(dict(stored.metadata), indent=2, sort_keys=True) + "\n"
        try:
            self._make_folder(path.parent)
            self._replace_if_different(Path(f"{path}{METADATA_SUFFIX}"), sidecar.encode("utf-8"))
            self._replace_if_different(path, stored.body)
        except OSError as error:
            raise MirrorWriteError(
                f"cannot keep {key} in the mirror {self.directory}: {error}. If permission "
                "is denied, root may have made some of its folders; give them to the owner of "
                f"{self.directory.parent}"
            ) from error

    def _keys(self, source: Source) -> Iterator[str]:
        for folder, _, names in os.walk(self.directory / object_prefix(source), onerror=_reraise):
            for name in names:
                if not name.endswith(METADATA_SUFFIX) and not name.startswith(_UNFINISHED_PREFIX):
                    yield (Path(folder) / name).relative_to(self.directory).as_posix()

    def _make_folder(self, folder: Path) -> None:
        if folder.is_dir():
            return
        self._make_folder(folder.parent)
        folder.mkdir(exist_ok=True)
        self._give_to_the_owner_of_its_folder(folder)

    def _replace_if_different(self, path: Path, content: bytes) -> None:
        if path.is_file() and path.read_bytes() == content:
            return
        # WHY-NOT(temporary): written with write_bytes, not tempfile, whose files only their owner
        # can read; the host's user must read what root wrote even where it cannot be given away.
        temporary = path.with_name(f"{_UNFINISHED_PREFIX}{uuid.uuid4().hex}")
        try:
            temporary.write_bytes(content)
            self._give_to_the_owner_of_its_folder(temporary)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _give_to_the_owner_of_its_folder(self, added: Path) -> None:
        if os.geteuid() != 0:
            return
        owner = added.parent.stat()
        try:
            os.chown(added, owner.st_uid, owner.st_gid)
        except OSError as error:
            if not self._ownership_warned:
                logger.warning(
                    "Folders root adds to the mirror %s stay root's, and only root can add to those: %s",
                    self.directory,
                    error,
                )
            self._ownership_warned = True

    def _path(self, key: str) -> Path:
        path = (self.directory / key).resolve()
        if not path.is_relative_to(self.directory.resolve()):
            raise ValueError(f"object key {key!r} leaves the directory")
        return path


class OfflineMirror(LocalDirectory):
    """The mirror read alone, by request, on a stack whose original is S3.

    Only copies whose content matches their metadata are read. What is missing or damaged here
    may exist in S3, so nothing listed from here verifies a source.
    """

    offline = True

    def read(self, listed: ListedObject) -> StoredObject:
        """Read a copy that passes its checksum; another raises ``UnverifiedObjectError``."""
        stored = super().read(listed)
        if not content_matches_metadata(stored):
            raise UnverifiedObjectError(listed.key)
        return stored


class MirroredSource:
    """``original``, read through a mirror that keeps every object downloaded from it."""

    def __init__(self, original: ObjectSource, mirror: LocalDirectory) -> None:
        self._original = original
        self._mirror = mirror

    @property
    def offline(self) -> bool:
        return self._original.offline

    def list_objects(self, source: Source, after: str | None) -> Iterator[ListedObject]:
        """The original's listing; the mirror never stands in for it."""
        return self._original.list_objects(source, after)

    def read(self, listed: ListedObject) -> StoredObject:
        """The mirror's copy if it matches its metadata and the listing, else the original's."""
        mirrored = self._mirror.stored(listed.key)
        if (
            mirrored is not None
            and _md5(mirrored.body) == listed.etag
            and content_matches_metadata(mirrored)
        ):
            return mirrored
        downloaded = self._original.read(listed)
        self._mirror.keep(listed.key, downloaded)
        return downloaded


def verified_content(stored: StoredObject) -> bytes:
    """The decompressed bytes; raise ``DamagedContentError`` unless the metadata records their SHA-256."""
    try:
        raw = gzip.decompress(stored.body)
    except (OSError, EOFError, zlib.error) as error:
        raise DamagedContentError(f"cannot decompress: {error}") from error
    digest = hashlib.sha256(raw).hexdigest()
    recorded = stored.metadata.get(CONTENT_SHA256_FIELD)
    if digest != recorded:
        raise DamagedContentError(f"content SHA-256 is {digest}, metadata records {recorded}")
    return raw


def content_matches_metadata(stored: StoredObject) -> bool:
    """Whether ``verified_content`` accepts the object."""
    try:
        verified_content(stored)
    except DamagedContentError:
        return False
    return True


def _md5(body: bytes) -> str:
    return hashlib.md5(body, usedforsecurity=False).hexdigest()


def _sidecar(path: Path) -> dict[str, str]:
    """The metadata beside ``path``, empty when absent or malformed; failing to read it raises."""
    try:
        document = json.loads(Path(f"{path}{METADATA_SUFFIX}").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(document, dict):
        return {}
    return {name: value for name, value in document.items() if isinstance(value, str)}


def _reraise(error: OSError) -> None:
    """``os.walk`` skips folders it cannot list unless told otherwise; an absent prefix is empty."""
    if not isinstance(error, FileNotFoundError):
        raise error
