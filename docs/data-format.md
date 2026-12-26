# The data folder

Everything Paperdesk knows about your papers is in one folder of text files, PDFs and zip files. You can read it without
Paperdesk, copy it, put it under version control, and edit it with a text editor.

`paperdesk where` prints where it is. The command line option `--data FOLDER` and the environment variable
`PAPERDESK_HOME` select another folder for one run.

```
paperdesk.yaml               marks the folder; holds the version of the format
settings.yaml                time zone, your fields, venues you added or removed, estimates on or off
papers/<id>.yaml             one record per paper
reviews/<id>/<submission>/   review texts, meta-review.md, discussion.md and import.json
versions/<id>/               the PDF and the Overleaf source as they were submitted
conflicts/                   records that two computers changed at the same time, see sync.md
extras.yaml                  optional: your own dates and notes about venues, see below
calibration.yaml             optional: your own numbers for the estimates, see estimates.md
.gitignore, .gitattributes   for sync
.local/                      this computer only, never synced
```

`.local/` holds the folders of your papers on this computer (`paths.yaml`), the downloaded venue data (`cache/`),
imports that you have not confirmed (`imports/`, for one day), removed papers (`trash/`), records as they were before a
newer version rewrote them (`before-split/`), copies of Overleaf projects (`overleaf/`) and the log file.

What belongs to this computer and not to your papers is in a second folder: where the data folder is, how sync is set
up, and the stored tokens if there is no system keyring. `paperdesk where` prints it as "Settings". It is never synced.

## A paper record

An invented example, `papers/lantern.yaml`:

```yaml
slug: lantern
name: Lantern
title: 'Lantern: Reading Old Maps by Candlelight'
areas: [nlp, cv]
notes: Ask Ada about the second map collection.
project:
  github: https://github.com/example/lantern
paper:
  overleaf: https://www.overleaf.com/project/0123456789abcdef01234567
  main_tex: main.tex
status: awaiting
round: 1
submissions:
- id: s7ea808
  round: 1
  venue: ARR
  edition: October 2026
  target: ACL 2027
  form: arr
  number: '1234'
  url: https://openreview.net/forum?id=InventedId
  submitted: '2026-10-12'
  reviews_received: '2026-11-20'
  reviews:
  - reviewer: aB3d
    scores: {overall: 3.5, soundness: 4, excitement: 3, confidence: 4}
    file: reviews/lantern/s7ea808/aB3d.md
  - reviewer: xY9z
    scores: {overall: 3, soundness: 3.5, excitement: 3, confidence: 3}
    file: reviews/lantern/s7ea808/xY9z.md
  rebuttal: {due: '2026-11-26', tz: aoe, sent: '2026-11-25'}
  meta: {date: '2026-12-10', score: 3.5, note: Asks for a comparison with a second collection.}
  commitment: {}
  decision: {}
  version:
    overleaf: https://www.overleaf.com/project/0123456789abcdef01234567
    main_tex: main.tex
    github: https://github.com/example/lantern
    kept: '2026-10-12'
    pdf_copy: versions/lantern/s7ea808-arr-october-2026.pdf
deadlines:
- {label: Send the poster to the printer, date: '2027-01-20', done: false, tz: local}
log:
- {date: '2026-10-12', text: 'Submitted to ARR October 2026 (#1234)'}
- {date: '2026-11-20', text: Reviews received from ARR October 2026}
```

| Field | Meaning |
|---|---|
| `slug` | The id of the paper and the name of its file: lowercase letters, digits, `-` and `_`. The file name wins. |
| `areas` | Any of `nlp ml cv ai ir dm robotics hci systems security speech`. |
| `status` | One of `preparing submitted reviews rebuttal awaiting accepted published`. Every status except `preparing` needs a submission that has no outcome yet or was accepted. |
| `round` | Starts at 1 and grows by one after every outcome that is not an acceptance. |
| `submissions` | The oldest first. The last one is the current one until it has an outcome. |
| `submissions[].id` | Letters, digits, `-` and `_`. New ones are random, so that two computers never choose the same one. |
| `form` | The review form: `arr aaai neurips iclr icml colm easychair generic`. |
| `form_fields`, `form_primary` | The venue's own form, when an import found one Paperdesk does not know: a list of `{key, label, min, max, step}`, and the key of the main score. |
| `reviews[].file`, `reviews[].id` | The review text, relative to the data folder, and the id of the review on OpenReview, if it is known. |
| `version.pdf_copy`, `version.source_copy` | The PDF and the Overleaf source that were kept with the submission. |
| `commitment.url` | The page of the commitment on OpenReview, which is not the page of the ARR submission. |
| `rebuttal`, `meta`, `commitment`, `decision`, `version` | Empty until the step has happened. |
| `decision.result` | One of `accepted rejected desk-rejected withdrawn resubmit`. |
| `decision.assumed` | `true` when an import had to assume this outcome, because a newer submission followed. |
| `deadlines[].tz` | `local`: the day ends at midnight in your time zone. `aoe`: it ends "Anywhere on Earth". A deadline without `tz` counts as `aoe`. |

Dates are written `YYYY-MM-DD`, with a year from 1990 to 2100. Keys that this version of Paperdesk does not know are
kept.

Folders and PDFs elsewhere on your computer are not in the record, because they mean nothing on another one. They are in
`.local/paths.yaml`. If you type such a path into a record, Paperdesk moves it there.

## Editing by hand

- Paperdesk notices a changed file the next time a page is loaded. It does not have to be restarted.
- A record it cannot use is left alone: the paper is missing from the list, and a banner names the file and the reason.
  The other papers are not affected.
- Comments in a record are lost the next time Paperdesk saves it.
- An empty file is not a paper without a title but a damaged one, and is reported like any other. With sync, its last
  version comes back.
- YAML anchors and references (`&name`, `*name`) are not accepted.

## Your own dates: extras.yaml

For dates that the public venue data does not have. They appear on the Deadlines page for the venues you watch, and on
the papers that were sent to that edition.

```yaml
dates:
  - {venue: ACL 2027, kind: notification, date: 2027-04-20, source: 'https://example.org/dates'}
notes:
  ACL 2027: One sentence shown next to this edition.
no_findings: [COLING 2027]
```

`kind` is one of `abstract paper arr commitment response meta reviews notification camera other`. The day ends "Anywhere
on Earth". `no_findings` lists editions that take papers with ARR reviews for the main conference only, so that the
estimate gives no chance for Findings.

## A backup

Copy the folder, or press "Export as a zip file" in Settings, which leaves out `.local`. With [sync](sync.md) switched
on, the git history holds every earlier version as well.
