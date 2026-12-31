"""Gokuk's local API: make songs from other programs over HTTP + JSON.

Off by default. Turn it on in Settings (it then runs inside the Gokuk window), or
start Gokuk without a window:  ``Gokuk.exe --api``  (``python Gokuk.py --api``).

Songs made through the API join the same queue as the Create button - one graphics
card, one job at a time - and are saved in the Library like any other song.

    GET  /api/v1/status              version, installed models, busy, queue
    GET  /api/v1/models              the song models and whether each is installed
    POST /api/v1/songs               start a song (JSON body, see SongRequest) -> job
    GET  /api/v1/jobs                every job since Gokuk started
    GET  /api/v1/jobs/<id>           one job: state, stage, progress, song, error
    POST /api/v1/jobs/<id>/cancel    stop a queued or running job
    GET  /api/v1/songs               songs in the Library, newest first (?limit=50)
    GET  /api/v1/songs/<id>          one song
    GET  /api/v1/songs/<id>/audio    its audio.flac
    GET  /api/v1/songs/<id>/score    its score.abc (melody and chords)
    POST /api/v1/shutdown            stop a headless (--api) Gokuk

Safety: it listens on 127.0.0.1 unless told otherwise, answers only requests whose
Host is that address (so a web page cannot reach it through DNS rebinding), takes
JSON bodies only (a web page cannot send those to it without the CORS permission
it never gives), and with an access token set, refuses any request without
``Authorization: Bearer <token>``.

The HTTP server runs in its own thread. Everything that touches the engine or the
song files is handed to the Qt thread through a queued signal.
"""
from __future__ import annotations

import hmac
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from PySide6.QtCore import QObject, Qt, Signal

from app.jobs import requests as rq
from app.jobs.engine import Job
from app.songs import Song, title_from_lyrics

API_VERSION = 1
DEFAULT_PORT = 7867
MAX_BODY = 1 << 20                     # 1 MiB: lyrics and a score fit many times over
COTS = ("full", "melody", "off")
#: Job states a client sees.
QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class SongRequest:
    """POST /api/v1/songs - every field but ``style`` is optional."""

    style: str
    lyrics: str = ""
    instrumental: bool = False        # ACE Music only: YuE2 cannot make a song without lyrics
    model: str | None = None          # "yue2" | "acemusic"; default: the first installed
                                      # (for an instrumental: ACE Music)
    title: str = ""
    seed: int | None = None           # default: a random one
    planning: str = "full"            # "full" | "melody" | "off"  (Create's "How to write it")
    style_strength: float | None = None   # 0-3, null = Auto  (Create's "Follow the style")
    score: str | None = None          # ABC text to follow; needs planning full or melody
    score_only: bool = False          # stop after writing the score (no audio)

    @classmethod
    def parse(cls, body: dict, installed: list[str]) -> "SongRequest":
        if not isinstance(body, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "The body must be a JSON object")
        unknown = set(body) - set(cls.__dataclass_fields__)
        if unknown:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"Unknown fields: {', '.join(sorted(unknown))}")
        if "style" not in body:
            raise ApiError(HTTPStatus.BAD_REQUEST, "style is required: genre, mood, voice, instruments …")
        request = cls(**body)
        if not isinstance(request.style, str) or not request.style.strip():
            raise ApiError(HTTPStatus.BAD_REQUEST, "style is required: genre, mood, voice, instruments …")
        if not isinstance(request.lyrics, str) or not isinstance(request.title, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "lyrics and title must be text")
        request.instrumental = bool(request.instrumental)
        if not request.instrumental and not request.lyrics.strip():
            raise ApiError(HTTPStatus.BAD_REQUEST, "lyrics are required unless instrumental is true")
        if request.model is None:
            if not installed:
                raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "No song model is installed - run Gokuk Setup")
            able = [m for m in installed if rq.can_be_instrumental(m)]
            if request.instrumental and not able:
                raise ApiError(HTTPStatus.CONFLICT, "instrumental needs ACE Music, which is not installed - "
                                                    "add it with Gokuk Setup")
            request.model = able[0] if request.instrumental else installed[0]
        if request.model not in rq.MODEL_NAMES:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"model must be one of: {', '.join(rq.MODEL_NAMES)}")
        if request.model not in installed:
            raise ApiError(HTTPStatus.CONFLICT, f"{request.model} is not installed - add it with Gokuk Setup")
        if request.instrumental and not rq.can_be_instrumental(request.model):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{request.model} cannot make a song without lyrics - "
                                                   "instrumental needs model acemusic")
        if request.planning not in COTS:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"planning must be one of: {', '.join(COTS)}")
        if request.seed is not None:
            if isinstance(request.seed, bool) or not isinstance(request.seed, int) or not 1 <= request.seed < 2**31:
                raise ApiError(HTTPStatus.BAD_REQUEST, "seed must be a whole number from 1 to 2147483647")
        if request.style_strength is not None:
            if isinstance(request.style_strength, bool) or not isinstance(request.style_strength, (int, float)) \
                    or not 0 <= request.style_strength <= 3:
                raise ApiError(HTTPStatus.BAD_REQUEST, "style_strength must be from 0 to 3, or null for Auto")
            request.style_strength = float(request.style_strength) or None
        if request.score is not None:
            if not isinstance(request.score, str) or not request.score.strip():
                raise ApiError(HTTPStatus.BAD_REQUEST, "score must be ABC text")
            if request.planning == "off":
                raise ApiError(HTTPStatus.BAD_REQUEST, "A score needs planning full or melody")
        if request.score_only and (request.score is not None or request.planning == "off"):
            raise ApiError(HTTPStatus.BAD_REQUEST, "score_only writes a new score: give no score, "
                                                   "and planning full or melody")
        return request


