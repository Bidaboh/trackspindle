import uuid
from django.conf import settings
from django.db import models
from django.contrib.postgres.indexes import GinIndex, OpClass
from django.db.models.functions import Upper
from django.db.models.fields.json import KeyTransform, KeyTextTransform
from django.utils import timezone

class Setting(models.Model):
    name = models.CharField(max_length=100, primary_key=True)
    value = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class Control(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    # Existing installations are established. Only supervisor initialization
    # of a new control row can grant the one-time browser setup capability.
    setup_phase = models.CharField(max_length=16, default='ready')
    setup_access = models.JSONField(default=dict, blank=True)
    paused = models.BooleanField(default=True)
    pause_revision = models.PositiveBigIntegerField(default=0)
    adoption_scanned = models.BooleanField(default=False)
    adoption_error = models.TextField(default='', blank=True)
    review_sweeping = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class Artist(models.Model):
    merged_into = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='merged_artists')
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.TextField(default='', blank=True)
    normalized_name = models.CharField(max_length=512, db_index=True)
    provenance = models.JSONField(default=dict, blank=True)
    manual_fields = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [GinIndex(OpClass(Upper('name'),name='gin_trgm_ops'),name='native_artist_name_trgm'), models.Index(fields=['normalized_name','id'],name='native_artist_order')]



class ArtistAlias(models.Model):
    artist = models.ForeignKey('native.artist', on_delete=models.PROTECT)
    name = models.TextField(default='', blank=True)
    normalized_name = models.CharField(max_length=512, db_index=True)


class Recording(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.TextField(default='', blank=True)
    artist = models.ForeignKey('native.artist', on_delete=models.PROTECT, null=True, blank=True)
    duration_ms = models.PositiveBigIntegerField(default=0)
    provenance = models.JSONField(default=dict, blank=True)
    manual_fields = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_record_title_trgm'),
                   models.Index(KeyTextTransform('recording', KeyTransform('local_link', 'provenance')),
                                name='native_record_local_mbid')]



class Album(models.Model):
    merged_into = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='merged_albums')
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.TextField(default='', blank=True)
    artist = models.ForeignKey('native.artist', on_delete=models.PROTECT, null=True, blank=True)
    provenance = models.JSONField(default=dict, blank=True)
    manual_fields = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_album_title_trgm')]



class Edition(models.Model):
    # Database-maintained invalidation for the draft and copy workspaces.
    roster_revision = models.PositiveBigIntegerField(default=0, editable=False)
    # Empty for provider editions. Local tracklists start sparse and become immutable on confirmation.
    local_state = models.CharField(max_length=12, blank=True, default='')
    # Existing editions without creation evidence remain unknown.
    added_at = models.DateTimeField(null=True, blank=True, default=timezone.now, editable=False)
    added_at_inferred = models.BooleanField(default=False, editable=False)
    publication_dirty = models.BooleanField(default=True, db_index=True)
    artwork_search = models.JSONField(default=dict, blank=True)
    artwork_retry_at = models.DateTimeField(null=True,blank=True,db_index=True)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    album = models.ForeignKey('native.album', on_delete=models.PROTECT)
    album_artist = models.ForeignKey('native.artist', on_delete=models.PROTECT, null=True, blank=True, related_name='credited_editions')
    album_artist_credit = models.TextField(default='',blank=True)
    title = models.TextField(default='', blank=True)
    date = models.CharField(max_length=32, blank=True, default='')
    country = models.CharField(max_length=16, blank=True, default='')
    provenance = models.JSONField(default=dict, blank=True)
    manual_fields = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['id'],condition=models.Q(publication_dirty=True),name='native_dirty_edition_order'),
            models.Index(models.F('added_at').desc(nulls_last=True), models.F('id').desc(), name='native_edition_added_order'),
            GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_edition_title_trgm'), GinIndex(OpClass(Upper('album_artist_credit'),name='gin_trgm_ops'),name='native_edition_credit_trgm')]



class Track(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT)
    recording = models.ForeignKey('native.recording', on_delete=models.PROTECT)
    disc = models.PositiveIntegerField(default=1)
    position = models.PositiveIntegerField()
    title = models.TextField(default='', blank=True)
    provenance = models.JSONField(default=dict, blank=True)
    manual_fields = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [GinIndex(OpClass(Upper('title'),name='gin_trgm_ops'),name='native_track_title_trgm'),
                   models.Index(fields=['edition','id'],name='native_track_edition_cursor')]
        constraints = [models.UniqueConstraint(fields=["edition","disc","position"], name='native_track_position')]


