# Sync and backup

Paperdesk works without sync. It then saves everything in the [data folder](data-format.md) on this computer, and making
a copy is up to you: Settings has "Export as a zip file".

With sync, the data folder is also a git repository with a copy elsewhere. You get a history, a copy that survives a
broken laptop, and the same papers on every computer. The copy can be in one of two places:

- **A private GitHub repository.** Paperdesk can make it for you.
- **Another git server** where you can already push: GitLab, Codeberg, the server of your university, or a folder on a
  network disk.

You set it up in the first start (step "Backup") or later with "Set up sync" in Settings. You need
[git](https://git-scm.com). Paperdesk runs the git you have, and changes none of its settings.

## A private GitHub repository

There are two ways to sign in.

**The GitHub command line tool `gh`.** Install it from <https://cli.github.com> and sign in once:

```
gh auth login --hostname github.com --git-protocol https --web
```

Paperdesk then shows your account name and can make the repository, which it calls `paperdesk-data` unless you type
another name. `gh` keeps the sign-in; Paperdesk never sees the token.

**An access token.** The form has links to the two GitHub pages with most fields filled in:

1. Make an empty **private** repository, without a README file. A token cannot do that for you.
2. Make a fine-grained token. Under "Repository access" choose "Only select repositories" and pick this one. It needs
   the permission "Contents: read and write" and nothing else.
3. Paste the token into Paperdesk.

Such a token ends after a year at most. Paperdesk then says that GitHub does not accept it any more, and you make a new
one.

Paperdesk refuses a repository that is public, open to a whole organisation, archived or read-only, and one that is not
empty and does not hold Paperdesk papers.

## Another git server

Make an empty private repository there and enter its address, such as `git@example.org:me/papers.git` or
`https://example.org/me/papers.git`, or the path of a folder. git has to be able to sign in by itself, for example with
an SSH key. Do not put a password or token into the address; Paperdesk refuses that, because the address is stored and
shown.

## A second computer

Install Paperdesk there and choose "A copy from my GitHub repository" on the first page of the setup. With another git
server, choose "A new folder" and enter the address of the repository in the step "Backup"; Paperdesk then fetches what
is there.

The folders of your papers are different on every computer, so they are not synced. Fill them in again with "Edit
details" on the page of a paper, if you need them there.

## When it happens

Every change is saved in the folder at once, committed a few seconds later and sent about 20 seconds after the last
change. Changes from other computers are fetched when Paperdesk starts, every 10 minutes, and when you press "Sync now"
or run `paperdesk sync`.

Without a network everything goes on as usual, and the side bar says how many changes are waiting.

If the disk is full or the computer loses power while changes from another computer are written, Paperdesk puts back the
files that were not finished and fetches the changes again. It takes an empty file for such damage. So to get rid of a
synced file, delete it; one that you only empty comes back.

## When two computers change the same paper

Name, title, notes, areas, links, deadlines and the log are merged one by one. If both computers changed the same title,
the newer one stays and the log gets a line with the other one.

The submissions of a paper and its status are not merged, because half of one story and half of the other makes no
sense. If both computers changed them, one version stays in use and the other is set aside in `conflicts/`. The Papers
page then has a notice with the button "Choose what to keep", which shows where the two versions differ. You can choose
on any of your computers.

A paper that was removed on one computer and changed on the other stays. If two different papers got the same id on two
computers, both stay, and the id of one gets a number at its end. git never writes `<<<<<<<` marks into a record.
If a merge cannot be finished, it is not started: both histories stay as they were.

## Is the repository really private?

Paperdesk checks this before the first push, at every start and once a day: it asks GitHub, and it also asks for the
repository like a stranger would. If it has become public, nothing is sent any more and every page shows a red banner.
What was sent before may already have been copied, so make the repository private and treat its content as known.

For a folder and for servers that only offer SSH, Paperdesk cannot tell. Settings then says so.

A private repository is not encrypted. GitHub, and every person and app with access to it, can read your unpublished
papers and the reviews. Think of the confidentiality of reviews before you invite somebody. Invite only people you
trust: a record they write can name a PDF on your computer, and Paperdesk may then copy it into the repository when you
record a submission.

## What is synced

`papers/`, `reviews/`, `versions/`, `conflicts/` and the settings files at the top of the data folder. Other files that
you put into the folder stay on this computer, and so does `.local/`. A file of more than 50 MB is left out, and the
side bar names it: GitHub would refuse the largest ones, and with them everything after.

Tokens and the folders of this computer are not in the synced files.

## Tokens

Paperdesk stores up to three tokens: for GitHub (only if you use one), Overleaf and OpenReview.

- On macOS and Windows they are in the keyring of the system: Keychain or Credential Manager.
- On Linux they are in `secrets.json` in the config folder, a file that only you can read. If you have a desktop keyring
  and want to use it, install the extra `keyring`:

  ```
  uv tool install --force "paperdesk[keyring] @ git+https://github.com/lekhang4497/paperdesk"
  ```

- On a server you can put them into the environment instead: `PAPERDESK_GITHUB_TOKEN`, `PAPERDESK_OVERLEAF_TOKEN`,
  `PAPERDESK_OPENREVIEW_TOKEN`. These win over stored ones.

The file is also used when the keyring does not work or cannot hold a token. Settings says where each token is and can
remove it.

## When it does not work

The side bar has one line about sync, and Settings has the reason in full. `paperdesk doctor` prints what works on this
computer.

| The side bar says | What it means |
|---|---|
| Saved on this computer | Sync is off. |
| Synced with GitHub 2 min ago | All is well. |
| 3 changes waiting | They will be sent in a moment. |
| Offline, 3 changes waiting | No connection. Paperdesk tries again by itself. |
| Changed on two computers | See above. Click the line to choose what to keep. |
| Not synced: sign in again | The token or the sign-in of `gh` is no longer accepted. |
| Sync stopped: repository is public | See above. |
| Not synced: git is missing | Install git and start Paperdesk again. |
| Not synced: see the settings | Settings says what happened and what to do. |

**The data folder is part of another git repository.** Paperdesk then does no git work, because its commits would mix
with yours. Everything else works. Commit the folder there yourself, or move it to a place of its own and choose it
again with `paperdesk setup --data FOLDER`.

**The sync history is damaged.** That can happen when a computer loses power or somebody deletes `.git` in the data
folder. Your papers are not affected. Connect the same repository again in Settings: Paperdesk puts the damaged history
aside, fetches it anew and adds what changed here.

**Dropbox, OneDrive, iCloud, Syncthing.** Such a service can hold the data folder while sync is off. Do not use both: a
git repository in a folder that another program copies at the same time breaks easily.

## Turning it off

"Disconnect" in Settings stops all git work and deletes the stored GitHub token. The papers, their history and the
repository stay as they are. To end the access completely, also delete the token on GitHub.
