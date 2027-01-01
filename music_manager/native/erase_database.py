"""Offline PostgreSQL reset. Never drop the schema or cascade into unreviewed tables."""
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, transaction

from . import backups, configuration, conversion, database_storage, metadata_policy
from .models import Control, Job, Profile, Setting


# Explicitly review the erase disposition of new tables, including SQL-only
# projections absent from Django's model registry. A prefix is not authority.
NATIVE = frozenset('native_' + name for name in """
    setting control artist artistalias recording album edition track externalidentity
    audioasset location permanentchange fingerprint fingerprintband job attempt
    event worker evidence bestmatchplacement placementreturn review reviewcandidate reviewdecision profile publication
    artwork providercache providerlimit fileoperation maintenanceevent statisticsday
    statistics metadatacopy work medium metadatafact metadatalink metadatarequest
    metadatarequestitem metadatarequesttask archiveentry statisticsdirty bulkretryrequest
    bulkretryitem albumobservation approvedassociation identificationoutcome
    reconsideration reconsideritem identityprogress identitynotice identificationfrontieritem
    identificationhypothesis identificationevidencelink
""".split())
PROJECTIONS = {'native_count_event', 'native_count_active', 'native_count_duplicate',
               'native_review_inputs'}
ACCOUNTS = {'auth_user', 'auth_group', 'auth_user_groups', 'auth_user_user_permissions',
            'auth_group_permissions'}
FRAMEWORK = {'django_content_type', 'django_migrations', 'auth_permission'}
TARGETS = NATIVE | PROJECTIONS | ACCOUNTS | {'django_session'}


def validate_schema():
    """Reject an unexpected schema before any authorized file removal."""
    native = apps.get_app_config('native')
    if connection.vendor != 'postgresql' or {
            model._meta.db_table for model in native.get_models(include_auto_created=True)
    } != NATIVE:
        raise ValueError('The reset table list must be reviewed for this application schema.')
    backups.installed_history()
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.relname, c.relkind, c.oid = to_regclass(quote_ident(c.relname)),
                   NOT c.relrowsecurity AND has_table_privilege(c.oid, 'TRUNCATE')
                   AND NOT EXISTS (
                       SELECT FROM pg_depend d JOIN pg_class seq ON seq.oid=d.objid AND seq.relkind='S'
                       WHERE d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass
                         AND d.refobjid=c.oid AND d.deptype IN ('a','i')
                         AND NOT pg_has_role(seq.relowner, 'USAGE')),
                   EXISTS (SELECT FROM pg_inherits i WHERE i.inhparent=c.oid OR i.inhrelid=c.oid),
                   EXISTS (SELECT FROM pg_constraint f WHERE f.contype='f' AND f.confrelid=c.oid
                           AND NOT f.conrelid IN (SELECT oid FROM pg_class
                               WHERE relnamespace='public'::regnamespace AND relname=ANY(%s)))
            FROM pg_class c WHERE c.relnamespace='public'::regnamespace
               AND c.relkind IN ('r','p','f')
        """, [sorted(TARGETS)])
        seen = set()
        for name, kind, visible, permission, inherited, referenced in cursor:
            if name not in TARGETS | FRAMEWORK:
                if name.startswith(('native_', 'auth_', 'django_')):
                    raise ValueError('An unrecognized application table needs review before reset.')
                continue
            if (kind != 'r' or not visible or inherited or
                    (name in TARGETS and (not permission or referenced))):
                raise ValueError('Check reset permissions, schema and dependencies before erasing.')
            seen.add(name)
        if seen != TARGETS | FRAMEWORK:
            raise ValueError('Required application tables are missing. Inspect the database first.')


def inventory():
    """Capture exact preview counts in a single PostgreSQL statement."""
    validate_schema()
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT (SELECT count(*) FROM auth_user),
                   (SELECT count(*) FROM native_job),
                   (SELECT count(*) FROM native_job WHERE state='queued'),
                   (SELECT count(*) FROM native_fileoperation WHERE state IN ('pending','conflict')),
                   (SELECT count(*) FROM native_track),
                   (SELECT count(*) FROM native_publication),
                   (SELECT count(*) FROM native_review),
                   count(*) FILTER (WHERE present),
                   count(*) FILTER (WHERE present AND role='hold'),
                   count(*) FILTER (WHERE present AND NOT managed AND role IN ('pre-share','share','jellyfin')),
                   count(*) FILTER (WHERE present AND track_id IS NULL AND role IN ('pre-share','share','jellyfin'))
            FROM native_location
        """)
        names = ('Users', 'Jobs', 'Queued jobs', 'Outstanding file operations', 'Tracks',
                 'Publication records', 'Review records', 'Present file locations',
                 'Review hold locations', 'Unmanaged output locations', 'Unplaced output locations')
        counts = dict(zip(names, cursor.fetchone(), strict=True))
    return {'counts': counts, 'size': database_storage.live_bytes()}


