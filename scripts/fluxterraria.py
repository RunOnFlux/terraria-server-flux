#!/usr/bin/env python3
"""Terraria dedicated server supervisor for Flux: vanilla and TShock in one image.

PID 1 is this program, never the game. It installs the edition and version the environment asks
for, refuses to open a world that build cannot read, carries the join password from config.json,
saves on stop, follows new releases with a warning in chat, and (vanilla only) answers the part of
TShock's REST API the FluxCloud panel reads, so the panel works the same on both editions.

CLI:  flux-terraria run [game args]   the supervisor
      flux-terraria status            JSON
      flux-terraria command <text>    a console command, the answer on stdout
      flux-terraria restart           save and start again (applies config.json)
"""
import hmac
import io
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GAME_PORT = 7777
REST_PORT = 7878

# World file format (and network protocol) each Terraria release writes. Verified by handshake and
# by the header of a world each one created. A newer, unlisted release is assumed to read anything.
FORMATS = {'1.4.5.6': 319, '1.4.5.8': 326, '1.4.6.1': 329, '1.4.6.2': 329}

# Vanilla below 1.4.6 crashes on a bare TCP probe (ObjectDisposedException), which is what FluxOS
# port checks send. It cannot run here.
VANILLA_FLOOR = (1, 4, 6, 1)
TSHOCK_FLOOR = (6, 2, 0)

VANILLA_NAMES_URL = 'https://terraria.org/api/get/dedicated-servers-names'
VANILLA_URL = 'https://terraria.org/api/download/pc-dedicated-server/terraria-server-{}.zip'
TSHOCK_RELEASES_URL = 'https://api.github.com/repos/Pryaxis/TShock/releases?per_page=30'
TSHOCK_ASSET = re.compile(r'^TShock-(\d+\.\d+\.\d+)-for-Terraria-([\d.]+)-linux-x64-Release\.zip$')

SIZES = {'small': '1', 'medium': '2', 'large': '3', '1': '1', '2': '2', '3': '3'}
DIFFICULTIES = {'classic': '0', 'expert': '1', 'master': '2', 'journey': '3',
                '0': '0', '1': '1', '2': '2', '3': '3'}
EVILS = {'corruption': 'corrupt', 'corrupt': 'corrupt', 'crimson': 'crimson'}


# The lines `playing` prints. The panel's polls are kept out of the customer's console.
ROSTER_END = re.compile(r'^(?::\s*)*(No players connected|\d+ players? connected)')
ROSTER_LINE = re.compile(r'^(?::\s*)*(?!<)(.+) \([^()]*\)$')


class Blocked(Exception):
    """The server must not start; the message says why, in words a customer can act on."""


def data_dir():
    return Path(os.environ.get('FLUX_DATA_DIR', '/tshock'))


def plugins_dir():
    return Path(os.environ.get('FLUX_PLUGINS_DIR', '/plugins'))


def flux_dir():
    return data_dir() / 'flux'


def run_dir():
    return Path(os.environ.get('FLUX_RUN_DIR', '/run/flux'))


