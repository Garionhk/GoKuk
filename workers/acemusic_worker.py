"""Gokuk worker: one ACE Music V1 Flash song per process.

Runs inside ``runtime/acemusic/python.exe``, the twin of ``yue2_worker.py``: the
GUI sends the same job fields, reads the same events (see ``_protocol.py``), and
finds the same files in the song folder afterwards (audio.flac, score.abc,
peaks.json, job.json). The process exits when the song is done, which hands
every byte of graphics memory back before the next job.

ACE Music runs its language model, DiT and audio decoder in model processes of
its own. This worker drives them through ``acemusic.pipeline.Pipeline`` - the
same calls ``python -m acemusic.generate`` makes - so it can turn the session's
events into Gokuk progress and pass a cancel on to them.

Job fields::

    style, lyrics, cot ("full"|"melody"|"off"), seed, abc (optional text),
    cfg_scale (optional), output_dir, stage ("audio"|"plan"),
    model_dir, memory ("fast"|"balanced"|"low"), backend ("torch"|"torch-eager")

How the shared fields map onto ACE Music:

* ``style`` is the caption (ACE's description of the song).
* ``cot`` "full" or "melody" writes a score (ABC) before the music; "off" does not.
* ``abc`` is followed as a given score, the way ACE makes a cover.
* ``stage`` "plan" stops after the score (ACE's ``music: false``).
* ``backend`` "torch" runs the language model on nanovllm, ACE's CUDA-graph
  runtime; "torch-eager" on plain Transformers, the slow but portable baseline.
* ``memory`` "balanced" sets ACEMUSIC_LOW_VRAM (the language model waits while
  audio renders); "low" also runs the stages one after the other (``--staged``).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _protocol as proto  # noqa: E402

#: Must equal EXPECTED_WORKER_VERSION in app/jobs/worker_proc.py (see yue2_worker.py).
WORKER_VERSION = 2

LM_BACKENDS = {"torch": "nanovllm", "torch-eager": "transformers"}
#: Session files Gokuk has no use for once the song is written: the raw float32
#: recording (about 23 MB a minute), the resume checkpoint and the renderer's
#: working arrays (decoded.npy, overlap.npy, window.npy: about 10 MB more).
DROP_AFTER = ("audio.f32", "state.npz", "*.npy")


class Reporter:
    """ACE session events -> Gokuk ``stage`` events, plus what the song folder needs."""

    def __init__(self, given_score: bool):
        self.started = time.perf_counter()
        self.stage_started = self.started
        self.current = None
        self.given_score = given_score
        self.abc = ""
        self.plan = ""
        self.metadata: dict = {}

    def stage(self, sid: str, label: str, completed=0, total=None, unit=None, status=None) -> None:
        now = time.perf_counter()
        if sid != self.current:
            if self.current:
                proto.emit("stage", id=self.current, label=self.current, completed=0, total=None,
                           unit=None, elapsed=round(now - self.stage_started, 2), status="completed")
            self.current, self.stage_started = sid, now
        proto.emit("stage", id=sid, label=label, completed=completed, total=total, unit=unit,
                   elapsed=round(now - self.stage_started, 2), status=status)

    def on_event(self, event: str, fields: dict) -> None:
        stage = fields.get("stage")
        if event == "abc":
            self.abc = fields.get("text") or self.abc
        elif event == "plan":
            self.plan = fields.get("text") or self.plan
        elif event == "metadata":
            self.metadata = fields.get("metadata") or self.metadata
        if event in ("lm_progress", "stage_end") and stage in ("plan", "abc"):
            sid = "score" if stage == "abc" and self.given_score else "plan"
            self.stage(sid, "Planning score", completed=fields.get("tokens") or 0)
        elif event == "lm_progress" and stage == "music":
            self.stage("sing", "Generating song", completed=fields.get("tokens") or 0, unit="tokens")
        elif event == "generation_progress":
            if stage in ("music", "first_window"):
                self.stage("sing", "Generating song", completed=fields.get("current") or 0,
                           total=fields.get("total"), unit="tokens")
            elif stage == "dit":
                self.stage("synth", "Synthesizing audio", completed=fields.get("current") or 0,
                           total=fields.get("total"))
        elif event == "stage_handoff":
            self.stage("synth", "Synthesizing audio")


def model_args(job: dict, staged: bool):
    """ACE's own model arguments, parsed by ACE's own parser, so its defaults hold."""
    from acemusic.backend import add_model_arguments

    parser = argparse.ArgumentParser()
    add_model_arguments(parser)
    argv = ["--models", job["model_dir"], "--backend", "pytorch",
            "--lm-backend", LM_BACKENDS.get(job.get("backend", "torch"), "nanovllm")]
    if staged:
        argv.append("--staged")
    return parser.parse_args(argv)


def watch_cancel(session, done: threading.Event) -> None:
    """Pass Gokuk's cancel file on to the session: its audio loop and model stop."""
    while not done.wait(0.2):
        if proto.cancelled():
            session.request_cancel()
            return


