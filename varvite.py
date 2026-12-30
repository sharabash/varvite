#!/usr/bin/env python3
"""Varvite: incremental, deduplicated, verified snapshots of a folder. One file, standard library only, Python 3.14+.

    store = varvite.Store("~/backups/run-data")
    snap = store.create("~/experiments/run-42", label="before cleaning")   # returns only after reading the backup back
    store.verify(snap.id)
    store.restore(snap.id, "~/restored/run-42")                            # a new folder; never overwrites
    varvite.Remote("host:backups/run-data").create("~/experiments/run-42") # the same, over ssh

A varve is the layer of sediment a lake lays down in one year; varvite is the rock a stack of them becomes. Here each layer
holds only what is new, and together they keep the whole record. README.md describes the format, what is guaranteed and what is not kept.
"""
import argparse
import contextlib
import datetime
import errno
import fcntl
import glob
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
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

__all__ = ["copy", "Copy", "estimate", "archive", "search", "recover", "Estimate", "Store", "Remote", "Snapshot", "VarviteError", "SourceChanged", "Damaged", "NotFound", "Busy", "Disconnected"]

FORMAT = 2            # 2: a file in several pieces may be cut anywhere. 1: every 8 MB. A snapshot without such a file is still written as 1
BLOCK = 8 << 20       # the largest piece. A file up to this size is one piece; a larger one is cut where its contents suggest it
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


class Disconnected(VarviteError):
    """The line to the other machine broke, or there was none. The same call can be made again, and goes on from what arrived."""


@dataclass(frozen=True)
class Snapshot:
    id: str
    created: datetime.datetime
    label: str
    source: Path                   # the folder, or the program whose output it holds
    files: int
    bytes: int
    manifest: Path | None = None   # the file that lists its paths; None when it is on another machine
    new_bytes: int = 0             # set by create(): contents the store did not have yet
    stored_bytes: int = 0          # set by create(): what they and the list of paths take on disk
    damaged: tuple = ()            # set by create() and verify(): names of damaged packs in the store that this snapshot can do without
    inexact: tuple = ()            # set by restore(): paths whose permissions, time or spelling the destination could not hold exactly
    _entries: dict = field(default=None, repr=False, compare=False)

    def entries(self):
        """Path in the snapshot -> what is recorded about it."""
        if self._entries is None:
            if self.manifest is None:
                raise VarviteError("the paths of a snapshot on another machine are known only to the object that create() returned")
            object.__setattr__(self, "_entries", {e["path"]: e for e in _read_manifest(self.manifest)[1]})
        return self._entries

    def matches(self, tree):
        """Compare a whole folder with the recorded paths, bytes, links, modes and modification times."""
        actual = _scan(Path(tree).expanduser())
        return {e["path"]: e for e in actual} == {
            path: {k: v for k, v in e.items() if k != "blocks"} for path, e in self.entries().items()}

    def matching_paths(self, terms, *, paths=False, location=""):
        """Return relative paths, [] for a folder match alone, or None for no match."""
        words = [os.path.expanduser(os.fspath(w)).casefold() for w in terms]
        title = f"{location} {self.source} {self.label} {self.created.date()} {self.id}".casefold()
        missing = [w for w in words if w not in title]
        if not words and not paths:
            return []
        ranked = {}
        for name in self.entries():
            if name == ".":
                continue
            path = name.casefold()
            if all(w in f"{self.source}/{name}".casefold() for w in missing):
                score = sum(w in path for w in words)
                if score or paths or missing:
                    ranked[name] = score
        if ranked or not missing:
            return sorted(ranked, key=ranked.get, reverse=True)

    def original(self, path):
        """Match the historical spelling without consulting the live filesystem."""
        path = Path(path).expanduser()
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("use an absolute original path without '..'")
        if path.is_relative_to(self.source):
            rel = path.relative_to(self.source).as_posix()
            if rel in self.entries():
                return rel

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


# --- cutting -----------------------------------------------------------------------------------------------------

SMALLEST = 1 << 20    # no piece but the last is smaller. After that a cut comes about once in 1 MB, so pieces are 2 MB on average
STRETCH = 64 << 10    # how much is searched for a cut at a time
REACH = 128           # a mark depends on at most 110 bytes before it, so a stretch is searched together with this many
MIX = bytes(sorted(range(256), key=lambda n: hashlib.sha256(bytes([n])).digest()))   # each byte value -> another, in no order
MARKS = bytes(b"A"[0] if n < 4 else b"B"[0] if n < 6 else b"C"[0] if n < 8 else b"-"[0] for n in range(256))


def _marks(data):
    """A letter for every byte, decided by that byte and the hundred before it. "ABC" comes up once in 2**20 places.

    The bytes become one very large integer. Each shift folds it over itself, so that every byte mixes with ones ever further back:
    a rolling hash of all positions at once, in a dozen operations that run in C. A loop over the bytes would take fifty times as long."""
    x = int.from_bytes(data.translate(MIX), "big")
    for shift in (13, 27, 53, 109, 219, 443):
        x ^= x >> shift
    return x.to_bytes(len(data), "big").translate(MARKS)


def _cut(f):
    """The pieces of a stream. A cut depends only on the bytes just before it, so after a change the cuts soon fall where they did.

    Changing anything here makes every large file count as new once. The tests hold on to where the cuts are."""
    data = f.read(BLOCK + 1)
    if len(data) <= BLOCK:
        yield from [data] if data else []
        return
    while data:
        end = min(len(data), BLOCK)
        for start in range(SMALLEST, end, STRETCH):
            found = _marks(data[start - REACH:min(start + STRETCH, end)]).find(b"ABC", REACH - 2)
            if found >= 0:
                end = start - REACH + found + 3
                break
        yield data[:end]
        data = data[end:] + f.read(end)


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


def _capture(path, rel, within=None, sizes=None):
    """What a regular file holds, from one read during which it did not change. None when no regular file is there.

    Its pieces are worked out only when `sizes` is given, where the length of each is noted."""
    for attempt in range(TRIES):
        if not (f := _open_regular(path, within)):
            return None
        with f:
            before = os.fstat(f.fileno())
            whole, blocks, size = hashlib.sha256(), [], 0
            for data in _cut(f) if sizes is not None else iter(lambda: f.read(BLOCK), b""):
                size += len(data)
                whole.update(data)
                if _progress:
                    _progress.add(len(data))
                if sizes is not None and before.st_size > BLOCK:
                    blocks.append(_hash(data))
                    sizes[blocks[-1]] = len(data)
            if _state(before) == _state(os.fstat(f.fileno())) and size == before.st_size:
                entry = {"path": rel, "kind": "file", "mode": stat.S_IMODE(before.st_mode), "mtime_ns": before.st_mtime_ns, "size": size,
                         "sha256": whole.hexdigest()}
                return {**entry, "blocks": blocks} if blocks else entry
        time.sleep(0.05 * (attempt + 1))
    raise SourceChanged(f"{rel or path} kept changing while it was read")


def _listed(patterns):
    """One path or pattern may be given as a plain string; without this it would be read letter by letter."""
    return (os.fspath(patterns),) if isinstance(patterns, (str, os.PathLike)) else tuple(map(os.fspath, patterns))


def _pieces(entry):
    return entry.get("blocks") or ([entry["sha256"]] if entry.get("size") else [])


def _placed(entry, sizes):
    """(piece, where in the file it starts, its length), for each piece of a file."""
    at = 0
    for piece in _pieces(entry):
        size = sizes[piece] if "blocks" in entry else entry["size"]
        yield piece, at, size
        at += size


def _scan(path, rel=".", exclude=(), within=None, sizes=None):
    """What is at a path, and everything below it, parents first. Links are recorded, never followed. Nothing there: an empty list."""
    for _ in range(TRIES):
        try:
            s = os.lstat(path, dir_fd=within)
        except (FileNotFoundError, NotADirectoryError):
            return []
        try:
            if stat.S_ISDIR(s.st_mode):
                if found := _scan_folder(path, rel, exclude, within, sizes):
                    return found
                continue
            if stat.S_ISLNK(s.st_mode):
                return [{"path": rel, "kind": "link", "target": os.readlink(path, dir_fd=within), "mtime_ns": s.st_mtime_ns}]
            if not stat.S_ISREG(s.st_mode):
                raise VarviteError(f"{rel} is a device, socket or pipe, which a snapshot cannot hold")
            if entry := _capture(path, rel, within, sizes):
                return [entry]
        except OSError as problem:
            if problem.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EINVAL):
                raise
        # It was replaced by something of another kind since the look at it: look again.
    raise SourceChanged(f"{rel} kept changing its kind while it was read")


def _scan_folder(path, rel, exclude, within, sizes):
    """A folder and everything below it. An empty list when it was moved away while it was read."""
    with _folder(path, within) as here:
        s = os.fstat(here)
        below = _scan_names(here, rel, exclude, sizes)
        if not os.path.samestat(s, os.stat(path, dir_fd=within, follow_symlinks=False)):
            return []
    return [{"path": rel, "kind": "dir", "mode": stat.S_IMODE(s.st_mode), "mtime_ns": s.st_mtime_ns}, *below]