def log(message):
    line = f'[flux] {message}'
    print(line, flush=True)
    path = Path(os.environ.get('FLUX_LOG_DIR', '/var/log/flux')) / 'flux.log'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > 5_000_000:
            path.replace(path.with_suffix('.log.1'))
        with path.open('a', encoding='utf-8') as handle:
            handle.write(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {line}\n')
    except OSError:
        pass


def version_tuple(text):
    return tuple(int(p) for p in str(text).split('.'))


def vanilla_version(file_name):
    """terraria-server-1462.zip -> 1.4.6.2"""
    match = re.match(r'^terraria-server-(\d{4,})\.zip$', file_name or '')
    if not match:
        return None
    digits = match.group(1)
    return '.'.join([digits[0], digits[1], digits[2], digits[3:]])


# ── settings ────────────────────────────────────────────────────────────────

def parse_args(args):
    """The launch arguments a spec made for the TShock image carries."""
    out = {}
    keys = {'-world', '-worldname', '-autocreate', '-difficulty', '-worldevil', '-seed', '-maxplayers'}
    i = 0
    while i < len(args):
        if args[i] in keys and i + 1 < len(args):
            out[args[i][1:]] = args[i + 1]
            i += 2
        else:
            i += 1
    return out


def memory_limit_mb():
    for path in ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory/memory.limit_in_bytes'):
        try:
            value = int(Path(path).read_text().strip())
        except (OSError, ValueError):
            continue
        if value < 1 << 50:
            return value // (1024 * 1024)
    return None


def clean_line(value):
    return re.sub(r'[\r\n\x00]+', ' ', str(value or '')).strip()


def settings_from(env, args):
    """Environment wins over the arguments: it is what the panel edits."""
    cli = parse_args(args)
    edition = (env.get('TERRARIA_EDITION') or 'vanilla').strip().lower()
    if edition not in ('vanilla', 'tshock'):
        raise Blocked(f'TERRARIA_EDITION must be vanilla or tshock, not "{edition}".')
    version = (env.get('TERRARIA_VERSION') or 'latest').strip().lower().lstrip('v')

    world = (env.get('WORLD_FILENAME') or Path(cli.get('world', '')).name or 'FluxWorld.wld').strip()
    if '/' in world or '\\' in world or world.startswith('.') or not world.lower().endswith('.wld'):
        raise Blocked(f'WORLD_FILENAME must be a file name ending in .wld, not "{world}".')

    size = SIZES.get(str(env.get('WORLD_SIZE') or cli.get('autocreate') or '').strip().lower())
    if size is None:
        limit = memory_limit_mb()
        size = '1' if limit is not None and limit < 1500 else '2'

    try:
        players = int(env.get('MAX_PLAYERS') or cli.get('maxplayers') or 255)
    except ValueError:
        players = 255

    return {
        'edition': edition,
        'version': version,
        'world': world,
        'worldname': clean_line(env.get('WORLD_NAME') or cli.get('worldname') or world[:-4]),
        'size': size,
        'difficulty': DIFFICULTIES.get(str(env.get('WORLD_DIFFICULTY') or cli.get('difficulty') or '0').strip().lower(), '0'),
        'evil': EVILS.get(str(env.get('WORLD_EVIL') or cli.get('worldevil') or '').strip().lower()),
        'seed': clean_line(env.get('WORLD_SEED') or cli.get('seed')),
        'maxplayers': max(1, min(255, players)),
        'motd': clean_line(env.get('MOTD')),
        'update_minutes': max(10, int(env.get('UPDATE_CHECK_MINUTES') or 60)),
        'warn_seconds': max(0, int(env.get('UPDATE_WARN_SECONDS') or 300)),
    }


# ── config.json: TShock's file, and the one settings store on both editions ──

def config_path():
    return data_dir() / 'config.json'


def read_config():
    """None when there is no file. A file that cannot be read BLOCKS: it may hold a password."""
    path = config_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(data, dict) or not isinstance(data.get('Settings', {}), dict):
            raise ValueError('not an object')
    except (OSError, ValueError) as error:
        raise Blocked(f'config.json cannot be read ({error}). Fix or delete it, then restart: '
                      'the server will not start without knowing your password.') from error
    return data


def ensure_vanilla_config():
    """A config.json the panel can edit on a server that never ran TShock."""
    data = read_config()
    if data is not None:
        return data
    data = {'Settings': {
        'ServerPassword': '',
        'MaxSlots': 255,
        'RestApiEnabled': False,
        'RestApiPort': REST_PORT,
        'ApplicationRestTokens': {},
    }}
    config_path().write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return data


def setting(config, key, default=None):
    return ((config or {}).get('Settings') or {}).get(key, default)


def token_ok(token):
    try:
        tokens = setting(read_config(), 'ApplicationRestTokens') or {}
    except Blocked:
        return False
    if not token or not isinstance(tokens, dict):
        return False
    for known, info in tokens.items():
        if (isinstance(info, dict) and info.get('UserGroupName') == 'superadmin'
                and len(known) >= 8 and hmac.compare_digest(known.encode(), token.encode())):
            return True
    return False


# ── versions and installs ───────────────────────────────────────────────────

def http_get(url, timeout=30):
    request = urllib.request.Request(url, headers={'User-Agent': 'flux-terraria-server'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def latest_vanilla():
    names = json.loads(http_get(VANILLA_NAMES_URL))
    found = [v for v in (vanilla_version(n) for n in names) if v]
    return max(found, key=version_tuple) if found else None


def tshock_releases():
    """[{version, terraria, url}] newest first, stable releases only."""
    out = []
    for release in json.loads(http_get(TSHOCK_RELEASES_URL)):
        if release.get('draft') or release.get('prerelease'):
            continue
        for asset in release.get('assets', []):
            match = TSHOCK_ASSET.match(asset.get('name', ''))
            if match and version_tuple(match.group(1)) >= TSHOCK_FLOOR:
                out.append({'version': match.group(1), 'terraria': match.group(2),
                            'url': asset['browser_download_url']})
    return sorted(out, key=lambda r: version_tuple(r['version']), reverse=True)


def install_dir(edition, version):
    return flux_dir() / 'server' / f'{edition}-{version}'


def installed(edition):
    """[(version, meta)] newest first."""
    out = []
    for marker in (flux_dir() / 'server').glob(f'{edition}-*/.flux.json'):
        try:
            meta = json.loads(marker.read_text())
            out.append((meta['version'], meta))
        except (OSError, ValueError, KeyError):
            continue
    return sorted(out, key=lambda item: version_tuple(item[0]), reverse=True)


def resolve(settings):
    """The build to run: {edition, version, terraria, url}. Falls back on what is installed."""
    edition, wanted = settings['edition'], settings['version']
    have = dict(installed(edition))
    if wanted != 'latest':
        if not re.match(r'^\d+(\.\d+){2,3}$', wanted):
            raise Blocked(f'TERRARIA_VERSION must be "latest" or a version number, not "{wanted}".')
        if edition == 'vanilla' and version_tuple(wanted) < VANILLA_FLOOR:
            raise Blocked(f'Vanilla {wanted} cannot run on Flux (it crashes on port checks). '
                          'Use 1.4.6.1 or newer, or the TShock edition.')
        if edition == 'tshock' and version_tuple(wanted) < TSHOCK_FLOOR:
            raise Blocked(f'TShock {wanted} is not supported. Use 6.2.0 or newer.')
        if wanted in have:
            return have[wanted]
    try:
        if edition == 'vanilla':
            version = latest_vanilla() if wanted == 'latest' else wanted
            if not version:
                raise ValueError('terraria.org listed no server')
            if version in have:
                return have[version]
            return {'edition': edition, 'version': version, 'terraria': version,
                    'url': VANILLA_URL.format(version.replace('.', ''))}
        releases = tshock_releases()
        if wanted != 'latest':
            releases = [r for r in releases if r['version'] == wanted]
            if not releases:
                raise Blocked(f'There is no TShock {wanted} release.')
        if not releases:
            raise ValueError('GitHub listed no TShock release')
        release = releases[0]
        return have.get(release['version']) or {'edition': edition, **release}
    except Blocked:
        raise
    except Exception as error:  # network, rate limit, a changed page
        if wanted == 'latest' and have:
            log(f'version lookup failed ({error}); keeping the installed build')
            return installed(edition)[0][1]
        raise


def safe_target(root, name):
    target = (root / name).resolve()
    if root.resolve() != target and root.resolve() not in target.parents:
        raise ValueError(f'unsafe path in archive: {name}')
    return target


def unpack_vanilla(payload, destination):
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        members = [n for n in archive.namelist() if re.match(r'^\d+/Linux/.', n)]
        if not members:
            raise ValueError('no Linux server in the archive')
        for name in members:
            target = safe_target(destination, name.split('/', 2)[2])
            if name.endswith('/'):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(name))
    (destination / 'TerrariaServer.bin.x86_64').chmod(0o755)


def unpack_tshock(payload, destination):
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        inner = [n for n in archive.namelist() if n.endswith('.tar')]
        if not inner:
            raise ValueError('no tar in the TShock archive')
        tar_bytes = archive.read(inner[0])
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        for member in tar.getmembers():
            target = safe_target(destination, member.name)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as source, target.open('wb') as sink:
                    shutil.copyfileobj(source, sink)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)
    (destination / 'TShock.Server').chmod(0o755)


def install(build):
    destination = install_dir(build['edition'], build['version'])
    if (destination / '.flux.json').exists():
        return destination
    log(f'downloading {build["edition"]} {build["version"]}')
    payload = http_get(build['url'], timeout=300)
    partial = destination.with_name(destination.name + '.partial')
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    (unpack_vanilla if build['edition'] == 'vanilla' else unpack_tshock)(payload, partial)
    (partial / '.flux.json').write_text(json.dumps(build))
    shutil.rmtree(destination, ignore_errors=True)
    partial.rename(destination)
    return destination


def prune_installs(keep):
    """The running build and the newest other one of each edition stay."""
    for edition in ('vanilla', 'tshock'):
        others = [v for v, _ in installed(edition) if install_dir(edition, v) != keep]
        for version in others[1:]:
            shutil.rmtree(install_dir(edition, version), ignore_errors=True)


# ── the world ───────────────────────────────────────────────────────────────

def world_format(path):
    try:
        with open(path, 'rb') as handle:
            head = handle.read(4)
    except OSError:
        return None
    return struct.unpack('<i', head)[0] if len(head) == 4 else None


def max_format(terraria):
    """The newest world format a release can read; None when it is newer than everything known."""
    if terraria in FORMATS:
        return FORMATS[terraria]
    newer = [v for v in FORMATS if version_tuple(v) > version_tuple(terraria)]
    return FORMATS[min(newer, key=version_tuple)] - 1 if newer else None


def check_world(path, build):
    if not path.exists():
        return
    found, limit = world_format(path), max_format(build['terraria'])
    if found is None:
        raise Blocked(f'{path.name} is not a world file (too short). Restore a backup.')
    if limit is not None and found > limit:
        label = 'TShock ' + build['version'] if build['edition'] == 'tshock' else 'Terraria ' + build['version']
        raise Blocked(f'{path.name} was saved by a newer Terraria than {label} can open '
                      f'(Terraria {build["terraria"]}). Switch back to the vanilla edition with the latest '
                      'version, or restore a world backup from before the upgrade.')


def state_path():
    return flux_dir() / 'state.json'


def read_state():
    try:
        return json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}


