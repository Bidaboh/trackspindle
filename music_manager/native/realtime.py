"""One LISTEN connection per web process. Sockets carry no commands or source data."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import json
import logging
import os
from time import monotonic
from urllib.parse import urlsplit
from datetime import timedelta

import psycopg
from django.conf import settings
from django.contrib import auth
from django.contrib.sessions.backends.db import SessionStore
from django.db import connections
from django.http import HttpRequest
from django.http.cookie import parse_cookie
from django.utils.crypto import constant_time_compare
from django.utils import timezone

from . import live_counts, operations, queue
from .models import Control, Statistics, Worker
from .processing_display import processing_status
from .templatetags.orientation import page_generation

log = logging.getLogger('gunicorn.error')
TOPICS = frozenset(('counts','jobs','workers','control','reviews','metadata','auth','retry',
                    'operations','library','worker_storage','permanent_inventory'))


def credentials(scope):
    if scope['path'] != '/workers/live/' or scope.get('query_string'):
        return None
    headers = {}
    for name, value in scope['headers']:
        key = name.lower()
        if key in (b'origin', b'host', b'cookie'):
            if key in headers:
                return None
            headers[key] = value.decode('latin1')
    request = HttpRequest()
    request.META['HTTP_HOST'] = headers.get(b'host', '')
    host = request.get_host().lower()
    origin = headers.get(b'origin', '').lower()
    # Require a browser origin on the exact public Host, including the port.
    # A TLS terminator may preserve HTTPS Origin while forwarding plain WS.
    allowed = {'https://' + host}
    if scope['scheme'] == 'ws' and not settings.SESSION_COOKIE_SECURE:
        allowed.add('http://' + host)
    if origin not in allowed or not urlsplit(origin).hostname:
        return None
    return parse_cookie(headers.get(b'cookie', '')).get(settings.SESSION_COOKIE_NAME)


def identity(key):
    # Read only: no session extension, rotation or write on a socket.
    try:
        session = SessionStore(session_key=key).load()
        backend = session.get(auth.BACKEND_SESSION_KEY)
        if backend not in settings.AUTHENTICATION_BACKENDS:
            return None
        user = auth.load_backend(backend).get_user(session.get(auth.SESSION_KEY))
        if not user or not user.is_active or not constant_time_compare(
                session.get(auth.HASH_SESSION_KEY, ''), user.get_session_auth_hash()):
            return None
        return user.pk, bool(user.is_staff), page_generation(user, key)
    finally:
        connections.close_all()


def worker_status():
    try:
        control = Control.objects.filter(pk=1).first()
        now = timezone.now()
        storage = Statistics.objects.filter(pk='worker_storage',
            refreshed_at__gte=now-timedelta(seconds=45)).first()
        target = storage.data.get('runtime', {}).get('target') if storage else None
        active = Worker.objects.filter(state='working',
            heartbeat__gte=now-timedelta(seconds=queue.LEASE_SECONDS)).count()
        return operations.worker_label(control, processing_status(control, target)['label'], active)
    finally:
        connections.close_all()


def snapshots():
    try:
        row = Statistics.objects.filter(pk=live_counts.KEY).first()
        return tuple(live_counts.project(row, staff) for staff in (False, True))
    finally:
        connections.close_all()


@dataclass(eq=False)
class Peer:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    topics: set = field(default_factory=set)
    counts: tuple | None = None
    status: str | None = None

    def push(self, topics, counts=None, status=None):
        # At most one pending snapshot and one finite set, even for slow readers.
        self.topics.update(topics)
        if counts is not None:
            self.counts = counts
        if status is not None:
            self.status = status
        self.event.set()


class Hub:
    def __init__(self):
        self.peers = set()
        self.online = False
        self.pending = set()
        self.wake = asyncio.Event()

    def signal(self, topic):
        self.pending.add(topic)
        self.wake.set()

    async def listen(self):
        delay = 1
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(os.environ['DATABASE_URL'],
                        autocommit=True, connect_timeout=8, application_name='trackspindle_live') as conn:
                    await conn.execute('LISTEN trackspindle_live')
                    self.online = True
                    self.signal('resync')
                    log.info('Live notifications connected')
                    delay = 1
                    while True:
                        async for notice in conn.notifies(timeout=15):
                            if notice.payload in TOPICS:
                                self.signal(notice.payload)
                        await conn.execute('SELECT 1')
            except Exception as exc:
                self.online = False
                for peer in self.peers:
                    peer.push({'offline'})
                log.warning('Live notifications unavailable type=%s retry_seconds=%d', type(exc).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    async def broadcast(self):
        check = 0
        previous = last_status = None
        status_check = 0
        while True:
            try:
                try:
                    await asyncio.wait_for(self.wake.wait(), 2)
                except TimeoutError:
                    pass
                await asyncio.sleep(0.05)
                topics, self.pending = self.pending, set()
                self.wake.clear()
                if not self.peers or not self.online:
                    continue
                counts = None
                if monotonic() >= check or topics.intersection(('counts','resync')):
                    pair = await asyncio.to_thread(snapshots)
                    check = monotonic() + 2
                    # Heartbeats change refreshed_at without changing the counts.
                    signature = tuple({k:v for k,v in item.items() if k != 'at'} for item in pair)
                    if signature != previous or topics.intersection(('resync', 'counts')):
                        counts = pair
                        previous = signature
                topics.discard('counts')
                status = None
                if monotonic() >= status_check or topics.intersection(('resync','control','workers','worker_storage')):
                    value = await asyncio.to_thread(worker_status)
                    status_check = monotonic() + 15
                    if value != last_status or 'resync' in topics:
                        status = last_status = value
                if counts or topics or status:
                    for peer in self.peers:
                        peer.push(topics, counts, status)
            except Exception as exc:
                log.warning('Live snapshot unavailable type=%s', type(exc).__name__)
                for peer in self.peers:
                    peer.push({'offline'})
                await asyncio.sleep(1)

    async def lifespan(self, receive, send):
        await receive()
        tasks = [asyncio.create_task(self.listen()), asyncio.create_task(self.broadcast())]
        await send({'type':'lifespan.startup.complete'})
        try:
            await receive()
        finally:
            self.online = False
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await send({'type':'lifespan.shutdown.complete'})

    async def stream(self, peer, send, key, principal):
        staff = principal[1]
        checked = heartbeat = monotonic()
        while True:
            try:
                await asyncio.wait_for(peer.event.wait(), max(0.01, 15 - (monotonic()-heartbeat)))
            except TimeoutError:
                pass
            topics, peer.topics = peer.topics, set()
            pair, peer.counts = peer.counts, None
            status, peer.status = peer.status, None
            peer.event.clear()
            if not self.online or 'offline' in topics:
                return 1013
            if topics.intersection(('auth','resync')) or monotonic()-checked >= 15:
                if await asyncio.to_thread(identity, key) != principal:
                    return 4401
                checked = monotonic()
            topics.discard('auth')
            if not staff:
                topics.difference_update(('metadata','retry'))
            if not topics and not pair and not status and monotonic()-heartbeat < 15:
                continue
            message = {'topics':sorted(topics)}
            if status:
                message['status'] = status
            if pair:
                message['counts'] = pair[staff]
            await asyncio.wait_for(send({'type':'websocket.send','text':json.dumps(message)}), 5)
            heartbeat = monotonic()

    async def connect(self, scope, receive, send):
        if (await receive())['type'] != 'websocket.connect':
            return
        try:
            key = credentials(scope)
            principal = await asyncio.to_thread(identity, key) if key else None
        except Exception:
            principal = None
        # Compare the page marker before accepting or queuing any snapshot.
        # Never add identifiers to notification topics, URLs or payloads.
        protocol = 'trackspindle.' + principal[2] if principal else ''
        offered = scope.get('subprotocols') or []
        if (not principal or not self.online or len(offered) != 1
                or not constant_time_compare(offered[0], protocol)):
            await send({'type':'websocket.close','code':1008})
            return
        await send({'type':'websocket.accept', 'subprotocol':protocol})
        peer = Peer()
        self.peers.add(peer)
        code = 1011
        tasks = []
        try:
            # Register first, then snapshot. Events arriving during the read
            # stay queued and take precedence over this initial baseline.
            initial = await asyncio.to_thread(snapshots)
            label = await asyncio.to_thread(worker_status)
            peer.push({'resync'}, peer.counts or initial, peer.status or label)
            writer = asyncio.create_task(self.stream(peer, send, key, principal))
            reader = asyncio.create_task(receive())
            tasks = [writer, reader]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if reader in done:
                if reader.result()['type'] == 'websocket.disconnect':
                    code = None
                else:
                    code = 1008
            else:
                code = writer.result()
        except Exception as exc:
            log.warning('Live connection interrupted type=%s', type(exc).__name__)
        finally:
            self.peers.discard(peer)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if code:
                with suppress(OSError, RuntimeError, TimeoutError):
                    await asyncio.wait_for(send({'type':'websocket.close','code':code}), 2)
