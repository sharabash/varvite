"""What Varvite promises, tested. Run: python3 -m unittest (in this folder)."""
import hashlib
import io
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import varvite as V

HERE = Path(__file__).resolve().parent
HASHER = next((c for c in ("shasum -a 256", "sha256sum") if shutil.which(c.split()[0])), None)


def picture(top):
    """A folder as plain facts, read without any code of the library."""
    seen = {}
    for folder, folders, files in os.walk(top):
        for name in [""] + folders + files:
            p = os.path.join(folder, name) if name else folder
            s = os.lstat(p)
            kind = "link " + os.readlink(p) if os.path.islink(p) else "dir" if os.path.isdir(p) else hashlib.sha256(Path(p).read_bytes()).hexdigest()
            seen[os.path.relpath(p, top)] = (kind, 0 if os.path.islink(p) else s.st_mode, s.st_mtime_ns)
    return seen


class Case(unittest.TestCase):
    def setUp(self):
        self.top = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.top, ignore_errors=True)
        self.tree, self.store = self.top / "tree", V.Store(self.top / "store")
        self.tree.mkdir()

    def write(self, name, data, mtime=None):
        path = self.tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if mtime:
            os.utime(path, ns=(mtime, mtime))
        return path

    def packs(self):
        return sorted(self.store.packs.glob("*"))

    def header(self, snap):
        return V._read_manifest(next(p for p in self.store.manifests.iterdir() if p.name.startswith(snap.id)))[0]

    def spoil(self, path, at=-9):
        data = bytearray(path.read_bytes())
        data[at] ^= 1
        path.write_bytes(data)


class RoundTrip(Case):
    def test_everything_comes_back(self):
        self.write("a.txt", b"hello", 1_600_000_000_123_456_789)
        self.write("deep/er/b.bin", os.urandom(5000))
        self.write("empty", b"")
        self.write("deep/run.sh", b"#!/bin/sh").chmod(0o755)
        self.write("naïve ☕ name\n", b"odd")
        (self.tree / "hollow/inside").mkdir(parents=True)
        os.symlink("../a.txt", self.tree / "deep/link")
        os.symlink("/nowhere/at all", self.tree / "dangling")
        self.write("locked/x", b"1")
        (self.tree / "locked").chmod(0o500)
        os.utime(self.tree / "hollow", ns=(10**18, 10**18))
        before = picture(self.tree)
        self.store.restore(self.store.create(self.tree).id, self.top / "out")
        self.assertEqual(picture(self.top / "out"), before)
        self.assertEqual(picture(self.tree), before)
        (self.tree / "locked").chmod(0o700)
        (self.top / "out/locked").chmod(0o700)

    def test_random_trees_through_many_snapshots(self):
        rnd, shots = random.Random(7), []
        for _ in range(6):
            for _ in range(12):
                name = "/".join(rnd.choice("abc") + rnd.choice("xyz") for _ in range(rnd.randint(1, 3))) + ".d"
                try:
                    self.write(name, rnd.choice([b"", b"same", rnd.randbytes(rnd.randint(1, 4000))]))
                except (NotADirectoryError, IsADirectoryError, FileExistsError):
                    continue
            for p in [p for p in self.tree.rglob("*") if p.is_file()]:
                if rnd.random() < 0.2:
                    p.unlink()
            shots.append((self.store.create(self.tree).id, picture(self.tree)))
        self.assertEqual(len(self.store.verify()), 6)
        for n, (id, before) in enumerate(shots):
            self.store.restore(id, self.top / f"out{n}")
            self.assertEqual(picture(self.top / f"out{n}"), before)

    def test_large_files_are_kept_in_pieces(self):
        with mock.patch.object(V, "BLOCK", 1000), mock.patch.object(V, "PACK", 3000):
            data = bytearray(os.urandom(10_500))
            self.write("big", data)
            self.assertEqual(self.store.create(self.tree).new_bytes, 10_500)
            data[4321] ^= 1
            self.write("big", data)
            second = self.store.create(self.tree)
            self.assertEqual(second.new_bytes, 1000)
            self.store.restore(second.id, self.top / "out")
            self.assertEqual((self.top / "out/big").read_bytes(), data)
            self.assertGreater(len(self.packs()), 3)

    def test_restored_files_share_nothing(self):
        for name in ("a", "b", "c/d"):
            self.write(name, b"the same bytes")
        self.store.restore(self.store.create(self.tree).id, self.top / "out")
        files = [self.top / "out" / n for n in ("a", "b", "c/d")]
        self.assertEqual(len({p.stat().st_ino for p in files}), 3)
        self.assertEqual({p.stat().st_nlink for p in files}, {1})
        files[0].write_bytes(b"changed")
        self.assertEqual(files[1].read_bytes(), b"the same bytes")
        self.store.verify()

    def test_part_of_a_snapshot(self):
        for name in ("runs/1/a", "runs/1/b", "runs/2/a", "notes"):
            self.write(name, name.encode())
        id = self.store.create(self.tree).id
        self.store.restore(id, self.top / "out", only=["runs/1", "notes"])
        self.assertEqual({p for p in picture(self.top / "out")}, {".", "runs", "runs/1", "runs/1/a", "runs/1/b", "notes"})
        with self.assertRaises(V.NotFound):
            self.store.restore(id, self.top / "out2", only=["runs/3"])
        self.assertFalse((self.top / "out2").exists())

    def test_excluded_paths_are_left_out_and_recorded(self):
        for name in ("keep", "cache/x", "deep/y.tmp"):
            self.write(name, b"1")
        snap = self.store.create(self.tree, exclude=["cache", "**/*.tmp"])
        self.assertEqual(set(snap.entries()), {".", "keep", "deep"})
        self.assertFalse(snap.covers(self.tree / "cache/x"))
        self.assertEqual(self.header(snap)["exclude"], ["cache", "**/*.tmp"])

    def test_one_pattern_or_path_may_be_a_plain_string(self):
        for name in ("a", "b", "ab", "x.tmp"):
            self.write(name, name.encode())
        snap = self.store.create(self.tree, exclude="*.tmp")
        self.assertEqual(set(snap.entries()), {".", "a", "b", "ab"})
        self.assertEqual(set(self.store.create(self.tree, exclude=iter(["*.tmp", "a"])).entries()), {".", "b", "ab"})
        self.store.restore(snap.id, self.top / "one", only="ab")
        self.assertEqual(set(picture(self.top / "one")), {".", "ab"})
        self.store.restore(snap.id, self.top / "all", only=".")
        self.assertEqual(set(picture(self.top / "all")), {".", "a", "b", "ab"})

    @unittest.skipUnless(HASHER and shutil.which("zstd"), "needs the zstd command, and shasum or sha256sum")
    def test_no_library_is_needed_to_read_a_store(self):
        self.write("x/one", b"first" * 100)
        self.write("two", b"second")
        self.store.create(self.tree)
        out = self.top / "by hand"
        out.mkdir()
        run = lambda c: subprocess.run(c, shell=True, check=True, capture_output=True, text=True, cwd=out).stdout
        for f in [*self.packs(), *self.store.manifests.iterdir()]:
            self.assertIn(run(f"{HASHER} '{f}'").split()[0], f.name)
        run(f"zstd -dc --long=27 '{self.packs()[0]}' | tar xf -")
        lines = [json.loads(l) for l in run(f"zstd -dc '{next(self.store.manifests.iterdir())}'").splitlines()[1:]]
        for e in lines:
            if e["kind"] == "file":
                self.assertEqual((out / "data" / e["sha256"]).read_bytes(), (self.tree / e["path"]).read_bytes())


def rows(n, seed=1):
    """Something like a dump of a table."""
    rnd = random.Random(seed)
    return b"".join(b"%d\t%s\t%d\n" % (i, rnd.randbytes(12).hex().encode(), rnd.randrange(10**6)) for i in range(n))


class Dribble(io.RawIOBase):
    """A pipe that hands over a little at a time."""

    def __init__(self, data):
        self.data, self.rnd = io.BytesIO(data), random.Random(5)

    def readable(self):
        return True

    def readinto(self, room):
        some = self.data.read(self.rnd.randint(1, min(len(room), 70_000)))
        room[:len(some)] = some
        return len(some)


