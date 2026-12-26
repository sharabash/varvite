#!/usr/bin/env python3
"""Varvite: incremental, deduplicated, verified snapshots of a folder. One file, standard library only, Python 3.14+.

    store = varvite.Store("~/backups/run-data")
    snap = store.create("~/experiments/run-42", label="before cleaning")   # returns only after reading the backup back
    store.verify(snap.id)
    store.restore(snap.id, "~/restored/run-42")                            # a new folder; never overwrites

A varve is the layer of sediment a lake lays down in one year; varvite is the rock a stack of them becomes. Here each layer
holds only what is new, and together they keep the whole record. README.md describes the format, what is guaranteed and what is not kept.
"""
import argparse
import contextlib
import datetime
import errno
import fcntl
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import unicodedata
import warnings
from collections import defaultdict
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

try:
    from compression import zstd
except ImportError:
    raise ImportError("Varvite needs Python 3.14 or newer, which has Zstandard built in.") from None

__all__ = ["Store", "Snapshot", "VarviteError", "SourceChanged", "Damaged", "NotFound", "Busy"]

FORMAT = 1
BLOCK = 8 << 20       # a file is kept in pieces of this size, so a change inside a large file stores one piece, not the file
PACK = 128 << 20      # uncompressed size at which a pack is closed; a pack is in memory while it is made
WINDOW = 27           # log2 of how far back zstd looks for repetition: a whole pack. This is where near-copies vanish.
EXTRA = 1100          # what a piece takes in a pack besides its bytes, at most: its tar header, padding and line in the index
TRIES = 5             # how often something that changes while it is read is read again
README = """This folder is a Varvite store: snapshots of a folder that share their contents. Varvite is one Python file; nothing here needs it.

packs/<sha256 of the file>.tar.zst         tar archives. index.json lists the pieces inside; data/<sha256> is one piece.
snapshots/<time>-<sha256 of the file>.jsonl.zst   line 1 describes the snapshot, each further line one path in it.

A file is its "blocks" joined in order. Without "blocks" it is the single piece named by its "sha256"; a file of size 0 has none.

Check a file here:     shasum -a 256 FILE                 (sha256sum FILE on Linux; must equal the name)
Read a snapshot:       zstd -dc snapshots/NAME | less
Unpack a pack:         zstd -dc --long=27 packs/NAME | tar xf -
"""


class VarviteError(Exception):
    pass


class SourceChanged(VarviteError):
    """A file kept changing while it was read, so no consistent copy of it exists. No snapshot was made."""


class Damaged(VarviteError):
    """Something in the store no longer has the contents its name promises. `problems` lists what is affected."""

    def __init__(self, problems):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__("; ".join(self.problems[:5]) + (f"; and {len(self.problems) - 5} more" if len(self.problems) > 5 else ""))


class NotFound(VarviteError):
    pass


class Busy(VarviteError):
    """Another process is writing to the store."""


@dataclass(frozen=True)
class Snapshot:
    id: str
    created: datetime.datetime
    label: str
    source: Path
    files: int
    bytes: int
    manifest: Path
    new_bytes: int = 0             # set by create(): contents the store did not have yet
    stored_bytes: int = 0          # set by create(): what they and the list of paths take on disk
    damaged: tuple = ()            # set by create() and verify(): names of damaged packs in the store that this snapshot can do without
    inexact: tuple = ()            # set by restore(): paths whose permissions, time or spelling the destination could not hold exactly
    _entries: dict = field(default=None, repr=False, compare=False)

    def entries(self):
        """Path in the snapshot -> what is recorded about it."""
        if self._entries is None:
            object.__setattr__(self, "_entries", {e["path"]: e for e in _read_manifest(self.manifest)[1]})
        return self._entries

    def covers(self, path):
        """Whether replacing this path of the source now would lose nothing: its present bytes are in the snapshot, or nothing is there."""
        path = Path(path)
        path = Path(os.path.realpath(path.parent), path.name)
        entry = self.entries().get(path.relative_to(self.source).as_posix())
        try:
            seen = _capture(path, "")
        except SourceChanged:
            return False
        if seen is None:
            return not os.path.lexists(path)
        return bool(entry) and entry["kind"] == "file" and entry["sha256"] == seen["sha256"]


