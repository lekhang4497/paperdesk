# Overleaf

A link to the Overleaf project works for everybody: paste the address of the project into "Edit details" of a paper, and
it is one click away.

With a Git token from Overleaf, Paperdesk can also read the project:

- **Last edited.** "Check" next to the Overleaf link shows when the project was last changed and by whom.
- **Keep the source.** When you record a submission, the box "Keep a copy of the Overleaf source, as it is now" stores
  the source as a zip file with the submission. Months later you still have what you sent. You can also do it
  afterwards.
- **What changed since.** If a copy was kept, "Check" lists the files that have changed after it.

Paperdesk only reads. It never changes an Overleaf project.

## What you need

Overleaf's Git access is a paid feature. It works for a project whose owner has a paid plan. Overleaf explains it
[here](https://docs.overleaf.com/integrations-and-add-ons/git-integration-and-github-synchronization/git-integration).
You also need [git](https://git-scm.com) on your computer.

1. In Overleaf, open [Account settings](https://www.overleaf.com/user/settings) and create a Git authentication token.
2. In Paperdesk, open Settings and save it under "Overleaf".

One token works for all projects that you can open with Git. It lasts one year. Where Paperdesk keeps it:
[Tokens](sync.md#tokens).

The link must be the address you see in the browser while the project is open: `https://www.overleaf.com/project/`,
followed by 24 letters and digits. A sharing link does not work for this.

## The PDF

Overleaf gives out the source this way, not the compiled PDF. To keep the PDF you submitted, enter where it is on your
computer under "Edit details" before you record the submission, or upload it on the page of the paper afterwards.

## Good to know

- Paperdesk asks Overleaf only when you press "Check" or keep a copy, never in the background, because Overleaf limits
  automated requests. The first time can take a few minutes for a large project.
- The copy holds what is in the project at that moment. If you go on writing after the deadline, keep the copy first.
- A source of more than 50 MB is not kept.

| Message | What to do |
|---|---|
| Your Overleaf token has expired | Create a new one in Overleaf and save it in Settings. |
| Overleaf does not accept the token | The same. Or the project belongs to an account that you are not a member of. |
| Overleaf gives no Git access to this project | Its owner has no paid plan. Download the source in Overleaf yourself. |
| Overleaf got too many requests | Wait an hour. Paperdesk does not ask again before that. |

Paperdesk is not affiliated with Overleaf.
