# Security

## Report a problem

Please report it privately on GitHub: <https://github.com/lekhang4497/paperdesk/security/advisories/new>. Do not open an
issue for it, and do not send real reviews or tokens as an example; an invented paper is enough.

Paperdesk is a spare-time project of one person, so there is no bounty and no guaranteed time for an answer.

Only the latest release gets fixes.

## What Paperdesk protects, and how

It holds unpublished papers, confidential reviews and, if you connect accounts, tokens that can act for you.

- It listens on 127.0.0.1 only. Any other address needs a password.
- It answers only to host names it knows, and every form carries a token of your browser session, so another web page in
  your browser cannot read or change anything. The one exception is the address that receives an import from the
  OpenReview button: it needs a key that only your own button has, and it stores nothing but a preview that you have to
  confirm.
- Pages run no inline scripts and load nothing from other sites.
- Only files inside the data folder are sent to the browser, and the PDF you named yourself, if it really is a PDF.
  Links out of the folder are not followed.
- Tokens are kept in the keyring of your system, or in a file that only you can read. They are never written to the data
  folder, to a page, to an address or to the log.
- With sync to GitHub or to a server that answers over HTTPS, it checks that the repository is private before it sends
  anything. For a folder, or a server that only offers SSH, it cannot tell; check that yourself. See
  [docs/sync.md](docs/sync.md).

## What it does not protect

- Somebody who can use your account on the computer can read everything.
- Other users of the same computer can open 127.0.0.1 as well. Set a password there: [docs/server.md](docs/server.md).
- A password over plain HTTP can be read on the network. Use an SSH tunnel or HTTPS.
- The data folder is not encrypted, and neither is a private GitHub repository: GitHub, and everybody you invite, can
  read it.
- Somebody who can write to your repository can change your papers. A record they write can also name a PDF elsewhere on
  your computer: Paperdesk shows that file to you like your own, and may copy it into the repository when you record a
  submission. Invite only people you trust.