# --- files on disk ---------------------------------------------------------------------------------------------

def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _settle(fd):
    """Force the file to the disk itself, not only to the drive's cache."""
    if sys.platform == "darwin":
        with contextlib.suppress(OSError):
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
    os.fsync(fd)


def _settle_folder(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_disk(path):
    """Open for reading from the disk rather than from memory, as far as the system allows: a check must see what is stored."""
    f = open(path, "rb")
    if hasattr(fcntl, "F_NOCACHE"):
        fcntl.fcntl(f.fileno(), fcntl.F_NOCACHE, 1)
    elif hasattr(os, "posix_fadvise"):
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    return f


def _file_hash(path):
    with _open_disk(path) as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _named_by_contents(path):
    """Whether the file still has the contents its name promises."""
    return _file_hash(path) == path.name.partition(".")[0].rpartition("-")[2]


def _state(s):
    return s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


# Below, `within` is an open folder that a path is relative to. By way of it, a parent folder that is moved or replaced by a link
# in the meantime changes nothing: the names are still looked up in the folder that was opened.

@contextlib.contextmanager
def _folder(path, within=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=within)
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _folder_below(top, rel):
    with contextlib.ExitStack() as opened:
        here = opened.enter_context(_folder(top))
        for name in rel.split("/") if rel != "." else ():
            here = opened.enter_context(_folder(name, here))
        yield here


def _open_regular(path, within=None):
    """The regular file at a path, open for reading. None when there is none: it is gone, or something else has taken its place."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=within)
    except OSError as problem:
        if problem.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO, errno.EOPNOTSUPP):  # gone, gone, a link, a socket
            return None
        raise
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return open(fd, "rb")
    os.close(fd)
    return None


def _capture(path, rel, within=None):
    """What a regular file holds, from one read during which it did not change. None when no regular file is there."""
    for attempt in range(TRIES):
        if not (f := _open_regular(path, within)):
            return None
        with f:
            before = os.fstat(f.fileno())
            whole, blocks, size = hashlib.sha256(), [], 0
            while data := f.read(BLOCK):
                blocks.append(_hash(data))
                size += len(data)
                if before.st_size > BLOCK:
                    whole.update(data)
            if _state(before) == _state(os.fstat(f.fileno())) and size == before.st_size:
                entry = {"path": rel, "kind": "file", "mode": stat.S_IMODE(before.st_mode), "mtime_ns": before.st_mtime_ns, "size": size,
                         "sha256": whole.hexdigest() if len(blocks) != 1 else blocks[0]}
                return {**entry, "blocks": blocks} if len(blocks) > 1 else entry
        time.sleep(0.05 * (attempt + 1))
    raise SourceChanged(f"{rel or path} kept changing while it was read")


def _listed(patterns):
    """One path or pattern may be given as a plain string; without this it would be read letter by letter."""
    return (os.fspath(patterns),) if isinstance(patterns, (str, os.PathLike)) else tuple(map(os.fspath, patterns))


def _pieces(entry):
    return entry.get("blocks") or ([entry["sha256"]] if entry.get("size") else [])


def _scan(path, rel=".", exclude=(), within=None):
    """What is at a path, and everything below it, parents first. Links are recorded, never followed. Nothing there: an empty list."""
    for _ in range(TRIES):
        try:
            s = os.lstat(path, dir_fd=within)
        except (FileNotFoundError, NotADirectoryError):
            return []
        try:
            if stat.S_ISDIR(s.st_mode):
                if found := _scan_folder(path, rel, exclude, within):
                    return found
                continue
            if stat.S_ISLNK(s.st_mode):
                return [{"path": rel, "kind": "link", "target": os.readlink(path, dir_fd=within), "mtime_ns": s.st_mtime_ns}]
            if not stat.S_ISREG(s.st_mode):
                raise VarviteError(f"{rel} is a device, socket or pipe, which a snapshot cannot hold")
            if entry := _capture(path, rel, within):
                return [entry]
        except OSError as problem:
            if problem.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EINVAL):
                raise
        # It was replaced by something of another kind since the look at it: look again.
    raise SourceChanged(f"{rel} kept changing its kind while it was read")


def _scan_folder(path, rel, exclude, within):
    """A folder and everything below it. An empty list when it was moved away while it was read."""
    with _folder(path, within) as here:
        s = os.fstat(here)
        below = _scan_names(here, rel, exclude)
        if not os.path.samestat(s, os.stat(path, dir_fd=within, follow_symlinks=False)):
            return []
    return [{"path": rel, "kind": "dir", "mode": stat.S_IMODE(s.st_mode), "mtime_ns": s.st_mtime_ns}, *below]


def _scan_names(here, rel, exclude, skip=lambda child: False):
    """Everything in an open folder, but for the paths to skip."""
    below = {}
    for attempt in range(TRIES):
        gone = False
        for name in os.listdir(here):
            child = name if rel == "." else f"{rel}/{name}"
            if name in below or skip(child) or any(PurePosixPath(child).full_match(pattern) for pattern in exclude):
                continue
            if found := _scan(name, child, exclude, here):
                below[name] = found
            else:
                gone = True
        if not gone:
            return [e for name in sorted(below) for e in below[name]]
        time.sleep(0.01 * attempt)  # a listed name is gone. It may be here under a new name, so list the folder again
    raise SourceChanged(f"the names in {rel} kept changing while it was read")


def _scan_again(tree, changed, entries, exclude):
    """The entries, with the changed paths looked up again. The folder of each is listed again, since what was there may now have
    another name. What is known of the rest of that folder is not read again."""
    changed, fresh = set(changed), []
    for folder in {rel.rpartition("/")[0] or "." for rel in changed}:
        while True:
            try:
                with _folder_below(tree, folder) as here:
                    fresh += _scan_names(here, folder, exclude, skip=lambda child: child in entries and child not in changed)
                break
            except OSError as problem:
                if problem.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise
                if folder == ".":
                    raise SourceChanged(f"{tree} is gone, or is no longer a folder") from None
                changed.add(folder)  # the folder is gone too, so look through the one it was in
                folder = folder.rpartition("/")[0] or "."
    return {path: e for path, e in entries.items() if not _covered(path, changed)} | {e["path"]: e for e in fresh}


def _covered(path, chosen):
    """Whether a path is one of the chosen paths or lies below one."""
    parts = path.split("/")
    return "." in chosen or any("/".join(parts[:n]) in chosen for n in range(1, len(parts) + 1))


# --- packs and manifests -----------------------------------------------------------------------------------------

BROKEN = (zstd.ZstdError, tarfile.TarError, EOFError, ValueError, KeyError, TypeError, AttributeError)


@contextlib.contextmanager
def _unpacked(path):
    with _open_disk(path) as raw, zstd.ZstdFile(raw, "rb", options={zstd.DecompressionParameter.window_log_max: WINDOW}) as f:
        yield f


def _members(path):
    """The index of a pack, then (hash, bytes) for each piece, each checked against its name."""
    try:
        with _unpacked(path) as f, tarfile.open(fileobj=f, mode="r|") as tar:
            first = tar.next()
            index = json.loads(tar.extractfile(first).read())["blocks"]
            yield index
            left = dict(index)
            while member := tar.next():
                data = tar.extractfile(member).read()
                name = member.name.removeprefix("data/")
                if _hash(data) != name or left.pop(name) != len(data):
                    raise ValueError(f"piece {name[:12]} has other contents")
                yield name, data
            if left:
                raise ValueError(f"{len(left)} pieces are missing")
    except BROKEN as problem:
        raise Damaged(f"pack {path.name[:12]}: {problem}") from problem


def _read_manifest(path, header_only=False):
    try:
        if not _named_by_contents(path):
            raise ValueError("the file has changed since it was written")
        with _unpacked(path) as f:
            header = json.loads(f.readline())
            if header["format"] > FORMAT:
                raise VarviteError(f"{path.name} was written by a newer Varvite (format {header['format']})")
            return header, [] if header_only else [json.loads(line) for line in f]
    except BROKEN as problem:
        raise Damaged(f"snapshot {path.name[:26]}: {problem}") from problem


def _checked_paths(entries):
    """Refuse a list of paths that could write outside the folder being restored, or into a place it does not itself create."""
    folders = set()
    for e in entries:
        path, parent = e["path"], e["path"].rpartition("/")[0] or "."
        if path != "." and (path.startswith("/") or "\0" in path or {"", ".", ".."} & set(path.split("/")) or parent not in folders):
            raise Damaged(f"unsafe path in the snapshot: {path!r}")
        if e["kind"] == "dir":
            folders.add(path)
    if not folders:
        raise Damaged("the snapshot lists no folder")
    return entries


class Store:
    def __init__(self, root, *, level=10):
        self.root = Path(os.path.realpath(Path(root).expanduser()))
        self.packs, self.manifests, self._tmp = self.root / "packs", self.root / "snapshots", self.root / "tmp"
        self.level = level

    # writing

    def create(self, tree, *, label="", exclude=(), created=None, wait=60):
        """Take a snapshot of a folder. Returns once every piece it needs has been read back from the disk and checked.

        Each file is captured whole, at one moment; different files may be captured at different moments. `exclude` leaves out
        paths that match a pattern such as "cache" or "**/*.tmp", and the snapshot records the patterns. `created` dates an
        older backup that is being brought in. Waits up to `wait` seconds for another writer.
        """
        tree, exclude = Path(tree).expanduser().resolve(strict=True), _listed(exclude)
        if not tree.is_dir():
            raise NotADirectoryError(tree)
        if self.root == tree or tree in self.root.parents or self.root in tree.parents:
            raise ValueError("The store and the folder it backs up must not contain each other")
        with self._writing(wait):
            entries = {e["path"]: e for e in _scan(tree, exclude=exclude)}
            if not entries or entries["."]["kind"] != "dir":
                raise SourceChanged(f"{tree} is gone, or is no longer a folder")
            sound, damaged = self._sound_packs({p for e in entries.values() for p in _pieces(e)})
            known, new_bytes, stored = set(sound), 0, 0
            for _ in range(TRIES):
                missing = {}
                for e in entries.values():
                    for i, piece in enumerate(_pieces(e)):
                        if piece not in known:
                            missing.setdefault(piece, (e["path"], i * BLOCK, min(BLOCK, e["size"] - i * BLOCK)))
                changed = set()
                for pack, index in self._pack(tree, missing, changed):
                    known |= set(index)
                    new_bytes += sum(index.values())
                    stored += pack.stat().st_size
                if not changed:
                    break
                entries = _scan_again(tree, changed, entries, exclude)  # they changed before their new pieces were stored
            else:
                raise SourceChanged(f"{len(changed)} files kept changing, such as {tree / min(changed)}")
            return self._publish(tree, sorted(entries.values(), key=lambda e: _tree_order(e["path"])), label, created,
                                 exclude, new_bytes, stored, tuple(damaged))

    @contextlib.contextmanager
    def _writing(self, wait):
        for folder in (self.root, self.packs, self.manifests, self._tmp):
            folder.mkdir(mode=0o700, parents=folder == self.root, exist_ok=True)
            if folder.is_symlink():
                raise VarviteError(f"{folder} is a link; a store keeps its files inside itself")
        with open(os.open(self.root / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), "rb") as lock:
            end = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise Busy(f"{self.root} is being written to by another process") from None
                    time.sleep(0.1)
            for kind in ("pack-*", "snapshot-*", "README.txt-*"):  # left by a writer that was killed; the lock says none is alive
                for leftover in self._tmp.glob(kind):
                    leftover.unlink()
            if not (self.root / "README.txt").exists():
                self._write("README.txt", lambda f: f.write(README.encode()), lambda path, digest: self.root / "README.txt")
            yield

    def _write(self, kind, fill, target):
        """Write a file under a temporary name, force it to disk, and give it its final name. target(path, digest) checks it first."""
        fd, name = tempfile.mkstemp(prefix=kind + "-", dir=self._tmp)
        path = Path(name)
        try:
            with open(fd, "wb") as f:
                fill(f)
                f.flush()
                _settle(f.fileno())
            final = target(path, _file_hash(path))
            os.replace(path, final)  # the name is the contents, so replacing can only repair
            _settle_folder(final.parent)
            return final
        finally:
            path.unlink(missing_ok=True)

    def _zstd(self, f):
        p = zstd.CompressionParameter
        return zstd.ZstdFile(f, "wb", options={p.compression_level: self.level, p.window_log: WINDOW,
                                               p.enable_long_distance_matching: 1, p.checksum_flag: 1})

    def _pack(self, tree, missing, changed):
        """Store the missing pieces, yielding (pack, its index). A file that no longer has the piece goes into `changed`."""
        batch, held = {}, 0
        # Files of one name are often versions of one another; next to each other in a pack, only their differences take space.
        order = sorted(missing.items(), key=lambda m: (m[1][0].rpartition("/")[2], m[1][2], m[1][0], m[1][1]))
        for piece, (rel, offset, size) in order:
            data = b""
            if f := _open_regular(tree / rel):
                with f:
                    f.seek(offset)
                    data = f.read(size)
            if _hash(data) != piece:
                changed.add(rel)
                continue
            if held + size + EXTRA > PACK and batch:
                yield self._store_pack(batch)
                batch, held = {}, 0
            batch[piece], held = data, held + size + EXTRA
        if batch:
            yield self._store_pack(batch)

    def _store_pack(self, batch):
        index = {piece: len(data) for piece, data in batch.items()}

        def fill(f):
            with self._zstd(f) as z, tarfile.open(fileobj=z, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
                for name, data in [("index.json", json.dumps({"format": FORMAT, "blocks": index}).encode()),
                                   *(("data/" + piece, data) for piece, data in batch.items())]:
                    info = tarfile.TarInfo(name)
                    info.size, info.mode = len(data), 0o600
                    tar.addfile(info, io.BytesIO(data))

        def checked(path, digest):
            pieces = _members(path)  # read it back and check every piece before it may count as stored
            if next(pieces) != index:
                raise Damaged("the disk returned another pack than the one just written")
            for _ in pieces:
                pass
            return self.packs / f"{digest}.tar.zst"

        return self._write("pack", fill, checked), index

    def _publish(self, tree, entries, label, created, exclude, new_bytes, stored, damaged):
        _checked_paths(entries)
        created = (created or datetime.datetime.now()).astimezone()  # a time without a zone is local
        files = [e for e in entries if e["kind"] == "file"]
        header = {"format": FORMAT, "created": created.isoformat(), "label": label, "source": str(tree), "exclude": list(exclude),
                  "files": len(files), "bytes": sum(e["size"] for e in files)}

        def fill(f):
            with self._zstd(f) as z:
                for line in (header, *entries):
                    z.write(json.dumps(line, separators=(",", ":")).encode() + b"\n")

        def checked(path, digest):
            final = self.manifests / f"{created:%Y-%m-%d-%H%M%S}-{digest}.jsonl.zst"
            with _unpacked(path) as f:
                if [json.loads(line) for line in f] != [header, *entries]:
                    raise Damaged("the list of paths did not read back as written")
            return final

        final = self._write("snapshot", fill, checked)
        return self._snapshot(final, header, new_bytes=new_bytes, stored_bytes=stored + final.stat().st_size, damaged=damaged)

    # reading

    # Names that start with a dot are not ours: on some disks macOS puts a ._ file beside every file.

    def _index(self):
        """(piece -> packs that list it, packs whose index cannot be read)."""
        where, unreadable = defaultdict(list), []
        for path in sorted(self.packs.glob("[!.]*.tar.zst")):
            pieces = _members(path)
            try:
                for piece in next(pieces):
                    where[piece].append(path)
            except Damaged:
                unreadable.append(path)
            finally:
                pieces.close()
        return where, unreadable

    def _sound_packs(self, needed):
        """(needed piece -> a pack that has it and still has the bytes it was checked with, names of packs that do not).

        The name of a pack is the hash of its bytes, and those bytes were unpacked and checked before the pack got its name.
        The same bytes unpack to the same pieces, so hashing the pack again proves them, without unpacking."""
        where, unreadable = self._index()
        sound = {path: _named_by_contents(path) for path in {p for piece in needed for p in where.get(piece, ())}}
        found = {piece: pack for piece in needed if (pack := next((p for p in where.get(piece, ()) if sound[p]), None))}
        return found, [p.name for p in unreadable] + sorted(p.name for p, good in sound.items() if not good)

    def _snapshot(self, path, header, **more):
        stamp, _, digest = path.name.partition(".")[0].rpartition("-")
        return Snapshot(f"{stamp}-{digest[:8]}", datetime.datetime.fromisoformat(header["created"]), header["label"], Path(header["source"]),
                        header["files"], header["bytes"], path, **more)

    def _survey(self):
        """(readable snapshots, oldest first; path of each unreadable one -> what is wrong with it)."""
        if not self.manifests.is_dir():
            raise NotFound(f"there is no store at {self.root}")
        found, unreadable = [], {}
        for path in sorted(self.manifests.glob("[!.]*.jsonl.zst")):
            try:
                found.append(self._snapshot(path, _read_manifest(path, header_only=True)[0]))
            except Damaged as problem:
                unreadable[path] = str(problem)
        return sorted(found, key=lambda s: (s.created, s.id)), unreadable

    def snapshots(self):
        """All snapshots that can be read, oldest first. verify() also reports those that cannot."""
        return self._survey()[0]

    def get(self, id):
        """The snapshot with this id, or the only one whose id starts with it. 'latest' is the newest."""
        if id == "latest":
            found, unreadable = self._survey()
            if newer := [why for path, why in unreadable.items() if not found or _may_be_newer(path, found[-1])]:
                raise Damaged([*newer, f"the newest one that can be read is {found[-1].id}; ask for it by that id" if found else "no other is left"])
            if found:
                return found[-1]
        paths = [p for p in self.manifests.glob("[!.]*.jsonl.zst") if p.name.startswith(id)]
        if len(paths) == 1:
            return self._snapshot(paths[0], _read_manifest(paths[0], header_only=True)[0])
        raise NotFound(f"{len(paths)} snapshots in {self.root} start with {id!r}" if paths else f"no snapshot {id!r} in {self.root}")

    def verify(self, id=None):
        """Read one snapshot, or the whole store, back from the disk and check every piece. Returns the snapshots; raises Damaged.

        One snapshot's list of paths is in memory at a time, and each pack is unpacked once however many snapshots need it."""
        chosen, lost_lists = ([self.get(id)], {}) if id else self._survey()
        where, unreadable = self._index()
        problems, broken, sound = list(lost_lists.values()), {path.name: f"pack {path.name[:12]} cannot be read" for path in unreadable}, {}

        def whole(pack):
            if pack not in sound:
                try:
                    if not _named_by_contents(pack):
                        raise Damaged(f"pack {pack.name[:12]} has changed since it was written")
                    for _ in _members(pack):
                        pass
                    sound[pack] = True
                except Damaged as problem:
                    broken[pack.name] = str(problem)
                    sound[pack] = False
            return sound[pack]

        for pack in () if id else sorted({p for packs in where.values() for p in packs}):
            whole(pack)
        for snap in chosen:
            try:
                entries = _checked_paths(_read_manifest(snap.manifest)[1])
            except Damaged as problem:
                problems += problem.problems
                continue
            lost = [e["path"] for e in entries if not all(any(whole(pack) for pack in where.get(p, ())) for p in _pieces(e))]
            if lost:
                problems.append(f"snapshot {snap.id}: {len(lost)} files cannot be restored, such as {lost[0]}")
        if problems or broken and not chosen:  # without a snapshot, nothing shows that a damaged pack is not needed
            raise Damaged([*problems, *broken.values()])
        return [replace(snap, damaged=tuple(sorted(broken))) for snap in chosen]

    def restore(self, id, destination, *, only=()):
        """Write a snapshot out as a new folder. `only` limits it to some of its paths. Never overwrites.

        Every file is written in full, so none shares anything with another or with the store. The folder gets its name only
        after everything in it has been read back and compared with the snapshot. Contents must match exactly. Permissions, times or spellings
        that the destination cannot hold, such as on a USB stick, are named in `inexact` of the snapshot returned."""
        snap = self.get(id)
        final = Path(os.path.abspath(Path(destination).expanduser()))
        if os.path.lexists(final):
            raise FileExistsError(errno.EEXIST, "Varvite never overwrites; choose a new folder", str(final))
        entries = _choose(_checked_paths(_read_manifest(snap.manifest)[1]), [o.strip("/") for o in _listed(only)], snap.id)
        size = sum(e.get("size", 0) for e in entries)
        if shutil.disk_usage(final.parent).free < size + 4096 * len(entries):
            raise OSError(errno.ENOSPC, f"the snapshot needs {size} bytes", str(final.parent))
        stage = Path(tempfile.mkdtemp(prefix=".varvite-", dir=final.parent))
        try:
            self._fill(stage / "tree", entries)
            restored = _by_our_names(_scan(stage / "tree"), {e["path"] for e in entries})
            facts = lambda e: e and {k: v for k, v in e.items() if k not in ("path", "mode", "mtime_ns")}
            wanted = {e["path"]: e for e in entries}
            if differ := sorted(p for p in wanted.keys() | restored.keys() if facts(wanted.get(p)) != facts(restored.get(p))):
                raise VarviteError(f"the restored folder differs from the snapshot in {len(differ)} paths, such as {differ[0]}")
            inexact = tuple(e["path"] for e in entries if e != restored[e["path"]])
            if os.path.lexists(final):
                raise FileExistsError(errno.EEXIST, "appeared while restoring", str(final))
            os.chmod(stage / "tree", entries[0]["mode"] | 0o700)  # moving a folder needs leave to write in it
            os.rename(stage / "tree", final)  # a rename of a folder can replace nothing but an empty folder
            _dress(final, entries[0])
            _settle_folder(final.parent)
        finally:
            _discard(stage)
        return replace(snap, inexact=inexact)

    def _fill(self, top, entries):
        wanted = defaultdict(list)  # piece -> every place it belongs
        for e in entries:
            path = top / e["path"]
            try:
                if e["kind"] == "dir":
                    path.mkdir(mode=0o700)
                elif e["kind"] == "file":
                    with open(path, "xb") as f:
                        f.truncate(e["size"])
            except FileExistsError:
                raise VarviteError(f"this disk cannot hold {e['path']} beside another name that differs only in case or spelling") from None
            if e["kind"] == "file":
                for i, piece in enumerate(_pieces(e)):
                    wanted[piece].append((path, i * BLOCK))
        where, damaged = self._sound_packs(set(wanted))
        if lost := {str(places[0][0].relative_to(top)) for piece, places in wanted.items() if piece not in where}:
            raise Damaged([f"cannot restore {path}" for path in sorted(lost)] + [f"pack {name[:12]} is damaged" for name in damaged])
        for pack in dict.fromkeys(where.values()):
            pieces = _members(pack)
            next(pieces)
            for piece, data in pieces:
                for path, offset in wanted.pop(piece, ()):
                    with open(path, "r+b") as f:
                        f.seek(offset)
                        f.write(data)
        for e in entries:
            if e["kind"] == "link":
                os.symlink(e["target"], top / e["path"])
        for e in reversed(entries):  # contents before their folder, whose time they would change
            _dress(top / e["path"], e)
        for e in entries:
            if e["kind"] == "file":
                with open(top / e["path"], "rb") as f:
                    os.fsync(f.fileno())


def _dress(path, entry):
    """Set permissions and time as recorded. Where the destination refuses, the comparison that follows sees it."""
    if entry["kind"] != "link":
        with contextlib.suppress(OSError):
            os.chmod(path, entry["mode"])
    with contextlib.suppress(OSError):
        os.utime(path, ns=(entry["mtime_ns"],) * 2, follow_symlinks=False)


def _by_our_names(found, names):
    """A restored folder as scanned, by the names the snapshot has. Some disks spell é as e and a separate mark, and on some macOS
    puts a ._ file beside a file, for the attributes that the disk has no place for: those are left out."""
    spelled = {unicodedata.normalize("NFC", name): name for name in names}
    ours = lambda path: path if path in names else spelled.get(unicodedata.normalize("NFC", path))
    result = {}
    for e in found:
        folder, slash, name = e["path"].rpartition("/")
        if path := ours(e["path"]):
            result[path] = e
        elif not (name.startswith("._") and ours(folder + slash + name[2:])):
            result[e["path"]] = e
    return result


def _discard(folder):
    """Remove a folder of ours. Where macOS keeps ._ files, removing one file can remove or bring back another, so it may take a few goes."""
    for _ in range(TRIES):
        for path, folders, _ in os.walk(folder):
            for name in folders:
                if not os.path.islink(os.path.join(path, name)):
                    with contextlib.suppress(OSError):
                        os.chmod(os.path.join(path, name), 0o700)
        shutil.rmtree(folder, ignore_errors=True)
        if not os.path.lexists(folder):
            return
    warnings.warn(f"could not remove {folder}, which is no longer needed")


def _may_be_newer(path, snapshot):
    """Whether a file in snapshots/, which cannot be read, may hold a newer snapshot than this one. Its name gives a local time,
    which a change of time zone moves by up to 26 hours, so within that it may."""
    try:
        return datetime.datetime.strptime(path.name[:17], "%Y-%m-%d-%H%M%S") > snapshot.created.replace(tzinfo=None) - datetime.timedelta(hours=27)
    except ValueError:
        return True


def _tree_order(path):
    return [] if path == "." else path.split("/")


def _choose(entries, only, id):
    """The entries at or below the chosen paths, with the folders that lead to them."""
    if not only or "." in only:
        return entries
    paths = {e["path"] for e in entries}
    if unknown := [o for o in only if o not in paths]:
        raise NotFound(f"{unknown[0]!r} is not in snapshot {id}")
    leading = {"."} | {"/".join(o.split("/")[:n]) for o in only for n in range(1, o.count("/") + 1)}
    return [e for e in entries if e["path"] in leading or _covered(e["path"], only)]


# --- command line -----------------------------------------------------------------------------------------------

def _size(n):
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" or n >= 100 else f"{n:.1f} {unit}"
        n /= 1000


def _line(s):
    return f"{s.id}  {s.files:7} files  {_size(s.bytes):>9}  {s.source}" + (f"  ({s.label})" if s.label else "")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Incremental, deduplicated, verified snapshots of a folder.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, help, *arguments):
        p = commands.add_parser(name, help=help)
        p.add_argument("store")
        for argument, options in arguments:
            p.add_argument(argument, **options)

    command("create", "take a snapshot of a folder", ("tree", {}), ("--label", {"default": ""}),
            ("--exclude", {"action": "append", "default": [], "metavar": "PATTERN", "help": "such as cache or '**/*.tmp'; may be repeated"}))
    command("list", "list the snapshots, oldest first")
    command("verify", "check one snapshot, or all", ("id", {"nargs": "?"}))
    command("restore", "write a snapshot out as a new folder", ("id", {"help": "an id from list, its beginning, or 'latest'"}), ("destination", {}),
            ("--only", {"action": "append", "default": [], "metavar": "PATH", "help": "a file or folder in the snapshot; may be repeated"}))
    args = parser.parse_args(argv)
    store = Store(args.store)
    try:
        if args.command == "create":
            s = store.create(args.tree, label=args.label, exclude=args.exclude)
            print(f"{_line(s)}\nNew contents {_size(s.new_bytes)}, stored in {_size(s.stored_bytes)}. Read back and verified.")
            for name in s.damaged:
                print(f"Pack {name[:12]} is damaged. What this snapshot needs of it is stored again. Run verify to see what older ones lost.")
        elif args.command == "list":
            found, unreadable = store._survey()
            for s in found:
                print(_line(s))
            for why in unreadable.values():
                print(f"! {why}", file=sys.stderr)
        elif args.command == "verify":
            done = store.verify(args.id)
            print(f"{len(done)} snapshot{'s' if len(done) != 1 else ''} verified: every piece read back and its SHA-256 matches.")
            for name in done[0].damaged if done else ():
                print(f"Pack {name[:12]} is damaged, but nothing checked here needs it.")
        else:
            s = store.restore(args.id, args.destination, only=args.only)
            print(f"Restored {s.id} to {args.destination}. Every file was read back and compared.")
            if s.inexact:
                print(f"This disk could not hold the exact permissions, time or spelling of {len(s.inexact)} paths, such as {s.inexact[0]}.")
    except (VarviteError, OSError, ValueError) as problem:
        sys.exit(f"varvite: {problem}")


if __name__ == "__main__":
    main()