class Cutting(Case):
    def cuts(self, data):
        return [len(piece) for piece in V._cut(io.BytesIO(data))]

    def test_where_the_cuts_are(self):
        """If this fails, every large file in every store counts as new once. Only change it knowing that."""
        self.assertEqual(self.cuts(random.Random(1).randbytes(20 << 20)), [1886174, 1354137, 2156494, 2672853, 1120952, 1159042, 2175064, 2438410, 1839201, 3224241, 944952])
        self.assertEqual(self.cuts(rows(500_000)), [1113022, 1080935, 1758825, 1152563, 1814410, 2753829, 1324095, 1563112, 2680569, 1928154, 1901471, 262206])
        self.assertEqual(self.cuts(bytes(20 << 20)), [8 << 20, 8 << 20, 4 << 20])

    def test_pieces_are_the_file_and_neither_too_small_nor_too_large(self):
        for data in (rows(400_000), random.Random(2).randbytes(V.BLOCK + 1), bytes(range(256)) * 70_000, b"one row\n" * 2_000_000, os.urandom(V.BLOCK * 2)):
            pieces = list(V._cut(io.BytesIO(data)))
            self.assertEqual(b"".join(pieces), data)
            self.assertTrue(all(V.SMALLEST < len(p) <= V.BLOCK for p in pieces[:-1]) and pieces[-1])
            self.assertEqual(pieces, list(V._cut(io.BufferedReader(Dribble(data)))))

    def test_small_files_stay_whole(self):
        for size in (0, 1, V.SMALLEST + 1, V.BLOCK):
            self.assertEqual(self.cuts(os.urandom(size)), [size] if size else [])

    def test_a_row_added_or_removed_early_stores_little(self):
        table = rows(900_000)
        self.write("dump.sql", table)
        whole = self.store.create(self.tree).new_bytes
        self.assertEqual(whole, len(table))
        middle = table.index(b"\n", 6_000_000) + 1
        for changed in (b"-- a new first line\n" + table, table[:middle] + rows(1, seed=9) + table[middle:], table[middle:], table + rows(5)):
            self.write("dump.sql", changed)
            self.assertLess(self.store.create(self.tree).new_bytes, whole // 4)
        self.store.restore("latest", self.top / "out")
        self.assertEqual((self.top / "out/dump.sql").read_bytes(), changed)
        self.assertEqual(len(self.store.verify()), 5)


class OnlyWhatIsNew(Case):
    def test_an_unchanged_folder_stores_no_contents(self):
        self.write("a", os.urandom(10_000))
        self.store.create(self.tree)
        packs = self.packs()
        again = self.store.create(self.tree)
        self.assertEqual((again.new_bytes, self.packs()), (0, packs))

    def test_a_moved_or_copied_file_stores_no_contents(self):
        self.write("a", os.urandom(10_000))
        self.store.create(self.tree)
        os.rename(self.tree / "a", self.tree / "b")
        self.write("c", (self.tree / "b").read_bytes())
        self.assertEqual(self.store.create(self.tree).new_bytes, 0)

    def test_near_copies_take_almost_no_space(self):
        body = os.urandom(300_000)
        for n in range(20):
            self.write(f"{n}/session.json", body + b"%d" % n)
        self.assertLess(self.store.create(self.tree).stored_bytes, 330_000)


    def test_a_pack_counts_what_small_pieces_take_beside_their_bytes(self):
        for n in range(300):
            self.write(f"{n}", b"%d" % n)
        with mock.patch.object(V, "PACK", 100_000):
            self.store.create(self.tree)
        for p in self.packs():
            with V._unpacked(p) as f:
                self.assertLessEqual(len(f.read()), 100_000 + V.tarfile.RECORDSIZE)
        self.assertEqual(len(self.store.verify()), 1)


class ColdStorage(Case):
    def test_an_estimate_uses_the_real_packer_without_writing(self):
        data = b"hello" * 20000
        self.write("one", data)
        self.write("two", data)
        self.write("three", data + b".")
        first = V.estimate(self.store, self.tree)
        self.assertFalse(self.store.root.exists())
        self.assertEqual(first.duplicate_bytes, len(data))
        self.assertEqual(first.new_bytes, len(data) * 2 + 1)
        self.assertLess(first.stored_bytes, 5000)
        snap = self.store.create(self.tree)
        self.assertLess(abs(first.stored_bytes - snap.stored_bytes), 100)
        before = picture(self.store.root)
        again = V.estimate(self.store, self.tree)
        self.assertEqual(again.new_bytes, 0)
        self.assertEqual(picture(self.store.root), before)
        self.spoil(self.packs()[0])
        damaged = V.estimate(self.store, self.tree)
        self.assertTrue(damaged.damaged)
        self.assertEqual(damaged.new_bytes, first.new_bytes)

    def test_conflicting_locations_and_nonfolders(self):
        for location in [self.tree, self.tree / "store", self.top]:
            with self.assertRaises(ValueError):
                V.estimate(V.Store(location), self.tree)
        with self.assertRaises(NotADirectoryError):
            V.estimate(self.store, self.write("file", b"data"))

    def test_prove_the_full_tree_including_links_and_large_files(self):
        self.write("one", b"data" * (V.BLOCK // 4 + 1))
        (self.tree / "link").symlink_to("one")
        before = picture(self.tree)
        snap = V.archive(self.store, self.tree, label="finished")
        self.assertTrue(snap.matches(self.tree))
        self.assertEqual(picture(self.tree), before)
        self.assertFalse(list(self.store._tmp.iterdir()))
        self.write("extra", b"")
        self.assertFalse(snap.matches(self.tree))
        (self.tree / "extra").unlink()
        (self.tree / "one").chmod(0o500)
        self.assertFalse(snap.matches(self.tree))

    def test_archive_never_certifies_a_changed_source(self):
        self.write("one", b"before")
        restore = self.store.restore

        def changed(*a, **k):
            proof = restore(*a, **k)
            self.write("one", b"after!")
            return proof

        with mock.patch.object(self.store, "restore", changed), self.assertRaises(V.SourceChanged):
            V.archive(self.store, self.tree)
        self.assertEqual((self.tree / "one").read_bytes(), b"after!")
        self.assertFalse(list(self.store._tmp.iterdir()))

    def test_no_archive_success_without_a_real_restore(self):
        self.write("one", b"before")
        with mock.patch.object(self.store, "_fill", side_effect=OSError("full")), self.assertRaises(OSError):
            V.archive(self.store, self.tree)
        self.assertTrue((self.tree / "one").exists())
        self.assertFalse(list(self.store._tmp.iterdir()))


class ColdHistory(Case):
    def test_find_by_topic_and_old_path_after_move(self):
        original = self.write("reports/Result.txt", b"original")
        self.write("reports/extra", b"other")
        before = picture(self.tree)
        V.archive(self.store, self.tree, label="finished June run")
        self.assertEqual(picture(self.tree), before)
        self.tree.rename(self.top / "away")
        (key, snap, paths), = V.search(self.store, "june", "result.TXT")
        self.assertTrue(key.startswith(snap.id))
        self.assertEqual(paths, ["reports/Result.txt"])
        self.assertEqual(snap.entries()["reports/Result.txt"]["size"], 8)
        self.assertEqual(len(list(V.search(self.store, original))), 1)
        self.assertEqual(list(V.search(self.store, "no such topic")), [])
        out = self.top / "copy"
        V.recover(self.store, original, out)
        self.assertEqual((out / "reports/Result.txt").read_bytes(), b"original")
        self.assertFalse((out / "reports/extra").exists())
        self.assertFalse(self.tree.exists())
        with self.assertRaises(FileExistsError):
            V.recover(self.store, original, out)

    def test_reused_path_requires_a_dated_id(self):
        original = self.write("answer", b"A")
        first = self.store.create(self.tree)
        original.write_bytes(b"B")
        self.store.create(self.tree)
        out = self.top / "copy"
        with self.assertRaisesRegex(V.NotFound, "2 versions"):
            V.recover(self.store, original, out)
        with self.assertRaises(ValueError):
            V.recover(self.store, original, out, id="latest")
        with self.assertRaises(ValueError):
            V.recover(self.store, "answer", out)
        self.assertFalse(out.exists())
        key = next(k for k, snap, _ in V.search(self.store) if snap.id == first.id)
        V.recover(self.store, self.tree, out, id=key)
        self.assertEqual((out / "answer").read_bytes(), b"A")
        self.assertEqual(original.read_bytes(), b"B")

    def test_unreadable_manifest_cannot_hide_another_version(self):
        original = self.write("result", b"old")
        damaged = self.store.create(self.tree)
        original.write_bytes(b"new")
        second = self.store.create(self.tree)
        self.spoil(next(self.store.manifests.glob(damaged.id + "*")))
        out = self.top / "copy"
        with self.assertRaises(V.Damaged):
            V.recover(self.store, original, out)
        self.assertFalse(out.exists())
        V.recover(self.store, original, out, id=second.id)
        self.assertEqual((out / "result").read_bytes(), b"new")

    def test_search_reads_no_packs(self):
        self.write("logs/status", b"different")
        self.store.create(self.tree, label="old")
        self.spoil(self.packs()[0])
        (_, _, paths), = V.search(self.store, "old", paths=True)
        self.assertEqual(paths, ["logs", "logs/status"])
        with self.assertRaises(V.Damaged):
            V.recover(self.store, self.tree, self.top / "copy")


class NeverOverwrites(Case):
    def test_restore_refuses_whatever_is_there(self):
        self.write("a", b"1")
        id = self.store.create(self.tree).id
        for make in (lambda p: p.mkdir(), lambda p: p.write_text("mine"), lambda p: os.symlink("nowhere", p)):
            out = self.top / "out"
            make(out)
            with self.assertRaises(FileExistsError):
                self.store.restore(id, out)
            out.rmdir() if out.is_dir() else out.unlink()
        self.assertEqual({p.name for p in self.top.iterdir()}, {"tree", "store"})

    def test_a_file_that_appears_meanwhile_survives(self):
        self.write("a", b"1")
        id, out, real = self.store.create(self.tree).id, self.top / "out", V._scan
        with mock.patch.object(V, "_scan", side_effect=lambda *a: (out.write_text("mine"), real(*a))[1]):
            with self.assertRaises(FileExistsError):
                self.store.restore(id, out)
        self.assertEqual(out.read_text(), "mine")

    def test_a_snapshot_cannot_write_outside_its_folder(self):
        root = {"path": ".", "kind": "dir"}
        for bad in ("../x", "/etc/x", "a/../../x", "link/x", "a//b", ""):
            with self.assertRaises(V.Damaged, msg=bad):
                V._checked_paths([root, {"path": "link", "kind": "link", "target": "/"}, {"path": bad, "kind": "file"}])


class DamageIsFound(Case):
    def test_a_flipped_bit_anywhere(self):
        self.write("a", os.urandom(3000))
        snap = self.store.create(self.tree)
        for victim in (self.packs()[0], snap.manifest):
            for at in (5, 700 if victim != snap.manifest else 40, -1):
                good = victim.read_bytes()
                self.spoil(victim, at)
                with self.assertRaises(V.Damaged):
                    self.store.verify(snap.id)
                with self.assertRaises(V.Damaged):
                    self.store.restore(snap.id, self.top / "out")
                self.assertFalse((self.top / "out").exists())
                victim.write_bytes(good)
        self.store.verify()

    def test_a_missing_pack(self):
        self.write("a", b"1")
        id = self.store.create(self.tree).id
        self.packs()[0].unlink()
        with self.assertRaises(V.Damaged) as caught:
            self.store.verify(id)
        self.assertIn("a", str(caught.exception))

    def test_the_next_snapshot_does_not_trust_a_damaged_pack_and_heals_it(self):
        for at in (5, 700):
            with self.subTest(at=at):
                self.write("a", os.urandom(3000))
                first = self.store.create(self.tree)
                self.spoil(max(self.packs(), key=lambda p: p.stat().st_mtime_ns), at)
                second = self.store.create(self.tree)
                self.assertEqual((second.new_bytes, len(second.damaged)), (3000, 1))
                self.store.verify(second.id)
                self.store.verify(first.id)  # the same contents, whole again
                for p in self.packs():
                    if not V._named_by_contents(p):
                        p.unlink()

    def test_one_damaged_snapshot_does_not_hide_the_others(self):
        self.write("a", b"1")
        shots = [self.store.create(self.tree, created=V.datetime.datetime(2020, 1, n)) for n in (1, 9, 17)]
        for victim, latest in ((1, shots[2].id), (2, None)):
            good = shots[victim].manifest.read_bytes()
            shots[victim].manifest.write_bytes(good[:20])
            self.assertEqual([s.id for s in self.store.snapshots()], [s.id for s in shots if s != shots[victim]])
            with self.assertRaises(V.Damaged) as caught:
                self.store.verify()
            self.assertEqual(len(caught.exception.problems), 1)
            self.store.verify(shots[0].id)
            if latest:
                self.assertEqual(self.store.get("latest").id, latest)
            else:  # an older one must not pass for the newest
                with self.assertRaisesRegex(V.Damaged, shots[1].id):
                    self.store.restore("latest", self.top / "out")
            shots[victim].manifest.write_bytes(good)

    def test_an_older_snapshot_never_passes_for_the_newest(self):
        self.write("a", b"1")
        when = V.datetime.datetime(2026, 1, 9, 12)
        summer, winter = (V.datetime.timezone(V.datetime.timedelta(hours=h)) for h in (3, 2))
        for name, first, second in (("same second", when, when.replace(microsecond=9)), ("clocks went back", V.datetime.datetime(2026, 10, 30, 23, 50, tzinfo=summer), V.datetime.datetime(2026, 10, 30, 23, 10, tzinfo=winter))):
            with self.subTest(name):
                a, b = self.store.create(self.tree, created=first, label=name), self.store.create(self.tree, created=second, label=name)
                self.assertEqual(self.store.get("latest").id, b.id)
                good = b.manifest.read_bytes()
                b.manifest.write_bytes(good[:50])
                with self.assertRaisesRegex(V.Damaged, a.id):
                    self.store.get("latest")
                b.manifest.write_bytes(good)

    def test_a_flipped_bit_in_any_byte_of_a_snapshot_is_reported_and_hides_nothing(self):
        self.write("a", b"1")
        good = self.store.create(self.tree, created=V.datetime.datetime(2020, 1, 1))
        last = self.store.create(self.tree)
        data = last.manifest.read_bytes()
        for at in range(len(data)):
            changed = bytearray(data)
            changed[at] ^= 1 << at % 8
            last.manifest.write_bytes(changed)
            self.assertEqual([s.id for s in self.store.snapshots()], [good.id])
            for look in (self.store.verify, lambda: self.store.get("latest"), lambda: self.store.get(last.id)):
                self.assertRaises(V.Damaged, look)

    def test_verify_never_passes_over_nothing(self):
        with self.assertRaises(V.NotFound):
            V.Store(self.top / "mistyped").verify()
        self.write("a", os.urandom(3000))
        snap = self.store.create(self.tree)
        self.spoil(self.packs()[0], 5)
        manifest = snap.manifest.read_bytes()
        snap.manifest.unlink()
        with self.assertRaises(V.Damaged):
            self.store.verify()
        snap.manifest.write_bytes(manifest)
        self.write("b", b"so that the new pack is another one")
        self.assertEqual([len(s.damaged) for s in (self.store.create(self.tree), *self.store.verify())], [1, 1, 1])

    def test_what_does_not_read_back_is_never_published(self):
        self.write("a", b"1")
        real = V._settle

        def spoiling(fd):  # a disk that changes a byte on its way in
            real(fd)
            os.pwrite(fd, bytes([os.pread(fd, 1, 9)[0] ^ 1]), 9)
        self.store.create(self.tree)
        self.write("a", b"2")
        before = [*self.packs(), *self.store.manifests.iterdir()]
        with mock.patch.object(V, "_settle", spoiling):
            with self.assertRaises(V.Damaged):
                self.store.create(self.tree)
        self.assertEqual(([*self.packs(), *self.store.manifests.iterdir()], list(self.store._tmp.iterdir())), (before, []))

    def test_a_disk_that_returns_an_older_pack(self):
        self.write("a", b"old")
        self.store.create(self.tree)
        older, real = self.packs()[0], V._open_disk
        self.write("a", b"new")
        with mock.patch.object(V, "_open_disk", side_effect=lambda p: real(older)), self.assertRaises(V.Damaged):
            self.store.create(self.tree)
        self.assertEqual((len(self.packs()), len(self.store.verify())), (1, 1))

    def test_a_writer_takes_only_what_is_sound(self):
        """What a sender could get wrong, or could send on purpose. None of it may count as stored, or leave anything behind."""
        self.write("a", b"1")
        self.store.create(self.tree)
        writer, before = V._Writer(self.store, 0), self.packs()
        good = V._make_pack({V._hash(b"x"): b"x"}, 1)
        large = V._make_pack({V._hash(bytes(V.BLOCK + 1)): bytes(V.BLOCK + 1)}, 1)
        tar = lambda index: V.zstd.compress(self.tar({"index.json": json.dumps(index).encode()}))
        empty = V._hash(b"")
        for bad in (good + b"junk", V.zstd.compress(self.tar({"index.json": json.dumps({"blocks": {empty: 0}}).encode(), "else/" + empty: b""})),
                    tar({"blocks": []}), tar({"blocks": {"x": "1"}}), tar({}), tar([]), b"", b"noise", good[:-5], good[:20] + b"?" + good[21:], V._make_pack({V._hash(b"x"): b"y"}, 1), large):
            with self.assertRaises(V.Damaged, msg=bad[:30]):
                writer.put(bad)
        self.assertEqual((self.packs(), list(self.store._tmp.iterdir())), (before, []))
        about = {"label": "", "source": "x", "exclude": [], "created": None}
        top, file = {"path": ".", "kind": "dir", "mode": 0o700, "mtime_ns": 1}, {"path": "f", "kind": "file", "mode": 0o600, "mtime_ns": 1, "size": 1, "sha256": V._hash(b"x")}
        link = {"path": "f", "kind": "link", "target": "/etc", "mtime_ns": 1}
        for entries in ([top, file], [file], [], [top, {**file, "path": "../f"}], [top, {"path": "f"}], [top, link, {"path": "f", "kind": "x", "mode": 0o777, "mtime_ns": 1}],
                        [top, link, {**top, "path": "f"}], [top, {**link, "target": None}], [top, {**top, "path": 5}], [{**top, "mode": "7"}],
                        [top, {**top, "path": "d", "size": 1}], [top, {**file, "size": 0}], [top, {**link, "target": "a\0b"}], [top, 123], [top, []], [top, {**top, "path": []}]):
            with self.assertRaises(V.Damaged, msg=entries):
                writer.publish(entries, about)
        writer.put(good)
        for wrong in ({"source": None}, {"label": 5}, {"exclude": [1]}, {"created": "yesterday"}, {"created": "0001-01-01T00:00:00+14:00"}):
            with self.assertRaises(V.Damaged, msg=wrong):
                writer.publish([top, file], about | wrong)
        for wrong in ({"size": 2}, {"blocks": [V._hash(b"x")] * 2}, {"sha256": V._hash(b"y")}, {"size": None}):
            with self.assertRaises(V.Damaged, msg=wrong):
                writer.publish([top, {**file, **wrong}], about)
        self.assertEqual(len(self.store.snapshots()), 1)
        self.assertEqual(writer.publish([top, file], about).files, 1)
        writer.publish([top, file], about | {"created": "2020-01-01T00:00:00"})
        self.assertEqual(len(self.store.verify()), 3)

    def tar(self, files):
        made = io.BytesIO()
        with V.tarfile.open(fileobj=made, mode="w") as tar:
            for name, data in files.items():
                info = V.tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return made.getvalue()

    def test_what_nobody_may_read_comes_back_too(self):
        """Such as /etc/shadow, in a snapshot that root made."""
        writer = V._Writer(self.store, 0)
        writer.put(V._make_pack({V._hash(b"x"): b"x"}, 1))
        top = {"path": ".", "kind": "dir", "mode": 0o755, "mtime_ns": 10**18}
        file = {"path": "d/f", "kind": "file", "mode": 0, "mtime_ns": 10**18, "size": 1, "sha256": V._hash(b"x")}
        writer.publish([top, {**top, "path": "d", "mode": 0}, file], {"label": "", "source": "/etc", "exclude": [], "created": None})
        self.assertEqual(self.store.restore("latest", self.top / "out").inexact, ())
        self.assertEqual(os.lstat(self.top / "out/d").st_mode & 0o777, 0)
        (self.top / "out/d").chmod(0o700)
        self.assertEqual((os.lstat(self.top / "out/d/f").st_mode & 0o777, os.lstat(self.top / "out/d").st_mtime_ns), (0, 10**18))


class ALivingSource(Case):
    def test_covers_only_what_the_snapshot_holds(self):
        a = self.write("a", b"old")
        os.symlink("a", self.tree / "link")
        snap = self.store.create(self.tree)
        self.assertTrue(snap.covers(a))
        self.assertTrue(snap.covers(self.tree / "not there"))
        self.assertFalse(snap.covers(self.write("late", b"new")))
        self.assertFalse(snap.covers(self.tree / "link"))
        a.write_bytes(b"new")
        self.assertFalse(snap.covers(a))

    def test_a_file_that_never_rests_stops_the_snapshot(self):
        a, real = self.write("a", b"0"), os.fstat
        turn = iter(range(1, 1000))
        with mock.patch.object(V.os, "fstat", side_effect=lambda fd: (os.utime(a, ns=(next(turn), 1)), a.write_bytes(b"%d" % next(turn)), real(fd))[2]):
            with self.assertRaises(V.SourceChanged):
                self.store.create(self.tree)
        self.assertEqual(self.store.snapshots(), [])

    def test_a_file_changed_or_deleted_between_the_scan_and_the_pack(self):
        self.write("a", b"old"), self.write("b", b"other")
        real, done = V._scan, []

        def scan(*args, **more):
            found = real(*args, **more)
            if not done:
                done.append(1)
                self.write("a", b"new")
                (self.tree / "b").unlink()
            return found
        with mock.patch.object(V, "_scan", scan):
            snap = self.store.create(self.tree)
        self.store.restore(snap.id, self.top / "out")
        self.assertEqual({p.name: p.read_bytes() for p in (self.top / "out").iterdir()}, {"a": b"new"})

    def test_a_file_that_becomes_something_else_meanwhile(self):
        """At each of these moments the path holds something, so the snapshot must hold something there: the old or the new, never a gap."""
        def folder(p): p.mkdir(), (p / "in").write_bytes(b"in")
        def link(p): p.symlink_to("b")
        def pipe(p): os.mkfifo(p)
        for name, become, moment in ((n, f, m) for n, f in (("folder", folder), ("link", link), ("pipe", pipe)) for m in ("_capture", "_pack_files")):
            with self.subTest(becomes=name, before=moment):
                shutil.rmtree(self.tree)
                a = self.write("a", os.urandom(50))
                self.write("b", b"other")
                real, done = getattr(V, moment), []

                def then(*args):
                    if not done:
                        done.append(a.unlink())
                        become(a)
                    return real(*args)
                with mock.patch.object(V, moment, then):
                    if name == "pipe":
                        with self.assertRaisesRegex(V.VarviteError, "pipe"):
                            self.store.create(self.tree)
                        continue
                    snap = self.store.create(self.tree)
                self.store.restore(snap.id, self.top / (name + moment))
                without_top = lambda top: {k: v for k, v in picture(top).items() if k != "."}  # whose time the change above moved
                self.assertEqual(without_top(self.top / (name + moment)), without_top(self.tree))

    def test_a_source_that_goes_while_waiting_for_another_writer(self):
        self.write("a", b"1")
        real = V.Store._writing
        for become in (lambda: None, lambda: self.tree.symlink_to(self.top / "moved"), lambda: self.tree.write_bytes(b"file")):
            @V.contextlib.contextmanager
            def slow(store, wait):
                with real(store, wait):
                    self.tree.rename(self.top / "moved")
                    become()
                    yield
            with mock.patch.object(V.Store, "_writing", slow), self.assertRaises(V.SourceChanged):
                self.store.create(self.tree)
            self.assertEqual(self.store.snapshots(), [])
            self.tree.unlink(missing_ok=True)
            (self.top / "moved").rename(self.tree)

    def test_what_is_renamed_meanwhile_is_still_in_the_snapshot(self):
        for old, new in (("sub/x", "sub/y"), ("sub", "a sub"), ("sub", "z sub"), ("sub/x", "sub/a/b/x")):
            for moment in ("_capture", "_pack_files"):
                with self.subTest(old=old, new=new, before=moment):
                    shutil.rmtree(self.tree)
                    for name in ("sub/w", "sub/x", "m"):
                        self.write(name, os.urandom(50))
                    real, done = getattr(V, moment), []

                    def then(*args, **more):
                        if not done:
                            (self.tree / new).parent.mkdir(parents=True, exist_ok=True)
                            done.append((self.tree / old).rename(self.tree / new))
                        return real(*args, **more)
                    with mock.patch.object(V, moment, then):
                        snap = self.store.create(self.tree)
                    held = {e["sha256"] for e in snap.entries().values() if e["kind"] == "file"}
                    self.assertEqual(held, {hashlib.sha256(p.read_bytes()).hexdigest() for p in self.tree.rglob("*") if p.is_file()})
                    self.store.verify(snap.id)

    def test_a_log_that_is_rotated_before_it_is_stored(self):
        self.write("sub/log", b"what happened"), self.write("sub/other", b"1")
        real, done, reads = V._pack_files, [], []

        def then(*args):
            if not done:
                done.append((self.tree / "sub/log").rename(self.tree / "sub/last"))
                self.write("sub/log", b"")
            return real(*args)
        capture = V._capture
        with mock.patch.object(V, "_pack_files", then), mock.patch.object(V, "_capture", lambda name, *a: (reads.append(name), capture(name, *a))[1]):
            snap = self.store.create(self.tree)
        self.store.restore(snap.id, self.top / "out")
        self.assertEqual({p.name: p.read_bytes() for p in (self.top / "out/sub").iterdir()}, {"log": b"", "last": b"what happened", "other": b"1"})
        self.assertEqual(reads.count("other"), 1)  # what did not change is not read again

    def test_a_folder_moved_out_while_it_is_read(self):
        self.write("sub/x", b"1"), self.write("b", b"2")
        real, done = V._scan_names, []

        def then(here, rel, *args, **more):
            if rel == "sub" and not done:
                done.append((self.tree / "sub").rename(self.top / "elsewhere"))
                (self.top / "elsewhere/outside").write_bytes(b"not part of the tree")
            return real(here, rel, *args, **more)
        with mock.patch.object(V, "_scan_names", then):
            self.assertEqual(list(self.store.create(self.tree).entries()), [".", "b"])

    def test_links_and_folders_that_trade_places_never_let_anything_in(self):
        outside = self.top / "outside/deep"
        outside.mkdir(parents=True)
        (outside / "secret").write_bytes(b"not part of the tree")
        self.write("sub/deep/x", b"1"), self.write("b", b"2")
        spare, stop = self.top / "spare", threading.Event()

        def trade():
            while not stop.is_set():
                (self.tree / "sub").rename(spare)
                (self.tree / "sub").symlink_to(self.top / "outside")
                (self.tree / "sub").unlink()
                spare.rename(self.tree / "sub")
        thread = threading.Thread(target=trade)
        thread.start()
        try:
            end, taken = time.monotonic() + 1.5, 0
            while time.monotonic() < end:
                with V.contextlib.suppress(V.SourceChanged):
                    self.assertFalse([p for p in self.store.create(self.tree).entries() if "secret" in p])
                    taken += 1
        finally:
            stop.set()
            thread.join()
        self.assertTrue(taken)

    def test_a_folder_that_becomes_a_link_or_goes_is_not_followed(self):
        outside = self.top / "outside"
        outside.mkdir()
        (outside / "secret").write_bytes(b"not part of the tree")
        for become in (lambda p: p.symlink_to(outside), lambda p: p.write_bytes(b"file"), lambda p: None):
            shutil.rmtree(self.tree)
            self.write("sub/x", b"1")
            real, done = V._scan_folder, []

            def then(path, *args):
                if path == "sub" and not done:
                    done.append(shutil.rmtree(self.tree / path))
                    become(self.tree / path)
                return real(path, *args)
            with mock.patch.object(V, "_scan_folder", then):
                snap = self.store.create(self.tree)
            self.assertNotIn("sub/secret", snap.entries())
            self.assertEqual("sub" in snap.entries(), os.path.lexists(self.tree / "sub"))

    def test_every_captured_file_is_one_that_existed(self):
        """A program rewrites files the whole time. Each copy in the snapshot must be one complete version, never a mixture."""
        versions = [bytes([n]) * 200_000 for n in range(8)]
        for n in range(6):
            self.write(f"f{n}", versions[0])
        stop = threading.Event()

        def busy():
            rnd = random.Random(1)
            while not stop.is_set():
                tmp = self.top / "next"
                tmp.write_bytes(rnd.choice(versions))
                os.replace(tmp, self.tree / f"f{rnd.randrange(6)}")
                time.sleep(0.002)
        writer = threading.Thread(target=busy)
        writer.start()
        try:
            snaps = [self.store.create(self.tree).id for _ in range(5)]
        finally:
            stop.set()
            writer.join()
        for n, id in enumerate(snaps):
            self.store.restore(id, self.top / f"out{n}")
            for p in (self.top / f"out{n}").iterdir():
                self.assertIn(p.read_bytes(), versions)


class Interrupted(Case):
    def test_killed_at_every_step(self):
        """Kill the writer at each rename in turn. Whatever is visible afterwards must be whole, and the next run must work."""
        self.write("a", os.urandom(4000))
        self.store.create(self.tree)
        code = ("import os,sys,varvite as V\nV.BLOCK,V.PACK=1000,2000\nn=[int(sys.argv[3])]\nreal=os.replace\n"
                "def replace(a,b):\n    n[0]-=1\n    if n[0]==0 and sys.argv[4]=='before': os._exit(9)\n    real(a,b)\n    if n[0]==0: os._exit(9)\n"
                "os.replace=replace\nV.Store(sys.argv[1]).create(sys.argv[2])")
        killed = 0
        for step in range(1, 8):
            for when in ("before", "after"):
                self.write("new", os.urandom(3500))
                count = len(self.store.snapshots())
                done = subprocess.run([sys.executable, "-c", code, self.store.root, self.tree, str(step), when], cwd=HERE)
                killed += done.returncode == 9
                self.assertIn(done.returncode, (0, 9))
                self.store.verify()
                self.assertLessEqual(len(self.store.snapshots()), count + 1)
                with mock.patch.object(V, "BLOCK", 1000):
                    self.store.verify(self.store.create(self.tree).id)
                self.assertEqual(list(self.store._tmp.iterdir()), [])
        self.assertGreaterEqual(killed, 5)

    def test_a_restore_that_is_told_to_stop_leaves_nothing(self):
        self.write("a", os.urandom(1000))
        self.store.create(self.tree)
        code = "import varvite, os, signal\nreal = varvite.Store._fill\ndef fill(*a): real(*a); os.kill(os.getpid(), signal.{}); print('went on')\nvarvite.Store._fill = fill\nvarvite.main()"
        for ending in ("SIGTERM", "SIGHUP"):
            done = subprocess.run([sys.executable, "-c", code.format(ending), "restore", self.store.root, "latest", self.top / "out"], cwd=HERE, capture_output=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual({p.name for p in self.top.iterdir()}, {"tree", "store"}, done.stderr)
        ignored = "import signal\nsignal.signal(signal.SIGHUP, signal.SIG_IGN)\n" + code.format("SIGHUP")  # as under nohup
        self.assertEqual(subprocess.run([sys.executable, "-c", ignored, "restore", self.store.root, "latest", self.top / "out"], cwd=HERE, capture_output=True).returncode, 0)

    def test_a_full_disk(self):
        self.write("a", b"1")
        self.store.create(self.tree)
        self.write("b", b"2")
        with mock.patch.object(V, "_settle", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                self.store.create(self.tree)
        self.assertEqual((len(self.store.verify()), list(self.store._tmp.iterdir())), (1, []))
        self.store.create(self.tree)

    def test_two_writers_take_turns(self):
        self.write("a", os.urandom(1000))
        with self.store._writing(1):
            with self.assertRaises(V.Busy):
                V.Store(self.store.root).create(self.tree, wait=0.2)
        runs = [subprocess.Popen([sys.executable, HERE / "varvite.py", "create", self.store.root, self.tree], stdout=subprocess.DEVNULL) for _ in range(4)]
        self.assertEqual([r.wait() for r in runs], [0] * 4)
        self.assertEqual((len(self.store.verify()), len(self.packs())), (4, 1))


class FromCommand(Case):
    def run_(self, code, name="out.txt", **more):
        return self.store.create_from([sys.executable, "-c", code], name, **more)

    def test_the_output_becomes_a_file(self):
        for code, wanted in (("print('hello')", b"hello\n"), ("pass", b""), ("import sys; sys.stdout.buffer.write(bytes(range(256))*80000)", bytes(range(256)) * 80_000)):
            snap = self.run_(code, label="x")
            self.assertEqual((snap.files, snap.bytes, snap.label, str(snap.source)), (1, len(wanted), "x", sys.executable))
            self.store.restore(snap.id, self.top / f"out{len(wanted)}")
            self.assertEqual((self.top / f"out{len(wanted)}/out.txt").read_bytes(), wanted)
        self.assertEqual(self.run_(code).new_bytes, 0)

    def test_a_command_that_fails_leaves_no_snapshot(self):
        with self.assertRaisesRegex(V.VarviteError, "exit code 3"):
            self.run_("print('half of it', flush=True); raise SystemExit(3)")
        with self.assertRaises(FileNotFoundError):
            self.store.create_from(["no such program"], "x")
        for name in ("", ".", "..", "a/b", "/x"):
            with self.assertRaises(ValueError):
                self.run_("print(1)", name)
        self.assertEqual(self.snapshots(), [])

    def test_the_arguments_are_not_recorded(self):
        snap = self.run_("'a password'")
        self.assertNotIn("password", repr(snap) + repr(snap.entries()))

    def test_others_can_write_while_it_waits_for_the_command(self):
        self.write("a", b"1")
        go = self.top / "go"
        slow = threading.Thread(target=self.run_, args=(f"import os,time\nwhile not os.path.exists({str(go)!r}): time.sleep(.01)",))
        slow.start()
        try:
            self.store.create(self.tree, wait=5)
        finally:
            go.touch()
            slow.join()
        self.assertEqual(len(self.snapshots()), 2)

    def snapshots(self):
        return V.Store(self.top / "store").snapshots()


SSH = """#!/bin/sh
# Stands in for ssh: runs the command here. Settings: what the shell there prints first, and after how many bytes the line breaks.
for command; do :; done
printf '%b' "$NOISE"
[ -n "$INSTEAD" ] && command=$INSTEAD
if [ -n "$BREAKS" ]; then "$PASS_ON" "$BREAKS" | sh -c "exec $command" 2>/dev/null; exit 255; else exec sh -c "exec $command"; fi
"""
PASS_ON = f"""#!{sys.executable}
import os, sys
left = int(sys.argv[1])
while left and (data := os.read(0, min(left, 65536))):
    left -= os.write(1, data)
"""


class Far:
    """The same tests, with the store behind a line to another machine."""

    def setUp(self):
        super().setUp()
        (self.top / "bin").mkdir()
        for name, script in (("ssh", SSH), ("pass-on", PASS_ON)):
            (self.top / "bin" / name).write_text(script)
            (self.top / "bin" / name).chmod(0o755)
        path = mock.patch.dict(os.environ, PATH=f"{self.top / 'bin'}:{os.environ['PATH']}", PASS_ON=str(self.top / "bin/pass-on"))
        path.start()
        self.addCleanup(path.stop)
        self.here = V.Store(self.top / "store")
        self.store = V.Remote(f"there:{self.top / 'store'}", python=sys.executable)
        self.store.packs, self.store.manifests = self.here.packs, self.here.manifests


class RoundTripFar(Far, RoundTrip):
    pass


class FromCommandFar(Far, FromCommand):
    pass


class OnlyWhatIsNewFar(Far, OnlyWhatIsNew):
    test_a_pack_counts_what_small_pieces_take_beside_their_bytes = None  # looks inside a pack, which is made the same way


class ColdHistoryFar(Far, ColdHistory):
    def test_archive_needs_a_restore_back_here(self):
        self.write("item", b"old")
        with mock.patch.object(self.store, "restore", side_effect=V.Disconnected("gone")):
            with self.assertRaises(V.Disconnected):
                V.archive(self.store, self.tree)
        self.assertEqual((self.tree / "item").read_bytes(), b"old")


class OtherMachine(Far, Case):
    def test_a_line_that_breaks_anywhere(self):
        self.write("a", random.Random(1).randbytes(100_000)), self.write("b", b"2")
        said, real = [], V._Line._say
        with mock.patch.object(V._Line, "_say", lambda line, about, data=b"": (said.append(len(V._lines(about)) + len(data)), real(line, about, data))[1]):
            self.store.create(self.tree)
        ends = [sum(said[:n]) for n in range(1, len(said) + 1)]  # after each thing that was said; the last asks to make the snapshot
        for limit in sorted({0, 9, 5_000, ends[-1] - 1, *ends[:-1], *(end + 30 for end in ends[:-1]), ends[-2] - 50_000}):
            with self.subTest(limit=limit), mock.patch.dict(os.environ, BREAKS=str(limit)):
                shutil.rmtree(self.here.root, ignore_errors=True)
                with self.assertRaises(V.VarviteError):
                    self.store.create(self.tree)
                if self.here.root.exists():
                    with self.here._writing(5):  # when what still runs there has finished
                        self.assertEqual((self.here.verify(), list(self.here._tmp.iterdir())), ([], []))

    def test_what_arrived_before_a_break_is_not_sent_again(self):
        for n in range(5):
            self.write(f"f{n}", random.Random(n).randbytes(300_000))
        tries = 0
        with mock.patch.object(V, "PACK", 310_000), mock.patch.dict(os.environ, BREAKS=str(len((HERE / "varvite.py").read_bytes()) + 700_000)):
            while not self.here.root.exists() or not self.here.snapshots():
                before, tries = len(self.packs_()) if tries else 0, tries + 1
                with V.contextlib.suppress(V.VarviteError):
                    self.store.create(self.tree)
                self.assertEqual(len(self.packs_()), min(before + 2, 5))
        self.assertEqual((tries, len(self.here.verify())), (3, 1))

    def packs_(self):
        return list(self.here.packs.iterdir())

    def test_a_dropped_line_has_an_error_of_its_own(self):
        """So that a caller can tell what is worth doing again from what is not."""
        self.write("a", b"1")
        for limit in (0, 9, len((HERE / "varvite.py").read_bytes()) + 200):
            with mock.patch.dict(os.environ, BREAKS=str(limit)), self.assertRaises(V.Disconnected, msg=limit):
                self.store.create(self.tree)
        for instead in ("echo hello", "echo varvite wants its code 3 9", "echo varvite receives 99"):
            with mock.patch.dict(os.environ, INSTEAD=instead), self.assertRaises(V.VarviteError) as caught:
                self.store.snapshots()
            self.assertNotIsInstance(caught.exception, V.Disconnected)

    def test_a_line_that_breaks_while_the_snapshot_is_made(self):
        self.write("a", b"1")
        real = V._Line.call

        def call(line, name, *args, **more):
            if name == "publish":
                line.ssh.kill()
                line.ssh.wait()
            return real(line, name, *args, **more)
        with mock.patch.object(V._Line, "call", call), self.assertRaisesRegex(V.VarviteError, "see whether it exists"):
            self.store.create(self.tree)

    def test_a_line_that_breaks_in_the_middle_of_an_answer(self):
        self.write("a", b"1")
        for half in ('{\\"si', '{\\"size\\": 7}\\nabc', '{\\"size\\": -1}\\n', '[]\\n', ''):
            with mock.patch.dict(os.environ, INSTEAD=f"printf 'varvite receives 1\\n{half}'"), self.assertRaisesRegex(V.VarviteError, "broke", msg=half):
                self.store.create(self.tree)

    def test_what_makes_no_sense_ends_the_conversation(self):
        for said in (b"nonsense\n", b'{"call":"put","size":-1}\n', b'{"call":"put","size":99999999999}\n', b'{"call":"put","size":5}\nab', b"[]\n"):
            done = subprocess.run([sys.executable, HERE / "varvite.py", "receive", self.top / "store"], input=said, capture_output=True, timeout=20)
            self.assertEqual((done.returncode, done.stdout), (0, b"\nvarvite receives 1\n"), done.stderr)

    def test_a_machine_that_answers_with_another_snapshot(self):
        self.write("a", b"1")
        first, second = self.store.create(self.tree), self.store.create(self.tree)
        real = V._Line.call
        with mock.patch.object(V._Line, "call", lambda line, asked, *a, **k: real(line, asked, *a, **({"id": second.id} if asked == "get" else k))):
            with self.assertRaisesRegex(V.VarviteError, "when asked for"):
                self.store.restore(first.id, self.top / "out")
            self.store.restore(second.id[:-2], self.top / "out")

    def test_a_store_with_an_unusual_name(self):
        self.write("a", b"1")
        for name in ("a:b", "-x", "it's \"here\" $HOME", "naïve ☕"):
            with V.contextlib.chdir(self.top):  # where ssh would start
                V.Remote(f"there:{name}", python=sys.executable).create(self.tree)
            self.assertEqual(len(V.Store(f"{self.top}/{name}").verify()), 1)

    def test_a_stray_file_on_the_other_machine_is_not_run(self):
        self.write("a", b"1")
        for name in ("json", "random", "copy", "varvite"):
            (self.top / f"{name}.py").write_text("raise SystemExit('stray')")
        with V.contextlib.chdir(self.top):  # where ssh would start
            self.assertEqual(self.store.create(self.tree).files, 1)

    def test_a_shell_that_talks(self):
        self.write("a", b"1")
        with mock.patch.dict(os.environ, NOISE="Welcome to this machine!\\n\\nYou have mail. varvite wants "):
            self.assertEqual(self.store.create(self.tree).files, 1)
        with mock.patch.dict(os.environ, NOISE="x" * 70_000), self.assertRaisesRegex(V.VarviteError, "did not answer"):
            self.store.snapshots()

    def test_an_old_python_is_named(self):
        with mock.patch.dict(os.environ, INSTEAD="echo varvite wants its code 3 9"), self.assertRaisesRegex(V.VarviteError, "there has Python 3.9.*--python"):
            self.store.snapshots()
        with mock.patch.dict(os.environ, INSTEAD="echo varvite receives 99"), self.assertRaisesRegex(V.VarviteError, "another version"):
            self.store.snapshots()

    def test_a_key_that_may_only_add(self):
        """With `varvite receive STORE` as the only command of a key, its holder can add snapshots, and neither read nor remove any."""
        self.write("a", b"1")
        with mock.patch.dict(os.environ, INSTEAD=f"'{sys.executable}' '{HERE / 'varvite.py'}' receive '{self.top / 'store'}'"):
            other = V.Remote("there:/somewhere/else", python="whatever")
            self.assertEqual(other.create(self.tree).files, 1)
            self.assertGreater(other.create(self.tree, created=V.datetime.datetime(2020, 1, 1)).created.year, 2020)
            for reading in (other.snapshots, other.verify, lambda: other.get("latest"), lambda: other.restore("latest", self.top / "out")):
                with self.assertRaisesRegex(V.VarviteError, "does not answer"):
                    reading()
        self.assertEqual(len(self.here.verify()), 2)
        self.assertEqual({p.name for p in self.top.iterdir()}, {"tree", "store", "bin"})

    def test_reading_from_there(self):
        self.write("a", b"1"), self.write("sub/b", b"2")
        first = self.store.create(self.tree, label="one")
        self.write("a", b"3")
        second = self.store.create(self.tree)
        self.assertEqual([(s.id, s.label, s.created, s.source, s.files, s.bytes) for s in self.store.snapshots()],
                         [(s.id, s.label, s.created, s.source, s.files, s.bytes) for s in self.here.snapshots()])
        self.assertEqual([s.id for s in self.store.verify()], [first.id, second.id])
        self.assertEqual((self.store.get("latest").id, self.store.get(first.id[:-1]).label), (second.id, "one"))
        public = lambda c: {name for name in dir(c) if not name.startswith("_")}
        self.assertEqual(public(V.Remote), public(V.Store))
        self.assertEqual([s.id for s in self.store.verify(first.id)], [first.id])
        self.assertTrue(second.covers(self.tree / "a"))
        self.store.restore(first.id, self.top / "part", only=iter(["sub"]))
        self.assertEqual([str(p.relative_to(self.top / "part")) for p in sorted((self.top / "part").rglob("*"))], ["sub", "sub/b"])
        with self.assertRaises(V.NotFound):
            self.store.restore("nope", self.top / "out")
        with self.assertRaises(FileExistsError):
            self.store.restore("latest", self.tree)
        self.spoil(max(self.packs_(), key=lambda p: p.stat().st_size))
        with self.assertRaises(V.Damaged):
            self.store.verify()
        with self.assertRaises(V.Damaged):
            self.store.restore(first.id, self.top / "out")
        self.assertEqual({p.name for p in self.top.iterdir()}, {"tree", "store", "bin", "part"})

    def test_a_machine_that_answers_with_a_path(self):
        """The other machine names the files that are copied here. It must not choose where they go, nor pass one for another."""
        self.write("a", b"1")
        self.store.create(self.tree)
        real = V._Line.call
        for call in ("get", "packs"):
            answer = json.dumps(["../../tree/stolen", V._to_send(self.here.get("latest"))] if call == "get" else ["../../tree/stolen"])
            with mock.patch.object(V._Line, "call", lambda line, asked, *a, **k: answer if asked == call else b"x" if asked == "file" and "stolen" in k["name"] else real(line, asked, *a, **k)):
                with self.assertRaisesRegex(V.VarviteError, "no store has|when asked for"):
                    self.store.restore("latest", self.top / "out")
        self.assertEqual({p.name for p in self.tree.iterdir()}, {"a"})

    def test_places(self):
        for place, host, root in (("h:s", "h", "s"), ("me@h.example:/a b/c:d", "me@h.example", "/a b/c:d"), ("[::1]:~/s", "::1", "~/s"), ("me@[fe80::1%en0]:s", "me@fe80::1%en0", "s")):
            far = V.Remote(place)
            self.assertEqual((far.host, far.root), (host, root))
        for place in ("s", "./a:b", "/a:b", ":s", "h:"):
            self.assertFalse(V.PLACE.fullmatch(place))
            self.assertRaises(ValueError, V.Remote, place)

    def test_command_line(self):
        self.write("a", b"1")
        run = lambda *a: subprocess.run([sys.executable, HERE / "varvite.py", *map(str, a)], capture_output=True, text=True)
        there = (f"there:{self.top / 'store'}", "--python", sys.executable)
        self.assertIn("Read back and verified", run("send", *there, self.tree, "--label", "hi").stdout)
        done = run("send", *there, "--from-command", "dump", "--", sys.executable, "-c", "print('x' * 99)")
        self.assertIn("1 files  100 bytes", done.stdout, done.stderr)
        self.assertIn("(hi)", run("list", *there).stdout)
        self.assertIn("2 snapshots verified", run("verify", *there).stdout)
        self.assertEqual(run("restore", *there, "latest", self.top / "out").returncode, 0)
        self.assertEqual((self.top / "out/dump").read_text(), "x" * 99 + "\n")
        self.assertEqual(run("send", *there, "--from-command", "x", "--", "false").returncode, 1)
        self.assertEqual(run("send", *there, self.tree, self.tree).returncode, 2)


class TheRest(Case):
    def test_finding_a_snapshot(self):
        self.write("a", b"1")
        first, second = self.store.create(self.tree, label="one"), self.store.create(self.tree)
        self.assertEqual([s.id for s in self.store.snapshots()], [first.id, second.id])
        self.assertEqual((self.store.get("latest").id, self.store.get(first.id).label), (second.id, "one"))
        for bad in ("nope", "2"):
            with self.assertRaises(V.NotFound):
                self.store.get(bad)

    def test_a_store_never_backs_up_itself(self):
        for root, tree in ((self.tree / "in", self.tree), (self.tree, self.tree), (self.top, self.tree)):
            with self.assertRaises(ValueError):
                V.Store(root).create(tree)
        os.symlink(self.tree, self.top / "alias")
        with self.assertRaises(ValueError):
            V.Store(self.top / "alias/in").create(self.tree)
        self.assertEqual(list(self.tree.iterdir()), [])

    def test_a_store_never_reaches_outside_itself(self):
        precious = self.write("precious", b"1")
        self.store.root.mkdir()
        os.symlink(self.tree, self.store._tmp)
        with self.assertRaises(V.VarviteError):
            self.store.create(self.tree)
        self.assertTrue(precious.exists())
        self.store._tmp.unlink()
        os.symlink(self.tree / "made by the lock", self.store.root / "lock")
        with self.assertRaises(OSError):
            self.store.create(self.tree)
        self.assertEqual(list(self.tree.iterdir()), [precious])

    def test_a_disk_that_spells_names_its_own_way(self):
        """FAT and HFS+ disks list é as e and a separate mark."""
        self.write("café/أحمد.txt", b"1")
        snap, real = self.store.create(self.tree), V._scan
        apart = lambda *a, **k: [{**e, "path": V.unicodedata.normalize("NFD", e["path"])} for e in real(*a, **k)]
        with mock.patch.object(V, "_scan", lambda *a, **k: apart(*a, **k) if len(a) == 1 else real(*a, **k)):
            self.assertEqual(self.store.restore(snap.id, self.top / "out").inexact, ("café", "café/أحمد.txt"))
        self.assertEqual((self.top / "out/café/أحمد.txt").read_bytes(), b"1")

    def test_a_disk_that_cannot_hold_exact_times_or_permissions(self):
        """Such as a USB stick: the contents come back, and what is not exact is named."""
        self.write("a", b"1", 1_600_000_001_123_456_789).chmod(0o640)
        self.write("b", b"2", 1_600_000_000_000_000_000).chmod(0o700)
        os.utime(self.tree, ns=(10**18, 10**18))
        snap, real = self.store.create(self.tree), V._dress
        coarse = lambda path, e, besides=0: real(path, {**e, "mode": 0o700, "mtime_ns": e["mtime_ns"] // 2 // 10**9 * 2 * 10**9})

        def macos(path, e, besides=0):
            coarse(path, e)
            s = path.stat()
            exact = (s.st_mode & 0o777, s.st_mtime_ns) == (e["mode"] | besides, e["mtime_ns"])
            (path.parent / f"._{path.name}").write_bytes(b"what macOS adds on such a disk")
            return exact
        with mock.patch.object(V, "_dress", macos):
            self.assertEqual(self.store.restore(snap.id, self.top / "out").inexact, (".", "a") if self.tree.stat().st_mode & 0o777 != 0o700 else ("a",))
        self.assertEqual((self.top / "out/a").read_bytes(), b"1")
        self.assertEqual(self.store.restore(snap.id, self.top / "exact").inexact, ())
        for file in [*self.packs(), snap.manifest]:
            (file.parent / f"._{file.name}").write_bytes(b"what macOS adds on such a disk")
        self.assertEqual([s.damaged for s in self.store.verify()], [()])

    def test_an_older_backup_keeps_its_date(self):
        self.write("a", b"1")
        self.store.create(self.tree)
        old = self.store.create(self.tree, label="imported", created=V.datetime.datetime(2020, 1, 2, 3, 4, 5))
        self.assertEqual(([s.label for s in self.store.snapshots()], old.id[:17]), (["imported", ""], "2020-01-02-030405"))

    def test_what_it_cannot_hold_is_an_error_not_a_gap(self):
        os.mkfifo(self.tree / "pipe")
        with self.assertRaises(V.VarviteError):
            self.store.create(self.tree)

    def test_a_newer_format_is_refused(self):
        self.write("a", b"1")
        snap = self.store.create(self.tree)
        with mock.patch.object(V, "FORMAT", 0), self.assertRaises(V.VarviteError):
            self.store.verify(snap.id)

    def test_only_the_owner_can_read_a_store(self):
        self.write("a", b"1")
        self.store.create(self.tree)
        for p in [self.store.root, *self.store.root.rglob("*")]:
            self.assertEqual(p.stat().st_mode & 0o077, 0, p)

    def test_large_files_of_both_formats_come_back(self):
        """format-1-large/ was written by the first version, which cut every 8 MB, and format-2/ by the first that cuts by contents."""
        for name, format, size, end in (("format-1-large", 1, 16_778_216, b"b" + b"c" * 1000), ("format-2", 2, 11_496_000, b"\n")):
            old = V.Store(HERE / name)
            [snap] = old.verify()
            self.assertEqual(V._read_manifest(snap.manifest)[0]["format"], format)
            self.assertGreater(len(snap.entries()["large"]["blocks"]), 1)
            old.restore(snap.id, self.top / name)
            data = (self.top / name / "large").read_bytes()
            self.assertEqual((len(data), hashlib.sha256(data).hexdigest(), data.endswith(end)), (size, snap.entries()["large"]["sha256"], True))
            shutil.copytree(HERE / name, self.top / f"{name} store")
            more = V.Store(self.top / f"{name} store")
            again = more.create(self.top / name)
            self.assertEqual(len(more.verify()), 2)
            if format == 2:
                self.assertEqual(again.new_bytes, 0)

    def test_a_store_without_large_files_stays_readable_by_the_first_version(self):
        self.write("a", bytes(V.BLOCK))
        self.assertEqual(V._read_manifest(self.store.create(self.tree).manifest)[0]["format"], 1)
        self.write("a", bytes(V.BLOCK + 1))
        self.assertEqual(V._read_manifest(self.store.create(self.tree).manifest)[0]["format"], 2)

    def test_a_store_written_by_the_first_version_still_works(self):
        """format-1/ was written once and is never regenerated: every later version must read it."""
        old = V.Store(HERE / "format-1")
        self.assertEqual(len(old.verify()), 2)
        old.restore("latest", self.top / "out")
        self.assertEqual((self.top / "out/notes.txt").read_text(), "second version\n")
        self.assertEqual(os.readlink(self.top / "out/link"), "notes.txt")

    def test_command_line(self):
        self.write("a", b"1")
        run = lambda *a: subprocess.run([sys.executable, HERE / "varvite.py", *map(str, a)], capture_output=True, text=True)
        self.assertIn("verified", run("create", self.store.root, self.tree, "--label", "hi").stdout)
        self.assertIn("(hi)", run("list", self.store.root).stdout)
        self.assertIn("1 snapshot verified", run("verify", self.store.root).stdout)
        self.assertEqual(run("restore", self.store.root, "latest", self.top / "out").returncode, 0)
        self.assertEqual(picture(self.top / "out"), picture(self.tree))
        again = run("restore", self.store.root, "latest", self.top / "out")
        self.assertEqual((again.returncode, "never overwrites" in again.stderr), (1, True))
        self.assertEqual([run(c, self.top / "mistyped").returncode for c in ("list", "verify")], [1, 1])


class Copying(Case):
    def target(self):
        return self.top / "made/copy"

    def copy(self, **more):
        return V.copy(self.tree, self.target(), store=self.top / "beside", **more)

    def test_the_old_folder_is_renamed_never_changed(self):
        self.write("a", b"one"), self.write("skip.tmp", b"x")
        first = self.copy(exclude="*.tmp")
        self.assertEqual((first.previous, sorted(os.listdir(self.target()))), (None, ["a"]))
        (self.target() / "only there").write_bytes(b"mine")
        self.write("a", b"two")
        second = self.copy()
        self.assertEqual((self.target() / "a").read_bytes(), b"two")
        self.assertEqual((Path(second.previous.removeprefix("there:")) / "only there").read_bytes(), b"mine")
        self.assertEqual(sorted(os.listdir(self.target().parent)), sorted(["copy", Path(second.previous).name]))

    def test_nothing_moves_when_the_restore_fails(self):
        self.write("a", b"one")
        self.copy()
        with mock.patch.object(V.Store, "restore", side_effect=V.Damaged("no")), self.assertRaises(V.Damaged):
            self.copy()
        self.assertEqual(os.listdir(self.target().parent), ["copy"])

    def test_a_file_or_link_with_the_name_is_left(self):
        self.write("a", b"one")
        self.target().parent.mkdir()
        for make in (lambda: self.target().write_bytes(b"keep"), lambda: self.target().symlink_to(self.tree)):
            make()
            with self.assertRaises((V.VarviteError, ValueError)):
                self.copy()
            self.target().unlink()

    def test_not_inside_itself(self):
        self.write("a", b"one")
        for destination in (self.tree, self.tree / "below", self.top):
            with self.assertRaisesRegex((ValueError, V.VarviteError), "inside one another"):
                V.copy(self.tree, destination, store=self.top / "beside")


    def test_a_store_and_destination_inside_one_another_touch_nothing(self):
        self.write("a", b"one")
        mine = self.top / "dst/tmp/pack-user"
        mine.parent.mkdir(parents=True)
        mine.write_bytes(b"keep")
        for store, destination in ((self.top / "dst", self.top / "dst"), (self.top / "dst", self.top / "dst/tmp"),
                                   (self.top / "dst/below", self.top / "dst")):
            with self.assertRaisesRegex(V.VarviteError, "inside one another"):
                V.copy(self.tree, destination, store=store)
            self.assertEqual((mine.read_bytes(), os.listdir(self.top / "dst")), (b"keep", ["tmp"]))

    def test_dots_after_a_link_go_where_the_disk_goes(self):
        self.write("a", b"one")
        (self.top / "other/deep").mkdir(parents=True), (self.top / "out").mkdir()
        (self.top / "link").symlink_to(self.top / "other/deep")
        V.copy(self.tree, f"{self.top}/link/../out", store=self.top / "beside")
        self.assertEqual((os.listdir(self.top / "other/out"), os.listdir(self.top / "out")), (["a"], []))

    def test_told_to_stop_between_the_renames(self):
        self.write("a", b"one")
        self.copy()
        real, calls = os.rename, []

        def rename(old, new):
            calls.append(Path(old).name)
            if Path(old).name.startswith(".copy.varvite-"):
                raise SystemExit(143)
            real(old, new)
        store = V.Store(self.top / "beside")
        with mock.patch.object(os, "rename", rename), self.assertRaises(SystemExit):
            V._place(store, "latest", self.target())
        self.assertEqual((self.target() / "a").read_bytes(), b"one")

    def test_two_in_one_second(self):
        self.write("a", b"one")
        with mock.patch.object(V.time, "strftime", return_value="now"):
            self.copy(), self.copy(), self.copy()
        self.assertEqual(sorted(os.listdir(self.target().parent)), ["copy", "copy.now", "copy.now-2"])


    def test_sockets_are_left_out_and_named(self):
        self.write("a", b"one")
        with V.contextlib.chdir(self.tree), socket.socket(socket.AF_UNIX) as server:
            server.bind("[s].sock")     # a name that would be a pattern if it were not escaped
            done = self.copy()
        self.assertEqual((done.skipped, os.listdir(self.target())), (("[s].sock",), ["a"]))


class CopyingFar(Far, Copying):
    def copy(self, **more):
        return V.copy(self.tree, f"there:{self.target()}", store=self.top / "beside", python=sys.executable, **more)

    def test_nothing_moves_when_the_restore_fails(self):
        pass    # the patch cannot reach the other process; the same code is tried above

    def test_not_inside_itself(self):
        pass    # two machines

    # these call the local code; the far side runs the same
    test_a_store_and_destination_inside_one_another_touch_nothing = None
    test_dots_after_a_link_go_where_the_disk_goes = None
    test_told_to_stop_between_the_renames = None
    test_two_in_one_second = None

    def test_a_store_inside_the_far_destination_touches_nothing(self):
        self.write("a", b"one")
        mine = self.top / "dst/tmp/pack-user"
        mine.parent.mkdir(parents=True)
        mine.write_bytes(b"keep")
        with self.assertRaisesRegex(V.VarviteError, "inside one another"):
            V.copy(self.tree, f"there:{self.top / 'dst'}", store=self.top / "dst", python=sys.executable)
        self.assertEqual((mine.read_bytes(), os.listdir(self.top / "dst")), (b"keep", ["tmp"]))

    def test_the_other_machine_colors_only_if_this_one_does(self):
        self.write("a", b"1")       # ssh does not carry NO_COLOR across by itself
        (self.top / "bin/ssh").write_text(SSH.replace("for command; do :; done", "unset NO_COLOR TERM\nfor command; do :; done"))
        for unwanted, colored in (("1", False), ("", True)):
            done = subprocess.run([sys.executable, HERE / "varvite.py", "copy", self.tree, f"there:{self.target()}", "--store",
                                   self.top / "beside", "--python", sys.executable, "--progress-bar"],
                                  capture_output=True, text=True, env=os.environ | {"TERM": "xterm", "NO_COLOR": unwanted})
            self.assertEqual(done.returncode, 0, done.stderr)
            here, _, there = done.stderr.partition("writing")     # the other machine draws from here on
            self.assertEqual(("\x1b[32m" in here, "\x1b[32m" in there), (colored, colored), unwanted)

    def test_the_command_line_and_the_far_side_progress(self):
        self.write("a", b"a" * 100_000)
        for flags in (["--progress-log", "copy"], ["copy", "--progress-log"]):
            done = subprocess.run([sys.executable, HERE / "varvite.py", *flags, self.tree, f"there:{self.target()}",
                                   "--store", self.top / "beside", "--python", sys.executable], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("phase=checking state=done", done.stderr)
        self.assertIn("What was there is now there:", done.stdout)


class PlacingNeedsItsOwnLeave(Case):
    def test_leave_to_read_is_not_leave_to_place(self):
        self.write("a", b"1")
        snap = self.store.create(self.tree)
        said = V._lines({"call": "place", "size": 0, "id": snap.id, "destination": str(self.top / "out"), "progress": "none", "columns": 80})
        for flags in ([], ["--readable"], ["--placing"]):
            done = subprocess.run([sys.executable, HERE / "varvite.py", "receive", *flags, self.store.root], input=said, capture_output=True, timeout=20)
            self.assertIn(b"does not answer the call", done.stdout, flags)
            self.assertFalse((self.top / "out").exists())


class FindingPython(Far, Case):
    def test_without_a_name_it_is_found(self):
        self.write("a", b"1")
        old = self.top / "bin/python3"      # first on the PATH there, and too old
        old.write_text("#!/bin/sh\nexit 1\n")
        old.chmod(0o755)
        os.symlink(sys.executable, self.top / "bin/python3.14")
        self.assertEqual(V.Remote(f"there:{self.top / 'store'}").create(self.tree).files, 1)


class Progress(unittest.TestCase):
    def run_varvite(self, *arguments):
        return subprocess.run([sys.executable, str(Path(__file__).with_name("varvite.py")), *arguments],
                              capture_output=True, text=True)

    def test_log_is_plain_lines_and_bar_cannot_join_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp, "tree")
            tree.mkdir()
            (tree / "a").write_bytes(b"a" * 100_000)
            made = self.run_varvite("create", f"{tmp}/store", str(tree), "--progress-log")
            self.assertEqual(made.returncode, 0, made.stderr)
            self.assertIn("progress phase=reading state=done bytes=100000 total_bytes=100000 percent=100.0", made.stderr)
            self.assertIn("phase=storing state=done", made.stderr)
            self.assertNotIn("\x1b", made.stderr)
            back = self.run_varvite("restore", f"{tmp}/store", "latest", f"{tmp}/out", "--progress-bar")
            self.assertEqual(back.returncode, 0, back.stderr)
            self.assertRegex(back.stderr, r"checking .*100%")
            made = self.run_varvite("create", f"{tmp}/other", str(tree), "--progress-bar")
            self.assertIn("uncompressed", made.stderr)
            both = self.run_varvite("create", f"{tmp}/store", str(tree), "--progress-log", "--progress-bar")
            self.assertEqual(both.returncode, 2)
            self.assertIn("not allowed with", both.stderr)
            for flags in (["-q", "create"], ["create", "--quiet"]):
                silent = self.run_varvite(*flags, f"{tmp}/store", str(tree))
                self.assertEqual((silent.returncode, silent.stdout, silent.stderr), (0, "", ""))
            self.assertEqual(self.run_varvite("create", f"{tmp}/store", str(tree), "-q", "--progress-bar").returncode, 2)
            failed = self.run_varvite("create", f"{tmp}/store", f"{tmp}/missing", "-q")
            self.assertEqual((failed.returncode, failed.stdout), (1, ""))
            self.assertIn("varvite:", failed.stderr)
            quiet = self.run_varvite("create", f"{tmp}/store", str(tree))
            self.assertEqual(quiet.stderr, "")


if __name__ == "__main__":
    unittest.main()