def validate_settings():
    """Bind the complete saved configuration to the review, including encrypted credentials."""
    policies = {metadata_policy.SETTING_PREFIX + key for key in metadata_policy.OUTPUTS}
    overrides = dict(Setting.objects.values_list('name', 'value'))
    profiles = {profile.name: profile for profile in Profile.objects.all()}
    try:
        configuration.resolve(overrides)
        for key in policies & overrides.keys():
            metadata_policy.validate_policy(overrides[key])
        if any(not isinstance(profile.options, dict) for profile in profiles.values()):
            raise ValueError
    except (ValidationError, ValueError, TypeError):
        raise ValueError('Correct invalid settings or reset without keeping them.') from None
    return overrides, profiles


def _tables(names):
    return ', '.join('ONLY public.' + connection.ops.quote_name(name) for name in sorted(names))


@transaction.atomic(durable=True)
def reset(*, keep_users, keep_settings, actor, guard, completed):
    """Commit the offline reset and its receipt together, or preserve the entire old database."""
    if type(keep_users) is not bool or type(keep_settings) is not bool:
        raise ValueError('Invalid database reset selection.')
    targets = TARGETS - ACCOUNTS if keep_users else TARGETS
    if keep_settings:
        # Leave every saved row in place, including credential revisions,
        # timestamps, and settings unknown to this version of the application.
        targets = targets - {'native_setting', 'native_profile'}
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        # The supervisor has stopped the other processes. Never proceed
        # around a live writer, including one changing account privileges.
        cursor.execute(f'LOCK TABLE {_tables(TARGETS)} IN ACCESS EXCLUSIVE MODE')
        validate_schema()
        control = Control.objects.get(pk=1)
        if (not control.paused or control.setup_phase not in ('ready', 'hold') or control.review_sweeping
                or Job.objects.filter(state='running').exists()):
            raise ValueError('Processing must be paused and drained before reset.')
        users = get_user_model().objects
        if not users.filter(pk=actor, is_active=True, is_staff=True, is_superuser=True).exists():
            raise ValueError('An active superuser is required to complete the reset.')
        if guard(control) is False:
            raise ValueError('Reset authorization changed.')

        expected_users = users.count() if keep_users else 0
        saved, profiles = validate_settings() if keep_settings else ({}, {})
        # RESTRICT and ONLY keep every unlisted table out of scope. Identity
        # restarts, triggers, initialization and verification are transactional.
        cursor.execute(f'TRUNCATE TABLE {_tables(targets)} RESTART IDENTITY RESTRICT')
        cursor.execute('INSERT INTO public.native_review_inputs (singleton, revision) VALUES (true, 0)')
        phase = 'hold' if keep_users else 'owner'
        # A nonempty marker prevents first-issuance environment credentials
        # from becoming valid again when the supervisor issues a new code.
        Control.objects.create(pk=1, paused=True, setup_phase=phase,
                               setup_access={} if keep_users else {'reset': True})
        Profile.objects.bulk_create([Profile(name=key) for key in conversion.PROFILES if key not in profiles])
        # Statement triggers on TRUNCATE and profile inserts emit disposable
        # statistics invalidations. Let the normal fresh-start baseline run.
        cursor.execute('TRUNCATE TABLE ONLY public.native_statisticsdirty, ONLY public.native_count_event '
                       'RESTART IDENTITY RESTRICT')

        cleared = targets - {'native_control', 'native_profile', 'native_setting', 'native_review_inputs'}
        cursor.execute('SELECT ' + ', '.join(f'EXISTS (SELECT FROM {_tables([name])})' for name in cleared))
        if (any(cursor.fetchone()) or users.count() != expected_users
                or not Control.objects.filter(pk=1, paused=True, setup_phase=phase).exists()
                or Profile.objects.count() != len(set(conversion.PROFILES) | profiles.keys()) or Setting.objects.count() != len(saved)):
            raise ValueError('The new database state could not be verified. No reset was committed.')
        return completed()
