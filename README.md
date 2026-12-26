# Varvite

Incremental, deduplicated, verified snapshots of a folder. One Python file, standard library only.

A varve is the layer of sediment a lake lays down in one year. Varvite is the rock a stack of them becomes. Each layer holds
only what is new, and together they keep the whole record.

```sh
python3 varvite.py create  ~/backups/runs ~/experiments/run-42 --label "before cleaning"
python3 varvite.py list    ~/backups/runs
python3 varvite.py verify  ~/backups/runs                      # or one snapshot: add its id
python3 varvite.py restore ~/backups/runs latest ~/restored    # a new folder; add --only PATH for a part
```

```python
import varvite

store = varvite.Store("~/backups/runs")
snap = store.create("~/experiments/run-42", label="before cleaning", exclude=["cache", "**/*.tmp"])
if snap.covers(path):        # the bytes at path right now are in the snapshot, so replacing them loses nothing
    ...
store.snapshots(); store.verify(snap.id); store.restore(snap.id, "~/restored", only=["results"])
```

It needs Python 3.14 or newer, on macOS or Linux.

## Why another one

Files that are nearly the same, such as many versions of one record, shrink far more together than alone. Varvite puts new files
of one name next to each other in one compressed stream. On the folder it was written for, 880 MB in 2,800 JSON files, the first
snapshot takes 1.1 MB and later ones about 0.2 MB. Compressing the same files one by one took 42 MB.

Nothing in a store needs Varvite to be read: packs are tar files, snapshots are lists of JSON lines, both compressed with zstd,
and every file is named by the SHA-256 of its own bytes. Each store carries a README.txt that says how.

Use [restic](https://restic.net) or [Borg](https://www.borgbackup.org) for encryption, remote storage, or removing old snapshots.

## What it promises

- **`create` returns only after reading back.** Every new piece is read from the disk, unpacked and compared with its SHA-256. A
  pack that an earlier snapshot wrote is hashed again each time, never trusted: its name is the hash of the bytes that were
  checked when it was made. If one is damaged, what the new snapshot needs of it is stored again.
- **Every file is one that existed.** A file that changes while it is read is read again, and if it never rests, `create` fails.
  Different files may be from different moments: a snapshot of a folder in use is not one instant. A file that gets
  another name or place while the snapshot is taken is looked for again, but may be in it twice or, rarely, not at all.
- **Damage is not hidden.** A damaged snapshot is reported and does not block the others. `latest` fails if the newest may be a
  damaged one; it never gives an older one instead.
- **All or nothing.** A snapshot appears only when it is complete. A crash, a kill or a full disk leaves the earlier ones as they were.
- **`restore` never overwrites.** It writes a new folder, compares all of it with the snapshot, and only then gives it its name.
  Every file is written in full and shares nothing with any other. Contents must match exactly. On a disk that cannot hold the
  exact permissions, times or spelling of names, such as a USB stick, it restores the contents and names the paths that are not exact.
- **`verify` unpacks everything** in the store, or all that one snapshot needs, and checks each piece. The order of the pieces of a file over 8 MB is protected
  by the hash of the snapshot itself, and `restore` also checks the hash of the whole file.

It keeps folders, empty ones too, files, links as links, permissions and modification times. It does **not** keep owners, extended
attributes, access lists, creation times or hard links (each name becomes its own file). A device, socket or pipe is an error,
not a gap. A store is not encrypted; only its owner can read it.

## Size

Files are kept in pieces of 8 MB, so a change inside a large file stores one piece. Data inserted in the middle moves every later
piece, and they are stored again. Memory holds one pack while it is made, about 350 MB in all, and the list of paths, about 2 GB
for a million files.
Nothing is ever removed from a store. Folders can be nested as deep as the system lets a program have files open, 256 on a Mac.

## Tests and licence

Tests: `python3 -m unittest`, in this folder. `format-1/` is a store written by the first version; every later version must read it.

MIT licence, see [LICENSE](LICENSE). What may come next is in [ROADMAP.md](ROADMAP.md).