def _scan_names(here, rel, exclude, sizes, skip=lambda child: False):
    """Everything in an open folder, but for the paths to skip."""
    below = {}
    for attempt in range(TRIES):
        gone = False
        for name in os.listdir(here):
            child = name if rel == "." else f"{rel}/{name}"
            if name in below or skip(child) or any(PurePosixPath(child).full_match(pattern) for pattern in exclude):
                continue
            if found := _scan(name, child, exclude, here, sizes):
                below[name] = found
            else:
                gone = True
        if not gone:
            return [e for name in sorted(below) for e in below[name]]
        time.sleep(0.01 * attempt)  # a listed name is gone. It may be here under a new name, so list the folder again
    raise SourceChanged(f"the names in {rel} kept changing while it was read")


def _scan_again(tree, changed, entries, exclude, sizes):
    """The entries, with the changed paths looked up again. The folder of each is listed again, since what was there may now have
    another name. What is known of the rest of that folder is not read again."""
    changed, fresh = set(changed), []
    for folder in {rel.rpartition("/")[0] or "." for rel in changed}:
        while True:
            try:
                with _folder_below(tree, folder) as here:
                    fresh += _scan_names(here, folder, exclude, sizes, skip=lambda child: child in entries and child not in changed)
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

OURS = "[!.]*"        # names that start with a dot are not: on some disks macOS puts a ._ file beside every file
BROKEN = (zstd.ZstdError, tarfile.TarError, EOFError, ValueError, KeyError, TypeError, AttributeError, OverflowError)


@contextlib.contextmanager
def _unpacked(path):
    with _open_disk(path) as raw, zstd.ZstdFile(raw, "rb", options={zstd.DecompressionParameter.window_log_max: WINDOW}) as f:
        yield f


def _members(path):
    """The index of a pack, then (hash, bytes) for each piece, each checked against its name."""
    try:
        with _unpacked(path) as f, tarfile.open(fileobj=f, mode="r|") as tar:
            first = tar.next()
            if first.name != "index.json" or first.size > PACK:
                raise ValueError("it does not begin with an index")
            index = json.loads(tar.extractfile(first).read())["blocks"]
            if any(type(size) is not int for size in index.values()):
                raise ValueError("its index is not one")
            yield index
            left = dict(index)
            while member := tar.next():
                if member.size > BLOCK:
                    raise ValueError("a piece is too large")
                data = tar.extractfile(member).read()
                name = _hash(data)
                if member.name != "data/" + name or left.pop(name) != len(data):
                    raise ValueError(f"{member.name[:17]} has other contents")
                yield name, data
            while f.read(1 << 20):  # to the end, where zstd keeps a checksum
                pass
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


FACTS = {"dir": {"mode": int, "mtime_ns": int}, "file": {"mode": int, "mtime_ns": int, "size": int, "sha256": str},
         "link": {"mtime_ns": int, "target": str}}     # what is recorded about each kind of path


def _described(e):
    """Whether an entry has the facts that its kind has and no others, and they could be true."""
    facts = FACTS.get(e["kind"], {}) | {"path": str, "kind": str} | ({"blocks": list} if e["kind"] == "file" and "blocks" in e else {})
    return (e.keys() == facts.keys() and all(type(e[k]) is kind for k, kind in facts.items()) and "\0" not in e.get("target", "")
            and (e.get("size") != 0 or e["sha256"] == _hash(b"")))


def _checked_paths(entries):
    """Refuse a list of paths that could write outside the folder being restored, or into a place it does not itself create."""
    folders, seen = set(), set()
    for e in entries:
        try:
            path, known = e["path"], _described(e) and e["path"] not in seen
        except BROKEN:
            path, known = e, False
        if not known:
            raise Damaged(f"the snapshot does not describe {path!r} as it should")
        if path != "." and ("\0" in path or {"", ".", ".."} & set(path.split("/")) or (path.rpartition("/")[0] or ".") not in folders):
            raise Damaged(f"unsafe path in the snapshot: {path!r}")
        seen.add(path)
        if e["kind"] == "dir":
            folders.add(path)
    if not folders:
        raise Damaged("the snapshot lists no folder")
    return entries


class _Packs:
    """The packs of a store: where each piece is, and which packs are sound. Each is checked once, when it is first needed."""

    def __init__(self, folder, check):
        self.check, self.where, self.damaged, self._sound = check, defaultdict(list), {}, {}
        for path in sorted(folder.glob(OURS + ".tar.zst")):
            pieces = _members(path)
            try:
                self.add(path, next(pieces))
            except Damaged:
                self.damaged[path.name] = f"pack {path.name[:12]} cannot be read"
            finally:
                pieces.close()

    def add(self, path, index):
        for piece, size in index.items():
            self.where[piece].append((path, size))

    def sound(self, path):
        if path not in self._sound:
            try:
                self.check(path)
                self._sound[path] = True
            except Damaged as problem:
                self.damaged[path.name] = str(problem)
                self._sound[path] = False
        return self._sound[path]

    def find(self, piece):
        """(a sound pack that holds the piece, the length of the piece), or None."""
        return next(((path, size) for path, size in self.where.get(piece, ()) if self.sound(path)), None)


def _unchanged(path):
    """The name of a pack is the hash of its bytes, and those bytes were unpacked and checked before the pack got its name. The same
    bytes unpack to the same pieces, so hashing the pack again proves them, without unpacking."""
    if not _named_by_contents(path):
        raise Damaged(f"pack {path.name[:12]} has changed since it was written")


def _unpacks(path):
    _unchanged(path)
    for _ in _members(path):
        pass


class _Packer:
    """Gathers the pieces a store lacks and gives them to its writer, a pack at a time."""

    def __init__(self, writer, level):
        self.writer, self.level, self.known, self.batch, self.filled = writer, level, set(), {}, 0
        self.new_bytes = self.stored_bytes = 0

    def lacking(self, pieces):
        """Which of these pieces the store does not have, and has not been given."""
        asked = [piece for piece in dict.fromkeys(pieces) if piece not in self.known and piece not in self.batch]
        held = self.writer.held(asked) if asked else set()
        self.known |= held
        return [piece for piece in asked if piece not in held]

    def add(self, piece, data):
        if _progress:
            _progress.compare(piece, data, self.level)
        if self.filled + len(data) + EXTRA > PACK:
            self.flush()
        self.batch[piece] = data
        self.filled += len(data) + EXTRA

    def flush(self):
        if self.batch:
            pack = _make_pack(self.batch, self.level)
            self.known |= self.batch.keys()
            added = sum(map(len, self.batch.values()))
            self.new_bytes += added
            self.stored_bytes += len(pack)
            self.batch, self.filled = {}, 0  # before the pack is written and read back, which takes memory of its own
            self.writer.put(pack)
            if _progress:
                _progress.add(added, len(pack))


