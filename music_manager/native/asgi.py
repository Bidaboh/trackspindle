"""Single-port ASGI entry. Keep Django's synchronous streaming HTTP pipeline."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import logging
import sys
import threading
from time import monotonic

from django.db import connections

from ..wsgi import application as django_http
from .realtime import Hub
from . import cover_metrics

log = logging.getLogger('gunicorn.error')


class Admission:
    """Bound the waiting room as well as the synchronous request workers."""

    def __init__(self, workers, waiting, name):
        self.name = name
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self.slots = asyncio.Semaphore(workers)
        self.limit = threading.BoundedSemaphore(workers + waiting)

    async def dispatch(self, scope, receive, send):
        if self.name=='cover':
            cover_metrics.count('requested')
        if not self.limit.acquire(blocking=False):
            if self.name=='cover':
                cover_metrics.count('busy_full')
            return await busy(send, self.name)
        try:
            await asyncio.wait_for(self.slots.acquire(), timeout=1.5)
        except TimeoutError:
            if self.name=='cover':
                cover_metrics.count('busy_timeout')
            self.limit.release()
            return await busy(send, self.name)
        except BaseException:
            self.limit.release()
            raise

        def finished(future):
            self.slots.release()
            self.limit.release()
            if future is not None and not future.cancelled():
                future.exception()  # Observe a late failure after client cancellation.

        loop = asyncio.get_running_loop()
        cancelled = threading.Event()
        try:
            work = loop.run_in_executor(self.executor, serve_http, scope, receive, send, loop, cancelled)
        except BaseException:
            finished(None)
            raise
        # The slot belongs to the worker until response.close() and connection
        # cleanup finish, even if the ASGI request is cancelled before it starts.
        work.add_done_callback(finished)
        try:
            await asyncio.shield(work)
        finally:
            cancelled.set()


async def busy(send, lane):
    log.warning('http_response status=503 admission_busy lane=%s', lane)
    await send({'type':'http.response.start', 'status':503,
                'headers':[(b'content-type', b'text/plain; charset=utf-8'),
                           (b'cache-control', b'no-store'), (b'retry-after', b'3')]})
    await send({'type':'http.response.body',
                'body':b'Server busy. This request was not started. Try again shortly.'})


def long_request(scope):
    path = scope['path']
    if ('/audio/' in path or '/inspect/' in path or path.endswith(('/download/', '/cover/',
            '/artwork-upload/', '/database/import/', '/database/import-local/',
            '/statistics/identification/simulation/'))):
        return True
    for name, value in scope['headers']:
        if name.lower() == b'content-type' and value.lower().startswith(b'multipart/'):
            return True
        if name.lower() == b'content-length':
            try:
                if int(value) > 1048576:
                    return True
            except ValueError:
                return True
    return False


# Readiness runs through the same bounded Django path as interactive controls.
interactive = Admission(4, 32, 'http')
transfers = Admission(2, 4, 'transfer')
# A gallery must neither displace streaming transfers nor wait behind them.
covers = Admission(2, 8, 'cover')
hub = Hub()


class Input(io.RawIOBase):
    """Pull only when WSGI reads. In particular, never pre-spool a backup
    before authentication, storage admission and the private upload handler.
    """
    def __init__(self, exchange, receive):
        self.receive = receive
        self.exchange = exchange
        self.tail = memoryview(b'')
        self.more = True

    def readable(self):
        return True

    def readinto(self, target):
        while not self.tail and self.more:
            event = self.exchange(self.receive())
            if event['type'] != 'http.request':
                raise ConnectionAbortedError()
            self.tail = memoryview(event.get('body', b''))
            self.more = event.get('more_body', False)
        n = min(len(target), len(self.tail))
        target[:n] = self.tail[:n]
        self.tail = self.tail[n:]
        return n


def environ(scope, body):
    host, port = scope.get('server') or ('localhost', 80)
    remote, remote_port = scope.get('client') or ('', 0)
    env = {
        'REQUEST_METHOD': scope['method'], 'SCRIPT_NAME': '',
        'PATH_INFO': scope['path'].encode('utf-8').decode('latin1'),
        'QUERY_STRING': scope.get('query_string', b'').decode('latin1'),
        'SERVER_PROTOCOL': 'HTTP/' + scope.get('http_version', '1.1'),
        'SERVER_NAME': host, 'SERVER_PORT': str(port),
        'REMOTE_ADDR': remote, 'REMOTE_PORT': str(remote_port),
        'wsgi.version': (1, 0), 'wsgi.url_scheme': scope['scheme'],
        'wsgi.input': body, 'wsgi.errors': sys.stderr,
        'wsgi.multithread': True, 'wsgi.multiprocess': False, 'wsgi.run_once': False,
    }
    for raw, value in scope['headers']:
        if b'_' in raw:
            continue
        key = raw.decode('latin1').upper().replace('-', '_')
        if key not in ('CONTENT_TYPE', 'CONTENT_LENGTH'):
            key = 'HTTP_' + key
        sep = '; ' if key == 'HTTP_COOKIE' else ','
        env[key] = (env[key] + sep if key in env else '') + value.decode('latin1')
    return env


def serve_http(scope, receive, send, loop, cancelled):
    def exchange(awaitable):
        if cancelled.is_set():
            awaitable.close()
            raise ConnectionAbortedError()
        future = asyncio.run_coroutine_threadsafe(awaitable, loop)
        deadline = monotonic() + 90
        while not cancelled.is_set() and monotonic() < deadline:
            try:
                return future.result(timeout=0.5)
            except TimeoutError:
                if future.done():
                    return future.result()
        future.cancel()
        raise ConnectionAbortedError()

    status = 500
    started = False
    start = monotonic()

    pending = None

    def begin(line, headers, exc_info=None):
        # Django calls start_response before handing us its closeable iterable.
        # Capture only. Even header encoding must wait until we own the response.
        nonlocal pending
        pending = line, headers

    def send_headers():
        nonlocal status, started
        line, headers = pending
        status = int(line.split()[0])
        encoded = [(key.lower().encode('ascii'), value.encode('latin1')) for key, value in headers]
        started = True
        exchange(send({'type':'http.response.start', 'status':status, 'headers':encoded}))

    raw = Input(exchange, receive)
    try:
        with io.BufferedReader(raw, buffer_size=65536) as body:
            response = django_http(environ(scope, body), begin)
            try:
                if getattr(response, "streaming", False):
                    connections.close_all()
                send_headers()
                for chunk in response:
                    if chunk:
                        exchange(send({'type':'http.response.body', 'body':chunk, 'more_body':True}))
                exchange(send({'type':'http.response.body', 'body':b''}))
            finally:
                response.close()
    except ConnectionError:
        return
    except Exception as exc:
        log.error('HTTP stream interrupted type=%s', type(exc).__name__)
        if not started:
            begin('500 Server Error', [('Content-Type', 'text/plain')])
            send_headers()
            exchange(send({'type':'http.response.body','body':b'Server error'}))
        else:
            raise RuntimeError('Incomplete HTTP stream') from None
    finally:
        connections.close_all()
        quiet = scope['method'] in ('GET','HEAD') and (
            scope['path'] in ('/workers/counts/', '/workers/chrome/', '/healthz/') or
            (b'x-trackloom-live', b'1') in scope['headers'])
        if status>=400 and scope['path'].endswith('/cover/'):
            cover_metrics.count('http_error')
        if status >= 400 or not quiet:
            log.info('http_response status=%d duration_us=%d', status, int((monotonic()-start)*1000000))


async def application(scope, receive, send):
    if scope['type'] == 'lifespan':
        await hub.lifespan(receive, send)
    elif scope['type'] == 'websocket':
        await hub.connect(scope, receive, send)
    elif scope['type'] == 'http':
        path = scope['path']
        if (scope['method'] in ('GET','HEAD') and path.startswith('/albums/')
                and path.endswith('/cover/') and path.count('/')==4):
            lane = covers
        else:
            lane = transfers if long_request(scope) else interactive
        await lane.dispatch(scope, receive, send)
