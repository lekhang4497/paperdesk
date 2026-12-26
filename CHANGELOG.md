# Changelog

Versions follow [semantic versioning](https://semver.org). Before 1.0 a minor version may change the format of the data
folder; Paperdesk then converts an older folder when it opens it.

## 0.1.0 (2026-12-26)

The first public release.

- Papers with their whole life cycle: preparing, submission, reviews, rebuttal, meta-review, commitment, decision,
  publication, and new rounds after a rejection. The submitted PDF is kept with each submission.
- Import from OpenReview from a printed page (PDF), a JSON file, a bookmark in the browser or your account, with a
  preview before anything is saved.
- Review forms of ARR, AAAI, NeurIPS, ICLR, ICML, COLM and EasyChair; other venues bring their own form when they are
  imported.
- Deadlines in your own time zone, from the public ccfddl list and the ACL Rolling Review dates page, with ready-made
  lists for ten fields, and the response and decision dates of the venues where your papers are.
- A chance of acceptance for ARR papers, from a model fitted to public statistics. It can be switched off.
- Optional sync of the data folder with a private GitHub repository or another git server.
- Optional Overleaf access: the last edit of a project, a copy of the submitted source, and what changed since.
- A command line for the same data, and a demo with invented papers.

Known limits: see [What is not tested yet](README.md#what-is-not-tested-yet).
