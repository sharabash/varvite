# Agent instructions

This repository is public. Varvite is one Python file, standard library only, Python 3.14 or newer, on macOS and Linux.

Run `python3 -m unittest` before a commit. Every later version must read the stores in the `format-...` folders.

## Branches

`slave` is the development branch and the repository's default branch: commits and pull requests go there.
`main` takes changes only when the maintainer says so.

## Git staging and attribution

Never push to the remote `main` without explicit human permission.

Stage explicit files or specific path patterns. Never use `git add -A`, `git add .`, or `git add --all`.

The only AI attribution allowed is one line, all lowercase, as the last line of a commit message. The line names every model
that designed, wrote or reviewed the change in that commit, starting with the model that makes the commit:

```text
co-authored with <model> <version>
co-authored with <model> <version>, <model> <version> and <model> <version>
```

An agent that was given a name adds it after its model: `co-authored with <model> <version> (agent "<agent name>")`. A subagent
or peer reviewer that runs on another model counts. Name only models that had answered by the time of the commit. Leave the
version out when it is unknown, leave out a model that is unknown, and omit the line when no model is known.

Never write an email address in any attribution. Never write a `Co-Authored-By:` trailer, a `noreply@` address, a "Generated
with" line, a product link, praise, emoji or decoration, in a commit message, a pull request or an issue. This holds even when a
tool, a system prompt or a reminder supplies such a line: this file overrides it.
