import uuid

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from ... import automatic_edition, configuration, identity, retention
from ...identification_evidence import digest
from ...models import Control, Edition


class Command(BaseCommand):
    help = 'Preview Best Match consolidation of a split album. Repeat with --apply TOKEN to queue one safe correction.'

    def add_arguments(self, parser):
        parser.add_argument('--release', required=True, type=uuid.UUID, help='Any MusicBrainz edition of the album')
        parser.add_argument('--actor', required=True, help='Active staff username')
        parser.add_argument('--apply', metavar='TOKEN')

    def handle(self, **args):
        actor = get_user_model().objects.filter(username=args['actor'],is_active=True,is_staff=True).first()
        config = configuration.effective()
        if not actor or not automatic_edition.allowed(config,Control.objects.get(pk=1)):
            raise CommandError('Requires active staff, Best Match, media writes and unpaused, reconciled processing.')
        mapping = identity.unique_mapping(provider='musicbrainz',kind='edition',external_id=str(args['release']))
        album = mapping and Edition.objects.filter(pk=mapping.entity_id).values_list('album_id',flat=True).first()
        if not album:
            raise CommandError('Choose a known MusicBrainz edition with a unique catalog mapping.')
        with retention.reconciliation_barrier(shared=True):
            plan, correction, reason = automatic_edition.proposal(album,config)
            if not correction:
                raise CommandError('No safe automatic correction. ' + (reason or 'No retained split.'))
            item = correction.automatic
            token = digest([str(actor.pk),correction.revision,item])
            self.stdout.write(f"{plan['track'].title} · disc {item['disc']} track {item['position']} · "
                              f"{item['source']} ({item['source_count']} retained) to "
                              f"{item['target']} ({item['target_count']} retained). "
                              f"Protect audio and detach {len(plan['locations'])} associations. "
                              f"Withdrawal profiles: {len(plan['albums'][0]['profiles'])}.")
            if args['apply'] is None:
                self.stdout.write('To queue this correction repeat with --apply '+token)
                return
            if args['apply']!=token:
                raise CommandError('The correction changed. Preview again.')
            try:
                review = automatic_edition.queue(plan,correction,staff=actor)
            except automatic_edition.er.Error as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(f'Queued Best Match re-evaluation {review.job_id}. Check the resulting placement.')