@dataclass
class ApiJob:
    id: str
    request: SongRequest
    state: str = QUEUED
    created: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    started: float = 0.0
    finished: float = 0.0
    stage: str = ""
    completed: int = 0
    total: int | None = None
    song_id: str = ""
    error: str = ""
    seed: int = 0
    engine_job: Job | None = None

    def to_dict(self) -> dict:
        labels = dict(rq.STAGES)
        return {
            "id": self.id, "state": self.state, "created": self.created,
            "model": self.request.model, "title": self.request.title, "seed": self.seed,
            "instrumental": self.request.instrumental, "score_only": self.request.score_only,
            "stage": self.stage or None, "stage_label": labels.get(self.stage),
            "progress": {"completed": self.completed, "total": self.total},
            "elapsed_seconds": round((self.finished or time.time()) - self.started, 1) if self.started else 0,
            "song": self.song_id or None,
            "song_url": f"/api/v1/songs/{self.song_id}" if self.song_id else None,
            "audio_url": f"/api/v1/songs/{self.song_id}/audio" if self.song_id and not self.request.score_only
            else None,
            "error": self.error or None,
        }


def song_summary(song: Song) -> dict:
    return {
        "id": song.folder.name, "title": song.title, "kind": song.kind, "model": song.model,
        "instrumental": bool(song.extra.get("instrumental")), "style": song.style, "seed": song.seed,
        "created": song.created, "seconds": round(song.seconds, 2), "favourite": song.favourite,
        "has_audio": song.has_audio, "has_score": song.score.is_file(),
        "audio_url": f"/api/v1/songs/{song.folder.name}/audio" if song.has_audio else None,
        "score_url": f"/api/v1/songs/{song.folder.name}/score" if song.score.is_file() else None,
    }


