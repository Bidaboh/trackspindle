"""Temporary read-only HTTP status while Django and database are unavailable.

No database access, credentials, SQL or file names are exposed. Only the
administrator who requested restoration receives the short-lived capability.
"""
import hashlib
import hmac
import html
import os
import threading
from contextlib import contextmanager
from http.cookies import SimpleCookie,CookieError
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer

@contextmanager
def serve(token_hash):
    progress={'phase':'Preparing restore','bytes':0,'total':None}
    lock=threading.Lock()
    def update(phase,bytes_sent=0,total=None):
        with lock:
            progress.update(phase=phase,bytes=bytes_sent,total=total)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_GET(self):
            valid=False
            try:
                cookie=SimpleCookie(self.headers.get('Cookie',''))
                token=cookie.get('mm_restore')
                if token and token_hash:
                    valid=hmac.compare_digest(hashlib.sha256(token.value.encode()).hexdigest(),token_hash)
            except (CookieError,ValueError):
                pass
            with lock:
                snapshot=dict(progress)
            phase=html.escape(snapshot['phase']) if valid else 'Database maintenance is in progress.'
            amount=''
            if valid:
                done,total=snapshot['bytes'],snapshot['total']
                if total:
                    amount=(f'<progress aria-label="Archive validation" value="{done}" max="{total}"></progress>'
                            f'<p>{done:,} of {total:,} bytes checked ({100*done/total:.1f}%).</p>')
                else:
                    amount='<progress aria-label="Maintenance in progress"></progress>'
                    if done:amount+=f'<p>{done:,} bytes processed in this phase.</p>'
                amount+='<p>After restart, sign in with the restored account and open Database to follow the permanent inventory.</p>'
            body=('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="color-scheme" content="light dark"><meta name="viewport" content="width=device-width,initial-scale=1">'
                  '<meta http-equiv="refresh" content="4"><title>TrackSpindle maintenance</title>'
                  '<main style="max-width:48rem;margin:3rem auto;padding:1rem;font:1rem system-ui">'
                  '<h1>TrackSpindle maintenance</h1><p>'+phase+'</p>'+amount+
                  '<p>Normal web access returns after maintenance. Processing remains paused after restoration.</p></main></html>').encode()
            self.send_response(503)
            self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            self.send_header('Retry-After','4')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('X-Frame-Options','DENY')
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            self.send_error(503,'Maintenance in progress')
    class Server(ThreadingHTTPServer):
        allow_reuse_address=True
        daemon_threads=True
    server=Server(('0.0.0.0',int(os.environ.get('HTTP_PORT','8095'))),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        yield update
    finally:
        server.shutdown();server.server_close();thread.join()
