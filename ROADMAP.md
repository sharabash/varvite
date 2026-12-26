# After the first release

Ideas agreed on but not built. Nothing here works yet.

## `varvite send`: back up straight to another machine

```sh
varvite send HOST:STORE ~/experiments                                 # a folder
varvite send HOST:STORE --from-command mydb.sql -- pg_dump mydb       # what a command prints, kept as one file
```

- It starts `ssh HOST varvite receive STORE` and talks both ways over that connection, as rsync does. Varvite is needed on both machines.
- It asks which pieces the store already holds and sends only the others. It keeps no local copy.
- The receiver checks every SHA-256 and publishes the snapshot last, so an interrupted transfer leaves no snapshot.
- With `--from-command`, a command that fails leaves no snapshot. A plain pipe cannot promise that: a dump that was cut off
  looks the same as one that finished.

Needed first: cutting pieces where the contents suggest a boundary (content-defined chunking). With pieces of a fixed 8 MB, one
row added early in a dump moves everything after it, and nearly all of it is sent and stored again. Older stores must stay readable.
