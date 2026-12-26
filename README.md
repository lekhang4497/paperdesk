# Paperdesk

Paperdesk keeps track of your research papers from draft to camera-ready: submissions, reviews, rebuttals, decisions and
deadlines. It is a small web app that runs on your own computer and stores everything in a folder of text files that
belongs to you.

![The Papers page, with invented papers at different stages](docs/img/papers.png)

This is the first release. Some parts have only been run against test servers so far: see [What is not tested
yet](#what-is-not-tested-yet).

## Install

With [uv](https://docs.astral.sh/uv/getting-started/installation/), which also gets a suitable Python if you have none:

```
uv tool install git+https://github.com/lekhang4497/paperdesk
paperdesk
```

To look around first, with invented papers and without installing anything:

```
uvx --from git+https://github.com/lekhang4497/paperdesk paperdesk demo
```

It runs on Linux, macOS and Windows. The commands need git to be installed.

<details>
<summary>With pipx or pip, updating, removing</summary>

Both need Python 3.11 or newer.

```
pipx install git+https://github.com/lekhang4497/paperdesk
```

```
python -m venv paperdesk-env
paperdesk-env/bin/pip install git+https://github.com/lekhang4497/paperdesk
paperdesk-env/bin/paperdesk
```

On Windows it is `paperdesk-env\Scripts\pip` and `paperdesk-env\Scripts\paperdesk`.

If your terminal does not find `paperdesk` after the installation, run `uv tool update-shell` or `pipx ensurepath` and
open a new one.

Update with `uv tool upgrade paperdesk` or `pipx upgrade paperdesk`. Remove it with `uv tool uninstall paperdesk` or
`pipx uninstall paperdesk`; your papers stay where they are.

Paperdesk is not on PyPI, so `pip install paperdesk` would not get this program.

</details>

## The first five minutes

1. Run `paperdesk`. Your browser opens the setup, which has four short steps. All but the first can be skipped.
2. Choose a folder for your papers; `~/Paperdesk` is proposed. Then choose your field, which decides whose deadlines you
   see. A copy on GitHub and the accounts can wait: they are in Settings too.
3. Press "Import from OpenReview" for a paper that is already submitted, or "Add a paper" and type its short name.
4. Open the paper. The box at the top always holds the next step: record the submission, add the reviews, start the
   rebuttal, record the meta-review, commit to a venue, record the outcome. After a rejection the paper starts a new
   round and keeps its history.
5. Look at "Deadlines". Conference dates are shown in your own time zone, together with your own deadlines and, for
   papers under review, the days of the author response and the decision.

| Setup | One paper |
|---|---|
| ![The first step of the setup](docs/img/setup.png) | ![The page of one paper with its reviews](docs/img/paper.png) |

## Reviews from OpenReview

There are three ways. You see what was found and can correct it before anything is saved.

| | Upload the page | From your browser | Connect your account |
|---|---|---|---|
| What you do | Print the page to a PDF and upload it | Click a bookmark on the paper's page | Sign in once, then select your papers |
| Your password | not needed | not needed | sent to OpenReview once, not stored |
| What stays on your computer | the reviews | the reviews | the reviews, and for up to 7 days a token that can act as you |
| Formulas in reviews | often lost | kept as LaTeX | kept as LaTeX |
| To look for news | print it again | click again | one button on the paper |
| Good for | one paper, right now | coming back now and then | many papers |

![The Import page with the three ways](docs/img/import.png)

More about each, and what OpenReview's terms say: [docs/openreview.md](docs/openreview.md). For other venues you can
type in the scores and paste the text of a review, or read a folder of review texts.

## Where your data is

In one folder: a small YAML file for each paper, the review texts as Markdown, and the PDFs you submitted. You can read
and edit it without Paperdesk ([docs/data-format.md](docs/data-format.md)).

**Sync.** If you like, Paperdesk copies this folder to a **private** GitHub repository or another git server. That gives
you a history and the same papers on every computer. It refuses a public repository, because the folder holds
confidential reviews ([docs/sync.md](docs/sync.md)).

**Overleaf.** A link to the project works for everybody. With an Overleaf Git token, Paperdesk also shows the last edit
and keeps the source as you submitted it; this needs a project whose owner has a paid plan
([docs/overleaf.md](docs/overleaf.md)).

**On a server.** Start it there and open it through an SSH tunnel ([docs/server.md](docs/server.md)).

## Privacy

There is no Paperdesk server, no account and no usage statistics. The program contacts others only for this:

| Who | When | What for |
|---|---|---|
| GitHub (raw.githubusercontent.com) | At the start, when there are no lists yet or they are more than a week old, and when you press "Update venue data" | To download the public lists of conference dates. Nothing about you or your papers is sent. |
| OpenReview | When you connect your account, look at your papers there, or press "Check OpenReview" | To read your own submissions |
| GitHub, or your git server | With sync switched on or while you set it up, also when the setup step "Backup" is only opened and the `gh` command is installed, and in `paperdesk doctor` | To see which account is signed in, to check that the repository is private, and to store the content of your data folder there |
| Overleaf | Only with a token, when you press "Check" or keep the source | To read that project |

It listens on 127.0.0.1, so other computers cannot open it. Tokens are kept in the keyring of your system or in a
private file, never in the data folder ([SECURITY.md](SECURITY.md)).

## Estimates

For papers reviewed by ACL Rolling Review, Paperdesk shows a chance of acceptance. It comes from a model fitted to
public statistics. The ACL conferences do not publish which scores were accepted, so **nobody can check whether the
model is right**, and it is often wrong for a single paper. For other venues you only see the acceptance rate of earlier
years. You can switch it off in Settings. The method and its weak points: [docs/estimates.md](docs/estimates.md).

## What is not tested yet

- No step that needs a real account has been run with one: signing in to OpenReview, the list of your papers there, the
  bookmark on the real site, reading an Overleaf project, and pushing to a private GitHub repository. They were built
  from the official documentation and source code, and tested against servers that imitate the real ones.
- Reading a printed page was tested with Chrome and Firefox prints of pages that imitate OpenReview's. Edge should work
  like Chrome; Safari is not tested.
- Paperdesk is developed on Linux. On macOS and Windows only the automatic tests run.

If something fails, [an issue](https://github.com/lekhang4497/paperdesk/issues) helps. Please never paste reviews or
tokens into one.

## Command line

```
paperdesk                        # start the web app and open the browser
paperdesk add Lantern            # add a paper
paperdesk list                   # papers and their status
paperdesk show lantern           # one paper with its scores
paperdesk deadlines --mine       # dates that concern your papers
paperdesk suggest lantern        # where it can go next
paperdesk import page.pdf        # import a printed OpenReview page
paperdesk sync                   # exchange changes with your repository now
paperdesk doctor                 # what works on this computer and what does not
paperdesk demo                   # the web app with invented papers
```

`paperdesk --help` lists all commands.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). One rule comes first: only invented papers and reviews, everywhere.

## Licence

[MIT](LICENSE). The package also contains fonts (SIL OFL 1.1) and icons (ISC and MIT) by others. It downloads conference
dates from [ccf-deadlines](https://github.com/ccfddl/ccf-deadlines) (MIT) and from [ACL Rolling
Review](https://aclrollingreview.org/dates). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

Paperdesk is not affiliated with OpenReview, ACL, ACL Rolling Review, GitHub or Overleaf.