def backup_before_change(world, build):
    """A world about to be opened by a different build is copied first: saving upgrades it."""
    key = f'{build["edition"]}-{build["version"]}'
    last = read_state().get('build')
    if last == key or not world.exists():
        return None
    folder = data_dir() / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f'flux-{time.strftime("%Y%m%d-%H%M%S")}-before-{key}-{world.name}'
    shutil.copy2(world, target)
    for old in sorted(folder.glob('flux-*-before-*.wld'))[:-10]:
        old.unlink(missing_ok=True)
    log(f'world backed up to backups/{target.name}')
    return target


def write_version_log(build):
    """Vanilla writes no log files; the panel reads the build from the newest one in logs/."""
    folder = data_dir() / 'logs'
    folder.mkdir(parents=True, exist_ok=True)
    name = f'{time.strftime("%Y-%m-%d_%H-%M-%S")}_flux.log'
    (folder / name).write_text(f'Terraria Server v{build["terraria"]}\n', encoding='utf-8')
    for old in sorted(folder.glob('*_flux.log'))[:-5]:
        old.unlink(missing_ok=True)


def hourly_backup(world, keep_hours=72):
    """A copy of the world per hour for three days. An unchanged world is not copied again."""
    try:
        info = world.stat()
    except OSError:
        return None
    folder = data_dir() / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    kept = sorted(folder.glob(f'flux-*-hourly-{world.name}'))
    now = time.time()
    # Not while the server may still be writing it.
    if now - info.st_mtime < 20:
        return None
    if kept:
        last = kept[-1].stat()
        if (int(last.st_mtime), last.st_size) == (int(info.st_mtime), info.st_size):
            return None
    if shutil.disk_usage(folder).free < max(5 * info.st_size, 200_000_000):
        log('not enough free disk for a world backup')
        return None
    target = folder / f'flux-{time.strftime("%Y%m%d-%H%M%S")}-hourly-{world.name}'
    partial = target.with_name(target.name + '.partial')
    shutil.copy2(world, partial)
    partial.replace(target)
    for old in sorted(folder.glob(f'flux-*-hourly-{world.name}'))[:-keep_hours]:
        old.unlink(missing_ok=True)
    return target


