# Contributing to Fred

Contributions are welcome. Please read this page before opening a pull request.

## What this repository is

This is a source snapshot, refreshed from a separate development repository.
It holds the Python package and browser assets only. It has no tests and no
site assets, and it does not run on its own; the README explains why.

## How to contribute

1. Fork the repository and make your change on a branch.
2. Open a pull request against `main`. Say what the change does and why.
3. Sign the contributor agreement (below). The pull request cannot be merged
   until every author of its commits has signed.

Keep each pull request to one change. Fred writes job files for a welding
robot, so:

- do not weaken or remove a machine-safety or data-integrity check;
- if a change alters an emitted robot job, show the lines before and after;
- do not add robot job content that is not backed by the controller manuals or
  by a job known to load on the controller.

## Contributor agreement

Before a first contribution is merged, each author signs the
[Contributor License Agreement](CLA.md). You keep the copyright in your work;
the agreement gives the project the right to use it and to license it.

A check runs on every pull request. If you have not signed, it posts a comment
with the agreement and the pull request shows a failing check. To sign, post
this comment on the pull request:

> I have read the CLA Document and I hereby sign the CLA

You sign once. Later pull requests pass without asking again. If the check
looks stuck, comment `recheck`.

## What happens to an accepted change

Accepted changes are applied in the development repository and appear here in
the next snapshot. You are credited by name in the commit that carries your
change.

## License

Fred is released under the GNU Affero General Public License, version 3. See
`LICENSE`.