def _make_pack(batch, level):
    index = {"format": 1, "blocks": {piece: len(data) for piece, data in batch.items()}}
    pack = io.BytesIO()
    with _compressing(pack, level) as z, tarfile.open(fileobj=z, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in [("index.json", json.dumps(index).encode()), *(("data/" + piece, data) for piece, data in batch.items())]:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o600
            tar.addfile(info, io.BytesIO(data))
    return pack.getvalue()


def _compressing(f, level):
    p = zstd.CompressionParameter
    return zstd.ZstdFile(f, "wb", options={p.compression_level: level, p.window_log: WINDOW, p.enable_long_distance_matching: 1, p.checksum_flag: 1})


def _lines(*lines):
    return b"".join(json.dumps(line, separators=(",", ":")).encode() + b"\n" for line in lines)


# --- progress ----------------------------------------------------------------------------------------------------

SAMPLE = 16     # one new piece in this many is also compressed on its own, to estimate what compressing files one by one would take


class _Progress:
    """Says on stderr how far a long command is: as a panel redrawn in place for a person, or as lines of key=value for a program."""

    def __init__(self, out, bar):
        self.out, self.bar, self.name = out, bar, None
        self.sample = self.alone = 0
        self.color = not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
        try:
            "█▏▁⠋✔·".encode(out.encoding or "ascii")
            self.fancy = True
        except (UnicodeError, LookupError):
            self.fancy = False
        self.drawn = self.ticks = 0     # lines of the panel now on screen, and redraws so far

    def phase(self, name, total=None):
        self.end()
        self.name, self.total, self.done, self.stored = name, total, 0, 0
        self.began = self.said = self.sampled = time.monotonic()
        self.last, self.speeds, self.writes = (0, 0), [], []
        if self.bar:
            self.say()

    def add(self, done=0, stored=0):
        if self.name:
            self.done += done
            self.stored += stored
            if time.monotonic() - self.said >= (0.1 if self.bar else 10):
                self.say()

    def compare(self, piece, data, level):
        if int(piece[:8], 16) % SAMPLE == 0:
            self.sample += len(data)
            self.alone += len(zstd.compress(data, level))

    def say(self, last=False):
        self.said = time.monotonic()
        taken = max(self.said - self.began, 1e-6)
        rate = self.done / taken
        part = min(1, self.done / self.total) if self.total else None
        left = max(0, self.total - self.done) / rate if self.total and rate and not last else None
        if self.bar:
            self._draw(last, taken, rate, part, left)
        else:
            facts = {"phase": self.name, "state": "done" if last else "running", "bytes": self.done, "total_bytes": self.total,
                     "percent": None if part is None else f"{100 * part:.1f}", "bytes_per_second": int(rate), "seconds": int(taken),
                     "seconds_left": None if left is None else int(left)}
            if self.stored:
                facts |= {"compressed_bytes": self.stored, "compressed_bytes_per_second": int(self.stored / taken),
                          "ratio": f"{self.done / self.stored:.2f}",
                          "one_by_one_ratio_estimate": f"{self.sample / self.alone:.2f}" if self.alone else None}
            self.out.write("progress " + " ".join(f"{k}={v}" for k, v in facts.items() if v is not None) + "\n")
        self.out.flush()

    def _meter(self, part, width, empty="░"):
        """A bar, to an eighth of a column."""
        if not self.fancy:
            return "#" * int(part * width), "-" * (width - int(part * width))
        whole, rest = divmod(int(part * width * 8), 8)
        full = "█" * whole + (" ▏▎▍▌▋▊▉"[rest] if rest else "")
        return full, (empty if self.fancy else "-") * (width - len(full))

    def _spark(self, history):
        top = max(history, default=0) or 1
        marks = "▁▂▃▄▅▆▇█" if self.fancy else "_.-=+*#@"
        return "".join(marks[int(v / top * 7)] for v in history)

    def _draw(self, last, taken, rate, part, left):
        columns = shutil.get_terminal_size().columns - 1
        width = max(10, min(40, columns - 46))
        dot = "·" if self.fancy else "-"
        self.ticks += 1
        if (gap := self.said - self.sampled) >= 0.4:    # the speed just now, not since the start
            self.speeds = [*self.speeds, (self.done - self.last[0]) / gap][-24:]
            self.writes = [*self.writes, (self.stored - self.last[1]) / gap][-24:]
            self.sampled, self.last = self.said, (self.done, self.stored)

        mark = ("✔" if self.fancy else "*") if last else ("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if self.fancy else "|/-\\")[self.ticks % (10 if self.fancy else 4)]
        full, empty = self._meter(part if part is not None else 1 if last else 0, width)
        line = [("32" if last else "36", f" {mark} "), ("1", f"{self.name:9}"), ("32" if last else "36", full), ("90", empty)]
        line.append(("1", f" {100 * part:3.0f}%" if part is not None else "     "))
        line.append(("", f"  {_size(self.done):>8}"))
        if last:
            line.append(("90", f"  {_size(rate)}/s {dot} {_time(taken)}"))
        elif self.total:
            line.append(("90", f" of {_size(self.total)}"))
        lines = [line]

        if not last:
            def speed(name, history, average, color):
                now = history[-1] if history else average
                return [("90", f"     {name:11}"), (color, f"{self._spark(history):24}"), ("1", f"  {_size(now)}/s"),
                        ("90", f" {dot} {now * 8 / 1e6:.0f} Mbit/s")]

            lines.append(speed("speed", self.speeds, rate, "36"))
            if self.stored:
                lines.append(speed("to store", self.writes, self.stored / taken, "35"))
            lines.append([("90", f"     elapsed    {_time(taken)}" + (f"     left  {_time(left)}" if left is not None else ""))])

        if self.stored:     # the same bytes, three ways
            rows = [("uncompressed", self.done, None, "37")]
            if self.alone:
                rows.append(("one by one", self.done * self.alone / self.sample, self.sample / self.alone, "33"))
            rows.append(("varvite", self.stored, self.done / self.stored, "32"))
            biggest = max(size for _, size, _, _ in rows)
            lines.append([])
            for name, size, ratio, color in rows:
                full, empty = self._meter(size / biggest, width, " ")
                lines.append([("90", f"     {name:14}"), (color, full), ("", empty), ("1", f"  {_size(size):>8}"),
                              (color, f"  {ratio:.1f}x" if ratio else "")])
            if self.alone:
                lines.append([("90", f"     one by one is an estimate, from 1 piece in {SAMPLE}")])
            lines.append([])

        text = "".join(self._fit(line, columns) + "\x1b[K\n" for line in lines)
        self.out.write((f"\x1b[{self.drawn}F" if self.drawn else "\r") + "\x1b[J" + text)
        self.drawn = 0 if last else len(lines)     # a finished phase stays where it is

    def _fit(self, line, columns):
        """Colored parts as one line, cut to the terminal: a line that wrapped could not be redrawn."""
        text = ""
        for color, part in line:
            part = part[:max(0, columns)]
            columns -= len(part)
            text += f"\x1b[{color}m{part}\x1b[0m" if color and part and self.color else part
        return text

    def end(self):
        if self.name:
            self.say(last=True)
            self.name = None


_progress = None    # a _Progress while the command line wants one


def _rate(n):
    return f"{_size(n)}/s ({n * 8 / 1e6:.0f} Mbit/s)"


def _time(seconds):
    m, sec = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02}m" if h else f"{m}m{sec:02}s" if m else f"{sec}s"


def _tree_size(tree, exclude):
    """About how much there is to read, from names and sizes alone."""
    total = 0
    for folder, folders, files in os.walk(tree):
        rel = os.path.relpath(folder, tree)

        def kept(name):
            return not any(PurePosixPath(name if rel == "." else f"{rel}/{name}").full_match(p) for p in exclude)

        folders[:] = filter(kept, folders)
        for name in filter(kept, files):
            with contextlib.suppress(OSError):
                found = os.lstat(os.path.join(folder, name))
                total += found.st_size if stat.S_ISREG(found.st_mode) else 0
    return total


# --- stores ------------------------------------------------------------------------------------------------------

class _Target:
    """Taking a snapshot, wherever the store is. A store lends it a writer, which answers three calls:

    held(pieces)   which of these pieces the store has, in packs whose bytes it has just checked
    put(pack)      keep a pack. Returns once the pack has been read back from the disk and every piece in it checked
    publish(...)   make the snapshot, if every piece it needs was confirmed by one of the other two
    """
    level = 10

    def create(self, tree, *, label="", exclude=(), created=None, wait=60):
        """Take a snapshot of a folder. Returns once every piece it needs has been read back from the disk and checked.

        Each file is captured whole, at one moment; different files may be captured at different moments. `exclude` leaves out
        paths that match a pattern such as "cache" or "**/*.tmp", and the snapshot records the patterns. `created` dates an
        older backup that is being brought in. Waits up to `wait` seconds when another process is writing to the store.
        """
        tree, exclude = Path(tree).expanduser().resolve(strict=True), _listed(exclude)
        if not tree.is_dir():
            raise NotADirectoryError(tree)
        self._refuse(tree)
        with self._writer(wait) as writer:
            packer, sizes = _Packer(writer, self.level), {}
            if _progress:
                _progress.phase("reading", _tree_size(tree, exclude))
            entries = {e["path"]: e for e in _scan(tree, exclude=exclude, sizes=sizes)}
            if not entries or entries["."]["kind"] != "dir":
                raise SourceChanged(f"{tree} is gone, or is no longer a folder")
            for _ in range(TRIES):
                if not (changed := _pack_files(tree, entries.values(), sizes, packer)):
                    break
                entries = _scan_again(tree, changed, entries, exclude, sizes)  # they changed before their new pieces were stored
            else:
                raise SourceChanged(f"{len(changed)} files kept changing, such as {tree / min(changed)}")
            return _finish(packer, sorted(entries.values(), key=lambda e: _tree_order(e["path"])), label, tree, exclude, created)

    def create_from(self, command, name, *, label="", created=None, wait=60):
        """Take a snapshot of what a command prints, as one file with this name. A command that fails leaves no snapshot.

        The output is read once and is never on this machine's disk. The arguments may hold a password, so they are not recorded."""
        if name in ("", ".", "..") or "/" in name or "\0" in name:
            raise ValueError(f"{name!r} is not a file name")
        command, now = _listed(command), time.time_ns()
        file = {"path": name, "kind": "file", "mode": 0o600, "mtime_ns": now, "size": 0}
        entries = [{"path": ".", "kind": "dir", "mode": 0o700, "mtime_ns": now}, file]
        whole, blocks = hashlib.sha256(), []
        with self._writer(wait) as writer, subprocess.Popen(command, stdout=subprocess.PIPE) as process:
            try:
                packer = _Packer(writer, self.level)
                for some in itertools.batched(_cut(process.stdout), 8):
                    pieces = {_hash(data): data for data in some}
                    for data in some:
                        whole.update(data)
                        file["size"] += len(data)
                    blocks += map(_hash, some)
                    for piece in packer.lacking(pieces):
                        packer.add(piece, pieces[piece])
                file["sha256"] = whole.hexdigest()
                if len(blocks) > 1:
                    file["blocks"] = blocks
                packer.flush()
                if code := process.wait():
                    raise VarviteError(f"{command[0]} failed (exit code {code}), so there is no snapshot")
            except BaseException:
                process.kill()
                raise
            return _finish(packer, entries, label, command[0], (), created)

    def snapshots(self):
        """All snapshots that can be read, oldest first. verify() also reports those that cannot."""
        return self._survey()[0]


def _pack_files(tree, entries, sizes, packer):
    """Give the packer what the store lacks of these files. Returns the files that no longer have the pieces they had."""
    places, changed = {}, set()
    for e in entries:
        for piece, offset, size in _placed(e, sizes):
            places.setdefault(piece, (e["path"].rpartition("/")[2], e["size"], e["path"], offset, size))
    # In that order: files of one name are often versions of one another, and next to each other only their differences take space.
    wanted = sorted(packer.lacking(places), key=places.get)
    if _progress:
        _progress.phase("storing", sum(places[piece][-1] for piece in wanted))
    for piece in wanted:
        *_, rel, offset, size = places[piece]
        data = b""
        if f := _open_regular(tree / rel):
            with f:
                f.seek(offset)
                data = f.read(size)
        if _hash(data) == piece:
            packer.add(piece, data)
        else:
            changed.add(rel)
    packer.flush()
    return changed


def _finish(packer, entries, label, source, exclude, created):
    if _progress:
        _progress.end()
    snap = packer.writer.publish(entries, {"label": label, "source": str(source), "exclude": list(exclude),
                                           "created": created and created.astimezone().isoformat()})
    return replace(snap, new_bytes=packer.new_bytes, stored_bytes=snap.stored_bytes + packer.stored_bytes, _entries={e["path"]: e for e in entries})


def _manifest(entries, about, level):
    try:
        _checked_paths(entries)
        files = [e for e in entries if e["kind"] == "file"]
        created = (datetime.datetime.fromisoformat(about["created"]) if about["created"] else datetime.datetime.now()).astimezone()
        header = {"format": 2 if any("blocks" in e for e in files) else 1, "created": created.isoformat(), "label": "" + about["label"],
                  "source": "" + about["source"], "exclude": ["" + pattern for pattern in about["exclude"]],
                  "files": len(files), "bytes": sum(e["size"] for e in files)}
    except BROKEN as problem:
        raise Damaged(f"the list of paths is not one a snapshot can have: {problem!r}") from problem
    packed = io.BytesIO()
    with _compressing(packed, level) as z:
        z.write(_lines(header, *entries))
    return created, header, packed.getvalue()


class _Writer:
    """Writes to a store on this machine. It holds the store's lock only while it writes a file, never while it waits for anything."""

    def __init__(self, store, wait):
        self.store, self.wait = store, wait
        with store._writing(wait):
            pass  # a store that cannot be written to is better found out now than after an hour of reading
        self.packs, self.sizes = _Packs(store.packs, _unchanged), {}

    def held(self, pieces):
        for piece in pieces:
            if piece not in self.sizes and (found := self.packs.find(piece)):
                self.sizes[piece] = found[1]
        return {piece for piece in pieces if piece in self.sizes}

    def put(self, pack):
        index = {}

        def check(path):
            pieces = _members(path)
            index.update(next(pieces))
            for _ in pieces:
                pass

        with self.store._writing(self.wait):
            self.store._write("pack", pack, self.store.packs / f"{_hash(pack)}.tar.zst", check)
        self.sizes |= index

    def publish(self, entries, about):
        created, header, data = _manifest(entries, about, self.store.level)
        try:
            files = (e for e in entries if e["kind"] == "file")
            if wrong := [e["path"] for e in files if sum(self.sizes[piece] for piece in _pieces(e)) != e["size"]]:
                raise ValueError(f"{wrong[0]} does not have the length of its pieces")
        except BROKEN as problem:
            raise Damaged(f"the list of paths does not match its pieces: {problem!r}") from problem

        def check(path):
            with _unpacked(path) as f:
                if [json.loads(line) for line in f] != [header, *entries]:
                    raise Damaged("the list of paths did not read back as written")

        with self.store._writing(self.wait):
            final = self.store._write("snapshot", data, self.store.manifests / f"{created:%Y-%m-%d-%H%M%S}-{_hash(data)}.jsonl.zst", check)
        return self.store._snapshot(final, header, stored_bytes=len(data), damaged=tuple(sorted(self.packs.damaged)))


@dataclass(frozen=True)
class Estimate:
    """Bytes in the source, repeated files, distinct new pieces and what a local snapshot would add."""
    files: int
    bytes: int
    duplicate_bytes: int
    new_bytes: int
    stored_bytes: int
    allocated_bytes: int
    source_allocated_bytes: int
    private_bytes: int | None
    damaged: tuple
    same_volume: bool


class _Meter:
    """The same packer as a write, but keep only the lengths. Never open the store for writing."""

    def __init__(self, store):
        self.packs = _Packs(store.packs, _unchanged)
        self.lengths = []

    def held(self, pieces):
        return {piece for piece in pieces if self.packs.find(piece)}

    def put(self, pack):
        self.lengths.append(len(pack))


def _private_size():
    """macOS reports the storage a file owns apart from clones and snapshots. Other systems get no claim."""
    if sys.platform != "darwin":
        return lambda path: None
    import ctypes
    import struct

    # getattrlist with ATTR_CMN_RETURNED_ATTRS and ATTR_CMNEXT_PRIVATESIZE in the extended bitmap.
    query = struct.pack("=HHIIIII", 5, 0, 0x80000000, 0, 0, 0, 8)
    result = ctypes.create_string_buffer(64)
    get = ctypes.CDLL(None).getattrlist
    get.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]

    def private(path):
        if get(os.fsencode(path), query, result, len(result), 0x21) == 0:  # NOFOLLOW | ATTR_CMN_EXTENDED
            if struct.unpack_from("=I", result, 20)[0] & 8:
                return struct.unpack_from("=Q", result, 24)[0]
        return None

    return private


