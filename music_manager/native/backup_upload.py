"""Authenticate and admit backup uploads before Django writes multipart files."""
import tempfile
from time import monotonic

from django.contrib.auth.views import redirect_to_login
from django.core.files.uploadedfile import UploadedFile
from django.core.files.uploadhandler import FileUploadHandler
from django.http import HttpResponse, HttpResponseForbidden
from django.middleware.csrf import CsrfViewMiddleware
from django.db import transaction

from . import archive_io, backups, space, storage_budget
from .models import Control


class BackupUpload(FileUploadHandler):
    """One private, anonymous disk spool per file; no default Django temp copy."""

    chunk_size = 64 * 1024

    def __init__(self, request):
        super().__init__(request)
        self.event = None
        self.config = None
        self.reservation = None
        self.streams = []
        self.fields = set()
        self.received = 0
        self.size = 0
        self.check_at = 0
        self.next_report = 0
        self.success = False
        self.error = 'Browser upload did not complete'
        self.interrupted = False

    def handle_raw_input(self, input_data, META, content_length, boundary, encoding=None):
        if content_length is None or content_length <= 0:
            raise ValueError('Browser import needs a known request length. Use the private server inbox if unavailable.')
        self.event, self.config = backups.begin_browser_import(self.request.user.pk)
        storage_budget.release_connection()
        self.size = content_length
        self.event.details={**self.event.details,'upload_body_bytes':content_length,
                            'upload_received_bytes':0}
        folder = backups.root(self.config)
        self.reservation = storage_budget.BrowserReservation(self.event.pk, folder, self.config, content_length)
        self.event.save(update_fields=['details','updated_at'])
        storage_budget.release_connection()
        self.next_report = monotonic() + 3

    def new_file(self, field_name, file_name, content_type, content_length, charset=None, content_type_extra=None):
        if self.reservation is None:
            raise ValueError('Browser upload was not admitted')
        if field_name not in ('archive','manifest') or field_name in self.fields:
            raise ValueError('Choose exactly one archive and one signed manifest')
        self.fields.add(field_name)
        super().new_file(field_name,file_name,content_type,content_length,charset,content_type_extra)
        # TemporaryFile uses an unnamed or immediately unlinked file on Linux.
        # No client filename is used to construct a path, and a killed child
        # cannot leave a named multipart spool for a later request to mistake.
        self.file = tempfile.TemporaryFile(mode='w+b',dir=self.reservation.folder,buffering=0)
        self.streams.append(self.file)

    def receive_data_chunk(self, raw_data, start):
        size = len(raw_data)
        if self.file.tell() != start:
            raise ValueError('Unexpected browser upload offset')
        if self.field_name == 'manifest' and start + size > 65536:
            raise ValueError('Backup manifest is too large')
        if self.received + size > self.size:
            raise ValueError('Browser upload exceeds admitted request size')
        if self.received >= self.check_at:
            self.reservation.check()
            self.check_at = self.received + 8 * archive_io.BLOCK
        if self.file.write(raw_data) != size:
            raise OSError('Incomplete write to browser backup spool')
        self.reservation.wrote(size)
        self.received += size
        if monotonic() >= self.next_report:
            self.report()
        # No other handler writes this content.
        return None

    def report(self):
        self.event.details={**self.event.details,'upload_received_bytes':self.received}
        self.event.save(update_fields=['details','updated_at'])
        storage_budget.release_connection()
        self.next_report = monotonic() + 3

    def file_complete(self, file_size):
        if self.file.tell() != file_size:
            raise ValueError('Incomplete browser upload file')
        self.file.seek(0)
        return UploadedFile(file=self.file,name=self.file_name,content_type=self.content_type,
            size=file_size,charset=self.charset,content_type_extra=self.content_type_extra)

    def upload_interrupted(self):
        self.interrupted = True

    def import_files(self, files):
        if self.reservation is None or self.interrupted or self.fields != {'archive','manifest'}:
            raise ValueError('Incomplete browser upload')
        if set(files) != {'archive','manifest'} or any(len(files.getlist(name))!=1 for name in self.fields):
            raise ValueError('Choose exactly one archive and one signed manifest')
        self.event.details={**self.event.details,'phase':'Checking uploaded manifest'}
        self.report()
        backups.import_archive(files['archive'],files['manifest'],self.event,self.config,self.reservation)
        self.success = True

    def finish(self):
        # Finish the event only after closing every spool, including a partial
        # file not returned in request.FILES. On process death descriptors close
        # and the supervisor recovers the still-running gate.
        for stream in self.streams:
            try:
                stream.close()
            except OSError:
                self.success = False
                self.error = 'Unable to close a browser upload spool; inspect the imported archive before retrying.'
        if any(not stream.closed for stream in self.streams):
            # Fail closed: a live descriptor still owns disk capacity. Keep
            # admission blocked rather than promise that cleanup succeeded.
            raise RuntimeError('Browser spool could not be closed; restart the application before retrying')
        if self.event is not None:
            with transaction.atomic():
                Control.objects.select_for_update().get(pk=1)
                storage_budget.release_upload(self.event.pk)
                self.event.state = 'succeeded' if self.success else 'failed'
                self.event.details={**self.event.details,'upload_received_bytes':self.received}
                if not self.success:
                    self.event.details={**self.event.details,'error':self.error}
                self.event.save(update_fields=['state','details','updated_at'])
            storage_budget.release_connection()


class BackupUploadCsrfMiddleware(CsrfViewMiddleware):
    """Scope the upload handler to the backup POST and retain normal CSRF checks.

    CsrfViewMiddleware reads request.POST before the view. Install the handler
    first, but let the original origin/referer/token checks run unmodified.
    Staff authentication occurs before any multipart read. A rejected CSRF
    token may have spooled data but cannot enter the import view.
    """

    def process_view(self, request, callback, callback_args, callback_kwargs):
        from .maintenance_views import import_backup, maintenance_error
        from .artwork_review import upload_cover
        if callback is upload_cover and request.method=='POST':
            # Authenticate and bound the request before CSRF triggers
            # multipart parsing. Django's temporary upload handlers are
            # sufficient for this small, single-image body; the view also
            # verifies the actual file length and decoded raster.
            from .artwork import MAX_IMAGE
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if not request.user.is_staff:return HttpResponseForbidden()
            if request.content_type!='multipart/form-data':
                return HttpResponse('Choose an image using the album artwork upload form',status=400)
            try:length=int(request.META.get('CONTENT_LENGTH',''))
            except (ValueError,TypeError):length=0
            if length<=0:
                return HttpResponse('The image upload requires a known request length',status=400)
            if length>MAX_IMAGE+65536:
                return HttpResponse('Image upload exceeds 25 MiB plus form data',status=413)
            return super().process_view(request,callback,callback_args,callback_kwargs)
        if callback is not import_backup or request.method != 'POST':
            return super().process_view(request,callback,callback_args,callback_kwargs)
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_staff:
            return HttpResponseForbidden()
        if request.content_type != 'multipart/form-data':
            return HttpResponse('Choose the archive and signed manifest using the import form',status=400)
        handler = BackupUpload(request)
        request.backup_upload = handler
        request.upload_handlers = [handler]
        try:
            response = super().process_view(request,callback,callback_args,callback_kwargs)
            if response is not None:
                handler.error = 'Browser upload request rejected'
            return response
        except (OSError,ValueError,space.InsufficientSpace) as exc:
            handler.error = str(exc)[:1000]
            return maintenance_error(exc)

    def __call__(self, request):
        try:
            return super().__call__(request)
        finally:
            handler = getattr(request,'backup_upload',None)
            if handler is not None:
                handler.finish()
