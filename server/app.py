"""Single-process HTTPS application. SQLite transactions serialize game decisions.
No host shell or real network targets are exposed to the learning simulator.

This file is the entry point and the HTTP layer: TLS server, routing table, request parsing,
security headers, the event stream and static files. Each feature lives in its own module:
    core.py    database, rate limits, validation, passwords
    auth.py    register, login, sessions          twofa.py   email two-factor authentication
    users.py   profile, avatar, saves             social.py  search, friends, chat
    arena.py   multiplayer quiz                   stats.py   statistics and progression
    gdpr.py    data export and erasure
"""
import hashlib
import json
import os
import re
import socket
import sqlite3
import ssl
import sys
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

if not __package__:  # started as a script (python3 server/app.py): make the `server` package importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import arena, auth, core, gdpr, social, stats, twofa, users
from server.core import ROOT, ALLOWED_ORIGINS, ApiError, now, rate
from server.recovery import BackupService

BACKUPS = None
STARTED = time.monotonic()

# Requests that need no session. Each handler writes its own response (they set the cookie).
PUBLIC_ROUTES = {
    ('POST', '/api/register'): auth.register,
    ('POST', '/api/login'): auth.login,
    ('POST', '/api/login/2fa'): auth.login_2fa,
    ('POST', '/api/login/2fa/resend'): auth.login_2fa_resend,
}

# Signed-in requests: handler(req, c, user, data, *url_groups) returns the JSON body.
ROUTES = [
    ('GET', r'/api/me', users.me),
    ('PUT', r'/api/me', users.update_me),
    ('DELETE', r'/api/me', gdpr.erase),
    ('GET', r'/api/export', gdpr.export),
    ('POST', r'/api/logout', auth.logout),
    ('POST', r'/api/2fa/(.*)', twofa.settings),
    ('GET', r'/api/save', users.load_save),
    ('PUT', r'/api/save', users.store_save),
    ('PUT', r'/api/avatar', users.set_avatar),
    ('GET', r'/api/avatar/(\d+)', users.avatar),
    ('GET', r'/api/users', social.search),
    ('GET', r'/api/friends', social.friends),
    ('POST', r'/api/friends', social.add_friend),
    ('DELETE', r'/api/friends', social.remove_friend),
    ('GET', r'/api/messages', social.messages),
    ('POST', r'/api/messages', social.post_message),
    ('POST', r'/api/matchmaking', arena.matchmaking),
    ('GET', r'/api/rooms', arena.list_rooms),
    ('POST', r'/api/rooms', arena.create_room),
    ('GET', r'/api/rooms/(\d+)', arena.room),
    ('POST', r'/api/rooms/(\d+)/(join|start|answer|hint|ready|leave|rematch)', arena.room_action),
    ('GET', r'/api/stats', stats.stats),
]

SECURITY_HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'same-origin',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                               "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    'Strict-Transport-Security': 'max-age=31536000',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
}
CLEAR_COOKIE = f'{auth.COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0'

# Only these files are ever served: the URL is never joined to a filesystem path directly.
STATIC_PAGES = {'/': 'index.html', '/hub.html': 'hub.html', '/privacy.html': 'privacy.html', '/terms.html': 'terms.html',
                '/status.html': 'status.html', '/manifest.webmanifest': 'manifest.webmanifest', '/sw.js': 'sw.js'}
STATIC_FILES = {
    '/assets/icon-192.png', '/assets/icon-512.png', '/assets/icon-maskable-192.png', '/assets/icon-maskable-512.png',
    '/assets/apple-touch-icon.png', '/assets/signal-lost/opening-cover.png', '/assets/characters/main_characters_walkcycles.png',
    '/assets/characters/npc_8_roles_walkcycles.png', '/assets/terrain/asphalt_paving_additional_tiles.png',
    '/assets/terrain/asphalt_cobblestone_full_tileset.png', '/assets/terrain/stone-atlas.png', '/assets/terrain/stone-platform.png',
    '/assets/terrain/road-atlas.png', '/assets/objects/midnight-ramen.png', '/assets/signal-lost/tape-room.png',
    '/assets/signal-lost/portraits.png',
}
STATIC_PATTERNS = [
    r'/src/[a-zA-Z0-9_.-]+\.(js|mjs|css)',
    r'/assets/nulls/(bg-room-svg|char-(?:01-desert|02-ocean|03-ice|04-lava|05-cyber|06-gas|07-crystal|08-jungle|09-void|10-hive))\.svg',
    r'/assets/city/(terrain|buildings|long_buildings|vehicles_game|characters_game|parks)\.png',
]
MIME_TYPES = {'.svg': 'image/svg+xml', '.png': 'image/png', '.css': 'text/css', '.webmanifest': 'application/manifest+json',
              '.js': 'text/javascript', '.mjs': 'text/javascript', '.html': 'text/html'}


