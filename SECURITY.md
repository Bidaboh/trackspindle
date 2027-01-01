# Security and private data

TrackSpindle is intended for trusted self-hosted installations. Keep the UI
authenticated and private, bind it to localhost by default, and use HTTPS
if serving trusted remote users. Keep PostgreSQL off public networks. Use
independent generated secrets and private backups. Only trusted staff should
be permitted to manage jobs, paths, provider settings, publication and
database operations.

## Protect setup and administrator access

On new installations with guided setup, the app prints a temporary ownership
code directly to container output and attempts to write a private configuration
file. Limit access to the container console, log aggregators, configuration
mount and environment before starting the app. A valid code grants the ability
to create the first superuser. Previously captured output can persist after
expiry. Do not publish or forward it to untrusted readers.

Use a Viewer account for read-only browsing. Administrators can manage processing, files and backups. Keep reset and erase controls disabled for ordinary operation. Some reset modes can permanently remove existing media, including files the app originally adopted.

## Before sharing diagnostics

Review the contents of exported archives and screenshots privately. Even a cropped screenshot can show a relative path, a track name, a timestamp or a server setting. Keep the original backup archive, signed manifest and signing key private.

Do not include audio, artwork, filenames, catalog rows, manifests, database
dumps, tokens, password values, private server names, IP addresses, local
logs or secret keys in public issues or contributions. Redact screenshots
and use minimal synthetic examples instead.

## Report a vulnerability

Use [Report a vulnerability](https://github.com/Bidaboh/trackspindle/security/advisories/new) for a confidential report. If private reporting is unavailable, use the [issue tracker](https://github.com/Bidaboh/trackspindle/issues) only to request a private contact route. Keep the vulnerability details out of that request.

For ordinary bugs, follow the [contribution guide](CONTRIBUTING.md). The project makes no response-time or stable-version support commitment.