def run(job: dict) -> int:
    import torch

    output = Path(job["output_dir"])
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(f"Output folder is not empty: {output}")
    output.mkdir(parents=True, exist_ok=True)

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is not available - Gokuk needs an NVIDIA graphics card")
    props = torch.cuda.get_device_properties(0)
    proto.emit("hello", worker="acemusic", torch=torch.__version__, gpu=props.name,
               vram_gib=round(props.total_memory / 2**30, 1))
    # This process only coordinates; the models load in ACE's own processes.
    del torch

    memory = job.get("memory", "balanced")
    staged = memory == "low"
    if memory in ("balanced", "low"):
        os.environ["ACEMUSIC_LOW_VRAM"] = "1"     # inherited by the model processes
    print(f"memory mode: {memory} (staged={staged}), lm backend: "
          f"{LM_BACKENDS.get(job.get('backend', 'torch'))}", file=sys.stderr)

    from acemusic.audio_output import committed_pcm, write_audio
    from acemusic.backend import worker_commands
    from acemusic.host.logging_setup import configure
    from acemusic.options import validate_options
    from acemusic.pipeline import Pipeline
    from acemusic.session import Session
    from acemusic.timeline import SAMPLE_RATE

    configure("cli")
    score = (job.get("abc") or "").strip() or None
    cot = job.get("cot", "full")
    if score and cot == "off":
        raise ValueError("A supplied score needs full or melody planning")
    plan_only = job.get("stage") == "plan"
    options = validate_options(dict(
        caption=job["style"], lyrics=job["lyrics"], seed=job.get("seed"),
        abc=bool(score) or cot != "off", music=not plan_only, score=score,
        cfg_scale=job.get("cfg_scale") or 1, fixed_window=True, streaming=True,
    ))
    (output / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

    reporter = Reporter(given_score=bool(score))
    reporter.stage("load", "Loading model")
    args = model_args(job, staged)
    session = Session(output, options, key="ace")
    emit = session.emit

    def forward(event, **fields):
        emit(event, **fields)
        try:
            reporter.on_event(event, fields)
        except Exception as exc:  # noqa: BLE001 - progress must never stop the song
            print(f"progress skipped: {exc}", file=sys.stderr)

    session.emit = forward
    started = time.perf_counter()
    done = threading.Event()
    threading.Thread(target=watch_cancel, args=(session, done), daemon=True).start()
    pipeline = Pipeline(worker_commands(args), session.directory / "logs", staged=staged)
    try:
        if proto.cancelled():
            raise InterruptedError("Cancelled")
        reporter.stage("plan" if not score else "score", "Planning score")
        pipeline.run(session)
    finally:
        done.set()
        pipeline.close()

    if session.cancelled.is_set() or proto.cancelled():
        raise InterruptedError("Cancelled")
    if session.status != "complete":
        error = next((e["message"] for e in reversed(session.events) if e["event"] == "error"), "")
        raise RuntimeError(f"generation {session.status}: {error}")

    abc = (session.state or {}).get("abc") or reporter.abc or score or ""
    if abc:
        (output / "score.abc").write_text(abc.strip() + "\n", encoding="utf-8")
    state = session.state or {}
    (output / "plan.json").write_text(json.dumps({
        "plan": state.get("plan") or reporter.plan,
        "metadata": state.get("metadata") or reporter.metadata,
        "seed": options["seed"],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    if plan_only:
        if not abc:
            raise RuntimeError("ACE Music wrote no score")
        cleanup(session.directory)
        proto.emit("done", stage="plan", dir=str(output), truncated=False,
                   seconds=round(time.perf_counter() - started, 1))
        return 0

    reporter.stage("decode", "Decoding audio")
    audio = committed_pcm(session.pcm)
    if not len(audio):
        raise ValueError("empty generated audio")
    write_audio(audio, output / "audio.flac", "flac")
    seconds = len(audio) / SAMPLE_RATE
    del audio                                  # release the memory map before the file is deleted
    write_peaks(output / "audio.flac", output / "peaks.json")
    cleanup(session.directory)
    proto.emit("summary", audio_seconds=round(seconds, 2),
               elapsed=round(time.perf_counter() - started, 2), truncated=False)
    proto.emit("done", stage="audio", dir=str(output), audio=str(output / "audio.flac"),
               truncated=False, seconds=round(time.perf_counter() - started, 1))
    return 0


def cleanup(directory: Path) -> None:
    """Keep ACE's events and logs beside the song, drop the bulky working files."""
    for pattern in DROP_AFTER:
        for path in directory.glob(pattern):
            try:
                path.unlink()
            except OSError as exc:      # Windows may still hold a mapped file; harmless
                print(f"kept {path.name}: {exc}", file=sys.stderr)
    shutil.rmtree(directory / "tmp", ignore_errors=True)


def write_peaks(audio: Path, target: Path, points: int = 600) -> None:
    """A tiny waveform summary so the GUI can draw it without numpy."""
    try:
        import numpy as np
        import soundfile as sf

        data, rate = sf.read(str(audio), dtype="float32", always_2d=True)
        mono = np.abs(data).max(axis=1)
        size = max(1, len(mono) // points)
        trimmed = mono[: size * points].reshape(-1, size).max(axis=1)
        target.write_text(json.dumps({"seconds": len(mono) / rate,
                                      "peaks": [round(float(v), 3) for v in trimmed]}))
    except Exception as exc:  # noqa: BLE001 - a missing waveform must not fail the song
        print(f"peaks skipped: {exc}", file=sys.stderr)


def main() -> int:
    proto.claim_stdout()
    try:
        return run(proto.read_job())
    except BaseException as exc:  # noqa: BLE001 - report everything to the window
        message = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, (InterruptedError, KeyboardInterrupt)) or proto.cancelled():
            kind = "cancelled"
        elif isinstance(exc, (FileNotFoundError, ModuleNotFoundError)):
            kind = "missing_files"      # ACE says "No model found in ...", which classify_error misses
        else:
            kind = proto.classify_error(message)
        traceback.print_exc()
        proto.emit("error", kind=kind, message=message)
        return 2 if kind == "cancelled" else 1


if __name__ == "__main__":
    raise SystemExit(main())
