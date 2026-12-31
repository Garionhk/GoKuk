"""The local API, against a stand-in engine: no GPU, no worker."""
import json
import urllib.error
import urllib.request

import pytest
from PySide6.QtCore import QCoreApplication

from app.api import ApiServer, SongRequest, ApiError
from app.config import Config
from app.jobs import requests as rq
from app.songs import Library, Song


class FakeInstall:
    song_models = ["acemusic"]


class FakeEngine:
    def __init__(self):
        self.queue, self.submitted, self.cancelled, self.busy = [], [], [], False

    def submit(self, job):
        self.submitted.append(job)
        self.queue.append(job)

    def cancel(self, job):
        self.cancelled.append(job)
        self.queue.remove(job)
        job.on_fail({"type": "error", "kind": "cancelled", "message": "Cancelled", "queued": True})
        return True


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("GOKUK_ROOT", str(tmp_path))
    app = QCoreApplication.instance() or QCoreApplication([])
    library = Library(tmp_path / "songs")
    server = ApiServer(FakeEngine(), Config(tmp_path / "settings.json"), FakeInstall(), library, version="test")
    server.start("127.0.0.1", 0, token="")
    port = server.httpd.server_address[1]

    def call(method, path, body=None, headers=None, raw=False):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        if body is not None:
            request.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                payload = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            payload, status = error.read(), error.code
        app.processEvents()
        return status, (payload if raw else json.loads(payload or b"null"))

    # urllib sends Host: 127.0.0.1:<port>; the server was started for port 0.
    server.hosts.add(f"127.0.0.1:{port}")
    yield server, call, library, app
    server.stop()


def test_status_and_models(api):
    server, call, _, _ = api
    status, body = call("GET", "/api/v1/status")
    assert status == 200 and body["models"] == ["acemusic"] and body["api"] == 1
    status, body = call("GET", "/api/v1/models")
    assert {m["id"]: m["installed"] for m in body["models"]} == {"yue2": False, "acemusic": True}
    assert call("GET", "/api/v1/nope")[0] == 404
    assert call("GET", "/elsewhere")[0] == 404


def test_song_request_validation():
    ok = SongRequest.parse({"style": "pop", "instrumental": True}, ["acemusic"])
    assert ok.model == "acemusic" and ok.instrumental
    # An instrumental goes to ACE Music even when YuE2 is listed first ...
    assert SongRequest.parse({"style": "pop", "instrumental": True}, ["yue2", "acemusic"]).model == "acemusic"
    # ... and YuE2 cannot make one: it always needs lyrics.
    for body, installed, status in (({"style": "pop", "instrumental": True, "model": "yue2"}, ["yue2", "acemusic"], 400),
                                    ({"style": "pop", "instrumental": True}, ["yue2"], 409)):
        with pytest.raises(ApiError) as error:
            SongRequest.parse(body, installed)
        assert error.value.status == status
    bad = [
        ({"lyrics": "la"}, 400),                                  # no style
        ({"style": "pop"}, 400),                                  # no lyrics, not instrumental
        ({"style": "pop", "lyrics": "la", "model": "yue2"}, 409),  # not installed
        ({"style": "pop", "lyrics": "la", "model": "x"}, 400),
        ({"style": "pop", "lyrics": "la", "planning": "x"}, 400),
        ({"style": "pop", "lyrics": "la", "seed": 0}, 400),
        ({"style": "pop", "lyrics": "la", "seed": True}, 400),
        ({"style": "pop", "lyrics": "la", "style_strength": 9}, 400),
        ({"style": "pop", "lyrics": "la", "score": "X:1", "planning": "off"}, 400),
        ({"style": "pop", "lyrics": "la", "colour": "red"}, 400),  # unknown field
    ]
    for body, status in bad:
        with pytest.raises(ApiError) as error:
            SongRequest.parse(body, ["acemusic"])
        assert error.value.status == status, body


def test_instrumental_job_reaches_the_engine_and_cancels(api):
    server, call, library, app = api
    status, job = call("POST", "/api/v1/songs", {"style": "Cantonese, pop, piano", "instrumental": True,
                                                  "seed": 42})
    assert status == 202 and job["state"] == "queued" and job["seed"] == 42
    app.processEvents()
    engine_job = server.engine.submitted[0]
    assert engine_job.worker == "acemusic"
    assert engine_job.data["lyrics"] == rq.INSTRUMENTAL_LYRICS["acemusic"]
    assert engine_job.data["style"].endswith("instrumental") and engine_job.data["instrumental"] is True
    assert call("GET", f"/api/v1/jobs/{job['id']}")[1]["title"] == "Instrumental"
    status, cancelled = call("POST", f"/api/v1/jobs/{job['id']}/cancel", {})
    app.processEvents()
    assert status == 202 and call("GET", f"/api/v1/jobs/{job['id']}")[1]["state"] == "cancelled"
    assert not any(library.root.iterdir())                    # the empty folder was cleaned up


def test_finished_job_is_a_song_with_audio(api):
    server, call, library, app = api
    _, job = call("POST", "/api/v1/songs", {"style": "pop", "lyrics": "[verse]\nhello", "title": "Hi"})
    app.processEvents()
    engine_job = server.engine.submitted[0]
    folder = library.root / next(iter(library.root.iterdir())).name
    (folder / "audio.flac").write_bytes(b"fLaC-not-really")
    (folder / "score.abc").write_text("X:1\nK:C\n|C|\n", encoding="utf-8")
    engine_job.on_start()
    engine_job.on_done({"type": "done"})
    body = call("GET", f"/api/v1/jobs/{job['id']}")[1]
    assert body["state"] == "done" and body["song"] == folder.name and body["audio_url"]
    song = call("GET", f"/api/v1/songs/{folder.name}")[1]
    assert song["model"] == "acemusic" and song["title"] == "Hi" and song["lyrics"].startswith("[verse]")
    assert call("GET", body["audio_url"], raw=True)[1] == b"fLaC-not-really"
    assert call("GET", f"/api/v1/songs/{folder.name}/score", raw=True)[1].startswith(b"X:1")
    listed = call("GET", "/api/v1/songs")[1]
    assert listed["total"] == 1 and listed["songs"][0]["id"] == folder.name
    assert Song.load(folder).extra["source"] == "api"


def test_refuses_paths_outside_the_library(api):
    _, call, _, _ = api
    for bad in ("..", "_trash", "%2e%2e", "..%5c..%5cWindows"):
        assert call("GET", f"/api/v1/songs/{bad}/audio")[0] == 404


def test_token_host_and_content_type(api):
    server, call, _, _ = api
    server.token = "s3cret"
    assert call("GET", "/api/v1/status")[0] == 401
    assert call("GET", "/api/v1/status", headers={"Authorization": "Bearer wrong"})[0] == 401
    assert call("GET", "/api/v1/status", headers={"Authorization": "Bearer s3cret"})[0] == 200
    server.token = ""
    assert call("GET", "/api/v1/status", headers={"Host": "evil.example:80"})[0] == 403
    port = server.httpd.server_address[1]
    form = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/songs", data=b"style=pop", method="POST")
    form.add_header("Content-Type", "text/plain")
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(form, timeout=10)
    assert error.value.code == 415
    assert call("POST", "/api/v1/shutdown", {})[0] == 403          # only a headless Gokuk stops this way