def _footprint(tree, files):
    """Count a hard-linked file once. Credit no space to removing a name that may have other links."""
    private, seen, allocated, owned = _private_size(), set(), 0, 0
    for e in files:
        path = tree / e["path"]
        s = path.lstat()
        key = s.st_dev, s.st_ino
        if key in seen:
            continue
        seen.add(key)
        allocated += s.st_blocks * 512
        if s.st_nlink == 1 and owned is not None:
            size = private(path)
            owned = None if size is None else owned + size
    return allocated, owned


def _source(store, tree):
    tree = Path(tree).expanduser()
    if tree.is_symlink():
        raise ValueError("Use the directory itself, not a symbolic link")
    tree = tree.resolve(strict=True)
    store._refuse(tree)
    if not tree.is_dir():
        raise NotADirectoryError(tree)
    return tree


def estimate(store, tree, *, label=""):
    """Simulate a full snapshot against the current local store. No lock, temporary files or writes."""
    if not isinstance(store, Store):
        raise ValueError("Use a local Store")
    tree = _source(store, tree)
    sizes, meter = {}, _Meter(store)
    packer = _Packer(meter, store.level)
    entries = _scan(tree, sizes=sizes)
    if not entries or _pack_files(tree, entries, sizes, packer):
        raise SourceChanged(f"{tree} changed during the estimate")
    _, head, manifest = _manifest(entries, dict(label=label, source=str(tree), created=None, exclude=[]), store.level)
    files = [e for e in entries if e["kind"] == "file"]
    unique = sum({e["sha256"]: e["size"] for e in files}.values())
    parent = next(path for path in (store.root, *store.root.parents) if path.is_dir())
    block = os.statvfs(parent).f_frsize or 4096
    lengths = [*meter.lengths, len(manifest)]
    if not (store.root / "README.txt").exists():
        lengths.append(len(README.encode()))
    cost = sum((size + block - 1) // block * block for size in lengths)
    return Estimate(len(files), head["bytes"], head["bytes"] - unique, packer.new_bytes,
                    packer.stored_bytes + len(manifest), cost, *_footprint(tree, files), tuple(sorted(meter.packs.damaged)),
                    parent.stat().st_dev == tree.stat().st_dev)


def archive(store, tree, *, label=""):
    """Take a full snapshot, prove a restore here and compare the source again. Keep the source."""
    tree = _source(store, tree)
    snap = store.create(tree, label=label)
    # A concurrent writer can change the meaning of 'latest'. Pin the complete manifest name.
    if snap.manifest is not None:
        key = snap.manifest.name.removesuffix(".jsonl.zst")
        parent = store._tmp
    else:
        (key, recorded), = store._history(snap.id)
        if recorded.entries() != snap.entries() or recorded.source != tree:
            raise Damaged("the remote snapshot differs from the source inventory")
        parent = Path(tempfile.gettempdir()).resolve()
        if parent.is_relative_to(tree):
            raise ValueError("the temporary restore folder would be inside the source")
    store.verify(key)
    scratch = Path(tempfile.mkdtemp(prefix="trial-", dir=parent))
    try:
        proof = store.restore(key, scratch / "tree")
        if proof.inexact or not snap.matches(scratch / "tree"):
            raise VarviteError(f"{key} did not restore exactly")
        if not snap.matches(tree):
            raise SourceChanged(f"{tree} differs from the archive {key}")
    finally:
        _discard(scratch)
    return snap


def search(store, *terms, paths=False):
    """Yield (full ID, snapshot, relative paths), newest first. No file contents are searched."""
    for key, snap in store._history():
        matches = snap.matching_paths(terms, paths=paths, location=key)
        if matches is not None:
            yield key, snap, matches


def recover(store, original, destination, *, id=None):
    """Recover the unique version of an old absolute path under a new directory. Never infer 'latest'."""
    if id is not None and not re.fullmatch(r"\d{4}-\d\d-\d\d-\d{6}-[0-9a-f]{8,64}", id):
        raise ValueError("use a dated snapshot ID from search")
    matches = [(key, rel) for key, snap in store._history(id) if (rel := snap.original(original)) is not None]
    if len(matches) != 1:
        raise NotFound(f"{len(matches)} versions of {original!r}. Search for the old path and choose a snapshot ID.")
    key, rel = matches[0]
    return store.restore(key, destination, only=[rel])


@dataclass(frozen=True)
class Copy:
    """A folder that copy() made. `previous` is where what had its name is now, or None if nothing had it."""
    snapshot: Snapshot
    destination: str
    previous: str | None
    inexact: tuple = ()     # paths whose permissions, time or spelling the destination's disk could not hold
    skipped: tuple = ()     # sockets, which cannot be copied: a program makes its own when it starts


def copy(tree, destination, *, store=None, exclude=(), python=None):
    """Make a folder, here or as HOST:FOLDER, hold what `tree` holds. Only what the store beside it lacks is sent.

    A snapshot is taken into a store on the destination's machine, restored into a new folder there, checked, and only then given
    the name. A folder that already has the name is renamed with the date, never changed or removed. `store` is a folder on that
    machine; by default one under ~/.local/share/varvite/copy, named after the destination, so that the next copy sends little.
    A relative path on another machine starts at the home folder there.
    """
    far = PLACE.fullmatch(os.fspath(destination))
    folder = far[2] if far else os.fspath(destination)
    named = os.path.normpath(folder.removeprefix("~/"))
    if os.path.basename(folder.rstrip("/")) in ("", ".", "..", "~"):
        raise ValueError(f"{destination!r} does not name a folder to make")
    default = f".local/share/varvite/copy/{Path(named).name}-{hashlib.sha256(os.fsencode(named)).hexdigest()[:8]}"
    store = os.fspath(store) if store else default if far else f"~/{default}"
    if PLACE.fullmatch(store):
        raise ValueError("the store is on the destination's machine, so give it as a folder there, without HOST:")
    label = "copy to " + os.fsencode(folder).decode(errors="replace")
    skipped = _sockets(Path(tree).expanduser(), _listed(exclude))
    exclude = (*_listed(exclude), *map(glob.escape, skipped))
    if far:
        target = Remote(f"{far[1]}:{store}", python=python)
        target._placeable(folder)   # before anything is written
        snap = target.create(tree, exclude=exclude, label=label)
        return replace(target._place(snap.id, folder), skipped=skipped)
    source, final, target = Path(tree).expanduser().resolve(strict=True), _spot(folder), Store(store)
    if _within(source, final) or _within(final, source):
        raise ValueError("the folder and its copy must not be inside one another")
    _placeable(target, final)   # before anything is written
    snap = target.create(tree, exclude=exclude, label=label)
    return replace(_place(target, snap.id, final), skipped=skipped)


def _sockets(tree, exclude):
    """The sockets in a tree, but for what is excluded anyway."""
    found = []
    for folder, folders, files in os.walk(tree):
        rel = os.path.relpath(folder, tree)

        def child(name):
            return name if rel == "." else f"{rel}/{name}"

        def kept(name):
            return not any(PurePosixPath(child(name)).full_match(pattern) for pattern in exclude)

        folders[:] = filter(kept, folders)
        for name in filter(kept, files):
            with contextlib.suppress(OSError):
                if stat.S_ISSOCK(os.lstat(os.path.join(folder, name)).st_mode):
                    found.append(child(name))
    return tuple(sorted(found))


def _spot(destination):
    """Where a name is: the folder it is in as the disk resolves it, links and '..' in turn, and the name itself unresolved."""
    head, name = os.path.split(os.path.expanduser(os.fspath(destination)).rstrip("/"))
    if name in ("", ".", ".."):
        raise ValueError(f"{destination!r} does not name a folder to make")
    return Path(os.path.realpath(head or "."), name)


def _within(path, folder):
    """Whether a path is a folder or below it, also on a disk where one folder can be spelled in two ways."""
    path, folder = path.resolve(), folder.resolve()
    return path.is_relative_to(folder) or folder.exists() and any(p.exists() and p.samefile(folder) for p in (path, *path.parents))


def _placeable(store, final):
    if final.is_symlink() or final.exists() and not final.is_dir():
        raise VarviteError(f"{final} is not a folder, so it is left as it is")
    if _within(store.root, final) or _within(final, store.root):
        raise VarviteError(f"the store {store.root} and {final} must not be inside one another")


def _place(store, id, destination):
    """Restore a snapshot under a name. What has the name already is renamed out of the way once the new folder is complete."""
    final = _spot(destination)
    _placeable(store, final)
    final.parent.mkdir(parents=True, exist_ok=True)
    new = final.parent / f".{final.name}.varvite-{os.urandom(4).hex()}"
    snap = store.restore(id, new)
    previous = None
    try:
        if os.path.lexists(final):
            _placeable(store, final)
            dated = f"{final.name}.{time.strftime('%Y-%m-%d-%H%M%S')}"
            aside, n = final.with_name(dated), 1
            while os.path.lexists(aside):
                n += 1
                aside = final.with_name(f"{dated}-{n}")
            os.rename(final, aside)
            previous = aside
        _must_be_new(final)     # something may have taken the name since
        os.rename(new, final)
    except BaseException as problem:    # also when told to stop between the two renames
        if previous and os.path.lexists(new) and not os.path.lexists(final):
            os.rename(previous, final)
        if isinstance(problem, OSError):
            raise VarviteError(f"the copy is complete at {new}, but could not be named {final}: {problem}") from problem
        raise
    _settle_folder(final.parent)
    return Copy(snap, str(final), previous and str(previous), snap.inexact)


class Store(_Target):
    """A store on this machine."""

    def __init__(self, root, *, level=10):
        self.root = Path(os.path.realpath(Path(root).expanduser()))
        self.packs, self.manifests, self._tmp = self.root / "packs", self.root / "snapshots", self.root / "tmp"
        self.level = level

    def _refuse(self, tree):
        if self.root == tree or tree in self.root.parents or self.root in tree.parents:
            raise ValueError("The store and the folder it backs up must not contain each other")

    @contextlib.contextmanager
    def _writer(self, wait):
        yield _Writer(self, wait)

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
                self._write("README.txt", README.encode(), self.root / "README.txt")
            yield

    def _write(self, kind, data, final, check=lambda path: None):
        """Write a file under a temporary name, force it to disk, read it back and check it, and only then give it its final name."""
        fd, name = tempfile.mkstemp(prefix=kind + "-", dir=self._tmp)
        path = Path(name)
        try:
            with open(fd, "wb") as f:
                f.write(data)
                f.flush()
                _settle(f.fileno())
            if _file_hash(path) != _hash(data):
                raise Damaged(f"the disk did not return the {kind} as it was written")
            check(path)
            os.replace(path, final)  # the name is the contents, so replacing can only repair
            _settle_folder(final.parent)
            return final
        finally:
            path.unlink(missing_ok=True)

    def _snapshot(self, path, header, **more):
        stamp, _, digest = path.name.partition(".")[0].rpartition("-")
        try:
            return Snapshot(f"{stamp}-{digest[:8]}", datetime.datetime.fromisoformat(header["created"]).astimezone(), "" + header["label"],
                            Path(header["source"]), 0 + header["files"], 0 + header["bytes"], path, **more)
        except BROKEN as problem:
            raise Damaged(f"snapshot {path.name[:26]}: {problem!r}") from problem

    def _survey(self):
        """(readable snapshots, oldest first; path of each unreadable one -> what is wrong with it)."""
        if not self.manifests.is_dir():
            raise NotFound(f"there is no store at {self.root}")
        found, unreadable = [], {}
        for path in sorted(self.manifests.glob(OURS + ".jsonl.zst")):
            try:
                found.append(self._snapshot(path, _read_manifest(path, header_only=True)[0]))
            except Damaged as problem:
                unreadable[path] = str(problem)
        return sorted(found, key=lambda s: (s.created, s.id)), unreadable

    def _history(self, id=None):
        chosen, lost = ([self.get(id)], {}) if id else self._survey()
        for snap in reversed(chosen):
            yield snap.manifest.name.removesuffix(".jsonl.zst"), snap
        if lost:
            raise Damaged(list(lost.values()))

    def get(self, id):
        """The snapshot with this id, or the only one whose id starts with it. 'latest' is the newest."""
        if id == "latest":
            found, unreadable = self._survey()
            if newer := [why for path, why in unreadable.items() if not found or _may_be_newer(path, found[-1])]:
                raise Damaged([*newer, f"the newest one that can be read is {found[-1].id}; ask for it by that id" if found else "no other is left"])
            if found:
                return found[-1]
        paths = [p for p in self.manifests.glob(OURS + ".jsonl.zst") if p.name.startswith(id)]
        if len(paths) == 1:
            return self._snapshot(paths[0], _read_manifest(paths[0], header_only=True)[0])
        raise NotFound(f"{len(paths)} snapshots in {self.root} start with {id!r}" if paths else f"no snapshot {id!r} in {self.root}")

    def verify(self, id=None):
        """Read one snapshot, or the whole store, back from the disk and check every piece. Returns the snapshots; raises Damaged.

        One snapshot's list of paths is in memory at a time, and each pack is unpacked once however many snapshots need it."""
        chosen, lost_lists = ([self.get(id)], {}) if id else self._survey()
        packs, problems = _Packs(self.packs, _unpacks), list(lost_lists.values())

        def whole(e):
            found = [packs.find(piece) for piece in _pieces(e)]
            return all(found) and sum(size for _, size in found) == e.get("size", 0)

        for path in () if id else sorted({path for found in packs.where.values() for path, _ in found}):
            packs.sound(path)
        for snap in chosen:
            try:
                entries = _checked_paths(_read_manifest(snap.manifest)[1])
            except Damaged as problem:
                problems += problem.problems
                continue
            if lost := [e["path"] for e in entries if not whole(e)]:
                problems.append(f"snapshot {snap.id}: {len(lost)} files cannot be restored, such as {lost[0]}")
        if problems or packs.damaged and not chosen:  # without a snapshot, nothing shows that a damaged pack is not needed
            raise Damaged([*problems, *packs.damaged.values()])
        return [replace(snap, damaged=tuple(sorted(packs.damaged))) for snap in chosen]

    def restore(self, id, destination, *, only=()):
        """Write a snapshot out as a new folder. `only` limits it to some of its paths. Never overwrites.

        Every file is written in full, so none shares anything with another or with the store. The folder gets its name only
        after everything in it has been read back and compared with the snapshot. Contents must match exactly. Permissions, times or spellings
        that the destination cannot hold, such as on a USB stick, are named in `inexact` of the snapshot returned."""
        snap = self.get(id)
        final = Path(os.path.abspath(Path(destination).expanduser()))
        _must_be_new(final)
        entries = _choose(snap.manifest, only)
        size = sum(e.get("size", 0) for e in entries)
        if shutil.disk_usage(final.parent).free < size + 4096 * len(entries):
            raise OSError(errno.ENOSPC, f"the snapshot needs {size} bytes", str(final.parent))
        stage = Path(tempfile.mkdtemp(prefix=".varvite-", dir=final.parent))
        try:
            if _progress:
                _progress.phase("writing", size)
            self._fill(stage / "tree", entries)
            if _progress:
                _progress.phase("checking", size)
            restored = _by_our_names(_scan(stage / "tree"), {e["path"] for e in entries})
            facts = lambda e: e and [e.get(k) for k in ("kind", "size", "sha256", "target")]
            wanted = {e["path"]: e for e in entries}
            if differ := sorted(p for p in wanted.keys() | restored.keys() if facts(wanted.get(p)) != facts(restored.get(p))):
                raise VarviteError(f"the restored folder differs from the snapshot in {len(differ)} paths, such as {differ[0]}")
            dress = lambda e: (e["path"], e["mtime_ns"], e.get("mode", 0) | READING[e["kind"]])
            if _progress:
                _progress.end()
            inexact = {e["path"] for e in entries if dress(e) != dress(restored[e["path"]])}
            if os.path.lexists(final):
                raise FileExistsError(errno.EEXIST, "appeared while restoring", str(final))
            for e in reversed(entries[1:]):  # what not even its owner may read had to stay readable until it was compared
                if e.get("mode", 0) & READING[e["kind"]] != READING[e["kind"]] and not _dress(stage / "tree" / e["path"], e):
                    inexact.add(e["path"])
            with contextlib.suppress(OSError):
                os.chmod(stage / "tree", entries[0]["mode"] | 0o700)  # moving a folder needs leave to write in it
            os.rename(stage / "tree", final)  # a rename of a folder can replace nothing but an empty folder
            if not _dress(final, entries[0]):
                inexact.add(".")
            _settle_folder(final.parent)
        finally:
            _discard(stage)
        return replace(snap, inexact=tuple(e["path"] for e in entries if e["path"] in inexact))

    def _fill(self, top, entries):
        packs = _Packs(self.packs, _unchanged)
        found = {piece: packs.find(piece) for e in entries for piece in _pieces(e)}
        if lost := [e["path"] for e in entries if not all(found[piece] for piece in _pieces(e))]:
            raise Damaged([f"cannot restore {path}" for path in lost] + list(packs.damaged.values()))
        sizes, wanted = {piece: size for piece, (_, size) in found.items()}, defaultdict(list)  # wanted: piece -> every place it belongs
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
            for piece, offset, _ in _placed(e, sizes):
                wanted[piece].append((path, offset))
        for pack in dict.fromkeys(path for path, _ in found.values()):
            pieces = _members(pack)
            next(pieces)
            for piece, data in pieces:
                for path, offset in wanted.pop(piece, ()):
                    with open(path, "r+b") as f:
                        f.seek(offset)
                        f.write(data)
                    if _progress:
                        _progress.add(len(data))
        for e in entries:
            if e["kind"] == "link":
                os.symlink(e["target"], top / e["path"])
        for e in reversed(entries):  # contents before their folder, whose time they would change
            _dress(top / e["path"], e, READING[e["kind"]])
        for e in entries:
            if e["kind"] == "file":
                with open(top / e["path"], "rb") as f:
                    os.fsync(f.fileno())


READING = {"dir": 0o500, "file": 0o400, "link": 0}    # the permissions it takes to read one


def _dress(path, entry, besides=0):
    """Set permissions and time as recorded. Returns whether the disk took them exactly."""
    mode, times = entry.get("mode", 0) | besides, (entry["mtime_ns"],) * 2
    with contextlib.suppress(OSError, OverflowError):
        if entry["kind"] != "link":
            os.chmod(path, mode)
    with contextlib.suppress(OSError, OverflowError):
        os.utime(path, ns=times, follow_symlinks=False)
    s = os.lstat(path)
    return s.st_mtime_ns == times[0] and (entry["kind"] == "link" or stat.S_IMODE(s.st_mode) == mode)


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


def _must_be_new(path):
    if os.path.lexists(path):
        raise FileExistsError(errno.EEXIST, "Varvite never overwrites; choose a new folder", str(path))


def _choose(manifest, only):
    """The entries of a snapshot at or below the chosen paths, with the folders that lead to them."""
    entries, only = _checked_paths(_read_manifest(manifest)[1]), [path.strip("/") for path in _listed(only)]
    if not only or "." in only:
        return entries
    paths = {e["path"] for e in entries}
    if unknown := [o for o in only if o not in paths]:
        raise NotFound(f"{unknown[0]!r} is not in snapshot {manifest.name[:26]}")
    leading = {"."} | {"/".join(o.split("/")[:n]) for o in only for n in range(1, o.count("/") + 1)}
    return [e for e in entries if e["path"] in leading or _covered(e["path"], only)]


# --- stores on other machines --------------------------------------------------------------------------------------
#
# Varvite here talks with Varvite there over ssh: one call, one answer, in turn. Each is a line of JSON and the bytes it announces.
# The calls that write are those of a writer. The machine with the store checks what arrives with the code it would use by itself.

PLACE = re.compile(r"((?:[^@:/]+@)?\[[^\]]+\]|[^:/\[]+):(.+)")     # HOST:STORE. As with rsync, a colon after a slash is part of a local path
# Gives up after a dead minute. ssh cannot notice that on a connection it shares with other sessions, so this one is not shared.
SSH = ("ssh", "-T", "-oConnectTimeout=30", "-oServerAliveInterval=15", "-oServerAliveCountMax=4", "-oControlMaster=no", "-oControlPath=none")
PROTOCOL = 1
NAME = re.compile(r"[0-9a-f]{64}\.tar\.zst|\d{4}-\d\d-\d\d-\d{6}-[0-9a-f]{64}\.jsonl\.zst")    # of a pack, or of a snapshot
LARGEST = 1 << 30     # the most bytes one call may announce
# What ssh starts there: a line that asks for the code of Varvite and runs it. The quotes and characters in it suit every shell.
# With -I, a stray Python file in the home folder there cannot take the place of a module.
BOOT = ('import sys,json;print("\\nvarvite wants its code",*sys.version_info[:2],flush=True);f=sys.stdin.buffer;'
        'm=json.loads(f.readline());sys.argv=m["argv"];exec(compile(f.read(m["size"]),"varvite.py","exec"))')


# Run by sh on the other machine when no Python is named: the first one there that has what Varvite needs. A shell reached by
# ssh often lacks ~/.local/bin on its PATH, and where uv installed Python it may have no python3.14 at all.
FIND = ('for p in python3 python3.14 "$HOME/.local/bin/python3.14" /opt/homebrew/bin/python3.14 /usr/local/bin/python3.14 '
        '"$(uv python find 3.14 2>/dev/null)" "$("$HOME/.local/bin/uv" python find 3.14 2>/dev/null)"; do '
        '"$p" -c "import compression.zstd" >/dev/null 2>&1 && exec "$p" -I -c "$0"; done; exec python3 -I -c "$0"')


class _Line:
    """The conversation, seen from here."""

    def __init__(self, host, root, python, placing=False):
        self.host = host
        start = f"{python} -I -c '{BOOT}'" if python else f"sh -c '{FIND}' '{BOOT}'"
        self.ssh = subprocess.Popen([*SSH, "--", host, start], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            greeting = self._greeting()
            if greeting[1] == "wants":
                if tuple(map(int, greeting[-2:])) < (3, 14):
                    raise VarviteError(f"{host} has Python {'.'.join(greeting[-2:])}, and Varvite needs 3.14 or newer there. "
                                       "If it has one under another name, give that name with --python")
                code = Path(__file__).read_bytes()
                flags = ["--readable", "--placing"] if placing else ["--readable"]
                self._say({"argv": ["varvite", "receive", *flags, "--", root], "size": len(code)}, code)
                greeting = self._greeting()
            if greeting != ["varvite", "receives", str(PROTOCOL)]:
                raise VarviteError(f"the Varvite installed on {host} is of another version")
        except BaseException:
            self.close(at_once=True)
            raise

    def _greeting(self):
        """The first line that is ours. What the shell there prints before it, such as a welcome, is passed over."""
        heard = 0
        while heard < 1 << 16 and (line := self.ssh.stdout.readline(1 << 16)):
            if line.startswith((b"varvite wants ", b"varvite receives ")):
                return line.decode().split()
            heard += len(line)
        try:
            dropped = heard < 1 << 16 and self.ssh.wait(10) == 255  # what ssh says when it was ssh that failed
        except subprocess.TimeoutExpired:
            dropped = True
        raise (Disconnected if dropped else VarviteError)(f"{self.host} did not answer as Varvite does")

    def _say(self, about, data=b""):
        try:
            self.ssh.stdin.write(_lines(about))
            self.ssh.stdin.write(data)
            self.ssh.stdin.flush()
        except OSError as problem:
            raise Disconnected(f"the connection to {self.host} broke") from problem

    def call(self, call, data=b"", /, **more):
        self._say({"call": call, "size": len(data), **more}, data)
        try:
            about = json.loads(self.ssh.stdout.readline(LARGEST))
            answer = self.ssh.stdout.read(_size_of(about))
        except BROKEN:  # half a line
            answer, about = b"", {"size": -1}
        if len(answer) != about["size"]:
            raise Disconnected(f"the connection to {self.host} broke")
        if kind := about.get("error"):
            known = {c.__name__: c for c in (SourceChanged, Damaged, NotFound, Busy)}
            raise known.get(kind, VarviteError)(about.get("problems") or f"{self.host}: {about.get('text')}")
        return answer

    def close(self, at_once=False):
        if at_once:
            self.ssh.kill()
        with contextlib.suppress(OSError):
            self.ssh.stdin.close()
        self.ssh.stdout.close()
        self.ssh.wait()


def _size_of(about):
    if not 0 <= about["size"] <= LARGEST:
        raise ValueError("no such size")
    return about["size"]


def _receive(store, readable, placing=False):
    """The conversation, seen from the machine with the store. Unless it is readable, all the other side can do is add to it."""
    hear, say = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # nothing but answers may go to the other side
    writer = packs = None

    def answer(call, data, about):
        nonlocal writer, packs
        pieces = lambda: [data[at:at + 32].hex() for at in range(0, len(data), 32)]
        match call:
            case "begin":
                writer = _Writer(store, about["wait"])
                return b""
            case "held" if writer:
                asked = pieces()
                held = writer.held(asked)
                return bytes(piece in held for piece in asked)
            case "put" if writer:
                writer.put(data)
                return b""
            case "publish" if writer:
                about, *entries = map(json.loads, io.BytesIO(zstd.decompress(data)))
                if not readable:
                    about["created"] = None  # whoever may only add does not choose which snapshot is the newest
                return _lines(_to_send(writer.publish(entries, about)))
            case "placeable" if placing and readable:
                _placeable(store, _spot(Path.home() / Path(about["destination"]).expanduser()))
                return b""
            case "place" if placing and readable:    # it writes outside the store, so leave to read is not enough
                global _progress
                if about["progress"] != "none":  # what is said here reaches the other side's screen through ssh
                    os.environ["COLUMNS"] = str(about["columns"])
                    _progress = _Progress(sys.stderr, about["progress"] == "bar")
                    _progress.color = about.get("color", _progress.color)     # as chosen where it is read
                try:
                    done = _place(store, about["id"], Path.home() / Path(about["destination"]).expanduser())
                finally:
                    _progress = None
                return _lines([_to_send(done.snapshot), done.destination, done.previous, done.inexact])
            case "survey" if readable:
                found, unreadable = store._survey()
                rows = [_to_send(s) for s in found]
                if about.get("full_ids"):
                    for row, snap in zip(rows, found):
                        row["id"] = snap.manifest.name.removesuffix(".jsonl.zst")
                return _lines([rows, {path.name: why for path, why in unreadable.items()}])
            case "verify" if readable:
                return _lines([_to_send(s) for s in store.verify(about["id"])])
            case "get" if readable:
                snap = store.get(about["id"])
                return _lines([snap.manifest.name, _to_send(snap)])
            case "packs" if readable:
                packs = packs or _Packs(store.packs, _unchanged)
                found = [packs.find(piece) for piece in pieces()]
                if not all(found):
                    raise Damaged([f"{found.count(None)} pieces of it are lost", *packs.damaged.values()])
                return _lines(sorted({path.name for path, _ in found}))
            case "file" if readable and about["folder"] in ("packs", "snapshots") and NAME.fullmatch(about["name"]):
                return (store.root / about["folder"] / about["name"]).read_bytes()
        raise VarviteError(f"this store does not answer the call {call!r}")

    say.write(f"\nvarvite receives {PROTOCOL}\n".encode())
    say.flush()
    while line := hear.readline(1 << 16):
        try:
            about = json.loads(line)
            if len(data := hear.read(_size_of(about))) != about["size"]:
                return
        except BROKEN:
            return  # the line broke, and with it what was being said
        try:
            result, about = answer(about["call"], data, about), {}
        except (VarviteError, OSError, *BROKEN) as problem:
            result, about = b"", {"error": type(problem).__name__, "text": str(problem), "problems": getattr(problem, "problems", None)}
        say.write(_lines({**about, "size": len(result)}) + result)
        say.flush()


def _to_send(snap):
    return {k: getattr(snap, k) for k in ("id", "label", "files", "bytes", "stored_bytes", "damaged")} | {
        "created": snap.created.isoformat(), "source": str(snap.source)}


def _as_sent(facts):
    return Snapshot(**facts | {"created": datetime.datetime.fromisoformat(facts["created"]), "source": Path(facts["source"]),
                               "damaged": tuple(facts["damaged"])})


class _FarWriter:
    """The three calls of a writer, answered by one on the other machine."""

    def __init__(self, line):
        self.line = line

    def held(self, pieces):
        return set(itertools.compress(pieces, self.line.call("held", b"".join(map(bytes.fromhex, pieces)))))

    def put(self, pack):
        self.line.call("put", pack)

    def publish(self, entries, about):
        try:
            return _as_sent(json.loads(self.line.call("publish", zstd.compress(_lines(about, *entries)))))
        except Disconnected as problem:
            raise Disconnected(f"{problem} just when the snapshot was being made. List the snapshots there to see whether it exists") from None


class Remote(_Target):
    """A store on another machine, reached with ssh. Varvite sends itself along, so all it needs there is Python 3.14 or newer."""

    def __init__(self, place, *, python=None, level=10):
        if not (parts := PLACE.fullmatch(place)):
            raise ValueError(f"{place!r} is not of the form HOST:STORE")
        self.host, self.root, self.python, self.level = re.sub(r"[\[\]]", "", parts[1]), parts[2], python, level

    @contextlib.contextmanager
    def _line(self, placing=False):
        line = _Line(self.host, self.root, self.python, placing)
        try:
            yield line
        except BaseException:
            line.close(at_once=True)
            raise
        line.close()

    @contextlib.contextmanager
    def _writer(self, wait):
        with self._line() as line:
            line.call("begin", wait=wait)
            yield _FarWriter(line)

    def _refuse(self, tree):
        pass

    def _survey(self):
        with self._line() as line:
            found, unreadable = json.loads(line.call("survey"))
        return list(map(_as_sent, found)), unreadable

    def _history(self, id=None):
        """Fetch only manifests over one connection. Keep at most one temporary manifest at a time."""
        with self._line() as line, tempfile.TemporaryDirectory() as tmp:
            if id is None:
                found, lost = json.loads(line.call("survey", full_ids=True))
                ids = [s["id"] for s in reversed(found)]
            else:
                ids, lost = [id], {}
            for short in ids:
                name, _ = self._get(line, short)
                path = Path(tmp) / name
                path.write_bytes(line.call("file", folder="snapshots", name=name))
                header, entries = _read_manifest(path)
                snap = Store(tmp)._snapshot(path, header, _entries={e["path"]: e for e in _checked_paths(entries)})
                path.unlink()
                yield name.removesuffix(".jsonl.zst"), replace(snap, manifest=None)
            if lost:
                raise Damaged(list(lost.values()))

    def _placeable(self, destination):
        with self._line(placing=True) as line:
            line.call("placeable", destination=destination)

    def _place(self, id, destination):
        """As _place, done by the other machine."""
        shown = "none" if not _progress else "bar" if _progress.bar else "log"
        color = bool(_progress and _progress.color)
        try:
            with self._line(placing=True) as line:
                facts, final, previous, inexact = json.loads(line.call("place", id=id, destination=destination, progress=shown,
                                                              color=color, columns=shutil.get_terminal_size().columns))
        except Disconnected as problem:
            raise Disconnected(f"{problem} while the folder was being made there. It may or may not have finished: look before "
                               "running this again") from None
        return Copy(_as_sent(facts), f"{self.host}:{final}", previous and f"{self.host}:{previous}", tuple(inexact))

    def get(self, id):
        """As Store.get."""
        with self._line() as line:
            return self._get(line, id)[1]

    def _get(self, line, id):
        name, facts = json.loads(line.call("get", id=id))
        if not NAME.fullmatch(name) or not name.startswith(facts["id"]) or id != "latest" and not name.startswith(id):
            raise VarviteError(f"{self.host} answered with snapshot {name[:26]} when asked for {id}")
        return name, _as_sent(facts)

    def verify(self, id=None):
        """As Store.verify. The other machine reads and checks; nothing is copied here."""
        with self._line() as line:
            return list(map(_as_sent, json.loads(line.call("verify", id=id))))

    def restore(self, id, destination, *, only=()):
        """As Store.restore. The packs it needs are first copied to a store beside the destination, which checks them and is then removed."""
        final, only = Path(os.path.abspath(Path(destination).expanduser())), _listed(only)
        _must_be_new(final)
        with self._line() as line:
            near = Store(tempfile.mkdtemp(prefix=".varvite-", dir=final.parent))

            def fetch(folder, name):
                if not NAME.fullmatch(name):
                    raise VarviteError(f"{self.host} named a file {name!r}, which no store has")
                (near.root / folder).mkdir(exist_ok=True)
                (near.root / folder / name).write_bytes(data := line.call("file", folder=folder, name=name))
                if _progress:
                    _progress.add(len(data))
            try:
                fetch("snapshots", name := self._get(line, id)[0])
                needed = dict.fromkeys(piece for e in _choose(near.manifests / name, only) for piece in _pieces(e))
                if _progress:
                    _progress.phase("fetching")
                for pack in json.loads(line.call("packs", b"".join(map(bytes.fromhex, needed)))):
                    fetch("packs", pack)
                return replace(near.restore(name.partition(".")[0], final, only=only), manifest=None)
            finally:
                _discard(near.root)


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
        p = commands.add_parser(name, help=help, aliases=["send"] if name == "create" else [])
        if name != "copy":
            p.add_argument("store", help="a folder, or HOST:FOLDER to reach it with ssh")
        p.add_argument("--python", metavar="COMMAND", help="how to start Python 3.14 or newer on HOST; found by itself if not given")
        if name in ("create", "restore", "recover", "archive", "copy"):
            shown = p.add_mutually_exclusive_group()
            for flag, value, about in (("--progress-bar", "bar", "a bar redrawn in place, for a person (the default in a terminal)"),
                                       ("--progress-log", "log", "a line of key=value every 10 seconds, for a program or agent"),
                                       ("--no-progress", "none", "say nothing until done")):
                shown.add_argument(flag, dest="progress", action="store_const", const=value, help=about)
            shown.add_argument("-q", "--quiet", action="store_true", help="say nothing but warnings and errors")
        for argument, options in arguments:
            p.add_argument(argument, **options)

    command("create", "take a snapshot of a folder, or of what a command prints", ("source", {"nargs": "+", "help": "the folder, or after --from-command and -- the command"}),
            ("--from-command", {"metavar": "NAME", "help": "keep what a command prints, as a file with this name"}), ("--label", {"default": ""}),
            ("--exclude", {"action": "append", "default": [], "metavar": "PATTERN", "help": "such as cache or '**/*.tmp'; may be repeated"}))
    command("copy", "make a folder here or at HOST:FOLDER hold what this one holds", ("source", {"help": "a folder on this machine"}),
            ("destination", {"help": "a folder, or HOST:FOLDER; what has that name already is renamed with the date"}),
            ("--store", {"metavar": "FOLDER", "help": "where the destination's machine keeps the snapshots"}),
            ("--exclude", {"action": "append", "default": [], "metavar": "PATTERN", "help": "such as cache or '**/*.tmp'; may be repeated"}))
    command("estimate", "measure a snapshot without writing (local only)", ("source", {}), ("--label", {"default": ""}))
    command("archive", "prove a full restore and keep the source", ("source", {}), ("--label", {"default": ""}))
    command("search", "look up old paths, names, dates and labels", ("terms", {"nargs": "*"}),
            ("--paths", {"action": "store_true", "help": "show files even when a label or folder matched"}),
            ("--limit", {"type": int, "default": 10, "help": "maximum paths to print per snapshot"}))
    command("recover", "retrieve an exact old path into a new folder", ("original", {}), ("destination", {}),
            ("--id", {"help": "choose a dated snapshot when several contain the path"}))
    command("list", "list the snapshots, oldest first")
    command("verify", "check one snapshot, or all", ("id", {"nargs": "?"}))
    command("restore", "write a snapshot out as a new folder", ("id", {"help": "an id from list, its beginning, or 'latest'"}), ("destination", {}),
            ("--only", {"action": "append", "default": [], "metavar": "PATH", "help": "a file or folder in the snapshot; may be repeated"}))
    command("receive", "answer a Varvite on another machine; for a key that may do nothing but add to this store", ("--readable", {"action": "store_true", "help": "let it read as well"}),
            ("--placing", {"action": "store_true", "help": "let it make and rename folders anywhere this account can, as copy does"}))
    argv = sys.argv[1:] if argv is None else list(argv)
    early = 0       # --progress-bar, --quiet and their like may also come before the command
    while early < len(argv) and argv[early] in ("--progress-bar", "--progress-log", "--no-progress", "-q", "--quiet"):
        early += 1
    if early:
        argv = argv[early:early + 1] + argv[:early] + argv[early + 1:]
    args = parser.parse_args(argv)
    for ending in (signal.SIGTERM, signal.SIGHUP):  # when told to stop, remove what is only half written first
        if signal.getsignal(ending) is signal.SIG_DFL:  # nohup, for one, has it ignored
            signal.signal(ending, lambda number, frame: sys.exit(128 + number))
    if args.command in ("create", "send") and not args.from_command and len(args.source) > 1:
        parser.error("one folder at a time")
    global _progress
    quiet = getattr(args, "quiet", False)
    shown = "none" if quiet else getattr(args, "progress", "none") or ("bar" if sys.stderr.isatty() else "none")
    say = (lambda *a, **k: None) if quiet else print     # what only reports success
    warn = (lambda text: print(text, file=sys.stderr)) if quiet else print
    _progress = None if shown == "none" else _Progress(sys.stderr, shown == "bar")
    try:
        if args.command == "copy":
            if PLACE.fullmatch(args.source):
                parser.error("copy sends a folder from this machine; run it on the machine that has the folder")
            done = copy(args.source, args.destination, store=args.store, exclude=args.exclude, python=args.python)
            say(f"Copied to {done.destination}: {done.snapshot.files} files, {_size(done.snapshot.bytes)}. Read back and compared.")
            if done.previous:
                say(f"What was there is now {done.previous}")
            if done.skipped:
                warn(f"Left out {len(done.skipped)} socket{'s' if len(done.skipped) != 1 else ''}, which cannot be copied:")
                for path in done.skipped:
                    warn(f"   {path!r}")
            if done.inexact:
                warn(f"This disk could not hold the exact permissions, time or spelling of {len(done.inexact)} paths, such as {done.inexact[0]}.")
            return
        store = Remote(args.store, python=args.python) if PLACE.fullmatch(args.store) and args.command != "receive" else Store(args.store)
        if args.command == "estimate" and isinstance(store, Remote):
            parser.error(f"{args.command} needs a local store")
        if args.command == "estimate":
            e = estimate(store, args.source, label=args.label)
            print(f"{e.files} files, {e.bytes} logical bytes, {e.source_allocated_bytes} allocated, {e.duplicate_bytes} repeated.")
            print(f"{e.new_bytes} new bytes before compression, {e.stored_bytes} compressed including the manifest.")
            print(f"Estimated additional allocation: {e.allocated_bytes} bytes.")
            if not e.same_volume:
                print(f"Separate volumes. Source private bytes: {e.private_bytes}.")
            elif e.private_bytes is not None:
                print(f"Source private bytes: {e.private_bytes}. Estimated net saving if retired: {e.private_bytes - e.allocated_bytes} bytes.")
            else:
                print("Private allocation unknown. Net saving unknown.")
            if e.damaged:
                print(f"Warning: {len(e.damaged)} damaged pack(s).", file=sys.stderr)
        elif args.command == "archive":
            snap = archive(store, args.source, label=args.label)
            say(f"{_line(snap)}\nVerified a full restore. Source kept.")
            if snap.manifest:
                say(f"Manifest: {snap.manifest}")
        elif args.command == "search":
            if args.limit < 0:
                parser.error("--limit must be nonnegative")
            shown = False
            for key, snap, matches in search(store, *args.terms, paths=args.paths):
                print(key, repr(str(snap.source)), repr(snap.label))
                for path in matches[:args.limit]:
                    print("  ", repr(path))
                if len(matches) > args.limit:
                    print(f"  {len(matches) - args.limit} more paths. Increase --limit to see more.")
                shown = True
            if not shown:
                print("No matching snapshots.")
        elif args.command == "receive":
            _receive(store, args.readable, args.placing)
        elif args.command in ("create", "send"):
            if args.from_command:
                s = store.create_from(args.source, args.from_command, label=args.label)
            else:
                s = store.create(args.source[0], label=args.label, exclude=args.exclude)
            say(f"{_line(s)}\nNew contents {_size(s.new_bytes)}, stored in {_size(s.stored_bytes)}. Read back and verified.")
            for name in s.damaged:
                warn(f"Pack {name[:12]} is damaged. What this snapshot needs of it is stored again. Run verify to see what older ones lost.")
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
            if args.command == "recover":
                s = recover(store, args.original, args.destination, id=args.id)
            else:
                s = store.restore(args.id, args.destination, only=args.only)
            say(f"Restored {s.id} to {args.destination}. Every file was read back and compared.")
            if s.inexact:
                warn(f"This disk could not hold the exact permissions, time or spelling of {len(s.inexact)} paths, such as {s.inexact[0]}.")
    except (VarviteError, OSError, ValueError) as problem:
        sys.exit(f"varvite: {problem}")
    finally:
        _progress = None


if __name__ == "__main__":
    main()
