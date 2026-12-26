# Third-party notices

Paperdesk's own code is MIT licensed, see [LICENSE](LICENSE). This page lists what it contains and what it downloads
that was made by others. The licence texts are in [paperdesk/licenses](paperdesk/licenses) and are installed with the
package.

## Included in this repository and in the package

| What | Copyright | Licence | Text |
|---|---|---|---|
| [Inter](https://github.com/rsms/inter), a font | 2016 The Inter Project Authors | SIL OFL 1.1 | [Inter-OFL.txt](paperdesk/licenses/Inter-OFL.txt) |
| [Newsreader](https://github.com/productiontype/Newsreader), a font | 2020 The Newsreader Project Authors | SIL OFL 1.1 | [Newsreader-OFL.txt](paperdesk/licenses/Newsreader-OFL.txt) |
| [JetBrains Mono](https://github.com/JetBrains/JetBrainsMono), a font | 2020 The JetBrains Mono Project Authors | SIL OFL 1.1 | [JetBrainsMono-OFL.txt](paperdesk/licenses/JetBrainsMono-OFL.txt) |
| [Lucide](https://lucide.dev) 1.96.0, icons | 2026 Lucide Icons and Contributors | ISC | [Lucide-LICENSE.txt](paperdesk/licenses/Lucide-LICENSE.txt) |
| [Feather](https://feathericons.com), from which some Lucide icons derive | 2013-present Cole Bemis | MIT | in the same file |

The fonts are unmodified woff2 subsets from [Fontsource](https://fontsource.org): `@fontsource-variable/inter` 5.2.8,
`@fontsource-variable/newsreader` 5.2.10 and `@fontsource-variable/jetbrains-mono` 5.2.8.

`paperdesk/data/calibration.yaml` holds numbers this project computed from public statistics: the score histograms of
[ACL Rolling Review](https://stats.aclrollingreview.org) and the acceptance counts in the front matter of proceedings in
the [ACL Anthology](https://aclanthology.org) (CC BY 4.0). It also holds the seven score counts of the newest cycle as
ARR published them. Every entry names its sources. The result is unofficial and is not endorsed by ARR or ACL. How it is
computed: [docs/estimates.md](docs/estimates.md).

## Downloaded while Paperdesk runs, not included

| What | From | Licence |
|---|---|---|
| Conference deadlines and acceptance rates | [ccfddl/ccf-deadlines](https://github.com/ccfddl/ccf-deadlines), 2021 CCFDDL | MIT, [ccf-deadlines-MIT.txt](paperdesk/licenses/ccf-deadlines-MIT.txt) |
| Dates of the ARR cycles | [acl-org/aclrollingreview](https://github.com/acl-org/aclrollingreview), the source of [aclrollingreview.org/dates](https://aclrollingreview.org/dates) | MIT |

A copy of these files stays in `.local/cache/` of the data folder, on your computer only.

## Python packages

Installed next to Paperdesk by your package manager, each with its own licence file. The ones it uses directly, and what
Flask needs, are permissive: Flask, Werkzeug, Jinja2, MarkupSafe, Click, ItsDangerous and pypdf (BSD-3-Clause), Blinker,
PyYAML, platformdirs, filelock and keyring (MIT), waitress (ZPL-2.1), tzdata (Apache-2.0, on Windows). keyring brings a
few more, on macOS and Windows and with the extra `keyring` on Linux.

## Names

Paperdesk is not affiliated with OpenReview, ACL, ACL Rolling Review, GitHub or Overleaf. Their names are used only to
say what Paperdesk works with.
