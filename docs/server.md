# Paperdesk on a server

Paperdesk is made for one person on one computer. If your papers live on a lab server, there are two ways to reach it
from your laptop. The first one is simpler and safer.

## An SSH tunnel (recommended)

On the server, start it without a browser. It listens on 127.0.0.1, so nobody else on the network can open it:

```
paperdesk serve --no-browser --port 8730
```

On your laptop, open a tunnel and leave it running:

```
ssh -N -L 8730:127.0.0.1:8730 you@server.example.org
```

Then open <http://127.0.0.1:8730> on the laptop. SSH encrypts the connection and checks who you are, so Paperdesk needs
no password. The bookmark for OpenReview works too, because the address is still 127.0.0.1. If you change the port on
the laptop, drag the bookmark again.

People who can log in to the same server can also open its 127.0.0.1. If you share the server, add a password even with
a tunnel, see below.

Without `--port`, Paperdesk takes the first free port from 8730 to 8739 and prints it.

## Keep it running with systemd

[`contrib/paperdesk.service`](../contrib/paperdesk.service) is a unit for your own user; it does not need root:

```
mkdir -p ~/.config/systemd/user
curl -o ~/.config/systemd/user/paperdesk.service \
  https://raw.githubusercontent.com/lekhang4497/paperdesk/main/contrib/paperdesk.service
systemctl --user daemon-reload
systemctl --user enable --now paperdesk
```

It expects the command in `~/.local/bin`, where `uv tool install` and `pipx install` put it. Run `paperdesk setup` once
before, or open the page and answer the questions there.

```
systemctl --user status paperdesk
journalctl --user -u paperdesk
loginctl enable-linger            # keep it running after you log out; some servers ask an administrator for this
```

After an update of Paperdesk: `systemctl --user restart paperdesk`.

A service has no desktop session. Tokens are then usually kept in a private file (mode 0600) in the config folder and
not in a keyring. They can also come from the environment: see [Tokens](sync.md#tokens).

## With a password

Paperdesk asks for a password when `PAPERDESK_PASSWORD` is set or a password file is given. The user name can be
anything.

```
install -m 600 /dev/null ~/.paperdesk-password      # an empty file that only you can read
nano ~/.paperdesk-password                          # the password on the first line
paperdesk serve --no-browser --password-file ~/.paperdesk-password
```

There is no option for the password itself, because every user of the computer can see the options of a running program.

## Open to the network

`paperdesk serve --host 0.0.0.0` listens for other computers. Paperdesk refuses to start like this without a password.

**The connection is plain HTTP.** Everybody between you and the server can read the password and your reviews: on a
campus or conference network, in a café, anywhere that is not a private network you trust. Do not do this on an open
network. Use one of these instead:

- the SSH tunnel above,
- a VPN such as WireGuard or Tailscale, with `--host` set to the address of the server inside it,
- a web server with HTTPS in front of it. Paperdesk keeps listening on 127.0.0.1, still with a password.

Paperdesk only answers to names it knows, which protects it from other web pages that try to reach it through your
browser. Name every other name you open it under:

```
paperdesk serve --no-browser --password-file ~/.paperdesk-password --allow-host papers.example.org
```

An example with [Caddy](https://caddyserver.com), which gets its certificate by itself:

```
papers.example.org {
    reverse_proxy 127.0.0.1:8730
}
```

Without `--allow-host` you get the page "Paperdesk does not answer to this address". IPv6 addresses are not supported.

The bookmark for OpenReview is not offered at such an address, because OpenReview only allows a page to be sent to
127.0.0.1.

Paperdesk warns where you enter a password or a token over a connection that is not encrypted. It recognises HTTPS when
the web server runs on the same computer and sends the header `X-Forwarded-Proto`. Caddy does that by itself; in nginx
add `proxy_set_header X-Forwarded-Proto $scheme;` and `proxy_set_header Host $host;`, and `client_max_body_size 32m;`
for uploads.

Never offer such a page to other people. Paperdesk has no user accounts: whoever knows the password sees and changes
everything. And OpenReview's terms tell users to keep their password to themselves, so a shared page must never ask for
it.
