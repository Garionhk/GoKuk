"""Write setup/catalog.json: every file Gokuk Setup downloads, pinned.

Run by the maintainer, never on a user's machine:

    python tools/build_manifest.py              # everything
    python tools/build_manifest.py --only ace   # just these components; the rest of
                                                # catalog.json is kept exactly as it is

Needs Python 3.11+ (tomllib), network access, and ``uv`` on PATH or in
``spike/uv``. What it does:

1. Resolves both Python environments with ``uv pip compile`` for Windows x64 and
   writes the lock files to setup/locks/ (kept in the repo for review).
2. Flattens each lock into one wheel per package: URL, size and sha256, so Setup
   can download them with byte-level progress and verify every one.
3. Pins each model repository to its current commit and records every file's
   size and sha256 (LFS oid) from the HuggingFace API.
4. Downloads the few archives that publish no size/hash we can trust in one call
   (uv, Python runtimes, FFmpeg) and hashes them locally.

The output is deterministic for a given set of upstream releases, so a diff of
catalog.json shows exactly what a new Gokuk release will download.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCKS = ROOT / "setup" / "locks"
CATALOG = ROOT / "setup" / "catalog.json"

UV_VERSION = "0.12.13"
PBS_RELEASE = "20260901"
PY_YUE2 = "3.12.14"
PY_SHEETSAGE = "3.11.16"
YUE2_WHEEL = ("https://github.com/multimodal-art-projection/YuE/releases/download/"
              "yue2-v0.1.6/yue2_infer-0.1.6-py3-none-any.whl")
FFMPEG = ("https://github.com/GyanD/codexffmpeg/releases/download/6.1.1/"
          "ffmpeg-6.1.1-full_build-shared.zip")
# ACE Music V1 Flash: the acemusic package is not on PyPI, so it is pinned to a commit
# of its repository and built from GitHub's tarball of that commit during Setup.
PY_ACE = "3.12.14"
ACE_GIT = "https://github.com/ACE-Music/ACE-Music-V1-Flash"
ACE_COMMIT = "9354d79f0c4bb25ceb14e4a96ebf69d5f9c74c3c"

ENVS = {
    "yue2": {
        "python": PY_YUE2,
        "requirements": [f"yue2-infer @ {YUE2_WHEEL}"],
        "index": "https://download.pytorch.org/whl/cu128",
    },
    "sheetsage": {
        "python": PY_SHEETSAGE,
        # Pinned exactly as m-a-p/SheetSage2 requirements.txt, plus soundfile
        # for reading the uploaded song.
        "requirements": [
            "torch==2.8.0", "torchaudio==2.8.0", "transformers==4.45.2",
            "huggingface-hub==0.36.0", "safetensors==0.5.3", "numpy==1.24.3",
            "scipy==1.13.1", "mir_eval==0.8.2", "pretty_midi==0.2.10", "mido==1.3.3",
            "setuptools==78.1.1", "soundfile==0.13.1",
        ],
        "index": "https://download.pytorch.org/whl/cu128",   # cu128 also covers RTX 50-series (sm_120)
    },
    "acemusic": {
        "python": PY_ACE,
        # It cannot share YuE2's environment: yue2-infer pins numpy 2.2.6, acemusic needs
        # numpy>=2.3, transformers>=5.20 and torch>=2.14. Torch and triton-windows are the
        # pair ACE Music's own Windows extra is checked with; triton lets the DiT's
        # flash-linear-attention kernels and the nanovllm runtime run on Windows.
        "requirements": [
            f"acemusic[pytorch] @ git+{ACE_GIT}@{ACE_COMMIT}",
            "torch==2.14.0", "triton-windows==3.8.0.post29",
            "setuptools>=68",          # builds acemusic from its source during Setup
        ],
        "index": "https://download.pytorch.org/whl/cu130",   # CUDA 13: NVIDIA driver 580 or newer
        "component": "ace",
    },
}

#: HuggingFace repository -> (component, only these paths or None for all).
MODELS = {
    "m-a-p/YuE2-3B": ("song", None),
    "m-a-p/YuE2-Vae": ("song", None),
    "m-a-p/SheetSage2": ("cover", None),
    "m-a-p/MERT-v2-FullSong": ("cover", None),
    "m-a-p/YuE2-Vae-legacy": ("legacy", None),
    # The BF16 language model, DiT and decoder. Gokuk runs the LM on nanovllm (which packs
    # it to 4 bits as it loads) or Transformers (BF16 only), so the drafter and the
    # pre-quantized lm-* folders, for vLLM and MLX, are left out: about 10.5 of 25 GB.
    "ACE-Music/ACE-Music-V1-Flash": ("ace", ("lm/", "dit/", "decoder/", "config.json", "README.md",
                                             "LICENSE", "LICENSE-APACHE-2.0.txt")),
}

COMPONENTS = [
    # uv installs every environment; whichever song model is chosen needs it.
    {"id": "base", "label": "Installer tools", "required": True, "default": True, "hidden": True,
     "detail": "uv, which installs the Python libraries"},
    {"id": "song", "label": "YuE2", "required": False, "default": True, "choice": "model",
     "detail": "Style + lyrics to a finished song with YuE2 (song model)"},
    {"id": "ace", "label": "ACE Music V1 Flash", "required": False, "default": False, "choice": "model",
     "detail": "Style + lyrics to a finished song with ACE Music V1 Flash (song model, needs NVIDIA driver 580+)"},
    {"id": "cover", "label": "Cover maker", "required": False, "default": True,
     "detail": "Turn a recording into a new song with its melody (SheetSage2)"},
    {"id": "legacy", "label": "Benchmark decoder", "required": False, "default": False,
     "detail": "The paper's evaluation decoder - most people never need it"},
]
#: Files in the model repos Gokuk never needs.
MODEL_SKIP_PREFIXES = ("assets/", "render_assets/", "examples/", "benchmarks/")
MODEL_SKIP_SUFFIXES = (".whl", ".md", ".png", ".jpg", ".gif", ".pdf")
MODEL_KEEP = {"README.md", "LICENSE", "THIRD_PARTY_NOTICES.md"}


def uv() -> str:
    found = shutil.which("uv") or str(ROOT / "spike" / "uv" / "uv.exe")
    if not Path(found).exists():
        sys.exit("uv not found: install it or put uv.exe in spike/uv/")
    return found


def _open(url: str):
    # Some mirrors refuse urllib's default User-Agent with a 403.
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "GokukBuild/1.0"}), timeout=120)


def get_json(url: str):
    with _open(url) as r:
        return json.load(r)


def hash_remote(url: str) -> tuple[int, str]:
    digest, size = hashlib.sha256(), 0
    with _open(url) as r:
        while chunk := r.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    print(f"  hashed {url.rsplit('/', 1)[-1]}: {size:,} bytes")
    return size, digest.hexdigest()


def archive(item_id: str, url: str, dest: str, strip: str | None, component: str) -> dict:
    size, sha = hash_remote(url)
    return {"id": item_id, "kind": "archive", "component": component, "url": url,
            "size": size, "sha256": sha, "dest": dest, "strip": strip}


def compile_env(name: str, spec: dict) -> dict:
    LOCKS.mkdir(parents=True, exist_ok=True)
    lock = LOCKS / f"pylock.{name}.toml"
    with tempfile.TemporaryDirectory() as tmp:
        req = Path(tmp) / "requirements.in"
        req.write_text("\n".join(spec["requirements"]) + "\n", encoding="utf-8")
        subprocess.run([
            uv(), "pip", "compile", str(req), "-o", str(lock), "--no-header",
            "--python-version", spec["python"], "--python-platform", "x86_64-pc-windows-msvc",
            "--extra-index-url", spec["index"], "--index-strategy", "unsafe-best-match",
        ], check=True)

    tag = "cp" + "".join(spec["python"].split(".")[:2])
    data = tomllib.loads(lock.read_text(encoding="utf-8"))
    wheels = []
    for package in data["packages"]:
        if "vcs" in package:
            # A git dependency: GitHub's tarball of that exact commit, built during Setup.
            vcs = package["vcs"]
            repo = vcs["url"].removeprefix("git+").split("@")[0].removesuffix(".git")
            url = f"{repo}/archive/{vcs['commit-id']}.tar.gz"
            size, sha = hash_remote(url)
            wheels.append({"name": package["name"], "url": url, "size": size, "sha256": sha,
                           "build": True})
            print(f"  {package['name']}: git {vcs['commit-id'][:10]}, built during Setup")
            continue
        if "archive" in package:
            entry = package["archive"]
            wheels.append({"name": package["name"], "url": entry["url"],
                           "size": entry.get("size") or hash_remote(entry["url"])[0],
                           "sha256": entry["hashes"]["sha256"]})
            continue
        chosen = pick_wheel(package.get("wheels", []), tag)
        if chosen is None:
            # Source-only packages (pretty_midi, mir_eval) are pure Python: Setup
            # builds them offline with the setuptools from this same lock.
            if "sdist" not in package:
                sys.exit(f"No Windows wheel or sdist for {package['name']} {package['version']} ({tag})")
            sdist = package["sdist"]
            wheels.append({"name": package["name"], "url": sdist["url"], "size": sdist["size"],
                           "sha256": sdist["hashes"]["sha256"], "build": True})
            print(f"  {package['name']}: source only, built during Setup")
            continue
        url = chosen["url"].split("#")[0]
        size, sha = chosen.get("size"), chosen.get("hashes", {}).get("sha256")
        if not sha and "#sha256=" in chosen["url"]:
            sha = chosen["url"].split("#sha256=", 1)[1]
        if not size or not sha:
            # The PyTorch index mirrors some small wheels without metadata.
            size, sha = hash_remote(url)
        wheels.append({"name": package["name"], "url": url, "size": size, "sha256": sha})
    component = spec.get("component") or ("song" if name == "yue2" else "cover")
    return {"id": f"env:{name}", "kind": "wheels", "component": component,
            "python": f"runtime/{name}/python.exe", "lock": f"setup/locks/{lock.name}",
            "size": sum(w["size"] for w in wheels), "wheels": wheels}


def pick_wheel(wheels: list[dict], tag: str) -> dict | None:
    """The one wheel a Windows x64 CPython of this version would install.

    Platform wheels beat pure ones: soundfile ships ``py3-none-win_amd64`` with
    libsndfile.dll inside *and* a ``py3-none-any`` without it, and choosing the
    pure one installs a package that cannot load.
    """
    def score(url: str) -> int:
        file = url.rsplit("/", 1)[-1].split("#")[0]
        parts = file[:-4].split("-")
        if not file.endswith(".whl") or len(parts) < 5:
            return 0
        python, abi, platform = parts[-3], parts[-2], parts[-1]
        pythons = python.split(".")
        if platform == "win_amd64":
            if tag in pythons:
                return 5
            if abi == "abi3" and any(p.startswith("cp3") for p in pythons):
                return 4
            if abi == "none" and "py3" in pythons:
                return 3
            return 0
        if platform == "any" and abi == "none":
            return 1
        return 0
    ranked = sorted(wheels, key=lambda w: score(w["url"]), reverse=True)
    return ranked[0] if ranked and score(ranked[0]["url"]) else None


def model(repo_id: str, component: str, only: tuple[str, ...] | None = None) -> dict:
    repo = repo_id.split("/", 1)[1]
    info = get_json(f"https://huggingface.co/api/models/{repo_id}")
    sha = info["sha"]
    tree = get_json(f"https://huggingface.co/api/models/{repo_id}/tree/{sha}?recursive=true")
    files = []
    for entry in tree:
        path = entry["path"]
        if entry["type"] != "file" or path.startswith(MODEL_SKIP_PREFIXES):
            continue
        if only is not None and not any(path == p or (p.endswith("/") and path.startswith(p)) for p in only):
            continue
        if path.endswith(MODEL_SKIP_SUFFIXES) and path not in MODEL_KEEP:
            continue
        lfs = entry.get("lfs") or {}
        files.append({"path": path, "size": entry["size"], "sha256": lfs.get("oid", ""),
                      "url": f"https://huggingface.co/{repo_id}/resolve/{sha}/{path}"})
    print(f"  {repo}@{sha[:10]}: {len(files)} files, {sum(f['size'] for f in files):,} bytes")
    return {"id": f"model:{repo}", "kind": "model", "component": component, "repo": repo_id,
            "revision": sha, "dest": f"models/{repo}", "size": sum(f["size"] for f in files),
            "files": files}


def main() -> None:
    parser = argparse.ArgumentParser(description="Write setup/catalog.json")
    parser.add_argument("--only", nargs="+", metavar="COMPONENT",
                        help="rebuild only the items of these components and keep the others "
                             "exactly as they are in the current catalog.json")
    only = set(parser.parse_args().only or [])
    wanted = (lambda component: component in only) if only else (lambda component: True)

    pbs = "https://github.com/astral-sh/python-build-standalone/releases/download"
    items = []
    print("Models")
    # Models first: they are the biggest downloads, so Setup starts on them.
    for repo, (component, paths) in MODELS.items():
        if wanted(component):
            items.append(model(repo, component, paths))
    print("Archives")
    archives = [
        ("tool:uv", f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/"
         f"uv-x86_64-pc-windows-msvc.zip", "runtime/uv", None, "base"),
        ("python:yue2", f"{pbs}/{PBS_RELEASE}/cpython-{PY_YUE2}%2B{PBS_RELEASE}-"
         f"x86_64-pc-windows-msvc-install_only_stripped.tar.gz", "runtime/yue2", "python", "song"),
        ("python:acemusic", f"{pbs}/{PBS_RELEASE}/cpython-{PY_ACE}%2B{PBS_RELEASE}-"
         f"x86_64-pc-windows-msvc-install_only_stripped.tar.gz", "runtime/acemusic", "python", "ace"),
        ("python:sheetsage", f"{pbs}/{PBS_RELEASE}/cpython-{PY_SHEETSAGE}%2B{PBS_RELEASE}-"
         f"x86_64-pc-windows-msvc-install_only_stripped.tar.gz", "runtime/sheetsage", "python", "cover"),
        ("tool:ffmpeg", FFMPEG, "runtime/ffmpeg", "ffmpeg-6.1.1-full_build-shared", "cover"),
    ]
    items += [archive(*entry) for entry in archives if wanted(entry[4])]
    print("Environments")
    for name, spec in ENVS.items():
        if wanted(spec.get("component") or ("song" if name == "yue2" else "cover")):
            items.append(compile_env(name, spec))

    if only:
        # Keep every other item byte for byte: a partial rebuild must not move the
        # pins of environments that were tested and shipped.
        old = json.loads(CATALOG.read_text(encoding="utf-8"))
        component_of = {entry[0]: entry[4] for entry in archives}
        kept = []
        for item in old["items"]:
            item["component"] = component_of.get(item["id"], item["component"])
            if not wanted(item["component"]):
                kept.append(item)
        order = [i["id"] for i in old["items"]]
        fresh = {i["id"] for i in items}
        items = kept + items
        # Stable order: old items where they were, new ones after the models of their kind.
        rank = {"model": 0, "archive": 1, "wheels": 2}
        items.sort(key=lambda i: (rank[i["kind"]], order.index(i["id"]) if i["id"] in order else len(order)))
        print(f"Rebuilt {len(fresh)} items for {', '.join(sorted(only))}; kept {len(kept)}")

    catalog = {"schema": 1, "components": COMPONENTS, "items": items}
    CATALOG.write_text(json.dumps(catalog, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    total = sum(i["size"] for i in items)
    print(f"Wrote {CATALOG} - {len(items)} items, {total / 2**30:.2f} GiB")


if __name__ == "__main__":
    main()
