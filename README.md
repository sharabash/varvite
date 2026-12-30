# Varvite

Incremental, deduplicated, verified snapshots of a folder, on this machine or over ssh. One Python file, standard library only.

A varve is the layer of sediment a lake lays down in one year. Varvite is the rock a stack of them becomes. Each layer holds
only what is new, and together they keep the whole record.

```sh
python3 varvite.py create  ~/backups/runs ~/experiments/run-42 --label "before cleaning"
python3 varvite.py list    ~/backups/runs
python3 varvite.py verify  ~/backups/runs                      # or one snapshot: add its id
python3 varvite.py restore ~/backups/runs latest ~/restored    # a new folder; add --only PATH for a part
```

To make a folder on another machine hold what one here holds, without handling a store yourself, use
[`copy`](#copy-a-folder):

```sh
python3 varvite.py copy ~/dev/project server:dev/project     # what has that name there is renamed, never overwritten
```

Any store can be on another machine, as `HOST:STORE`. Nothing is kept here, and only what that store lacks is sent. (As with
`rsync`, a colon before the first slash means another machine. Write `./a:b` for a folder here with such a name.)

```sh
python3 varvite.py send    server:backups/runs ~/experiments/run-42                    # `send` is another word for `create`
python3 varvite.py send    server:backups/db --from-command mydb.sql -- pg_dump mydb   # what a command prints, as one file
python3 varvite.py restore server:backups/db latest ~/restored
```

```python
import varvite

store = varvite.Store("~/backups/runs")
snap = store.create("~/experiments/run-42", label="before cleaning", exclude=["cache", "**/*.tmp"])
if snap.covers(path):        # the bytes at path right now are in the snapshot, so replacing them loses nothing
    ...
store.snapshots(); store.verify(snap.id); store.restore(snap.id, "~/restored", only=["results"])

there = varvite.Remote("server:backups/db")      # has the same methods
there.create_from(["pg_dump", "mydb"], "mydb.sql")
```

It needs Python 3.14 or newer, on macOS or Linux. In a terminal, long commands show a [progress panel](#progress). A program or
an AI agent that runs Varvite should read [For agents](#for-agents).

## Copy a folder

```sh
python3 varvite.py copy ~/dev/project server:dev/project
```

`copy` takes a snapshot of the folder into a store on the destination's machine, restores it there into a new folder, checks it,
and gives it the name. A folder that already has the name is renamed with the date, such as `project.2026-12-30-101500`. It is
never changed or removed, so remove old ones yourself. The destination can also be a folder on this machine.

The store stays, by default under `~/.local/share/varvite/copy` on the destination's machine, so the next copy sends only what
changed. It takes disk space beside the folder itself; `--store` puts it elsewhere. Each copy writes the whole folder again.
What `--exclude` leaves out is not in the new folder. Sockets cannot be copied; `copy` leaves them out and names them. As in any snapshot, a folder in use may be caught at different moments:
for a git repository, copy while nothing commits, or check it afterwards with `git fsck`.

## Progress

`create` (and `send`), `copy`, `restore`, `recover` and `archive` show how far they are. In a terminal that is a panel on stderr,
redrawn in place and in color. This one is taking a snapshot:

```
 ✔ reading  █████████████████████████████████ 100%    777 MB  1.3 GB/s · 0s
 ⠋ storing  ████████████░░░░░░░░░░░░░░░░░░░░░  37%    267 MB of 727 MB
     speed      ▇█                        90.9 MB/s · 727 Mbit/s
     to store   ▇█                        73.2 MB/s · 585 Mbit/s
     elapsed    3s     left  5s

     uncompressed  █████████████████████████████████    267 MB
     one by one    ████████████████████████████████▉    266 MB  1.0x
     varvite       ███████████████████████████▎         221 MB  1.2x
     one by one is an estimate, from 1 piece in 16
```

The last three bars are the same new bytes: as they are, about how small they would get if each piece were compressed on its own,
and as Varvite stores them. A snapshot reads and then stores; a restore writes and then checks, and fetches first when the store
is on another machine. `--from-command` shows no progress.

| Option | What you see |
| --- | --- |
| `--progress-bar` | The panel. This is the default in a terminal. |
| `--progress-log` | Plain lines of `key=value`, for programs. See [For agents](#for-agents). |
| `--no-progress` | Only the closing summary. This is what happens by default outside a terminal. |
| `-q`, `--quiet` | Only warnings and errors. |

Only one of them can be given. `NO_COLOR` turns the colors off, though the phases that the other machine draws during a `copy`
stay in color unless your ssh forwards that variable.

## For agents

An agent or a script has no use for a panel. It should ask for what it wants:

```sh
python3 varvite.py copy ~/dev/project server:dev/project --progress-log   # follow a long run
python3 varvite.py create server:backups/runs ~/experiments/run-42 -q      # only hear about trouble
```

`--progress-log` writes to stderr, at most every 10 seconds while bytes move, and once at the end of each phase:

```
progress phase=storing state=running bytes=660570023 total_bytes=860539148 percent=76.8 bytes_per_second=65674377 seconds=10 seconds_left=3 compressed_bytes=349902803 compressed_bytes_per_second=34787604 ratio=1.89 one_by_one_ratio_estimate=1.60
```

- `phase` is `reading`, `storing`, `fetching`, `writing` or `checking`. `state` is `running` or `done`. A field that does not apply
  is left out. `total_bytes` of the reading phase is what names and sizes said before reading, so treat it as close, not exact.
- Lines come only as bytes move. A quiet minute can be a slow disk or line, so wait for the process to end instead of guessing.
- Results are printed on stdout, errors on stderr. The exit status is 0 on success, 1 when Varvite could not do it, and 2 for a
  command line it does not understand. Rely on a snapshot or a copy only after status 0; if the line broke at the end, it may
  exist all the same.
- Without a terminal there is no progress unless you ask. `ssh host 'varvite ...'` is such a case.
- Before `copy`, know that it renames a folder that already has the destination's name, also one that is in use. Ask the person
  first if they have not asked for that. The line "What was there is now ..." says where it went.
- If `copy` reports that the line broke while the folder was being made, look at the destination before running it again.
- From Python, progress is silent. `varvite.copy(...)` returns where the folder is, where the old one went (`previous`), which
  sockets were left out (`skipped`) and what could not be kept exactly (`inexact`). Errors are subclasses of `varvite.VarviteError`, apart from
  the usual `OSError` and `ValueError`.

To find and recover old work, agents have the [cold-history skill](skills/cold-history/SKILL.md).

## Cold history

When a file disappears from a checkout, Varvite can find the original path and retrieve a copy without restoring a whole backup. People and agents can use the same commands.

```sh
python3 varvite.py search  ~/backups/runs run-42 check.txt
python3 varvite.py recover ~/backups/runs ~/experiments/run-42/reports/check.txt ~/recovered-run
```

The search reads snapshot manifests. Search terms match the source folder, relative path, date, ID or label, ignoring case. Varvite prints the full ID and paths relative to the original folder. The flag `--paths` includes files when the folder or label alone matches. The flag `--limit 50` raises the number of paths shown per snapshot. An SSH search brings back manifests without downloading file data.

The recovery command expects the exact former absolute path and a new destination. If several snapshots contain the path, Varvite asks for a dated ID. The person running recovery can choose the version with `--id ID`. The command preserves the path below the original snapshot root. When the snapshot root was `run-42`, the example creates `~/recovered-run/reports/check.txt`.

```python
import varvite

store = varvite.Store("~/backups/runs")
for key, snapshot, paths in varvite.search(store, "run-42", "check.txt"):
    print(key, snapshot.source, paths)
varvite.recover(store, "~/experiments/run-42/reports/check.txt", "~/another-copy")
```

The [cold-history agent skill](skills/cold-history/SKILL.md) explains how to find old work, choose a version and recover a separate copy. The skill needs a trusted Varvite checkout and the location of a store. A person can link the skill directory into a compatible agent's skills folder. For example, a Codex user with no existing `cold-history` skill can run the following commands from the checkout root.

```sh
mkdir -p "$HOME/.codex/skills"
python3 - <<'PYTHON'
from pathlib import Path
skill = Path("skills/cold-history").resolve(strict=True)
(Path.home() / ".codex/skills/cold-history").symlink_to(skill, target_is_directory=True)
PYTHON
```

A person who already has a custom cold-history skill should keep the existing installation. The public skill never schedules cleanup or removes sources.

## Estimate and test an archive

```sh
python3 varvite.py estimate ~/backups/runs ~/experiments/run-42
python3 varvite.py archive ~/backups/runs ~/experiments/run-42 --label "completed run"
```

The commands also work as Python functions, `varvite.estimate(store, tree)` and `varvite.archive(store, tree)`.

- `estimate` works with a local store and uses the real compression and deduplication code without creating a store or writing files. Repeated bytes
  count extra whole-file copies within the source. New bytes count distinct pieces absent from the store. The allocation
  estimate rounds packs and the manifest to filesystem blocks. Compression of the timestamp can change the last few bytes.
  On macOS, Varvite asks the filesystem for private bytes, excludes hard-linked files from that figure and estimates the
  difference for a store on the same volume. Clones, local snapshots and filesystem overhead can change actual savings.
- `archive` takes a complete snapshot and verifies the exact manifest. A local trial uses the store’s temporary directory.
  An SSH trial downloads the required packs and restores a temporary copy on the sending machine.
  Varvite compares paths, file bytes, link targets, file and directory modes, and modification times.
  Varvite checks the source again and removes the trial copy. The destination system assigns permissions to symbolic links.
  Allow free space for the archive, the entire expanded tree and any downloaded packs. A failed trial can leave a snapshot. A hard kill can
  leave a trial folder in the store or system temporary directory. The caller must wait for success. **Varvite always keeps the source.** Any retirement
  workflow must separately ensure exclusive ownership, confirm metadata requirements and guard against later changes.
  The rest of the store format and the limitations under “What it promises” apply unchanged.

## Why another one

Files that are nearly the same, such as many versions of one record, shrink far more together than alone. Varvite puts new files
of one name next to each other in one compressed stream. On the folder it was written for, 880 MB in 2,800 JSON files, the first
snapshot takes 1.1 MB and later ones about 0.2 MB. Compressing the same files one by one took 42 MB.

Nothing in a store needs Varvite to be read: packs are tar files, snapshots are lists of JSON lines, both compressed with zstd,
and every file is named by the SHA-256 of its own bytes. Each store carries a README.txt that says how.

Use [restic](https://restic.net) or [Borg](https://www.borgbackup.org) for encryption, cloud storage, or removing old snapshots.

## Another machine

It has to let you in with ssh and have Python 3.14 or newer. Varvite need not be installed there: it sends itself along each time.
It looks for that Python by itself, also in `~/.local/bin` and among those uv installed. To choose one, say so:
`--python python3.15`, or `--python "uv run --no-project --python 3.14 python"`.

- **The other machine checks everything itself,** with the same code as a local store: each pack is read back from its disk and every
  piece compared with its SHA-256 before it counts. Its clock dates the snapshot.
- **If the line breaks, there is no snapshot.** Run the same command again: every pack that had arrived whole is found and not sent
  again. Only when it breaks at the very last step can Varvite not know, and then it says so.
- **A command that fails leaves no snapshot,** even if it printed something first. In a pipeline the shell reports only the last
  command, so use `bash -o pipefail -c "..."`. Its arguments are not recorded, since they may hold a password; its name is.
- **Do not compress what you send.** Varvite does that. In a dump that is already compressed, one new row changes everything after it.
  Newer versions of `pg_dump` write a random key into each dump; with `--restrict-key=any` two dumps of the same data are the same.
- `list` and `verify` run on the other machine. `restore` first copies the packs it needs next to the destination.
- What a failed run had sent stays in the store, unused, until a later run needs it.

A key can be limited to adding, so that whoever takes over the sending machine can neither read nor remove its backups, nor date
a new one. They can still fill the disk, and find out whether the store holds a file they already have. Put `varvite.py` on the
server and this in `~/.ssh/authorized_keys` there:

```
restrict,command="python3 varvite.py receive backups/db" ssh-ed25519 AAAA...
```

Such a key cannot be used by `copy`, which writes outside the store. `receive` does that only when given both `--readable` and `--placing`.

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
- **`verify` unpacks everything** in the store, or all that one snapshot needs, and checks each piece. The order of the pieces of
  a large file is protected by the hash of the snapshot itself, and `restore` also checks the hash of the whole file.

It keeps folders, empty ones too, files, links as links, permissions and modification times. It does **not** keep owners, extended
attributes, access lists, creation times or hard links (each name becomes its own file). A device, socket or pipe is an error,
not a gap; only `copy` leaves sockets out, and names them. A store is not encrypted; only its owner can read it.

## Size

A file over 8 MB is cut into pieces of about 2 MB. Where it is cut depends on the bytes just before the cut, so when something is
added or removed, the cuts after it fall where they fell before, and only the pieces around the change are new. In a 400 MB database
dump, one row added near the beginning took 0.3 MB. Cutting runs at about 300 MB/s, and compressing what is new at 40 MB/s or more.

The first version cut every 8 MB. Its stores work as they are, but files over 8 MB in them are stored once more by the first new
snapshot. Once a store holds a snapshot with such a file made by this version, the first version can only restore its own older
snapshots from it, by id.

Memory holds one pack while it is made, 450 to 800 MB in all, and the list of paths, about 2 GB for a million files.
Nothing is ever removed from a store. Folders can be nested as deep as the system lets a program have files open, 256 on a Mac.

## Tests and licence

Tests: `python3 -m unittest`, in this folder. The folders `format-...` are stores written by earlier versions; every
later version must read them.

MIT licence, see [LICENSE](LICENSE).