class ExternalIdentity(models.Model):
    provider = models.CharField(max_length=64)
    kind = models.CharField(max_length=32)
    external_id = models.CharField(max_length=255)
    entity_id = models.UUIDField(null=True, blank=True, db_index=True)
    evidence = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["provider","kind","external_id"], name='native_external_lookup')]


class AudioAsset(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sha256 = models.CharField(max_length=64, unique=True)
    size = models.PositiveBigIntegerField(default=0)
    pcm_sha256 = models.CharField(max_length=64, blank=True, default='', db_index=True)
    technical = models.JSONField(default=dict, blank=True)
    quality = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Location(models.Model):
    @property
    def ownership_label(self):
        from .ownership import location_state
        return location_state(self).label

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    role = models.CharField(max_length=16)
    root = models.TextField(default='', blank=True)
    relative_path = models.TextField(default='', blank=True)
    path_key = models.CharField(max_length=64, unique=True)
    asset = models.ForeignKey('native.audioasset', on_delete=models.PROTECT, null=True, blank=True)
    track = models.ForeignKey('native.track', on_delete=models.PROTECT, null=True, blank=True)
    present = models.BooleanField(default=True)
    signature = models.CharField(max_length=64)
    portable_signature = models.CharField(max_length=64, blank=True, default='')
    stable_since = models.DateTimeField()
    last_scan = models.UUIDField(db_index=True)
    generation = models.PositiveBigIntegerField(default=1)
    observed_tags = models.JSONField(default=dict, blank=True)
    managed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [GinIndex(OpClass(Upper('relative_path'),name='gin_trgm_ops'),name='native_location_path_trgm'), models.Index(fields=['role','id'],name='native_location_order'), models.Index(fields=['role','id'],condition=models.Q(present=True,track__isnull=True),name='native_unplaced_path'), models.Index(fields=['track','asset'],condition=models.Q(role='pre-share',present=True),name='native_pre_share_present'), models.Index(fields=['asset','track'],condition=models.Q(role__in=['pre-share','jellyfin'],present=True),name='native_permanent_asset'), models.Index(fields=["role","present"], name='native_location_role'), models.Index(fields=['track','asset','id'],condition=models.Q(managed=True,present=True),name='native_managed_track_asset'),
                   models.Index(fields=['asset','id'],condition=models.Q(role__in=['pre-share','share','jellyfin']),name='native_move_asset_order'),
                   models.Index(fields=['track','id'],condition=models.Q(role__in=['pre-share','share','jellyfin']),name='native_move_track_order'),
                   models.Index(fields=['signature','id'],condition=models.Q(role__in=['pre-share','share','jellyfin']),name='native_move_signature_order'),
                   models.Index(fields=['portable_signature','id'],condition=models.Q(role__in=['pre-share','share','jellyfin']),name='native_move_portable_order')]


class PermanentChange(models.Model):
    """Historical observation only. Never grants file ownership or identity."""
    location = models.ForeignKey(Location, on_delete=models.PROTECT)
    kind = models.CharField(max_length=24)
    generation = models.PositiveBigIntegerField()
    signature = models.CharField(max_length=64)
    portable_signature = models.CharField(max_length=64, blank=True, default='')
    previous_asset = models.UUIDField(null=True)
    previous_track = models.UUIDField(null=True)
    was_managed = models.BooleanField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['location','-id'],name='native_change_history'),
                   models.Index(fields=['kind','-id'],name='native_change_kind')]


class Fingerprint(models.Model):
    asset = models.ForeignKey('native.audioasset', on_delete=models.PROTECT)
    algorithm = models.CharField(max_length=32)
    duration_ms = models.PositiveBigIntegerField(default=0)
    raw = models.TextField(default='', blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["asset","algorithm"], name='native_fp_asset_algo')]


class FingerprintBand(models.Model):
    fingerprint = models.ForeignKey('native.fingerprint', on_delete=models.PROTECT)
    band = models.PositiveIntegerField()
    value = models.CharField(max_length=64)

    class Meta:
        indexes = [models.Index(fields=["band","value"], name='native_fp_candidate')]
        constraints = [models.UniqueConstraint(fields=["fingerprint","band","value"], name='native_fp_band_unique')]