# ── launch ──────────────────────────────────────────────────────────────────

def vanilla_serverconfig(settings, config):
    world = data_dir() / settings['world']
    lines = [
        f'world={world}',
        f'worldpath={data_dir()}',
        f'worldname={settings["worldname"]}',
        f'autocreate={settings["size"]}',
        f'difficulty={settings["difficulty"]}',
        f'maxplayers={settings["maxplayers"]}',
        f'port={GAME_PORT}',
        f'password={clean_line(setting(config, "ServerPassword", ""))}',
        f'banlist={data_dir() / "banlist.txt"}',
        'upnp=0',
        'secure=1',
    ]
    if settings['seed']:
        lines.append(f'seed={settings["seed"]}')
    if settings['motd']:
        lines.append(f'motd={settings["motd"]}')
    return '\n'.join(lines) + '\n'


def tshock_command(settings, directory):
    data = data_dir()
    command = [
        str(directory / 'TShock.Server'),
        '-configpath', str(data), '-logpath', str(data / 'logs'), '-crashdir', str(data / 'crashes'),
        '-worldselectpath', str(data), '-additionalplugins', str(plugins_dir()),
        '-port', str(GAME_PORT),
        '-world', str(data / settings['world']), '-worldname', settings['worldname'],
        '-autocreate', settings['size'], '-difficulty', settings['difficulty'],
        '-maxplayers', str(settings['maxplayers']),
    ]
    if settings['evil']:
        command += ['-worldevil', settings['evil']]
    if settings['seed']:
        command += ['-seed', settings['seed']]
    return command


