# Import from OpenReview

Paperdesk reads the submission, scores, review texts, meta-review, decision and discussion of your own papers. There are
three ways to bring them in: press "Import" in the side bar, or "Import from OpenReview" on the page of a paper.

| | 1. Upload the page | 2. From your browser | 3. Connect your account |
|---|---|---|---|
| What you do | Print the page to a PDF and upload it | Click a bookmark on the paper's page | Sign in once, then select your papers |
| Your OpenReview password | not needed | not needed | sent to OpenReview once, not stored |
| What stays on your computer besides the import | nothing | nothing | a token that can act as you, for 1 or 7 days |
| Scores and texts | what the page showed when you printed it | everything you may read | everything you may read |
| Formulas in the texts | often lost | kept as LaTeX | kept as LaTeX |
| To look for news | print it again | click again | "Check OpenReview" on the paper |
| All your papers at once | no | no | yes |

If you are not sure, take the first one. On a computer that others use too, take 1 or 2.

You see what was found before it is saved, and can correct the scores, the venue, the number and the date. The one
exception is the list of your papers in way 3: what you select there is imported right away, followed by a summary.

## 1. Upload the page

1. Sign in to OpenReview and open the page of your paper in Chrome, Edge or Firefox.
2. Check that all replies are open. "≡" (expand all) above the replies opens them; on a very long page also press "View
   More Replies" at the end.
3. Print the page (Ctrl+P, on a Mac ⌘P) and choose "Save as PDF" in the browser's own print window. Other PDF printers,
   such as "Microsoft Print to PDF", drop the structure of the page. Paperdesk then has to guess the fields from their
   looks, and says so.
4. Drop the file on the Import page.

Paperdesk compares the number of replies with the one the page states and warns when some are missing. Formulas do not
survive printing well. In a print from Chrome or Edge the places are marked with `[formula: ...]`; in one from Firefox
they are not, and the preview reminds you to look at them yourself.

**A JSON file instead.** OpenReview can also show the data of the page as a plain file, with formulas and exact dates.
Open "No bookmarks? Copy an address instead" on the Import page, enter the address of your paper's page and copy the
address you get. **Paste** it into a new tab of the browser where you are signed in, save the page (Ctrl+S) and upload
that file. It has to be pasted: a normal link would open without your sign-in. If you see a check page or an error, sign
in on openreview.net first.

`paperdesk import FILE` does the same on the command line for both kinds of file.

## 2. From your browser

Drag the button "Send to Paperdesk" from the Import page to your bookmarks bar once. Then, while Paperdesk is running,
open your paper on OpenReview and click the bookmark. The page changes to Paperdesk and shows what was found.

The bookmark is a small script. It asks OpenReview for the data of that page with the sign-in of your browser and hands
it to Paperdesk at 127.0.0.1. It does not see your password, and Paperdesk does not get your sign-in.

- It holds a key of your installation, so do not share it. Without the key nobody can send anything to your Paperdesk;
  with it they could only add a preview, which you would have to confirm.
- It works only while Paperdesk is open at 127.0.0.1 or localhost, which includes an [SSH tunnel](server.md).
  OpenReview's page rules allow no other address.
- It remembers the port. If Paperdesk runs on another port later, drag the button again.

## 3. Connect your account

You enter your e-mail address and password. They go from your computer straight to OpenReview's documented sign-in
address. OpenReview answers with a token, and the password is forgotten.

- **Two-factor sign-in.** Paperdesk asks for the code of your authenticator app, a code by e-mail or a recovery code.
  Passkeys only work on OpenReview's own page: take way 2 instead. After five wrong codes OpenReview locks the sign-in
  for 15 minutes.
- **The token** works for 1 or 7 days, as you choose. Until then it can do everything you can do on OpenReview, not only
  read. Paperdesk only reads with it. It is kept in the keyring of your system or in a private file, never in the data
  folder ([Tokens](sync.md#tokens)). "Disconnect" asks OpenReview to end the session and removes the token.
- **Which papers.** Submissions that name you as an author. Paperdesk never asks for reviews that you wrote for others.

"Your papers on OpenReview" then lists them. After an import, the page of the paper has the button "Check OpenReview":
it looks for new reviews, a meta-review or a decision and shows you what would change.

## What happens to a paper that is there already

- Paperdesk finds the paper by the address of the page, then by venue, year and number, then by title. A paper that has
  only a name yet is found by that. You can choose another one in the preview.
- Importing the same page twice adds nothing twice. That is also true when a review came from a PDF first and from your
  account later.
- A paper is never moved back, and an outcome that you recorded is not overruled. The preview tells you when OpenReview
  says something else.
- A score that you corrected stays corrected, until the reviewer changes it on OpenReview.
- A paper is at one venue at a time. If a newer submission is imported while an older one has no outcome yet, the older
  one is closed as "Revise and resubmit", marked as assumed; so is an older submission without an outcome that you
  import later. The real outcome replaces it when you import it, or when you press "Record the real outcome" in the
  history of the paper.
- Messages of the discussion are kept, also when OpenReview hides them later or you import an older copy of the page.
- Dates are those on OpenReview, not the day of the import.
- A venue whose review form Paperdesk does not know keeps its own names and scales.
- An ARR submission and its commitment to a venue are two pages on OpenReview. They belong to one submission here.

The texts are written to `reviews/<paper>/<submission>/` in the [data folder](data-format.md). If you changed such a
file by hand, your version is kept beside the new one with `-edited` in its name.

## Confidentiality and OpenReview's terms

Reviews of many venues are confidential, also for you as an author. OpenReview's
[terms](https://openreview.net/legal/terms) do not allow you to share what you read there beyond the people who may read
it. Paperdesk keeps the texts on your computer. With [sync](sync.md) they also go to your private repository, so think
about who else can open that.

The same terms say that you must keep your password confidential and not authorise a third party to use the system on
your behalf. Paperdesk is a program that you run yourself, like OpenReview's own Python client, and nobody else gets
your password. This project takes that to be within the terms, but nobody at OpenReview has confirmed it and this is not
legal advice. Ways 1 and 2 do not raise the question.

Do not run Paperdesk as a service for other people that asks for their OpenReview passwords.

Paperdesk is not affiliated with OpenReview.

## When something goes wrong

| What you see | What to do |
|---|---|
| "This PDF is not a page of OpenReview" | Print the page with the reviews, not the PDF of the paper. |
| Reviews are missing | They were closed or not loaded when you printed. Expand all and print again. |
| A score or text is wrong | Correct the score in the preview. Please [report it](https://github.com/lekhang4497/paperdesk/issues) with the venue and the name of the field, **without** the text of the review. |
| The bookmark leads to an error page of the browser | Paperdesk is not running, or runs on another port. |
| "Your sign-in at OpenReview has ended" | Connect your account again. |
| "OpenReview is busy and asks to wait" | It limits the number of requests. Try again after the time in the message. |
