"""Plain-language projections of recorded terminal job steps, not processing policy.

A step can survive a retry, so do not infer the current blocker from a
running/queued checkpoint or a previous step when a newer error was recorded.
All explanations are fixed display text; no provider payload or path probing.
"""
from typing import NamedTuple


class Outcome(NamedTuple):
    title: str
    explanation: str
    advice: str
    focus: str = ''
    retention: str = ''
    tone: str = 'warning'


MOVE_REVIEW = {
    'identity': ('Album identity changed', 'The current directory or file identities could not be linked to the recorded move. Matching content alone cannot establish ownership.'),
    'content': ('Album contents differ', 'The directory entries or file hashes do not match the expected album. Preserve all copies.'),
    'receipt': ('Album move evidence is incomplete', 'The stage or arrival record is missing, inconsistent or no longer matches the files.'),
    'missing': ('Album location unavailable', 'A required album directory or file could not be found. Check the configured paths and mounts.'),
    'ambiguous': ('Album move needs review', 'The recorded move and current paths cannot establish a single safe result. Preserve each location.'),
}


BLOCKED = {
    'better_version_exists': Outcome(
        'Better-quality version already exists',
        'When processing last ran, TrackSpindle found a preferred audio source recorded for this track in permanent storage. It declined to retain this candidate rather than displace the better version. This recorded blocker is a quality-protection decision, not a decoding error.',
        'Inspect the track’s Audio Locations. Retrying an unchanged candidate against the same retained sources is unlikely to help.',
        'audio', 'Existing better version kept', 'info'),
    'existing_playback_version': Outcome(
        'Existing playback version protected',
        'A different existing playback source prevented this playback-only candidate from being retained.',
        'Inspect Audio Locations before taking further action. Retry only if the relevant source or catalog situation has changed.',
        'audio', 'Existing playback version protected', 'info'),
    'equal_lossy_quality': Outcome(
        'Equal lossy quality, existing audio kept',
        'Both versions have the same confirmed quality rank, codec, bitrate, channels, sample rate and duration. The files may still contain different audio.',
        'Compare the two sources before removing anything. A retry with unchanged files cannot establish an upgrade.',
        'audio', 'Equal quality', 'info'),
    'quality_conflict': Outcome(
        'No safe quality replacement established',
        'The recorded comparison could not establish equivalent eligible audio or a permitted quality upgrade. TrackSpindle did not replace the protected version.',
        'Compare the available audio locations and the recorded quality evidence before retrying.',
        'audio', 'Quality conflict'),
    'competing_versions': Outcome(
        'Competing permanent audio versions',
        'More than one cataloged version in the target storage role prevented a safe retention choice.',
        'Inspect Audio Locations and resolve the competing versions through the existing catalog workflows before retrying.',
        'audio', 'Competing versions'),
    'adopted_version_protected': Outcome(
        'Existing adopted version protected',
        'An adopted file is protected from replacement, even when another candidate would otherwise qualify as an upgrade.',
        'Inspect Audio Locations. Retrying an unchanged candidate will not remove the protection.',
        'audio', 'Adopted version protected', 'info'),
    'destination_conflict': Outcome(
        'Retention destination conflict',
        'A recorded destination, file observation or protected intent prevented a safe installation. Unknown files are not overwritten.',
        'Check Audio Locations and outstanding operations. Resolve the conflict through the catalog or System before retrying.',
        'system', 'Destination conflict'),
    'pending_track_operation': Outcome(
        'Another job owns a file operation',
        'Another job had a pending or conflicting file operation for the same identified track.',
        'Inspect System recovery and wait for or resolve the other operation before retrying.',
        'system', 'Waiting for another operation'),
    'partial_retention': Outcome(
        'Permanent retention incomplete',
        'At least one storage role was retained or already satisfied, but a later role could not finish safely.',
        'Inspect the recorded role outcomes and related Audio Locations or file operations. Do not assume every destination completed.',
        '', 'Partial retention'),
    'retention_disabled': Outcome(
        'Media writes disabled',
        'The recorded attempt reached a media retention or protected quality-review hold that required write access.',
        'Check the intended media-write and review-retention configuration. Retry only in an authorized writable environment.',
        '', 'Media writes disabled'),
    'review_hold_disabled': Outcome(
        'Protected identity review hold unavailable',
        'Identity review evidence is available, but the configured protected review hold requires writable media access. No placement has been accepted.',
        'Review the intended write/hold configuration or deliberately choose raw-only review retention. Do not retry until the prerequisite is satisfied.'),
    'metadata_required': Outcome(
        'Required metadata or safe metadata preparation unavailable',
        'A required metadata value or a safe output preparation prevented retention from completing.',
        'Inspect the recorded metadata evidence and correct the underlying catalog or output issue before retrying.',
        '', 'Metadata prerequisite not met'),
    'review_source_missing': Outcome(
        'Review source no longer available',
        'The pending review source was found missing or no longer usable during the source check.',
        'Reconcile or restore the intended source observation before attempting another review or retry.'),
    'review_dismissed': Outcome(
        'Review dismissed without accepting audio',
        'The review was explicitly closed without accepting its placement. Media and history were preserved.',
        'View the recorded review decision. Retry only if you intend to reconsider the source.',
        '', '', 'info'),
    'adoption_deferred': Outcome(
        'Permanent file adoption deferred',
        'An administrator explicitly deferred this unresolved permanent file. The existing file was left unchanged.',
        'Inspect the recorded source and previous error before deliberately retrying.',
        '', '', 'info'),
    'identity_pending': Outcome(
        'Identity prerequisite pending',
        'The job has a recorded identity-pending blocker; no completed identity decision is implied.',
        'Check the related identity and source information before retrying.'),
    'metadata_writes_disabled': Outcome(
        'Metadata writes disabled',
        'The permanent metadata update could not proceed because media writes were disabled.',
        'Retry only after the intended authorized write prerequisite is satisfied.'),
    'metadata_operation_cancelled': Outcome(
        'Metadata replacement cancelled or conflicted',
        'A recorded metadata replacement was cancelled or conflicted; the update stopped without changing further paths.',
        'Inspect System recovery before taking further action.', 'system'),
    'metadata_other_operation': Outcome(
        'Another job owns a track operation',
        'A pending or conflicting operation for the track prevented metadata replacement.',
        'Inspect System recovery and allow the existing operation to finish or be resolved.', 'system'),
    'metadata_no_targets': Outcome(
        'No eligible metadata targets',
        'No current eligible target was selected for this metadata update.',
        'Review the current catalog and request a correction for an eligible managed copy if needed.'),
    'metadata_original_preserved': Outcome(
        'Original audio preserved',
        'A safe metadata-only output could not be established, so processing preserved the original target bytes.',
        'Inspect the recorded metadata policy outcome before requesting another correction.'),
    'metadata_catalog_changed': Outcome(
        'Metadata or output policy changed after staging',
        'The staged result no longer corresponded to the canonical facts or output policy.',
        'Preserve staged recovery material and request a fresh correction after reviewing the current catalog.'),
    'publication_writes_disabled': Outcome(
        'Publication writes disabled',
        'Publication could not proceed because media writes were disabled.',
        'Retry only after the intended authorized write prerequisite is satisfied.'),
    'publication_resume_review': Outcome(
        'Publication needs a recovery decision',
        'At startup, competing work or an outstanding file operation prevented automatic publication recovery.',
        'Check this edition’s jobs and System recovery. Resolve competing work before retrying the intended job.',
        'system'),
    'unconfirmed_tracklist': Outcome(
        'Expected tracklist not confirmed',
        'Publication requires a confirmed local edition tracklist.',
        'Open the album and confirm its expected tracklist before retrying.', 'album'),
    'metadata_update_pending': Outcome(
        'Permanent metadata update pending',
        'A pending or conflicting permanent metadata operation prevented publication.',
        'Inspect System recovery and finish or resolve the metadata operation before retrying.', 'system'),
    'withdrawal_blocked': Outcome(
        'Share withdrawal needs attention',
        'At least one Share profile could not be withdrawn safely. Other profiles may already be withdrawn.',
        'Check the album Publication tab and resolve the reported problem before retrying the withdrawal job.', 'publication'),
    'publication_blocked': Outcome(
        'Publication profiles blocked',
        'At least one recorded publication profile encountered a conflict, pending upgrade or failure.',
        'Inspect the recorded profile outcomes and current publication sources before retrying.', 'publication'),
    'share_metadata_blocked': Outcome(
        'Share metadata refresh incomplete',
        'At least one requested share profile did not reach the published result.',
        'Inspect the recorded profile outcomes and current publication sources before retrying.', 'publication'),
}

