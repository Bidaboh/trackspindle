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

log = logging.getLogger('gunicorn.error')
http_threads = ThreadPoolExecutor(max_workers=4, thread_name_prefix='http')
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
        try:
            return future.result(timeout=90)
        except TimeoutError:
            future.cancel()
            raise ConnectionAbortedError() from None

    status = 500
    started = False
    start = monotonic()

    def begin(line, headers, exc_info=None):
        nonlocal status, started
        status = int(line.split()[0])
        encoded = [(key.lower().encode('ascii'), value.encode('latin1')) for key, value in headers]
        exchange(send({'type':'http.response.start', 'status':status, 'headers':encoded}))
        started = True

    raw = Input(exchange, receive)
    try:
        with io.BufferedReader(raw, buffer_size=65536) as body:
            response = django_http(environ(scope, body), begin)
            try:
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
            exchange(send({'type':'http.response.body','body':b'Server error'}))
        else:
            raise RuntimeError('Incomplete HTTP stream') from None
    finally:
        connections.close_all()
        quiet = scope['method'] in ('GET','HEAD') and (
            scope['path'] in ('/workers/counts/', '/workers/chrome/', '/healthz/') or
            (b'x-trackloom-live', b'1') in scope['headers'])
        if status >= 400 or not quiet:
            log.info('http_response status=%d duration_us=%d', status, int((monotonic()-start)*1000000))


async def application(scope, receive, send):
    if scope['type'] == 'lifespan':
        await hub.lifespan(receive, send)
    elif scope['type'] == 'websocket':
        await hub.connect(scope, receive, send)
    elif scope['type'] == 'http':
        loop = asyncio.get_running_loop()
        cancelled = threading.Event()
        try:
            await loop.run_in_executor(http_threads, serve_http, scope, receive, send, loop, cancelled)
        finally:
            cancelled.set()
