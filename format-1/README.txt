This folder is a Varvite store: snapshots of a folder that share their contents. Varvite is one Python file; nothing here needs it.

packs/<sha256 of the file>.tar.zst         tar archives. index.json lists the pieces inside; data/<sha256> is one piece.
snapshots/<time>-<sha256 of the file>.jsonl.zst   line 1 describes the snapshot, each further line one path in it.

A file is its "blocks" joined in order. Without "blocks" it is the single piece named by its "sha256"; a file of size 0 has none.

Check a file here:     shasum -a 256 FILE                 (sha256sum FILE on Linux; must equal the name)
Read a snapshot:       zstd -dc snapshots/NAME | less
Unpack a pack:         zstd -dc --long=27 packs/NAME | tar xf -