class ApiServer(QObject):
    """The API, attached to one Engine and one Library."""

    _submit = Signal(str)
    _cancel = Signal(str)
    shutdown_requested = Signal()
    song_saved = Signal(object)        # Song, on the Qt thread - the window refreshes its Library

    def __init__(self, engine, cfg, install, library, *, version: str, headless: bool = False, parent=None):
        super().__init__(parent)
        self.engine, self.cfg, self.install, self.library = engine, cfg, install, library
        self.version, self.headless = version, headless
        self.jobs: dict[str, ApiJob] = {}
        self.lock = threading.Lock()
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.token = ""
        self.hosts: set[str] = set()
        self._submit.connect(self._start_job, Qt.QueuedConnection)
        self._cancel.connect(self._cancel_job, Qt.QueuedConnection)

    # --- lifecycle ----------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.httpd is not None

    @property
    def url(self) -> str:
        if not self.httpd:
            return ""
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/api/v1"

    def start(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT, token: str = "") -> None:
        """Listen on host:port. Raises OSError if the port is taken."""
        self.stop()
        self.token = token or ""
        names = {host, f"{host}:{port}"}
        if host in ("127.0.0.1", "localhost"):
            names |= {"127.0.0.1", "localhost", f"127.0.0.1:{port}", f"localhost:{port}"}
        self.hosts = names
        server = self

        class Handler(ApiHandler):
            api = server

        self.httpd = ThreadingHTTPServer((host, int(port)), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="gokuk-api", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    # --- called from HTTP threads -------------------------------------------
    def status(self) -> dict:
        with self.lock:
            active = [j for j in self.jobs.values() if j.state in (QUEUED, RUNNING)]
        return {
            "app": "Gokuk", "version": self.version, "api": API_VERSION, "headless": self.headless,
            "models": self.install.song_models, "busy": self.engine.busy,
            "queued": len(self.engine.queue), "api_jobs_active": len(active),
            "songs_dir": str(self.library.root),
        }

    def models(self) -> list[dict]:
        installed = self.install.song_models
        return [{"id": model, "name": name, "installed": model in installed}
                for model, name in rq.MODELS]

    def submit(self, body: dict) -> dict:
        request = SongRequest.parse(body, self.install.song_models)
        job = ApiJob(uuid.uuid4().hex[:12], request)
        job.seed = request.seed or rq.new_seed()
        with self.lock:
            self.jobs[job.id] = job
        self._submit.emit(job.id)
        return job.to_dict()

    def job(self, job_id: str) -> ApiJob:
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "No such job")
        return job

    def cancel(self, job_id: str) -> dict:
        job = self.job(job_id)
        if job.state in (QUEUED, RUNNING):
            self._cancel.emit(job_id)
        return job.to_dict()

    def song(self, song_id: str) -> Song:
        """A song by folder name - only a folder directly inside the Library."""
        if not song_id or "/" in song_id or "\\" in song_id or song_id in (".", "..") or song_id.startswith("_"):
            raise ApiError(HTTPStatus.NOT_FOUND, "No such song")
        folder = self.library.root / song_id
        song = Song.load(folder) if folder.parent == self.library.root else None
        if song is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "No such song")
        return song

    # --- on the Qt thread ---------------------------------------------------
    def _start_job(self, job_id: str) -> None:
        job = self.jobs[job_id]
        r = job.request
        lyrics = "" if r.instrumental else r.lyrics
        title = r.title.strip() or ("Instrumental" if r.instrumental else title_from_lyrics(lyrics))
        r.title = title
        stage = "plan" if r.score_only else "audio"
        folder = self.library.new_folder(title)
        song = Song(folder, title=title, kind="plan" if r.score_only else "song", style=r.style, lyrics=lyrics,
                    seed=job.seed, cot=r.planning)
        song.extra.update(model=r.model, source="api")
        if r.instrumental:
            song.extra["instrumental"] = True
        data = rq.song_job(self.cfg, style=r.style, lyrics=lyrics, cot=r.planning, seed=job.seed,
                           output_dir=folder, abc=r.score, stage=stage, cfg_scale=r.style_strength,
                           model=r.model, instrumental=r.instrumental)

        def started() -> None:
            job.state, job.started = RUNNING, time.time()

        def on_stage(event: dict) -> None:
            job.stage = rq.STAGE_ALIASES.get(event.get("id", ""), event.get("id", ""))
            job.completed, job.total = event.get("completed") or 0, event.get("total")

        def done(event: dict) -> None:
            song.created = datetime.now().isoformat(timespec="seconds")
            if r.score:
                try:
                    (folder / Song.INPUT_SCORE).write_text(r.score, encoding="utf-8")
                except OSError:
                    pass
            song.save()
            job.state, job.finished, job.song_id = DONE, time.time(), folder.name
            self.song_saved.emit(Song.load(folder) or song)

        def failed(event: dict) -> None:
            if folder.is_dir() and not (folder / "song.json").exists():
                import shutil
                shutil.rmtree(folder, ignore_errors=True)
            cancelled = event.get("kind") == "cancelled"
            job.state, job.finished = (CANCELLED if cancelled else FAILED), time.time()
            job.error = "" if cancelled else rq.friendly_error(event)

        job.engine_job = Job(r.model, data, on_start=started, on_stage=on_stage, on_done=done, on_fail=failed)
        self.engine.submit(job.engine_job)

    def _cancel_job(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if job and job.engine_job and job.state in (QUEUED, RUNNING):
            self.engine.cancel(job.engine_job)


class ApiHandler(BaseHTTPRequestHandler):
    api: ApiServer
    server_version = "Gokuk"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):        # noqa: A002 - quiet: no console in the window build
        return

    # --- plumbing -----------------------------------------------------------
    def _send(self, status: HTTPStatus, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: HTTPStatus, payload) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json(status, {"error": message, "status": int(status)})

    def _check(self) -> None:
        if self.headers.get("Host", "") not in self.api.hosts:
            raise ApiError(HTTPStatus.FORBIDDEN, "Unexpected Host header")
        if self.api.token:
            given = self.headers.get("Authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {self.api.token}".encode()):
                raise ApiError(HTTPStatus.UNAUTHORIZED, "Missing or wrong access token")

    def _read_body(self) -> None:
        """Read the whole body first: a reply sent over unread bytes breaks the connection."""
        self._raw = b""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The body is too large")
        if length:
            self._raw = self.rfile.read(length)

    def _body(self) -> dict:
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Send JSON with Content-Type: application/json")
        raw = self._raw or b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"The body is not valid JSON: {error}") from None

    def _route(self, method: str) -> None:
        try:
            if method == "POST":
                self._read_body()
            self._check()
            url = urlparse(self.path)
            parts = [p for p in url.path.split("/") if p]
            if parts[:2] != ["api", "v1"]:
                raise ApiError(HTTPStatus.NOT_FOUND, "Not found - the API lives under /api/v1")
            parts = parts[2:]
            handler = ROUTES.get((method, len(parts), parts[0] if parts else "",
                                  parts[2] if len(parts) > 2 else ""))
            if handler is None:
                raise ApiError(HTTPStatus.NOT_FOUND, f"No such endpoint: {method} {url.path}")
            handler(self, parts, parse_qs(url.query))
        except ApiError as error:
            self._error(error.status, error.message)
        except Exception as error:  # noqa: BLE001 - never let one request kill the server
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"{type(error).__name__}: {error}")

    def do_GET(self):  # noqa: N802
        self._route("GET")

    def do_HEAD(self):  # noqa: N802
        self._route("GET")

    def do_POST(self):  # noqa: N802
        self._route("POST")

    # --- endpoints ----------------------------------------------------------
    def get_status(self, parts, query):
        self._json(HTTPStatus.OK, self.api.status())

    def get_models(self, parts, query):
        self._json(HTTPStatus.OK, {"models": self.api.models()})

    def post_song(self, parts, query):
        job = self.api.submit(self._body())
        self._send(HTTPStatus.ACCEPTED, json.dumps(job, ensure_ascii=False, indent=1).encode("utf-8"),
                   "application/json; charset=utf-8", {"Location": f"/api/v1/jobs/{job['id']}"})

    def get_jobs(self, parts, query):
        with self.api.lock:
            jobs = [j.to_dict() for j in self.api.jobs.values()]
        self._json(HTTPStatus.OK, {"jobs": jobs[::-1]})

    def get_job(self, parts, query):
        self._json(HTTPStatus.OK, self.api.job(parts[1]).to_dict())

    def post_cancel(self, parts, query):
        self._json(HTTPStatus.ACCEPTED, self.api.cancel(parts[1]))

    def get_songs(self, parts, query):
        try:
            limit = max(1, min(500, int(query.get("limit", ["50"])[0])))
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be a number") from None
        songs = self.api.library.songs()
        self._json(HTTPStatus.OK, {"songs": [song_summary(s) for s in songs[:limit]], "total": len(songs)})

    def get_song(self, parts, query):
        song = self.api.song(parts[1])
        self._json(HTTPStatus.OK, {**song_summary(song), "lyrics": song.lyrics, "cot": song.cot,
                                   "parent": song.parent or None})

    def get_audio(self, parts, query):
        song = self.api.song(parts[1])
        if not song.has_audio:
            raise ApiError(HTTPStatus.NOT_FOUND, "This song has no audio (a score only)")
        self._send(HTTPStatus.OK, song.audio.read_bytes(), "audio/flac",
                   {"Content-Disposition": f'attachment; filename="{song.folder.name}.flac"'})

    def get_score(self, parts, query):
        song = self.api.song(parts[1])
        if not song.score.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "This song has no score")
        self._send(HTTPStatus.OK, song.score.read_bytes(), "text/vnd.abc; charset=utf-8")

    def post_shutdown(self, parts, query):
        if not self.api.headless:
            raise ApiError(HTTPStatus.FORBIDDEN, "Only a headless Gokuk (--api) can be shut down this way")
        self._json(HTTPStatus.ACCEPTED, {"stopping": True})
        self.api.shutdown_requested.emit()


