# TrackSpindle 0.1.0-alpha.4

## Changes since alpha.3

- **Identification.** Engine 69 compares recording identity, edition and track position separately. It checks recording and release-track lengths independently and records where timing evidence came from. It can reuse current release comparisons and continue large searches without repeating every lookup.
- **Reviews.** Compare conflicting identifiers, version differences, missing evidence and other tracks on the same edition. Use **Preview new artist searches** to inspect earlier raw reviews with sparse results. Confirming the preview queues eligible cases. The artist lookup runs only if ordinary discovery still finds no releases and the source supplies suitable tags.
- **Diagnostics.** Compare retry outcomes, provider coverage and remaining search limits. A new suggestion does not count as a recovered identity. Keep detailed exports private because they can include music metadata.
- **Live status.** Queue and review counts update across the interface. The web application and workers still share one application container with a separate PostgreSQL service.

## Limits and upgrade

A matching fingerprint can identify several versions. Nearby album tracks and related titles can help explain a candidate, but unresolved timing, credit or edition conflicts can still require manual review. Identification and lossless retention remain separate decisions.

Read the [upgrade guide](UPGRADING.md) before changing images. Startup advances alpha.3 databases from 0040 through 0046. Existing review history is preserved. See [installation](INSTALL.md) and [file identification](FILE_IDENTIFICATION.md) for details.
