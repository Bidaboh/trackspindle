import uuid
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from ... import edition_reconciliation, return_review


class Command(BaseCommand):
    help = 'Preview a single retained placement correction. Repeat with the preview token to queue it.'

    def add_arguments(self, parser):
        parser.add_argument('--source-release',type=uuid.UUID,required=True)
        parser.add_argument('--target-release',type=uuid.UUID,required=True)
        parser.add_argument('--actor',required=True,help='Active staff username authorizing this correction')
        parser.add_argument('--disc',type=int,required=True)
        parser.add_argument('--position',type=int,required=True)
        parser.add_argument('--apply',metavar='PREVIEW_TOKEN')

    def handle(self, **args):
        actor = get_user_model().objects.filter(username=args['actor'],is_active=True,is_staff=True).first()
        if not actor or not all(1<=args[k]<=2147483647 for k in ('disc','position')):
            raise CommandError('An active staff username and positive disc and position are required.')
        try:
            plan, correction = edition_reconciliation.preview(actor,str(args['source_release']),
                str(args['target_release']),args['disc'],args['position'])
            target = correction.destination
            self.stdout.write(f'{target.edition.album_artist_credit} / {target.edition.title} / '
                f'{target.disc}-{target.position} {target.title} (recording {target.recording_id})')
            self.stdout.write(f'{correction.source} to {correction.target}. '
                f'Detach {len(plan["locations"])} source associations and protect the audio. '
                f'Withdrawal profiles: {len(plan["albums"][0]["profiles"])}. '
                'A worker will check the new placement and retain eligible copies. Original files stay on disk.')
            if args['apply'] is None:
                self.stdout.write('To confirm, repeat this command with --apply '+correction.revision)
                return
            if args['apply']!=correction.revision:
                raise CommandError(return_review.STALE)
            result = return_review.confirm(track_id=plan['track'].pk,actor=actor,revision=plan['revision'],
                reason='Correct a split edition at the same recording and position.',correction=correction)
            self.stdout.write(f'Queued placement correction {result.job_id}. Check the job before counting this track.')
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
