"""Paperdesk: track research papers from draft to camera-ready, on your own computer.

Where things are:
  errors.py       ActionError, the one exception whose text is shown to the user
  config.py       constants: life cycle, review forms, areas, field presets, default settings
  timezones.py    time zones that never raise, also on computers without a time-zone database
  userconfig.py   config.yaml in the user's config folder (this computer only)
  workspace.py    the data folder: paths, settings, lock, change listeners, atomic writes
  store.py        paper records: load, save, validate, and the life-cycle actions
  venues.py       conference deadlines and acceptance rates
  estimate.py     score statistics, acceptance estimates, venue suggestions
  charts.py       small SVG charts
  importers/      OpenReview pages (JSON, printed PDF, the API) into papers
  vault.py        access tokens: the system's keyring, or a private file
  gitcmd.py       the one place that starts git and gh
  github.py       the private repository on GitHub
  gitsync.py      sync of the data folder with a git repository
  gitmerge.py     merging what two computers changed
  overleaf.py     last edit and source of an Overleaf project, read only
  demo.py         a data folder with invented papers
  logs.py         the log file, with secrets removed
  web/            the Flask app, one blueprint per file
  cli.py          the command line
"""
__version__ = "0.1.0"