class Job(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    location = models.ForeignKey('native.location', on_delete=models.PROTECT, null=True, blank=True)
    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT, null=True, blank=True)
    enrichment_track = models.ForeignKey('native.track', on_delete=models.PROTECT, null=True, blank=True)
    enrichment_artist = models.ForeignKey('native.artist', on_delete=models.PROTECT, null=True, blank=True)
    generation = models.PositiveBigIntegerField(default=0)
    signature = models.CharField(max_length=64)
    kind = models.CharField(max_length=16)
    blocking_adoption = models.BooleanField(default=True)
    identification_scope = models.CharField(max_length=64, null=True, blank=True)
    state = models.CharField(max_length=24, default='queued')
    priority = models.IntegerField(default=0)
    step = models.CharField(max_length=48, default='queued')
    progress = models.PositiveSmallIntegerField(default=0)
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(default='', blank=True)
    attempts = models.PositiveBigIntegerField(default=0)
    retry_baseline = models.PositiveBigIntegerField(default=0)
    token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    available_at = models.DateTimeField(default=timezone.now)
    worker = models.CharField(max_length=64, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['location','generation','kind'], name='native_job_generation'),
            models.UniqueConstraint(fields=['edition'], condition=models.Q(kind='publish',state__in=['queued','running']), name='native_active_publication'),
            models.UniqueConstraint(fields=['enrichment_track'], condition=models.Q(kind='enrich',state__in=['queued','running']),name='native_active_enrichment'),
            models.UniqueConstraint(fields=['enrichment_artist'],condition=models.Q(kind='enrich_artist',state__in=['queued','running']),name='native_active_artist_enrich'),
            models.CheckConstraint(condition=models.Q(kind='publish',edition__isnull=False,location__isnull=True,enrichment_track__isnull=True,enrichment_artist__isnull=True)|models.Q(kind='enrich',edition__isnull=False,location__isnull=True,enrichment_track__isnull=False,enrichment_artist__isnull=True)|models.Q(kind='enrich_artist',edition__isnull=True,location__isnull=True,enrichment_track__isnull=True,enrichment_artist__isnull=False)|(~models.Q(kind__in=['publish','enrich','enrich_artist']) & models.Q(location__isnull=False,enrichment_track__isnull=True,enrichment_artist__isnull=True)),name='native_job_source_or_edition')]
        indexes = [
            models.Index(fields=['kind','-finished_at','id'], name='native_job_timing_sample',
                         condition=models.Q(finished_at__isnull=False, state__in=['succeeded','review','blocked','failed'])),
            models.Index(fields=['identification_scope','state'],
                         condition=models.Q(state__in=['queued','running'],identification_scope__isnull=False),
                         name='native_id_wait_scope'),
            models.Index(fields=['available_at','id'],condition=models.Q(state='queued'),name='native_queued_wait'),
            models.Index(fields=['id'],condition=models.Q(state__in=['queued','failed']),name='native_stale_cursor'),
            models.Index(fields=['id'],condition=models.Q(kind='adopt',state='review'),name='native_adopt_review_cursor'),
            models.Index(fields=['edition'],condition=models.Q(kind__in=['publish','metadata_update'],state__in=['queued','running']),name='native_edition_work'),
            models.Index(fields=['edition','id'], name='native_pub_history_edition',
                         condition=models.Q(kind='publish') & (models.Q(state='blocked') | models.Q(result__has_key='open_publication_history') | models.Q(result__unresolved_destinations__0__isnull=False))),
            models.Index(fields=['id'], name='native_pub_history_cursor',
                         condition=models.Q(kind='publish') & (models.Q(state='blocked') | models.Q(result__has_key='open_publication_history') | models.Q(result__unresolved_destinations__0__isnull=False))),
            models.Index(KeyTransform('track_id','result'),KeyTransform('asset_id','result'),condition=models.Q(kind='metadata_update',state__in=['queued','running','failed','blocked']),name='native_meta_active_group'), models.Index(fields=['-finished_at', '-created_at', 'id'],name='native_job_finished_order'), models.Index(fields=['state', '-finished_at', '-created_at', 'id'],name='native_job_state_finished'), models.Index(fields=['-created_at','id'],name='native_job_order'), models.Index(fields=['state','-created_at','id'],name='native_job_state_order'), models.Index(fields=['-priority','created_at','id'],condition=models.Q(state='queued'),name='native_job_ready_order'), models.Index(fields=["state","kind","priority","created_at"], name='native_job_claim'), models.Index(fields=["state","lease_until"], name='native_job_lease'), models.Index(fields=['state','id'],condition=models.Q(kind='adopt',blocking_adoption=True),name='native_initial_adopt')]


class Attempt(models.Model):
    job = models.ForeignKey('native.job', on_delete=models.PROTECT)
    number = models.PositiveBigIntegerField(default=0)
    token = models.UUIDField(unique=True)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=24, default='running')
    failure_category = models.CharField(max_length=24, default='', blank=True)
    error = models.TextField(default='', blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job","number"], name='native_attempt_number')]


class Event(models.Model):
    job = models.ForeignKey('native.job', on_delete=models.PROTECT, null=True, blank=True)
    kind = models.CharField(max_length=48)
    message = models.TextField(default='', blank=True)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["job","created_at"], name='native_event_history'),
            models.Index(KeyTransform('subject', 'data'), KeyTransform('scope', 'data'),
                         KeyTransform('field', 'data'), models.F('id').desc(),
                         condition=models.Q(kind='manual_metadata_fact'), name='native_fact_decision_history'),
            models.Index(KeyTransform('target_subject', 'data'), KeyTransform('field', 'data'),
                         models.F('id').desc(), condition=models.Q(kind='manual_metadata_merge'),
                         name='native_fact_merge_history')]