def clean_legacy_plugins():
    """The old ryshe image seeded TShock's own DLL into the plugin folder; two copies crash TShock."""
    for name in ('TShockAPI.dll', 'TShockAPI.pdb', 'TShockAPI.xml', 'TShockAPI.deps.json'):
        (plugins_dir() / name).unlink(missing_ok=True)


# ── vanilla console translation ─────────────────────────────────────────────

def split_words(text):
    return [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', text)]


def read_bans():
    """Vanilla's banlist.txt: a `//name` line, then the identifier(s) banned under it."""
    try:
        lines = (data_dir() / 'banlist.txt').read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return []
    entries, current = [], None
    for line in lines:
        if line.startswith('//'):
            current = {'name': line[2:], 'ids': []}
            entries.append(current)
        elif line.strip():
            if current is None:
                current = {'name': line, 'ids': []}
                entries.append(current)
            current['ids'].append(line)
    return entries


def write_bans(entries):
    text = ''.join(f'//{e["name"]}\n' + ''.join(f'{i}\n' for i in e['ids']) for e in entries)
    (data_dir() / 'banlist.txt').write_text(text, encoding='utf-8')


def translate(command):
    """TShock's command words (what the panel sends) to vanilla's. -> ('send'|'reply'|..., text)"""
    text = clean_line(command).lstrip('/.').strip()
    words = split_words(text)
    if not words:
        return 'reply', 'No command.'
    verb = words[0].lower()
    if verb == 'kick' and len(words) > 1:
        return 'send', f'kick {words[1]}'
    if verb == 'ban':
        action = words[1].lower() if len(words) > 1 else ''
        if action == 'list':
            return 'banlist', ''
        if action == 'del' and len(words) > 2:
            return 'unban', words[2]
        if action == 'add' and len(words) > 2:
            return 'send', f'ban {words[2]}'
        if len(words) > 1 and action not in ('add', 'del'):
            return 'send', f'ban {text[4:].strip()}'
        return 'reply', 'Usage: ban <name>, ban list, ban del <number>.'
    if verb in ('broadcast', 'bc', 'say'):
        return 'send', 'say ' + text[len(words[0]):].strip()
    if verb in ('off', 'exit', 'stop'):
        return 'send', 'exit'
    if verb in ('who', 'online', 'playing'):
        return 'send', 'playing'
    if verb in ('mute', 'reload', 'setup', 'user', 'group', 'region', 'give', 'tp', 'godmode', 'whitelist'):
        return 'reply', f'"{verb}" is a TShock command. This server runs vanilla Terraria.'
    return 'send', text


def parse_playing(lines):
    players = []
    for line in lines:
        if ROSTER_END.match(line):
            return players
        match = ROSTER_LINE.match(line)
        if match:
            players.append(match.group(1))
    return players


# ── the supervisor ──────────────────────────────────────────────────────────

class Supervisor:
    def __init__(self, args):
        self.args = args
        self.settings = None
        self.build = None
        self.process = None
        self.state = 'starting'
        self.reason = None
        self.latest = None
        self.started_at = None
        self.lines = deque(maxlen=2000)
        self.line_count = 0
        self.console_lock = threading.Lock()
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.players_cache = (0.0, [])
        self.quiet = False
        self.rest = None

    # console ------------------------------------------------------------

    def pump(self, process):
        for raw in iter(process.stdout.readline, b''):
            line = raw.decode('utf-8', 'replace').rstrip('\r\n')
            self.lines.append(line)
            self.line_count += 1
            if not (self.quiet and (ROSTER_END.match(line) or ROSTER_LINE.match(line) or line.strip() in ('', ':'))):
                print(line, flush=True)
            if self.state == 'starting' and 'Server started' in line:
                self.state, self.started_at = 'running', time.time()
                log('server is up')

    def write(self, text):
        process = self.process
        if not process or process.poll() is not None:
            raise RuntimeError('The server is not running.')
        process.stdin.write((text + '\n').encode())
        process.stdin.flush()

    def command(self, text, wait=4.0, until=None, quiet=False):
        """Sends one line and returns what the server printed until it went quiet."""
        with self.console_lock:
            before = self.line_count
            self.quiet = quiet
            self.write(text)
            deadline, last, seen = time.time() + wait, time.time(), before
            while time.time() < deadline:
                time.sleep(0.1)
                if self.line_count != seen:
                    seen, last = self.line_count, time.time()
                    if until and any(until.match(line) for line in self.tail(seen - before)):
                        break
                elif seen != before and time.time() - last > 0.6:
                    break
            self.quiet = False
            return self.tail(self.line_count - before)

    def tail(self, count):
        return list(self.lines)[-count:] if count > 0 else []

    def players(self):
        at, names = self.players_cache
        if self.state != 'running':
            return []
        # A busy console answers from the cache, so a burst of status requests never queues.
        if time.time() - at < 20 or self.console_lock.locked():
            return names
        try:
            names = parse_playing(self.command('playing', until=ROSTER_END, quiet=True))
        except (RuntimeError, OSError):
            names = []
        self.players_cache = (time.time(), names)
        return names

    def console(self, text):
        """A command as the panel or the CLI sends it."""
        if self.build and self.build['edition'] == 'tshock':
            return self.command(clean_line(text))
        kind, value = translate(text)
        if kind == 'reply':
            return [value]
        if kind == 'banlist':
            bans = read_bans()
            return [f'{i}. {b["name"]}' for i, b in enumerate(bans, 1)] or ['No bans.']
        if kind == 'unban':
            bans = read_bans()
            if not value.isdigit() or not 1 <= int(value) <= len(bans):
                return ['No ban with that number.']
            gone = bans.pop(int(value) - 1)
            write_bans(bans)
            return [f'Unbanned {gone["name"]}.']
        output = self.command(value)
        return [re.sub(r'^(?::\s*)+', '', line) for line in output] or ['Done.']

    # status -------------------------------------------------------------

    def status(self, with_players=True):
        settings, build = self.settings or {}, self.build or {}
        names = self.players() if with_players and build.get('edition') == 'vanilla' else []
        world = data_dir() / settings.get('world', 'FluxWorld.wld')
        return {
            'state': self.state,
            'reason': self.reason,
            'edition': build.get('edition') or settings.get('edition'),
            'version': build.get('version'),
            'terraria': build.get('terraria'),
            'wanted': settings.get('version'),
            'latest': self.latest,
            'world': settings.get('world'),
            'worldFormat': world_format(world),
            'players': names,
            'maxPlayers': settings.get('maxplayers'),
            'uptime': int(time.time() - self.started_at) if self.started_at and self.state == 'running' else 0,
        }

    def rest_status(self, with_players):
        info = self.status()
        if info['state'] != 'running':
            return {'status': '503', 'error': info['reason'] or f'The server is {info["state"]}.', 'flux': info}
        seconds = info['uptime']
        try:
            password = bool(setting(read_config(), 'ServerPassword'))
        except Blocked:
            password = True
        payload = {
            'status': '200',
            'name': self.settings['worldname'],
            'serverversion': f'v{info["terraria"]}',
            'tshockversion': None,
            'port': GAME_PORT,
            'playercount': len(info['players']),
            'maxplayers': info['maxPlayers'],
            'world': self.settings['worldname'],
            'uptime': f'{seconds // 86400}.{seconds // 3600 % 24:02}:{seconds // 60 % 60:02}:{seconds % 60:02}',
            'serverpassword': password,
            'flux': info,
        }
        if with_players:
            payload['players'] = [{'nickname': n, 'username': '', 'group': ''} for n in info['players']]
        return payload

    # the status API, whenever TShock is not the one on that port ----------

    def start_rest(self):
        if self.rest:
            return
        supervisor = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 10

            def log_message(self, *_):
                pass

            def reply(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(url.query)
                first = lambda key: (query.get(key) or [''])[0]
                path = url.path.rstrip('/')
                try:
                    if path in ('/v2/server/status', '/status'):
                        payload = supervisor.rest_status(first('players').lower() == 'true')
                        return self.reply(int(payload['status']), payload)
                    if path not in ('/v2/players/list', '/v3/server/rawcmd'):
                        return self.reply(404, {'status': '404', 'error': 'Not found'})
                    if not token_ok(first('token')):
                        return self.reply(403, {'status': '403', 'error': 'Not authorized.'})
                    if path == '/v2/players/list':
                        return self.reply(200, {'status': '200', 'players': [
                            {'nickname': n, 'username': '', 'group': ''} for n in supervisor.players()]})
                    return self.reply(200, {'status': '200', 'response': supervisor.console(first('cmd'))})
                except (RuntimeError, OSError) as error:
                    return self.reply(503, {'status': '503', 'error': str(error)})

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        try:
            self.rest = Server(('0.0.0.0', int(os.environ.get('FLUX_REST_PORT', REST_PORT))), Handler)
        except OSError as error:
            log(f'status API could not start: {error}')
            return
        threading.Thread(target=self.rest.serve_forever, daemon=True).start()

    def stop_rest(self):
        if self.rest:
            self.rest.shutdown()
            self.rest.server_close()
            self.rest = None

    # the CLI's socket -----------------------------------------------------

    def start_control(self):
        supervisor = self
        path = run_dir() / 'control.sock'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    request = json.loads(self.rfile.readline())
                    if request['do'] == 'status':
                        answer = {'ok': True, 'data': supervisor.status()}
                    elif request['do'] == 'command':
                        answer = {'ok': True, 'data': supervisor.console(request['text'])}
                    elif request['do'] == 'restart':
                        supervisor.restart()
                        answer = {'ok': True, 'data': 'restarting'}
                    else:
                        answer = {'ok': False, 'error': 'unknown request'}
                except (ValueError, KeyError, RuntimeError, OSError) as error:
                    answer = {'ok': False, 'error': str(error)}
                self.wfile.write((json.dumps(answer) + '\n').encode())

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        server = Server(str(path), Handler)
        os.chmod(path, 0o600)
        threading.Thread(target=server.serve_forever, daemon=True).start()

    # lifecycle ------------------------------------------------------------

    def launch(self):
        self.settings = settings_from(os.environ, self.args)
        self.state, self.reason = 'installing', None
        build = resolve(self.settings)
        self.build = build
        directory = install(build)
        world = data_dir() / self.settings['world']
        check_world(world, build)
        env = dict(os.environ)
        if build['edition'] == 'vanilla':
            config = ensure_vanilla_config()
            path = run_dir() / 'serverconfig.txt'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(vanilla_serverconfig(self.settings, config), encoding='utf-8')
            path.chmod(0o600)
            command = [str(directory / 'TerrariaServer.bin.x86_64'), '-config', str(path), '-noupnp']
            env['MONO_IOMAP'] = 'all'
        else:
            read_config()
            clean_legacy_plugins()
            plugins_dir().mkdir(parents=True, exist_ok=True)
            command = tshock_command(self.settings, directory)
        backup_before_change(world, build)
        prune_installs(directory)
        state_path().write_text(json.dumps({'build': f'{build["edition"]}-{build["version"]}'}))
        if build['edition'] == 'vanilla':
            write_version_log(build)
            self.start_rest()
        else:
            self.stop_rest()
        log(f'starting {build["edition"]} {build["version"]} (Terraria {build["terraria"]})')
        self.state, self.players_cache = 'starting', (0.0, [])
        self.process = subprocess.Popen(command, cwd=directory, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        start_new_session=True)
        reader = threading.Thread(target=self.pump, args=(self.process,), daemon=True)
        reader.start()
        return reader

    def stop_game(self, timeout=60):
        process = self.process
        if not process or process.poll() is not None:
            return
        previous, self.state = self.state, 'stopping'
        if previous == 'running':
            try:
                # No console lock: a stop must not queue behind a slow command.
                self.write('exit')
                process.wait(timeout)
                return
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                log('the server did not exit on request')
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def restart(self):
        self.wake.set()
        threading.Thread(target=self.stop_game, daemon=True).start()

    def check_update(self):
        if self.settings['version'] != 'latest':
            return
        try:
            build = resolve(self.settings)
            self.latest = build['version']
            if version_tuple(build['version']) <= version_tuple(self.build['version']):
                return
            check_world(data_dir() / self.settings['world'], build)
            install(build)
        except Exception as error:  # an update that cannot be fetched is not a reason to stop
            log(f'update check failed: {error}')
            return
        log(f'{build["edition"]} {build["version"]} is out; restarting into it')
        say = 'say ' if build['edition'] == 'vanilla' else '/broadcast '
        remaining = self.settings['warn_seconds']
        try:
            while remaining > 0 and self.state == 'running':
                if build['edition'] == 'vanilla' and not self.players():
                    break
                if remaining in (300, 120, 60, 30, 10) or remaining == self.settings['warn_seconds']:
                    self.command(f'{say}Server update to {build["version"]}: restart in {remaining} seconds.', wait=1)
                if self.stopping.wait(10):
                    return
                remaining -= 10
        except (RuntimeError, OSError):
            pass
        self.restart()

    def run(self):
        signal.signal(signal.SIGTERM, lambda *_: self.shutdown())
        signal.signal(signal.SIGINT, lambda *_: self.shutdown())
        data_dir().mkdir(parents=True, exist_ok=True)
        self.start_control()
        failures = 0
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                reader = self.launch()
            except Blocked as error:
                self.state, self.reason = 'blocked', str(error)
                log(self.reason)
                self.start_rest()
                self.wake.wait(600)
                continue
            except Exception as error:  # downloads, disk
                failures += 1
                self.state, self.reason = 'failed', f'Could not start: {error}'
                log(self.reason)
                self.start_rest()
                self.wake.wait(min(300, 30 * failures))
                continue
            began, next_check = time.time(), time.time() + self.settings['update_minutes'] * 60
            updater = None
            next_backup = time.time() + 3600
            while self.process.poll() is None and not self.stopping.is_set():
                self.stopping.wait(2)
                if time.time() >= next_backup and self.state == 'running':
                    try:
                        made = hourly_backup(data_dir() / self.settings['world'])
                    except OSError as error:
                        log(f'world backup failed: {error}')
                        made = None
                    # Skipped (still being written, unchanged): look again shortly.
                    next_backup = time.time() + (3600 if made else 60)
                if time.time() >= next_check and self.state == 'running' and not (updater and updater.is_alive()):
                    next_check = time.time() + self.settings['update_minutes'] * 60
                    updater = threading.Thread(target=self.check_update, daemon=True)
                    updater.start()
            if self.stopping.is_set():
                break
            reader.join(5)
            asked = self.wake.is_set()
            failures = 0 if asked or time.time() - began > 600 else failures + 1
            self.state = 'restarting'
            pause = 300 if failures >= 5 else 5
            log(f'server exited (code {self.process.returncode}); starting again in {pause}s')
            self.stopping.wait(pause)
        self.stop_game()
        self.stop_rest()
        log('stopped')

    def shutdown(self):
        self.stopping.set()
        self.wake.set()


def ask(request):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(30)
        client.connect(str(run_dir() / 'control.sock'))
        client.sendall((json.dumps(request) + '\n').encode())
        return json.loads(client.makefile().readline())


def main(argv):
    verb = argv[0] if argv else 'run'
    if verb == 'run' or verb.startswith('-'):
        log(f'FluxCloud Terraria server, image {os.environ.get("FLUX_IMAGE_VERSION", "dev")}')
        Supervisor(argv[1:] if verb == 'run' else argv).run()
        return 0
    if verb not in ('status', 'command', 'restart') or (verb == 'command' and len(argv) < 2):
        print('usage: flux-terraria run|status|restart|command <text>', file=sys.stderr)
        return 2
    try:
        answer = ask({'do': verb, 'text': ' '.join(argv[1:])})
    except (OSError, ValueError) as error:
        print(f'the server is not running: {error}', file=sys.stderr)
        return 1
    if not answer['ok']:
        print(answer['error'], file=sys.stderr)
        return 1
    data = answer['data']
    print('\n'.join(data) if verb == 'command' else json.dumps(data))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