def init_db():
    core.DB.parent.mkdir(parents=True, exist_ok=True)
    with core.db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript((ROOT / 'server/schema.sql').read_text())
        # Additive migration preserves existing accounts, rooms and results.
        _add_column(c, 'players', 'ready', 'INTEGER NOT NULL DEFAULT 0')
        _add_column(c, 'rooms', 'rematch_of', 'INTEGER REFERENCES rooms(id)')
        _add_column(c, 'users', 'twofa', 'INTEGER NOT NULL DEFAULT 0')
        twofa.purge(c)
        twofa.key()  # fail at startup, not on the first login
        c.execute('CREATE UNIQUE INDEX IF NOT EXISTS one_rematch ON rooms(rematch_of) WHERE rematch_of IS NOT NULL')


def _add_column(c, table, column, definition):
    if column not in {r[1] for r in c.execute(f'PRAGMA table_info({table})')}:
        c.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')


def _reject_constant(value):
    raise ValueError('Non-finite JSON')  # NaN and Infinity are not JSON


def find_route(method, path):
    for route_method, pattern, handler in ROUTES:
        match = re.fullmatch(pattern, path)
        if match and route_method == method:
            return handler, match.groups()
    raise ApiError(404, 'Method or resource not found.')


class Handler(BaseHTTPRequestHandler):
    server_version = 'NullCity'

    def log_message(self, *args):
        pass  # Never log passwords, cookies, bodies, or query data.

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    # --- request and response -------------------------------------------------------------------

    @property
    def query(self):
        return parse_qs(urlsplit(self.path).query)

    def respond(self, status, data, headers=None, mime='application/json; charset=utf-8'):
        payload = json.dumps(data, ensure_ascii=False).encode() if mime.startswith('application/json') else data
        self.send_response(status)
        for k, v in {'Content-Type': mime, 'Content-Length': str(len(payload)), **SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def body(self):
        """CSRF protection (same Origin + custom header) and a size-capped JSON object."""
        origin = (self.headers.get('Origin') or '').rstrip('/')
        host = self.headers.get('Host')
        host_no_port = host.split(':')[0] if host else ''
        origin_ok = origin in ALLOWED_ORIGINS or (bool(host) and (origin == f'https://{host}' or origin == f'https://{host_no_port}'))
        if not origin_ok or self.headers.get('X-NullCity') != '1':
            raise ApiError(403, 'Non-application query.')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ApiError(415, 'You need JSON.')
        try:
            size = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            raise ApiError(400, 'Loooooooooooong query length.')
        if not 0 < size <= 200000:
            raise ApiError(413, 'Hit the query limit size.')
        try:
            data = json.loads(self.rfile.read(size), parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise ApiError(400, 'Wrong JSON.')
        if not isinstance(data, dict):
            raise ApiError(400, 'Need a JSON object.')
        return data

    def user(self, c):
        """The signed-in user from the session cookie, or 401."""
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie', ''))
        except Exception:
            raise ApiError(401, 'Enter the account.')
        token = cookie.get(auth.COOKIE)
        token = hashlib.sha256(token.value.encode()).hexdigest() if token else ''
        u = c.execute('SELECT u.* FROM users u JOIN sessions s ON u.id=s.user_id WHERE s.token=? AND s.expires>?', (token, now())).fetchone()
        if not u:
            raise ApiError(401, 'Enter the account.')
        c.execute('UPDATE users SET seen=? WHERE id=?', (now(), u['id']))
        self.session_token = token
        return u

    # --- dispatch -------------------------------------------------------------------------------

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def do_PUT(self):
        self.dispatch('PUT')

    def do_DELETE(self):
        self.dispatch('DELETE')

    def dispatch(self, method):
        self.after_commit = []    # run only once the transaction is committed (confirmation mails)
        self.clear_cookie = False
        try:
            path = urlsplit(self.path).path
            if not path.startswith('/api/'):
                if method != 'GET':
                    raise ApiError(405, 'This method is not supported.')
                return self.static(path)
            rate(('all', self.client_address[0]), 300, 60)
            data = self.body() if method != 'GET' else {}
            if path == '/api/status' and method == 'GET':
                return self.status()
            if path == '/api/health' and method == 'GET':
                with core.db() as c:
                    c.execute('SELECT 1')
                return self.respond(200, {'status': 'ok'})
            with core.db() as c:
                if (method, path) in PUBLIC_ROUTES:
                    return PUBLIC_ROUTES[method, path](self, c, data)
                u = self.user(c)
                if path == '/api/events' and method == 'GET':
                    c.commit()
                    return self.events(u['id'])
                handler, groups = find_route(method, path)
                result = handler(self, c, u, data, *groups)
            for task in self.after_commit:
                task()
            if method != 'GET':
                core.changed()
            self.respond(200, result, {'Set-Cookie': CLEAR_COOKIE} if self.clear_cookie else None)
        except ApiError as e:
            self.respond(e.status, {'error': e.message, **e.extra})
        except sqlite3.IntegrityError:
            self.respond(409, {'error': 'The operation conflicts with the existing data.'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLEOFError, ssl.SSLZeroReturnError):
            pass
        except Exception as e:
            print('Request failed:', type(e).__name__, flush=True)
            self.respond(500, {'error': 'Server error. Try again later'})

    # --- special responses ----------------------------------------------------------------------

    def status(self):
        database_ok = True
        try:
            with core.db() as c:
                database_ok = c.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
        except sqlite3.Error:
            database_ok = False
        backup = BACKUPS.status() if BACKUPS else {'status': 'disabled'}
        ready = database_ok and backup['status'] == 'ok'
        self.respond(200 if ready else 503, {'status': 'ok' if ready else 'degraded', 'database': 'ok' if database_ok else 'failed',
                                             'backups': backup, 'uptimeSeconds': int(time.monotonic() - STARTED)})

    def events(self, uid):
        """Server-Sent Events: sends the revision number whenever data changes; clients then refetch."""
        rate(('events', uid), 6, 60)  # one event stream per user limits idle worker consumption
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        seen = -1
        end = time.monotonic() + 25
        while time.monotonic() < end:
            seen = core.wait_for_change(seen, timeout=5)
            with core.db() as c:
                if not c.execute('SELECT 1 FROM sessions WHERE token=? AND expires>?', (self.session_token, now())).fetchone():
                    return
                c.execute('UPDATE users SET seen=? WHERE id=?', (now(), uid))
            self.wfile.write(f'data: {seen}\n\n'.encode())
            self.wfile.flush()

    def static(self, path):
        if path in STATIC_FILES or any(re.fullmatch(p, path) for p in STATIC_PATTERNS):
            name = path[1:]
        else:
            name = STATIC_PAGES.get(path)
        if not name or not (ROOT / name).is_file():
            raise ApiError(404, 'Page not found.')
        mime = MIME_TYPES.get(Path(name).suffix, 'text/html')
        if not mime.startswith('image/'):
            mime += '; charset=utf-8'
        extra = {'headers': {'Service-Worker-Allowed': '/', 'Cache-Control': 'no-cache'}} if name == 'sw.js' else {}
        self.respond(200, (ROOT / name).read_bytes(), mime=mime, **extra)


def lan_address():
    """The machine's LAN IP, found without sending anything (UDP connect only picks a route)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('10.255.255.255', 1))
            ip = s.getsockname()[0]
        return ip if ip and not ip.startswith('127.') else None
    except Exception:
        return None


if __name__ == '__main__':
    init_db()
    cert = os.environ.get('TLS_CERT', str(ROOT / 'data/tls/cert.pem'))
    key = os.environ.get('TLS_KEY', str(ROOT / 'data/tls/key.pem'))
    bind_host = os.environ.get('BIND', '0.0.0.0')
    port = int(os.environ.get('PORT', '8443'))
    server = ThreadingHTTPServer((bind_host, port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    BACKUPS = BackupService(core.DB, core.DB.parent / 'automatic-backups',
                            os.environ.get('BACKUP_INTERVAL_SECONDS', '21600'), os.environ.get('BACKUP_RETAIN', '7'))
    BACKUPS.start()
    print(f'NULL CITY HTTPS ready on {bind_host}:{port}', flush=True)
    print(f'  Local access:  https://localhost:{port}/', flush=True)
    lan_ip = lan_address()
    if lan_ip:
        print(f'  LAN access:    https://{lan_ip}:{port}/', flush=True)
    try:
        server.serve_forever()
    finally:
        BACKUPS.stop()
        server.server_close()
