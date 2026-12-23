# Security and private data

TrackSpindle is intended for trusted self-hosted installations. Keep the UI
authenticated and private, bind it to localhost by default, and use HTTPS
if serving trusted remote users. Keep PostgreSQL off public networks. Use
independent generated secrets and private backups. Only trusted staff should
be permitted to manage jobs, paths, provider settings, publication and
database operations.

On new installations with guided setup, the app prints a temporary ownership
code directly to container output and attempts to write a private configuration
file. Limit access to the container console, log aggregators, configuration
mount and environment before starting the app. A valid code grants the ability
to create the first superuser. Previously captured output can persist after
expiry. Do not publish or forward it to untrusted readers.

Do not include audio, artwork, filenames, catalog rows, manifests, database
dumps, tokens, password values, private server names, IP addresses, local
logs or secret keys in public issues or contributions. Redact screenshots
and use minimal synthetic examples instead.

For a suspected vulnerability, use the project's
[security advisories](https://github.com/Bidaboh/trackspindle/security/advisories)
and select **Report a vulnerability**. GitHub private vulnerability
reporting is the designated private contact channel and the maintainer has
enabled it.
If that option is unavailable, request a private contact route from the
maintainer using the [issue tracker](https://github.com/Bidaboh/trackspindle/issues);
do not include vulnerability details in that request. Do not post exploit
details, real backups or private data publicly.

Private reporting requires repository-owner configuration; if the report
button is absent, use the contact-request fallback above. Ordinary bug
reports belong in Issues and should contain only sanitized information.
No response-time guarantee, external monitoring, or stable-version support
commitment is implied by this policy.