#: (method, number of path parts after /api/v1, first part, third part) -> handler
ROUTES = {
    ("GET", 1, "status", ""): ApiHandler.get_status,
    ("GET", 1, "models", ""): ApiHandler.get_models,
    ("POST", 1, "songs", ""): ApiHandler.post_song,
    ("GET", 1, "jobs", ""): ApiHandler.get_jobs,
    ("GET", 2, "jobs", ""): ApiHandler.get_job,
    ("POST", 3, "jobs", "cancel"): ApiHandler.post_cancel,
    ("GET", 1, "songs", ""): ApiHandler.get_songs,
    ("GET", 2, "songs", ""): ApiHandler.get_song,
    ("GET", 3, "songs", "audio"): ApiHandler.get_audio,
    ("GET", 3, "songs", "score"): ApiHandler.get_score,
    ("POST", 1, "shutdown", ""): ApiHandler.post_shutdown,
}


def run_headless(argv: list[str]) -> int:
    """``Gokuk --api [--host H] [--port N] [--token T]``: the API with no window."""
    import argparse
    import signal
    import sys

    from PySide6.QtCore import QCoreApplication, QTimer

    from app import i18n
    from app.config import Config
    from app.install_state import InstallState
    from app.jobs.engine import Engine
    from app.songs import Library

    cfg = Config()
    parser = argparse.ArgumentParser(prog="Gokuk --api", description="Gokuk's local API, with no window")
    parser.add_argument("--api", action="store_true")
    parser.add_argument("--host", default=cfg.get("api_host") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=int(cfg.get("api_port") or DEFAULT_PORT))
    parser.add_argument("--token", default=cfg.get("api_token") or "")
    args = parser.parse_args(argv)

    app = QCoreApplication(sys.argv[:1])
    i18n.start()
    install = InstallState.load()
    if not install.ready:
        print("Gokuk is not installed yet - run Gokuk Setup first.", file=sys.stderr)
        return 2
    engine = Engine()
    engine.log_line.connect(lambda line: print(line, file=sys.stderr, flush=True))
    server = ApiServer(engine, cfg, install, Library(cfg.songs_dir()), version=version(), headless=True)
    try:
        server.start(args.host, args.port, args.token)
    except OSError as error:
        print(f"Cannot listen on {args.host}:{args.port}: {error}", file=sys.stderr)
        return 1

    def stop() -> None:
        engine.cancel_all()
        if engine.process:
            engine.process.proc.kill()
            engine.process.proc.waitForFinished(5000)
        server.stop()
        app.quit()

    server.shutdown_requested.connect(lambda: QTimer.singleShot(200, stop))
    signal.signal(signal.SIGINT, lambda *_: QTimer.singleShot(0, stop))
    keepalive = QTimer()                  # lets Python see Ctrl+C while Qt's loop runs
    keepalive.start(500)
    keepalive.timeout.connect(lambda: None)
    print(f"Gokuk API listening on {server.url} (models: {', '.join(install.song_models)})", file=sys.stderr,
          flush=True)
    return app.exec()


def version() -> str:
    from app.version import VERSION

    return VERSION