REVIEW = {
    'identity_review': Outcome(
        'Identity decision required',
        'Processing could not safely select an identity or release placement automatically.',
        'Open the pending review to compare the evidence and select or correct the identity.', 'review'),
    'quality_review': Outcome(
        'Audio quality decision required',
        'The recorded quality evidence did not establish automatic retention eligibility.',
        'Open the pending review and inspect the quality evidence before choosing an allowed action.', 'review'),
}

EVALUATED = {
    'share_withdrawn': Outcome(
        'Album withdrawn from Share',
        'The selected managed profiles left their published paths. The previous audio remains in protected recovery directories.',
        'Resolve the review to re-evaluate album completion.', 'publication', '', 'info'),
    'artwork_checked': Outcome(
        'Artwork checked',
        'No new cover was available. Existing publication outcomes were left in place.',
        'Open the album to review artwork and earlier profile results.', 'album', '', 'info'),
    'publication_external': Outcome(
        'Existing share audio verified',
        'At least one profile was satisfied externally. TrackSpindle left that audio and its tags untouched.',
        'Review each recorded profile for details.', 'publication', '', 'info'),
    'publication_incomplete': Outcome(
        'Publication evaluated — incomplete album',
        'The recorded publication evaluation found missing or conflicting sources, or no expected tracks. A succeeded evaluation does not mean an album was published.',
        'Inspect Publication Sources and the recorded profile outcomes.', 'publication', '', 'info'),
    'publication_evaluated': Outcome(
        'Publication evaluated — no published profile',
        'The publication evaluation finished without recording a published profile in this run.',
        'Inspect the recorded profile results and source eligibility.', 'publication', '', 'info'),
}

