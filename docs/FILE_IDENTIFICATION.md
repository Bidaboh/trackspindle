# How TrackSpindle identifies a music file

An AcoustID lookup can match a fingerprint to *Lone Digger* with a score of **0.997**. Which copy should TrackSpindle put in your library? The single, the album, or a compilation? All three could contain exactly the same audio.

TrackSpindle tries to answer three questions together. **What recording is this? Which edition does it belong to? Where on that edition does it go?** The last two answers affect the album folder, track numbers, artwork and which album might become complete.

This guide follows new files in the raw folder in TrackSpindle alpha.7 (Engine 83). It assumes **Balanced** and standard MusicBrainz discovery unless stated otherwise. Earlier releases may have different controls. The examples illustrate decisions, and the screenshots show separate jobs.

[Follow one file](#follow-one-file) · [Read the scores](#read-the-scores) · [Compare editions](#compare-editions) · [Work through a review](#work-through-a-review) · [Choose a profile](#choose-a-profile)

## Follow one file

Imagine adding `North Pier/Signal Lights/04 - Harbour.flac`. The embedded tags name North Pier as artist and album artist, give the date as `2021-06-18`, and say disc 1, track 4 of 10. The file plays for 213.420 seconds.

```mermaid
flowchart TD
    A["Stable file in raw"] --> B["Read tags, measure audio and collect clues"]
    B --> C{"Can the catalog establish a placement?"}
    C -->|Yes| F["Check conflicts, profile and current evidence"]
    C -->|No| D["Look for releases and compare tracklists"]
    D --> E{"Supported placement?"}
    E -->|Yes| F
    E -->|Unresolved after available checks| G["Identity review"]
    F -->|Unresolved| G
    F -->|Accepted| H["Associate the file with a track"]
    G -->|Approve a placement| H
    H --> I["Apply quality, duplicate and retention rules"]
```

This graph shows the decision points. Some evidence is collected before either search, and saved checkpoints let a retry resume partway through. A temporary provider failure can delay a job without producing a decision.

### 1. Collect evidence from the file

Discovery waits for a stable file and queues work. A worker reads the source, records technical details and gathers the evidence enabled in Settings. Open **Queue → Processing Details** to see the current step and the evidence saved for that attempt.

![Processing Details showing fingerprint analysis in progress and a separate lossless quality result](screenshots/processing.png)

*Read the processing step and the quality result separately. The scanner can report a quality concern while identification is still underway.*

| Clue | What it tells us about Harbour | What could still be wrong |
| --- | --- | --- |
| Embedded tags | The file claims *Signal Lights*, disc 1, track 4. | A tagging tool may have copied tags from a different pressing. |
| Filename and parent folders | The prefix `04` and the album directory support the tags. | A directory such as `flacs/16bit_44 1kHz` describes storage. Treat the inferred artist and album cautiously. |
| File hash | Identical bytes can connect this file to a known asset. | One asset may already appear on multiple releases. |
| Decoded audio hash | A retagged file may still contain exactly the same decoded samples. | A compilation can reuse those samples. |
| Acoustic fingerprint | Local similarity or an optional AcoustID lookup can suggest a recording. | A recording can have many placements. Similar passages can also occur in different versions. |
| Release and disc evidence | A release ID, barcode, label and catalog number, or disc table can narrow the edition. | A recording ID alone leaves the release open. A conflicting track total deserves investigation. |

When enabled, local section comparisons can check whether the beginning, middle and end agree. A shared introduction followed by different audio is a reason to look closer. Nearby CUE sheets, playlists and extraction logs can also provide order or disc clues. TrackSpindle limits what it reads and does not follow the files referenced by those hints.

### 2. Check the local catalog

Suppose you imported *Harbour* last week. Three similar-looking imports lead to different decisions.

- **An identical copy.** One unconflicted exact file match can reuse an established placement when the method is enabled and the remaining checks pass. Whether another physical copy is worth keeping is decided later.
- **A retagged copy.** Changing a comment can change the file hash while preserving the decoded audio hash. The exact audio route also looks for independent edition information and compatible duration. The original album, title, artist, album artist, date and track number matter here.
- **The same recording on two albums.** If *Harbour* also appears on *Pier Sessions*, the simple exact match cannot choose between them. A matching release ID or other independent evidence may settle it through another route.

TrackSpindle can also search established tracklists, including confirmed local editions. This matters when a catalog track exists before the library has a retained copy of its audio.

### 3. Compare MusicBrainz placements

With standard discovery enabled, TrackSpindle can use embedded identifiers, text and recording leads to find releases. It inspects the release tracklists. A search hit is a starting point.

For this fictional import, assume the embedded MusicBrainz release and release-track IDs point to A, and the lookup and album comparison are complete.

| Candidate | Disc / track | Length | Other evidence | Decision |
| --- | --- | ---: | --- | --- |
| A · *Signal Lights* | 1 / 4 | 213.600 s | IDs agree, 10 tracks, matching credits and date | Eligible for automatic placement |
| B · *Pier Sessions* | 1 / 7 | 213.420 s | Same recording, different release and position | Reject for this file |
| C · *Signal Lights* deluxe | 1 / 4 | 213.450 s | Different release ID, 14 tracks | Reject for this file |

**A can win even though B matches the duration exactly.** The difference for A is 180 ms, inside the default 2,000 ms limit. The other two have stronger contradictions. Before recording an automatic decision, TrackSpindle checks the selected placement again. Changed evidence can interrupt that decision.

Without embedded IDs, a single fully supported result can still qualify. For example, the complete metadata route considers title, artist, album, album artist, exact date, track, disc and country together with the discovered recording and duration. Other routes combine evidence such as a matching disc table, recording and assigned position. You do not need every possible tag for every route.

## Read the scores

Consider an example from a single tagged *Lone Digger - Single* by Caravan Palace.

| Displayed value | How to read it |
| --- | --- |
| AcoustID **0.997** | Strong recording evidence. With a configured lookup, the default minimum to seed discovery is 0.80. Multiple recording IDs can clear it. |
| Duration difference **1 ms** | The measured lengths agree very closely. Several editions can share that length. |
| Candidate ranks **88.0** and **87.2** | The first suggestion sorts ahead of the second. The gap of 0.8 does not grant approval. Neither score is a percentage probability. |
| **1 difference · 1 gap** | Inspect both rows. A different album title is a disagreement. An absent source country means there is no country claim to compare. |

For a MusicBrainz candidate, the initial rank starts at 100. Each mismatched field costs 10 points, an identifier conflict costs 30, each filename conflict costs 2, and duration costs one point per second of difference up to 30. A consistent multi-file assignment can add support. Local candidates use different scoring rules.

For example, one mismatched field, one filename conflict and a 0.8-second difference give **100 − 10 − 2 − 0.8 = 87.2** before any album adjustment. This illustrates the arithmetic. You cannot reconstruct which fields differed from the score alone.

A manual search can add candidates after the original attempt. The list you see then may be larger than the one available to the worker. Check **Why automatic identification stopped** before drawing conclusions from the new top result.

## Compare editions

### One recording, several releases

```mermaid
flowchart TD
    R["One recording of Lone Digger"] --> S["Single release group"]
    R --> A["Album or compilation"]
    S --> X["Edition X · track 1 · 2015"]
    S --> Y["Edition Y · track 1 · 2015-10-09"]
    A --> Z["Different tracklist or position"]
    X --> Q{"Only territory and compatible date precision differ?"}
    Y --> Q
    Q -->|All checks pass| P["Prefer Y for its more precise date"]
    Q -->|No| V["Resolve remaining ambiguity or review"]
```

*The arrows show where the same recording might appear. X and Y are illustrative. A shared recording alone cannot establish that two real releases are equivalent.*

**What about the “- Single” suffix?** TrackSpindle can recognize a release-type suffix when the base title matches both the MusicBrainz release and release group, and the group type agrees. A single tagged as an album or a conflicting version description still needs investigation.

**When can the country be chosen automatically?** Suppose the source says `2015` and has no country. Two strongly supported editions in different countries have the same recording, release group, format, credits, tracklist and position. The comparison must be complete, the assignments unambiguous and the remaining release data equivalent after accounting for territorial details and release-specific IDs. Standard discovery can then prefer the most precise compatible date, followed by rank and a stable release ID tie-breaker.

| Change just one detail | Effect on the country rule |
| --- | --- |
| X says `2015`, Y says `2015-10-09` | Prefer Y if all other checks pass, even if X ranks slightly higher. |
| X says `2015-11`, Y says `2015-10-09` | November and October conflict. Precision cannot break this tie. |
| X has no date | The country exception needs dates for both releases. |
| Y has a bonus instrumental track | The tracklists differ. Other evidence must distinguish the editions. |
| The source explicitly names a country | Compare that claim directly. The automatic country tie-breaker does not apply. |

The selected release keeps its own identity. TrackSpindle does not merge the alternatives.

### Why the rest of the folder matters

Imagine three files with weak tags. The middle file has no track number. Both editions contain the same recording of *Harbour*.

| Source in album order | Standard edition | Expanded edition |
| --- | --- | --- |
| `03 - Beacon.flac` | 03 · Beacon | 03 · Beacon |
| `Harbour.flac` | 04 · Harbour | 05 · Harbour |
| `05 - Night Ferry.flac` | 05 · Night Ferry | 06 · Night Ferry |

Track 5 helps distinguish the two sequences. The standard edition explains all three positions. The expanded edition puts *Harbour* in the position claimed by *Night Ferry*. TrackSpindle compares assignments across distinct inputs and checks for collisions, order breaks and competing explanations. A suggested position can still lack independent support.

With **Reconsider after related tracks** enabled, standard discovery and folder hints can allow one additional pass while nearby jobs finish, with up to five minutes of scheduled delay. A shared folder alone never establishes an album. Mixed download folders are a good reason to inspect which files contributed to the comparison.

## Reconsider earlier searches

In **Reviews**, staff can use **Preview new artist searches** to find pending raw identities with earlier empty or limited searches. This preview spans the inbox, including cases outside the current filters. Check the list before confirming. The preview uses saved evidence. Confirmation queues identification with current settings.

TrackSpindle can reuse saved audio analysis after checking the source digest. If ordinary discovery still finds no releases, it can browse releases by artists with matching names. Exact album leads go through the usual track and recording checks. Related titles remain suggestions. If a result set is incomplete, the review explains the gap.

Use the saved decision to tell a temporary provider interruption from an incomplete track list or a real disagreement. If the recording duration is missing, a similar release-track length cannot establish it. A group of neighboring tracks may fit the proposed edition while the recording itself remains uncertain.

### When should I try again?

- **After an outage**, use **Preview provider interruptions**. A failed request leaves an open question about the recording or edition.
- **After adding related tracks**, use **Preview identities with new evidence**. For a narrower selection, start with **Preview filtered identities**.
- **Before changing profiles**, use **Preview Best match** to estimate possible decisions using saved evidence and the current catalog. This preview skips provider requests and live file checks. It can include cases outside the current filters.

Check the scope before confirming. A confirmed retry runs with current settings and can automatically place and retain eligible audio. Automatic reconsideration is off by default. If enabled, it allows at most one automatic retry per source job. Prior approvals, quality reviews and tracks explicitly returned for correction are excluded from these identification previews.

## Work through a review

![Processing Details showing an identity decision request and the Open Review action](screenshots/decision.png)

*Start with the stated reason. A pending identification and a pending quality decision need different actions.*

1. **Open the review.** Read the reason under **What still needs a decision?** Expand **Why automatic identification stopped** when available.
2. **Check the source.** Play the file. Compare original tags, filename and folder evidence, disc evidence and the album comparison. Look for a version label, a disc number or an unexpected folder hint.
3. **Inspect competing placements.** Use **Compare** or **Inspect** and check the differences and gaps. Verify the album artist, edition, track totals and position. On compilations, a track artist can legitimately differ from the album artist.
4. **Search if the right placement is absent.** Use **Find another placement** to search by recording, release or local catalog. A recording search helps when the album name is unreliable. A release search helps when you know exactly which edition you own. Searching adds suggestions without approving them.
5. **Confirm only what you can establish.** Check the edition and track position before confirming. For several related files, inspect the proposed position map and any shared positions before group approval. If the provider lacks your edition, **Identify manually** can record a local placement. Leave unresolved cases pending when the evidence is insufficient.

![Review Audio comparing original tags and acoustic evidence with a MusicBrainz placement, including an album artist disagreement and missing country](screenshots/review.png)

*Read across each comparison row. A blank country and a contradictory album artist deserve different treatment. Inspecting the highlighted candidate leaves the decision open.*

### Compare two placements for one recording

![Comparison showing competing disc numbers, duration gaps and MusicBrainz track IDs](screenshots/compare.png)

Both rows point to the same recording. Disc 1 matches the file's release-track ID but differs by 980 ms. Disc 4 is only 20 ms away but conflicts with that ID. Check the disc total, neighboring tracks and edition before choosing. A smaller duration gap alone cannot settle the placement.

For a folder of related files, open **Related reviews**. **Select all strong matches** skips shared positions. **Select all suggested tracks** can include warnings. Both preserve your existing assignments on the current page. Preview up to 25 files per confirmation. Quality checks still apply individually.

### Correct an accepted match

From **Audio Catalog**, open the file and choose **Send back to review**. Preview one placement for a wrong disc or album. If the recording is wrong, inspect every placement using the same verified audio. Check the affected albums and proposed withdrawals from managed Share folders before confirming. TrackSpindle preserves the expected tracklist and protects the disputed audio until a person decides.

### Example: a remaster with a nearly identical title

For `05. Faidherbe Square (2018 Digital Remaster).flac`, suppose the original tags say 2011 and a proposed release says 2018. The candidate title matches, but the disc or track total also differs. The year in the filename could describe the remaster while the tag might describe the original album. Neither clue resolves the tracklist discrepancy.

Open the full tracklist for the 2018 edition. Check the preceding and following tracks, total tracks, medium and release identifiers. Compare the original version separately. If the file belongs to a different digital edition, look for that edition before approving the nearest title.

### Example: an approved track that still stops

Suppose *Gone Guru* by Lifeseeker has an approved placement and verified genuine lossless audio. Its MusicBrainz release has no date. A missing date can weaken the evidence available during matching. Once placement is established, it no longer blocks retention or publication on its own.

- For an undated provider edition, Legacy pre-share and Jellyfin naming can use `Lifeseeker (Unknown year)`. The release date tag stays absent.
- If only the year is established, **Correct release date** accepts `2000`. Enter `2000-01-01` only if the actual day is supported. The correction applies to the edition.
- For a job blocked by the earlier **Missing release year** rule, preserve the source or review hold and use **Retry job** when eligible on the updated version. Existing directories stay in place.

A **quality review** is another separate outcome. For example, an approved placement with a suspicious FLACCheck verdict still cannot count toward lossless completion. Changing identification profiles will not change that verdict. Likewise, the identity preview actions in Reviews can find zero cases even when the inbox contains many quality reviews.

## Review focus and small differences

Use **Review focus** in Pending to narrow the list or count reasons for the current path and type. Each case appears once, based on its reason and strongest recorded suggestion. Search can change that suggestion. Open the case to see every warning before deciding. A filtered reconsideration preview does not queue anything until confirmed.

A trailing “(Tutorial)” or a recognized soundtrack subtitle can be descriptive. Balanced and Permissive can accept one such difference only with matching MusicBrainz release, recording and release-track IDs, an ISRC match, one qualifying acoustic recording, consistent tags and timing within both the configured limit and one second. Tracklist assignment and final checks must also pass. Original tags remain available. Strict, Custom and Review everything keep their prior rules.

A different arrangement, conflicting release identifiers or shifted track numbers still need attention. Under Balanced, neighboring tracks can explain a numbering shift without approving it. Best match has a separate rule for a one-position error when exact identifiers, unique audio and supporting tracks agree. Use **Find editions of this recording** to compare additional MusicBrainz suggestions. The search does not change the accepted identity.

Equal measured lossy properties alone cannot establish identical audio. The existing file stays protected and the incoming source remains available. Processing details show the recorded comparison for new conflicts.

## Choose a profile

Start with **Settings → Music identification**. Check the settings recorded for the attempt in Processing Details, especially if you have changed them since importing the file.

| Profile | Practical effect |
| --- | --- |
| **Balanced** | Uses the normal acceptance routes. A single well-supported placement can proceed. Unresolved conflicts still go to review. |
| **Strict** | Requires at least two supported evidence families, tighter tracklist timing and a clear lead. Filename disagreements matter when hints are enabled. |
| **Permissive** | Widens tracklist comparisons and suggestions. A stronger suggestion still needs to satisfy the automatic placement rules. |
| **Best match** | Starts with Balanced and can infer a compatible edition from corroborating evidence. Surrounding tracks can help distinguish remasters or resolve a numbering discrepancy. Unresolved competing recordings still go to review. |
| **Review everything** | Requires human identification and quality decisions. |
| **Custom** | Lets you require specific evidence families and set coverage, separation and tracklist timing limits. |

With **Best match**, check **Audio Catalog → Automatic · Edition inferred**. After import, TrackSpindle can regroup inferred placements into a more complete edition when the recordings and positions are the same. Matching copies count once.

**Release search effort** is independent of the profile. Standard and Thorough budget 64 and 192 release comparisons respectively for broad fallback searches. Exhaustive allows up to 48 continuations within 90 minutes. A search can stop earlier. Unexamined alternatives remain unknown.

For example, a candidate is 3.2 seconds longer than the file. With the default 2-second automatic limit, Permissive can bring it into a wider tracklist comparison without granting automatic approval. Increasing the separate duration limit above 2 seconds still leaves the ordinary MusicBrainz comparison capped at 2 seconds unless corroborated embedded identifiers qualify.

Also check the **MusicBrainz lookup mode**. Suggestions-only mode deliberately sends MusicBrainz choices to review. Restricting discovery to embedded release IDs can leave an untagged file without a provider lead. A profile change cannot supply a missing credential or enable a disabled search method.

For a recurring pattern, open **Statistics → Identification diagnostics &amp; export → Simulate decisions**. Profile previews compare decisions using the evidence already collected. To revisit pending cases after better evidence arrives, use **Reviews → Reconsider Identification**, preview the scope and inspect the affected files before confirming. Confirmed work can lead to ordinary automatic placement and retention.

## Further reading

- [Return to the TrackSpindle README](../README.md)
- [Worker processing and saved decisions](../music_manager/native/processing.py)
- [MusicBrainz discovery and candidate ranking](../music_manager/native/identity.py)
- [Independent evidence routes](../music_manager/native/identification_routes.py)
- [Edition comparisons and country selection](../music_manager/native/edition_evidence.py)
- [Identification profiles and final checks](../music_manager/native/identification_policy.py)