class Worker(models.Model):
    name = models.CharField(max_length=64, primary_key=True)
    heartbeat = models.DateTimeField()
    job = models.ForeignKey('native.job', on_delete=models.PROTECT, null=True, blank=True, related_name='active_workers')
    state = models.CharField(max_length=24)


class Evidence(models.Model):
    job = models.ForeignKey('native.job', on_delete=models.PROTECT)
    kind = models.CharField(max_length=48)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Review(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey('native.job', on_delete=models.PROTECT)
    state = models.CharField(max_length=24, default='pending')
    reason = models.TextField(default='', blank=True)
    held_location = models.ForeignKey('native.location', on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    diagnostic = models.JSONField(null=True, blank=True)
    diagnostic_code = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    diagnostic_engine = models.PositiveIntegerField(null=True, blank=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=['state','-created_at','id'],name='native_review_order'), models.Index(fields=["state","created_at"], name='native_review_state')]


class ReviewCandidate(models.Model):
    review = models.ForeignKey('native.review', on_delete=models.PROTECT)
    evidence = models.JSONField(default=dict, blank=True)
    score = models.FloatField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(KeyTransform('release_id','evidence'),name='native_candidate_release'),
                   models.Index(fields=['review','id'],name='native_review_candidate_id')]



class ReviewDecision(models.Model):
    review = models.ForeignKey('native.review', on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True)
    decision = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(KeyTextTransform('edition_uuid', KeyTransform('candidate', 'decision')),
                                condition=models.Q(decision__action='approve'),
                                name='native_approved_edition'),
                   models.Index(fields=['-created_at','id'], name='native_decision_recent')]
        constraints = [
            models.UniqueConstraint(
                KeyTextTransform('retry_event', 'decision'),
                condition=models.Q(actor__isnull=True, decision__action='retry_outcome', decision__version=2),
                name='native_retry_outcome_once',
            ),
        ]


class Profile(models.Model):
    name = models.CharField(max_length=32, primary_key=True)
    enabled = models.BooleanField(default=True)
    options = models.JSONField(default=dict, blank=True)


class Publication(models.Model):
    @property
    def ownership_label(self):
        from .ownership import publication_state
        return publication_state(self).label

    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT)
    profile = models.ForeignKey('native.profile', on_delete=models.PROTECT)
    state = models.CharField(max_length=24, default='pending')
    details = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['state','profile'],name='native_publication_state')]
        constraints = [models.UniqueConstraint(fields=["edition","profile"], name='native_pub_edition_profile')]


class Artwork(models.Model):
    class Meta:
        indexes=[models.Index(fields=['sha256'],name='native_cover_digest')]

    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT)
    relative_path = models.TextField(default='', blank=True)
    sha256 = models.CharField(max_length=64, blank=True, default='')
    source = models.JSONField(default=dict, blank=True)


class ProviderCache(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    provider = models.CharField(max_length=64)
    response = models.JSONField(default=dict, blank=True)
    expires_at = models.DateTimeField(db_index=True)


class ProviderLimit(models.Model):
    provider = models.CharField(max_length=64, primary_key=True)
    next_request = models.DateTimeField()
    health = models.JSONField(default=dict, blank=True)


class FileOperation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey('native.job', on_delete=models.PROTECT)
    resource_key = models.CharField(max_length=64, db_index=True)
    source = models.TextField(default='', blank=True)
    destination = models.TextField(default='', blank=True)
    expected_sha256 = models.CharField(max_length=64)
    state = models.CharField(max_length=24, default='pending')
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['state','-created_at','id'],name='native_operation_state')]
        constraints = [models.UniqueConstraint(fields=['resource_key'], condition=models.Q(state='pending'), name='native_pending_resource')]


class MaintenanceEvent(models.Model):
    kind = models.CharField(max_length=48)
    state = models.CharField(max_length=24)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['kind','-id'],name='native_recent_maintenance'),
            models.Index(fields=['kind','state','-id'],name='native_maintenance_state')]



class StatisticsDay(models.Model):
    """Latest complete library observation on a UTC date. Never synthesize skipped dates."""
    day = models.DateField(primary_key=True)
    recorded_at = models.DateTimeField()
    data = models.JSONField(default=dict)