# Some terminal operations intentionally supply an error as well as a step.
# A prior terminal checkpoint can also survive a retry with a newer error.
EXPLICIT_ERRORS = {
    'unconfirmed_tracklist': 'Confirm the expected tracklist first',
    'metadata_update_pending': 'Finish the permanent metadata update first',
    'metadata_operation_cancelled': 'A replacement was cancelled or conflicts; inspect System. No further paths changed.',
    'metadata_other_operation': 'Another job owns a pending operation for this track',
    'metadata_catalog_changed': 'Catalog or output policy changed after staging; preserve stage and request a fresh correction',
}
METADATA_ERROR_STEPS = frozenset(('metadata_original_preserved','metadata_operation_cancelled',
                                 'metadata_other_operation','metadata_catalog_changed'))


def describe(state, step, error='', *, metadata_error=None, kind=None):
    """Interpret the durable current outcome; never override a newer error."""
    if kind == 'publish' and state in ('blocked', 'failed'):
        from .queue import LEGACY_MOVE_ERRORS
        if state == 'blocked' and step == 'publication_adopted':
            return Outcome('Album adopted without write permission',
                           'The existing audio was registered as external. Publication still needs a separate comparison.',
                           'Review the files first. Retry this job individually to compare the external audio and continue eligible profiles.',
                           'publication')
        reason = LEGACY_MOVE_ERRORS.get(error)
        if state == 'blocked' and step.startswith('move_review_'):
            reason = step.removeprefix('move_review_')
        if reason in MOVE_REVIEW:
            title, detail = MOVE_REVIEW[reason]
            return Outcome(title, detail,
                           'Pause and drain processing. In System recovery, choose Inspect publication. '
                           'After resolving the issue, retry individually. This can also run other eligible profiles.',
                           'move_review')
    if state == 'blocked':
        # A deferral follows the failure and preserves its text for inspection.
        # A retry leaves this step before another attempt can report an error.
        if kind == 'adopt' and step == 'adoption_deferred':
            return BLOCKED[step]
        if error and not (
            error == step or error == EXPLICIT_ERRORS.get(step) or
            (kind == 'metadata_update' and step in METADATA_ERROR_STEPS and error == metadata_error)
        ):
            return None
        if step == 'metadata_required' and metadata_error == 'Missing release year':
            return Outcome(
                'An earlier attempt required a release year',
                'An unknown release date no longer prevents retention.',
                'Retry this job when eligible. You can add a verified date later.',
                'history', 'Retry available when eligible')
        if (step in ('metadata_required','metadata_original_preserved') and
                'Container metadata layout requires manual resolution' in (metadata_error or '')):
            return Outcome(
                'File structure blocked metadata writing',
                'TrackSpindle could not safely prepare a tagged copy. The original was preserved. '
                'This check concerns the file layout and is separate from audio quality and tag differences.',
                'Check the container findings for each destination. Keep the original and retry only after '
                'the layout issue is resolved or support for this layout is available.',
                'container', 'Metadata preparation blocked')
        return BLOCKED.get(step)
    if state == 'review' and not error:
        return REVIEW.get(step)
    if state == 'succeeded' and not error:
        return EVALUATED.get(step)
    return None
