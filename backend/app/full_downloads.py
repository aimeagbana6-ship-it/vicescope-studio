"""Private full-video transfers, served by Studio's single Uvicorn worker."""
import hashlib
import json
import math
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, StrictBool

from .highlights import video_id

HEIGHTS = (360, 480, 720, 1080, 1440, 2160)
TTL = 24 * 3600
RESERVE = 256 * 1024**2
ACTIVE = {'queued', 'downloading', 'checking'}
CLI = [sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-playlist',
       '--js-runtimes', 'node', '--socket-timeout', '20', '--no-warnings']


class Source(BaseModel):
    url: str
    authorized: StrictBool


class Download(Source):
    resolution: int


def source_url(source):
    key = video_id(source.url)
    if not source.authorized or not key:
        raise HTTPException(400, 'Confirme tes droits et fournis un lien vidéo YouTube valide.')
    return 'https://www.youtube.com/watch?v=' + key


def catalog(url):
    try:
        result = subprocess.run(CLI + ['-J', url], capture_output=True, timeout=75)
        if result.returncode:
            raise ValueError(result.stderr.decode(errors='replace')[-500:])
        data = json.loads(result.stdout)
    except (ValueError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(502, 'Informations YouTube indisponibles. ' + str(exc)[:500])
    if data.get('live_status') in ('is_live', 'is_upcoming', 'post_live') or not data.get('duration'):
        raise HTTPException(422, 'La vidéo complète doit être disponible en replay.')
    formats = [f for f in data.get('formats', []) if not f.get('has_drm') and
               f.get('protocol') in ('https', 'http', 'm3u8_native', 'http_dash_segments')]
    audio = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none')]
    audio.sort(key=lambda f: (f.get('language_preference') or 0, f.get('ext') == 'm4a',
                              'drc' not in f['format_id'], f.get('abr') or 0), reverse=True)
    choices = {}
    for f in formats:
        h = f.get('height')
        if h not in HEIGHTS or f.get('vcodec') in (None, 'none') or f.get('ext') not in ('mp4', 'webm'):
            continue
        tracks = [f]
        if f.get('acodec') in (None, 'none'):
            if not audio:
                continue
            tracks.append(audio[0])
        rank = (f.get('ext') == 'mp4', f.get('fps') or 0, f.get('tbr') or 0)
        if h not in choices or choices[h][0] < rank:
            choices[h] = (rank, tracks)
    return {'title': data['title'], 'thumbnail': data.get('thumbnail'),
            'duration': data['duration'], 'resolutions': sorted(choices)}, choices


def verify(path, height, expected):
    probe = subprocess.check_output(['ffprobe', '-v', 'error', '-show_format',
                                     '-show_streams', '-of', 'json', str(path)], timeout=90)
    info = json.loads(probe)
    streams = info['streams']
    video = next(s for s in streams if s['codec_type'] == 'video')
    audio = next(s for s in streams if s['codec_type'] == 'audio')
    for s in (video, audio):
        duration = float(s.get('duration') or info['format']['duration'])
        if not math.isfinite(duration) or abs(duration - expected) > max(2, expected * .001):
            raise ValueError('Durée incomplète')
    if video['height'] != height or 'mp4' not in info['format']['format_name'].split(','):
        raise ValueError('Format ou résolution incorrects')
    return {'duration': float(info['format']['duration']), 'height': height, 'width': video['width'],
            'audio_codec': audio['codec_name'], 'video_codec': video['codec_name'], 'bytes': path.stat().st_size}


def install(app, base, authenticate):
    root = base / 'full-downloads'
    root.mkdir(mode=0o700, exist_ok=True)
    lock = threading.RLock()
    stop = threading.Event()
    probes = threading.BoundedSemaphore(2)

    def owner(request):
        authenticate(request)
        user = request.headers.get('x-studio-user')
        if not user:
            raise HTTPException(401, 'Ouvre VICEscope Studio depuis ton compte ChatGPT.')
        return hashlib.sha256(user.encode()).hexdigest()

    def save(directory, state):
        temp = directory / 'state.tmp'
        temp.write_text(json.dumps(state))
        temp.replace(directory / 'state.json')

    def load(directory):
        return json.loads((directory / 'state.json').read_text())

    def lookup(jid, user):
        if len(jid) != 24 or any(c not in '0123456789abcdef' for c in jid):
            raise HTTPException(404, 'Tâche introuvable')
        directory = root / jid
        try:
            state = load(directory)
        except FileNotFoundError:
            raise HTTPException(404, 'Tâche expirée ou introuvable')
        if state['owner'] != user:
            raise HTTPException(404, 'Tâche introuvable')
        return directory, state

    def clear_files(directory):
        for path in directory.iterdir():
            if path.is_file() and path.name != 'state.json':
                path.unlink(missing_ok=True)

    def run(directory):
        proc = None
        try:
            with lock:
                state = load(directory)
                if state['stage'] not in ACTIVE:
                    return
                state['stage'] = 'downloading'
                save(directory, state)
            command = CLI + ['--continue', '--abort-on-unavailable-fragments', '--newline', '--progress',
                '--progress-delta', '1', '--progress-template',
                'download:PROG %(info.format_id)s %(progress.downloaded_bytes)s %(progress.total_bytes)s %(progress.total_bytes_estimate)s',
                '--merge-output-format', 'mp4', '--remux-video', 'mp4', '-f', state['selector'],
                '-o', str(directory / 'video.%(ext)s'), state['url']]
            log = directory / 'transfer.log'
            with log.open('w') as writer, log.open() as reader:
                proc = subprocess.Popen(command, stdout=writer, stderr=subprocess.STDOUT, start_new_session=True)
                while True:
                    finished = proc.poll() is not None
                    with lock:
                        state = load(directory)
                        if stop.is_set():
                            return
                        if state['stage'] == 'cancelled':
                            raise RuntimeError('Annulé')
                        if shutil.disk_usage(root).free < RESERVE:
                            raise RuntimeError('Espace disque insuffisant pour terminer le transfert.')
                        if time.time() > state['created'] + TTL:
                            raise RuntimeError('Délai de transfert dépassé.')
                        for line in reader:
                            parts = line.split()
                            if len(parts) == 5 and parts[0] == 'PROG' and parts[2].isdigit():
                                fid = parts[1]
                                state['received'][fid] = int(parts[2])
                                size = next((int(v) for v in parts[3:] if v.isdigit()), 0)
                                if size:
                                    state['sizes'][fid] = size
                        save(directory, state)
                    if finished:
                        break
                    time.sleep(1)
                if proc.returncode:
                    with log.open('rb') as failure:
                        failure.seek(max(0, log.stat().st_size-2048))
                        denied = b'403' in failure.read()
                    raise RuntimeError('YouTube a refusé le transfert (HTTP 403).' if denied else
                                       'Le serveur n’a pas pu récupérer ou fusionner toutes les pistes.')
            with lock:
                state = load(directory)
                if state['stage'] == 'cancelled':
                    return
                state['stage'] = 'checking'
                save(directory, state)
            details = verify(directory / 'video.mp4', state['height'], state['duration'])
            with lock:
                state = load(directory)
                if state['stage'] != 'cancelled':
                    state.update(stage='done', media=details, expires=time.time() + TTL)
                    save(directory, state)
                    log.unlink(missing_ok=True)
        except Exception as exc:
            with lock:
                state = load(directory)
                if state['stage'] != 'cancelled':
                    state.update(stage='failed', error=str(exc)[:600])
                    save(directory, state)
        finally:
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            with lock:
                if load(directory)['stage'] in ('failed', 'cancelled'):
                    clear_files(directory)

    def sweep():
        while not stop.is_set():
            with lock:
                for file in root.glob('*/state.json'):
                    state = load(file.parent)
                    if state['stage'] not in ACTIVE and state['expires'] <= time.time():
                        shutil.rmtree(file.parent)
            stop.wait(30)

    @app.on_event('startup')
    def resume():
        for file in root.glob('*/state.json'):
            if load(file.parent)['stage'] in ACTIVE:
                threading.Thread(target=run, args=(file.parent,), daemon=True).start()
        threading.Thread(target=sweep, daemon=True).start()

    @app.on_event('shutdown')
    def shutdown():
        stop.set()

    def inspect(url):
        if not probes.acquire(blocking=False):
            raise HTTPException(429, 'Analyse en cours, réessaie dans un instant.')
        try:
            return catalog(url)
        finally:
            probes.release()

    @app.post('/api/full/info')
    def info(source: Source, request: Request):
        owner(request)
        return inspect(source_url(source))[0]

    @app.post('/api/full')
    def start(source: Download, request: Request):
        user = owner(request)
        url = source_url(source)
        meta, choices = inspect(url)
        if source.resolution not in choices:
            raise HTTPException(422, 'Résolution indisponible sur cette source.')
        tracks = choices[source.resolution][1]
        sizes = {t['format_id']: int(t.get('filesize') or t.get('filesize_approx') or 0) for t in tracks}
        with lock:
            if any(load(f.parent)['stage'] in ACTIVE for f in root.glob('*/state.json')):
                raise HTTPException(409, 'Un téléchargement intégral est déjà en cours.')
            if shutil.disk_usage(root).free < RESERVE + 2 * sum(sizes.values()):
                raise HTTPException(507, 'Espace disque insuffisant pour les pistes et le MP4.')
            jid = secrets.token_hex(12)
            directory = root / jid
            directory.mkdir(mode=0o700)
            save(directory, dict(id=jid, owner=user, url=url, height=source.resolution, title=meta['title'],
                 duration=meta['duration'], selector='+'.join(sizes), sizes=sizes, received={}, stage='queued',
                 created=time.time(), expires=time.time()+TTL))
            threading.Thread(target=run, args=(directory,), daemon=True).start()
        return {'id': jid, 'stage': 'queued'}

    @app.get('/api/full/{jid}')
    def status(jid: str, request: Request):
        with lock:
            directory, state = lookup(jid, owner(request))
            result = {k: state[k] for k in ('id','stage','title','height','media','error','expires') if k in state}
            count = sum(state['received'].values())
            total = sum(state['sizes'].values()) if all(state['sizes'].values()) else None
            result.update(received_bytes=count, estimated_bytes=total,
                          progress=100 if state['stage']=='done' else min(99, round(100*count/total,1)) if total else None)
            return result

    @app.get('/api/full/{jid}/file')
    def file(jid: str, request: Request):
        with lock:
            directory, state = lookup(jid, owner(request))
            if state['stage'] != 'done' or time.time() >= state['expires']:
                raise HTTPException(409, 'Fichier indisponible')
            return FileResponse(directory/'video.mp4', media_type='video/mp4', filename=f'VICEscope-{jid}.mp4')

    @app.post('/api/full/{jid}/cancel')
    def cancel(jid: str, request: Request):
        with lock:
            directory, state = lookup(jid, owner(request))
            if state['stage'] in ACTIVE:
                state['stage'] = 'cancelled'
                save(directory, state)
            return {'stage': state['stage']}

    @app.post('/api/full/{jid}/confirm')
    def confirm(jid: str, request: Request):
        with lock:
            directory, state = lookup(jid, owner(request))
            if state['stage'] != 'done':
                raise HTTPException(409, 'Aucun fichier à confirmer.')
            shutil.rmtree(directory)
            return {'confirmed': True}
