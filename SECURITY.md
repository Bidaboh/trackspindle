# Security and private data

TrackSpindle is intended for trusted self-hosted installations. Keep the UI
authenticated and private, bind it to localhost by default, and use HTTPS
if serving trusted remote users. Keep PostgreSQL off public networks. Use
independent generated secrets and private backups. Only trusted staff should
be permitted to manage jobs, paths, provider settings, publication and
database operations.

Do not include audio, artwork, filenames, catalog rows, manifests, database
dumps, tokens, password values, private server names, IP addresses, local
logs or secret keys in public issues or contributions. Redact screenshots
and use minimal synthetic examples instead.

For a suspected vulnerability, use the repository's private vulnerability
reporting channel if enabled, or contact its maintainers privately. Do not
post exploit details, real backups or private data publicly. A public
repository, reporting channel and support policy have not yet been
established in this draft; no response-time guarantee is implied.
