# Contributing

## Report a problem

Check the [installation guide](docs/INSTALL.md), [upgrade notes](docs/UPGRADING.md) and [identification examples](docs/FILE_IDENTIFICATION.md) first. For a bug report, include the version and schema shown in **About**, your installation method, what you expected and what happened. For a match, include the identification profile and engine recorded for the attempt. Use an invented example that preserves the relevant difference, such as a disc number or a missing date.

For confidential reports, follow the [security policy](SECURITY.md).

## Propose a change

Develop against a fresh, separate Compose project with a disposable media
tree and PostgreSQL database. Do not include real music, provider responses,
credentials, host-specific infrastructure or private operational history.
Describe the affected workflows, file formats and any checks performed. Identify behavior that remains untested. If a setting, label or workflow changes, update the relevant guide and its links. Review screenshots for visible paths, account information and artwork before submitting them.

Preserve internal recording/edition/placement identifiers, manual identity
decisions, quality evidence, reversible staged file operations, and the
distinction between observed and managed locations. Preserve original audio
samples. Do not infer permission to overwrite, automatically delete raw files,
or make existing library modifications. Use Django migrations for schema
changes; keep database operations scalable and short-lived.

Original application source is GPL-3.0-or-later; see [LICENSE](LICENSE) and [COPYRIGHT](COPYRIGHT).
Use the [issue tracker](https://github.com/Bidaboh/trackspindle/issues)
for ordinary bug reports and feature discussions.
Discuss substantial changes before submitting a pull request against the
project's main branch. Contributions must be your own work or material
you are authorized to submit under compatible terms, with relevant
third-party attribution and notices. By submitting original code for
inclusion, you are offering it under the project's GPL-3.0-or-later license.
No separate contributor agreement, acceptance guarantee, or support SLA
is established here.