class Statistics(models.Model):
    key = models.CharField(max_length=32,primary_key=True)
    data = models.JSONField(default=dict)
    refreshed_at = models.DateTimeField(auto_now=True)

class MetadataCopy(models.Model):
    """Verified tag-only relationship, scoped to a specific track placement."""
    source = models.ForeignKey('native.audioasset',on_delete=models.PROTECT,related_name='metadata_outputs')
    output = models.ForeignKey('native.audioasset',on_delete=models.PROTECT,related_name='metadata_inputs')
    track = models.ForeignKey('native.track',on_delete=models.PROTECT)
    tag_signature = models.CharField(max_length=64)
    proof = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints=[models.UniqueConstraint(fields=['source','output','track','tag_signature'],name='native_metadata_copy_unique')]
        indexes=[models.Index(fields=['source','track'],name='native_metadata_source_track'),models.Index(fields=['output','track'],name='native_metadata_output_track')]

class Work(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.TextField(default='', blank=True)


class Medium(models.Model):
    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT)
    position = models.PositiveIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['edition','position'],name='native_medium_position')]


class MetadataFact(models.Model):
    """Immutable value/evidence history; selection may change, facts are not deleted."""
    artist = models.ForeignKey('native.artist', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    album = models.ForeignKey('native.album', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    recording = models.ForeignKey('native.recording', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    track = models.ForeignKey('native.track', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    asset = models.ForeignKey('native.audioasset', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    work = models.ForeignKey('native.work', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    medium = models.ForeignKey('native.medium', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_facts')
    field = models.CharField(max_length=64)
    values = models.JSONField(default=list)
    source = models.CharField(max_length=32)
    source_entity = models.CharField(max_length=255, blank=True, default='')
    rights = models.CharField(max_length=16, default='unreviewed')
    confidence = models.FloatField(null=True, blank=True)
    precision = models.CharField(max_length=32, blank=True, default='')
    digest = models.CharField(max_length=64)
    selected = models.BooleanField(default=False)
    manual = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(artist__isnull=False,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=False,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=False,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=False,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=False,asset__isnull=True,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=False,work__isnull=True,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=False,medium__isnull=True) | models.Q(artist__isnull=True,album__isnull=True,edition__isnull=True,recording__isnull=True,track__isnull=True,asset__isnull=True,work__isnull=True,medium__isnull=False), name='native_metadata_one_subject'),
            models.UniqueConstraint(fields=['artist','album','edition','recording','track','asset','work','medium','field','source','source_entity','digest'],
                nulls_distinct=False, name='native_metadata_fact_unique'),
            models.UniqueConstraint(fields=['artist','album','edition','recording','track','asset','work','medium','field'], condition=models.Q(selected=True),
                nulls_distinct=False, name='native_metadata_fact_selected'),
            models.CheckConstraint(condition=models.Q(rights__in=['unreviewed','allowed','withheld']),
                name='native_metadata_fact_rights'),
            models.CheckConstraint(condition=models.Q(confidence__isnull=True) | models.Q(confidence__gte=0,confidence__lte=1),
                name='native_metadata_confidence'),
        ]
        indexes = [models.Index(fields=['field','selected'],name='native_metadata_field'),
                   GinIndex(fields=['values'],condition=models.Q(selected=True),name='native_selected_values')]



class MetadataLink(models.Model):
    """Deduplicated provider relationship evidence, not automatic canonical selection."""
    edition = models.ForeignKey('native.edition', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_links')
    track = models.ForeignKey('native.track', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_links')
    recording = models.ForeignKey('native.recording', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_links')
    work = models.ForeignKey('native.work', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_links')
    target_artist = models.ForeignKey('native.artist', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_incoming')
    target_work = models.ForeignKey('native.work', on_delete=models.PROTECT, null=True, blank=True, related_name='metadata_incoming')
    role = models.CharField(max_length=128)
    source_entity = models.CharField(max_length=36)
    target_external = models.CharField(max_length=36)
    details = models.JSONField(default=dict)
    digest = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(edition__isnull=False,track__isnull=True,recording__isnull=True,work__isnull=True) | models.Q(edition__isnull=True,track__isnull=False,recording__isnull=True,work__isnull=True) | models.Q(edition__isnull=True,track__isnull=True,recording__isnull=False,work__isnull=True) | models.Q(edition__isnull=True,track__isnull=True,recording__isnull=True,work__isnull=False),name='native_meta_link_subject'),
            models.CheckConstraint(condition=models.Q(target_artist__isnull=False,target_work__isnull=True) | models.Q(target_artist__isnull=True,target_work__isnull=False),name='native_meta_link_target'),
        ]


class MetadataRequest(models.Model):
    """Explicit durable orchestration; only ordinary Job rows execute work."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    scope = models.CharField(max_length=16)
    track = models.ForeignKey('native.track',on_delete=models.PROTECT,null=True,blank=True)
    edition = models.ForeignKey('native.edition',on_delete=models.PROTECT,null=True,blank=True)
    artist = models.ForeignKey('native.artist',on_delete=models.PROTECT,null=True,blank=True)
    mode = models.CharField(max_length=16)
    refresh_share = models.BooleanField(default=False)
    restart_failed = models.BooleanField(default=False)
    actor = models.PositiveBigIntegerField()
    state = models.CharField(max_length=24,default='queued')
    cursor_edition = models.UUIDField(null=True,blank=True)
    cursor_track = models.UUIDField(null=True,blank=True)
    expanded = models.BooleanField(default=False)
    details = models.JSONField(default=dict)
    counts = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True,blank=True)

    class Meta:
        indexes = [models.Index(fields=['state','created_at','id'],name='native_meta_req_state'),
                   models.Index(fields=['-created_at','id'],name='native_meta_req_order')]
        constraints = [
            models.UniqueConstraint(fields=['state'],condition=models.Q(state='running'),name='native_one_meta_request'),
            models.CheckConstraint(condition=models.Q(scope='track',track__isnull=False,edition__isnull=True,artist__isnull=True)|models.Q(scope='edition',track__isnull=True,edition__isnull=False,artist__isnull=True)|models.Q(scope='artist',track__isnull=True,edition__isnull=True,artist__isnull=False)|models.Q(scope='library',track__isnull=True,edition__isnull=True,artist__isnull=True),name='native_meta_req_scope'),
            models.CheckConstraint(condition=models.Q(mode__in=['enrich','apply','enrich_apply']),name='native_meta_req_mode'),
        ]


class MetadataRequestItem(models.Model):
    request = models.ForeignKey('native.metadatarequest',on_delete=models.PROTECT,related_name='items')
    kind = models.CharField(max_length=16)
    edition = models.ForeignKey('native.edition',on_delete=models.PROTECT,null=True,blank=True)
    track = models.ForeignKey('native.track',on_delete=models.PROTECT,null=True,blank=True)
    phase = models.CharField(max_length=24,default='ready')
    outcome = models.CharField(max_length=24,default='pending')
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True,blank=True)

    class Meta:
        indexes = [models.Index(fields=['request','outcome','kind','id'],name='native_meta_item_active'),
                   models.Index(fields=['request','edition','kind','outcome'],name='native_meta_item_edition'),
                   models.Index(fields=['request','id'],name='native_meta_item_order')]
        constraints = [
            models.UniqueConstraint(fields=['request','track'],condition=models.Q(kind='track'),name='native_meta_item_track'),
            models.UniqueConstraint(fields=['request','edition'],condition=models.Q(kind='edition'),name='native_meta_item_album'),
            models.UniqueConstraint(fields=['request'],condition=models.Q(kind='artist'),name='native_meta_item_artist'),
            models.CheckConstraint(condition=models.Q(kind='track',track__isnull=False,edition__isnull=False)|models.Q(kind='edition',track__isnull=True,edition__isnull=False)|models.Q(kind='artist',track__isnull=True,edition__isnull=True),name='native_meta_item_kind'),
        ]


class MetadataRequestTask(models.Model):
    item = models.ForeignKey('native.metadatarequestitem',on_delete=models.PROTECT,related_name='tasks')
    kind = models.CharField(max_length=16)
    asset = models.ForeignKey('native.audioasset',on_delete=models.PROTECT,null=True,blank=True)
    anchor = models.ForeignKey('native.location',on_delete=models.PROTECT,null=True,blank=True)
    generation = models.PositiveBigIntegerField(default=0)
    job = models.ForeignKey('native.job',on_delete=models.PROTECT,null=True,blank=True,related_name='metadata_request_tasks')
    outcome = models.CharField(max_length=24,default='planned')
    message = models.TextField(blank=True,default='')
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True,blank=True)

    class Meta:
        indexes = [models.Index(fields=['item','outcome','id'],name='native_meta_task_state'),
                   models.Index(fields=['job','outcome'],name='native_meta_task_job'),
                   models.Index(fields=['item','id'],name='native_meta_task_order')]
        constraints = [
            models.UniqueConstraint(fields=['item','kind','asset'],nulls_distinct=False,name='native_meta_task_member'),
            models.CheckConstraint(condition=models.Q(kind='apply',asset__isnull=False,anchor__isnull=False)|models.Q(kind__in=['enrich','artist','share'],asset__isnull=True,anchor__isnull=True),name='native_meta_task_kind'),
        ]


class ArchiveEntry(models.Model):
    """Replaceable inventory cache. Never authority to read or restore a file."""
    id = models.BigAutoField(primary_key=True)
    generation = models.UUIDField()
    name = models.CharField(max_length=255)
    available = models.BooleanField()
    created = models.CharField(max_length=64, default='')
    details = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['generation', 'name'], name='native_archive_name')]
        indexes = [models.Index(fields=['generation', 'available', '-created', 'name'], name='native_archive_page')]


class StatisticsDirty(models.Model):
    """One pending invalidation per aggregate and PostgreSQL writer session."""
    key = models.CharField(max_length=48, primary_key=True)
    source = models.CharField(max_length=24)


class BulkRetryRequest(models.Model):
    """A prepared selection, not a new media-processing queue."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    actor = models.PositiveBigIntegerField()
    state = models.CharField(max_length=24, default='preparing')
    scope = models.JSONField(default=dict)
    cutoff = models.DateTimeField(default=timezone.now)
    cursor = models.UUIDField(null=True, blank=True)
    expected_count = models.PositiveBigIntegerField(default=0)
    selected_count = models.PositiveBigIntegerField(default=0)
    queued_count = models.PositiveBigIntegerField(default=0)
    skipped_count = models.PositiveBigIntegerField(default=0)
    failed_count = models.PositiveBigIntegerField(default=0)
    back = models.TextField(default='', blank=True)
    message = models.TextField(default='', blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['state','created_at','id'], name='native_retry_req_state'),
                   models.Index(fields=['actor','-created_at','id'], name='native_retry_req_actor')]


class BulkRetryItem(models.Model):
    request = models.ForeignKey('native.bulkretryrequest', on_delete=models.PROTECT, related_name='items')
    job = models.ForeignKey('native.job', on_delete=models.PROTECT)
    expected_state = models.CharField(max_length=24)
    expected_updated_at = models.DateTimeField()
    outcome = models.CharField(max_length=24, default='pending')
    message = models.TextField(default='', blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['request','job'], name='native_retry_item_unique')]
        indexes = [models.Index(fields=['request','outcome','id'], name='native_retry_item_state')]


class AlbumObservation(models.Model):
    """Replaceable search projection. Original job evidence is immutable."""
    job = models.OneToOneField(Job, primary_key=True, on_delete=models.CASCADE)
    folder = models.CharField(max_length=64, blank=True, db_index=True)
    album = models.CharField(max_length=64, blank=True, db_index=True)
    release = models.CharField(max_length=64, blank=True, db_index=True)
    barcode = models.CharField(max_length=64, blank=True, db_index=True)
    evidence = models.JSONField(default=dict)


class ApprovedAssociation(models.Model):
    decision = models.OneToOneField(ReviewDecision, primary_key=True, on_delete=models.PROTECT)
    scope = models.CharField(max_length=16)
    lookup = models.CharField(max_length=64, db_index=True)
    target = models.CharField(max_length=96)
    revision = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)


class IdentificationOutcome(models.Model):
    """First completed automatic decision per source job, before human intervention."""
    job = models.OneToOneField(Job, primary_key=True, on_delete=models.CASCADE)
    route = models.TextField()
    reason = models.CharField(max_length=96, blank=True)
    second_pass = models.BooleanField(default=False)
    family = models.CharField(max_length=32)
    missing = models.PositiveSmallIntegerField(default=0)
    acoustic = models.CharField(max_length=24)
    created_at = models.DateTimeField(auto_now_add=True)


    profile = models.CharField(max_length=16,default='unknown')
    gates = models.JSONField(default=dict)
    initial_track = models.UUIDField(null=True)
    revised = models.BooleanField(default=False)
    diagnostic = models.JSONField(null=True, blank=True)
    diagnostic_code = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    diagnostic_engine = models.PositiveIntegerField(null=True, blank=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=['-created_at','job'],name='native_recent_decisions')]


class Reconsideration(models.Model):
    id = models.UUIDField(primary_key=True,default=uuid.uuid4,editable=False)
    actor = models.PositiveBigIntegerField(db_index=True)
    scope = models.JSONField()
    policy = models.JSONField()
    state = models.CharField(max_length=20,default='previewing',db_index=True)
    cursor = models.UUIDField(null=True)
    total = models.PositiveBigIntegerField(default=0)
    counts = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ReconsiderItem(models.Model):
    id = models.BigAutoField(primary_key=True)
    plan = models.ForeignKey('native.reconsideration',on_delete=models.CASCADE)
    review = models.ForeignKey('native.review',on_delete=models.PROTECT)
    version = models.JSONField()
    prediction = models.CharField(max_length=64)
    state = models.CharField(max_length=24,default='pending')

    class Meta:
        indexes = [models.Index(fields=['plan','state','id'],name='native_reconsider_pending')]


class IdentityProgress(models.Model):
    job = models.OneToOneField('native.job',primary_key=True,on_delete=models.CASCADE)
    review = models.ForeignKey('native.review',null=True,on_delete=models.PROTECT)
    # Only an explicitly linked event can own a retry outcome. Older
    # projections have no implied relationship to the most recent decision.
    retry_event = models.ForeignKey('native.reviewdecision',null=True,blank=True,
        db_index=False,related_name='+',on_delete=models.PROTECT)
    pending_trigger = models.JSONField(null=True,blank=True)
    keys = models.JSONField(default=list)
    status = models.CharField(max_length=48,default='')
    reason = models.CharField(max_length=64,default='')
    profile = models.CharField(max_length=16,default='')
    family = models.CharField(max_length=32,default='')
    category = models.CharField(max_length=24,default='')
    stage = models.CharField(max_length=24,default='')
    outcome = models.CharField(max_length=24,default='')
    revision = models.CharField(max_length=64,default='')
    automatic = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [GinIndex(fields=['keys'],name='native_identity_signals'),
                   models.Index(fields=['status','job'],name='native_identity_changed')]


class IdentityNotice(models.Model):
    id = models.BigAutoField(primary_key=True)
    keys = models.JSONField(default=list)
    evidence = models.JSONField(null=True,blank=True)
    reason = models.CharField(max_length=64)
    cursor = models.UUIDField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class IdentificationFrontierItem(models.Model):
    """Current scheduling projection; immutable transitions live in Evidence.

    Neither a completed request nor a historical comparison authorizes a
    placement. The current attempt must still satisfy all applicable gates.
    """
    job = models.ForeignKey(Job, on_delete=models.PROTECT)
    scope = models.CharField(max_length=64)
    release_id = models.UUIDField()
    state = models.CharField(max_length=24, default='unexamined')
    cache_key = models.CharField(max_length=64, blank=True, default='')
    manifest_digest = models.CharField(max_length=64, blank=True, default='')
    reason = models.CharField(max_length=48, blank=True, default='')
    exclusion_scope = models.CharField(max_length=64, blank=True, default='')
    comparison_scope = models.CharField(max_length=64, blank=True, default='')
    comparison = models.JSONField(default=dict, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    last_attempt = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['job','scope','release_id'],
                                               name='native_frontier_unique')]
        indexes = [models.Index(fields=['job','scope','state','expires_at'],
                                name='native_frontier_state')]


class IdentificationHypothesis(models.Model):
    """A scoped identity proposition, never a catalog entity or decision."""
    job = models.ForeignKey(Job, on_delete=models.PROTECT)
    source_sha256 = models.CharField(max_length=64)
    axis = models.CharField(max_length=16)
    namespace = models.CharField(max_length=16)
    key = models.CharField(max_length=64)
    identity = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['job','source_sha256','axis','namespace','key'],
                                               name='native_hypothesis_key')]


class IdentificationEvidenceLink(models.Model):
    """Typed relationship to an immutable observation, not a positive vote."""
    hypothesis = models.ForeignKey(IdentificationHypothesis, on_delete=models.PROTECT)
    evidence = models.ForeignKey(Evidence, on_delete=models.PROTECT)
    relation = models.CharField(max_length=24)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['hypothesis','evidence','relation'],
                                               name='native_hypothesis_observation')]


class PlacementReturn(models.Model):
    """A rejected file generation stays detached until explicitly restored."""
    review = models.ForeignKey(Review, on_delete=models.PROTECT)
    track = models.ForeignKey(Track, on_delete=models.PROTECT)
    location = models.ForeignKey(Location, on_delete=models.PROTECT)
    generation = models.PositiveBigIntegerField()
    asset = models.ForeignKey(AudioAsset, on_delete=models.PROTECT)
    restored_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['location','generation'],
                                    condition=models.Q(restored_at=None),
                                    name='native_detached_generation')]
        indexes = [models.Index(fields=['asset','track'],condition=models.Q(restored_at=None),
                                name='native_disputed_placement')]


class BestMatchPlacement(models.Model):
    """Current source of dependent placements. Historical decisions live in Evidence."""
    asset = models.ForeignKey(AudioAsset, on_delete=models.PROTECT)
    track = models.ForeignKey(Track, on_delete=models.PROTECT)
    job = models.ForeignKey(Job, on_delete=models.PROTECT)
    inferred = models.BooleanField(default=False)
    explanation = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['asset','track'],name='native_best_match_asset_track')]
        indexes = [models.Index(fields=['track','asset'],condition=models.Q(inferred=True),
                                name='native_best_match_inferred')]
