"""What Varvite promises, tested. Run: python3 -m unittest (in this folder)."""
import hashlib
import json
import os
import random
import shutil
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
        self.assertEqual(V._read_manifest(snap.manifest)[0]["exclude"], ["cache", "**/*.tmp"])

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

    def test_a_pack_that_does_not_read_back_is_never_published(self):
        self.write("a", b"1")
        with mock.patch.object(V.Store, "_zstd", lambda self, f: V.zstd.ZstdFile(Torn(f), "wb")):
            with self.assertRaises(V.Damaged):
                self.store.create(self.tree)
        self.assertEqual((self.packs(), self.store.snapshots(), list(self.store._tmp.iterdir())), ([], [], []))


    def test_a_disk_that_returns_an_older_pack(self):
        self.write("a", b"old")
        self.store.create(self.tree)
        older, real = self.packs()[0], V._members
        self.write("a", b"new")
        with mock.patch.object(V, "_members", side_effect=lambda p: real(older)), self.assertRaises(V.Damaged):
            self.store.create(self.tree)
        self.assertEqual((len(self.packs()), len(self.store.verify())), (1, 1))


class Torn:
    """A disk that drops a byte."""

    def __init__(self, f):
        self.f = f

    def write(self, data):
        self.f.write(data[:-1])
        return len(data)

    def flush(self):
        self.f.flush()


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
        for name, become, moment in ((n, f, m) for n, f in (("folder", folder), ("link", link), ("pipe", pipe)) for m in ("_capture", "_pack")):
            with self.subTest(becomes=name, before=moment):
                shutil.rmtree(self.tree)
                a = self.write("a", os.urandom(50))
                self.write("b", b"other")
                owner = V if moment == "_capture" else V.Store
                real, done = getattr(owner, moment), []

                def then(*args):
                    if not done:
                        done.append(a.unlink())
                        become(a)
                    return real(*args)
                with mock.patch.object(owner, moment, then):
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
            for owner, moment in ((V, "_capture"), (V.Store, "_pack")):
                with self.subTest(old=old, new=new, before=moment):
                    shutil.rmtree(self.tree)
                    for name in ("sub/w", "sub/x", "m"):
                        self.write(name, os.urandom(50))
                    real, done = getattr(owner, moment), []

                    def then(*args, **more):
                        if not done:
                            (self.tree / new).parent.mkdir(parents=True, exist_ok=True)
                            done.append((self.tree / old).rename(self.tree / new))
                        return real(*args, **more)
                    with mock.patch.object(owner, moment, then):
                        snap = self.store.create(self.tree)
                    held = {e["sha256"] for e in snap.entries().values() if e["kind"] == "file"}
                    self.assertEqual(held, {hashlib.sha256(p.read_bytes()).hexdigest() for p in self.tree.rglob("*") if p.is_file()})
                    self.store.verify(snap.id)

    def test_a_log_that_is_rotated_before_it_is_stored(self):
        self.write("sub/log", b"what happened"), self.write("sub/other", b"1")
        real, done, reads = V.Store._pack, [], []

        def then(*args):
            if not done:
                done.append((self.tree / "sub/log").rename(self.tree / "sub/last"))
                self.write("sub/log", b"")
            return real(*args)
        capture = V._capture
        with mock.patch.object(V.Store, "_pack", then), mock.patch.object(V, "_capture", lambda name, *a: (reads.append(name), capture(name, *a))[1]):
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
        coarse = lambda path, e: real(path, {**e, "mode": 0o700, "mtime_ns": e["mtime_ns"] // 2 // 10**9 * 2 * 10**9})

        def macos(path, e):
            coarse(path, e)
            (path.parent / f"._{path.name}").write_bytes(b"what macOS adds on such a disk")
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


if __name__ == "__main__":
    unittest.main()
