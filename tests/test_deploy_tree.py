"""Guard the host deploy tree in deploy/.

deploy/ is the only copy of the scripts that build and run this fork on the
media host (deploy.sh, the import trigger, the curated collection YAML). The
host runs a git checkout of it, so a broken commit here is a broken deploy the
next time someone runs deploy.sh. These checks are cheap and static: nothing
here talks to Docker, Plex or the host.
"""

from __future__ import annotations

import py_compile
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY = REPO_ROOT / "deploy"
SCRIPTS = sorted(DEPLOY.glob("*.sh"))


def _env_example_keys() -> set[str]:
    keys = set()
    for line in (DEPLOY / ".env.example").read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*([A-Z_][A-Z0-9_]*)=", line)
        if match:
            keys.add(match.group(1))
    return keys


def test_scripts_exist():
    names = {p.name for p in SCRIPTS}
    assert {"deploy.sh", "down.sh", "logs.sh", "ps.sh"} <= names


@pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_scripts_parse(script):
    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)  # nosec B603 B607
    assert result.returncode == 0, result.stderr


def test_env_example_covers_every_variable_deploy_reads_from_env():
    # deploy.sh runs under `set -u` after `source ./.env`, so any ${VAR} it
    # neither assigns itself nor defaults with ${VAR:-...} must come from .env.
    # A fresh host built from .env.example would otherwise die mid-deploy.
    lines = (DEPLOY / "deploy.sh").read_text(encoding="utf-8").splitlines()
    text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    used = set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)\}", text))
    assigned = set(re.findall(r"^\s*([A-Z_][A-Z0-9_]*)=", text, flags=re.MULTILINE))
    missing = sorted(used - assigned - _env_example_keys())
    assert not missing, f".env.example is missing keys deploy.sh requires: {missing}"


def test_branch_name_is_not_hardcoded():
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    assert "--build-arg BRANCH_NAME=nightly" not in text
    assert 'BRANCH_NAME="${BRANCH_NAME:-nightly}"' in text


def test_kometa_ref_is_a_full_sha():
    ref = (DEPLOY / "KOMETA_REF").read_text(encoding="utf-8").strip()
    assert re.fullmatch(r"[0-9a-f]{40}", ref), "KOMETA_REF must pin a full commit SHA"


def test_import_trigger_compiles(tmp_path):
    py_compile.compile(str(DEPLOY / "trigger" / "import_trigger.py"), cfile=str(tmp_path / "t.pyc"), doraise=True)


def test_collections_are_synced_dirs_only():
    # deploy.sh only rsyncs these four dirs; a collection file anywhere else
    # would sit in git and never reach the live config.
    allowed = {"movies", "tv", "playlists", "overlays"}
    present = {p.name for p in (DEPLOY / "collections").iterdir() if p.is_dir()}
    assert present <= allowed, f"unsynced collection dirs: {sorted(present - allowed)}"


def test_no_inline_secrets():
    pattern = re.compile(r"(token|apikey|api_key|password|secret)['\" ]*[:=]['\" ]*[A-Za-z0-9_\-]{12,}", re.IGNORECASE)
    offenders = []
    for path in DEPLOY.rglob("*"):
        if path.is_file() and path.suffix in {".yml", ".yaml", ".txt", ".sh", ".py", ".md", ".example"}:
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{n}")
    assert not offenders, f"possible secret values committed: {offenders}"


def test_deploy_tree_is_kept_out_of_the_image():
    lines = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "deploy" in lines


def test_every_kometa_container_can_tell_the_bridge():
    # Any run that builds collections pushes the live_watch set (scoped runs too), and
    # the import trigger runs scoped rebuilds in its own container. A container started
    # without the bridge env silently skips the push.
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    # kometa-jf is the Jellyfin run: no live_watch push, so no bridge env.
    blocks = [b for b in text.split("docker run -d")[1:] if '"${IMAGE}:local"' in b and "--name kometa-jf" not in b]
    assert len(blocks) >= 2
    for block in blocks:
        assert '-e LB_BRIDGE_URL="${LB_BRIDGE_URL}"' in block, block
        assert '--env-file "${BRIDGE_ENV_FILE}"' in block, block


def test_kometa_jf_is_opt_in_and_guarded():
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    assert 'CONFIG_DIR_JF="${CONFIG_DIR_JF:-}"' in text
    assert "kometa-jf: CONFIG_DIR_JF unset, skipping" in text
    assert "jf_preflight" in text
    preflight = (DEPLOY / "jf-preflight.sh").read_text(encoding="utf-8")
    for key in ("KOMETA_JELLYFIN_URL", "KOMETA_JELLYFIN_TOKEN", "KOMETA_TMDB_APIKEY", "KOMETA_MDBLIST_APIKEY", "KOMETA_RADARR_URL", "KOMETA_RADARR_TOKEN"):
        assert key in preflight
    # Both locks are checked before either container is recreated.
    assert 'require_idle "$RUN_LOCK_JF"' in text
    once = (DEPLOY / "jf-once.sh").read_text(encoding="utf-8")
    assert "jf_preflight" in once
    assert "--name kometa-jf-once" in once and '"$@"' in once
    assert "CONFIG_DIR_JF" in _env_example_keys()


def test_deploy_builds_from_files_that_exist():
    """deploy.sh builds from the fork's own tree. When upstream moved Dockerfile.base under
    docker/ (2026-11), the first prod roll after the sync died at `docker build` because the
    script still pointed at the old path. Every file deploy.sh reads out of $SRC_DIR must exist."""
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    referenced = set(re.findall(r'"\$SRC_DIR/([A-Za-z0-9_./-]+)"', text))
    assert {"docker/Dockerfile.base", "Dockerfile", "VERSION", ".dockerignore"} <= referenced, referenced
    missing = sorted(path for path in referenced if not (REPO_ROOT / path).exists())
    assert not missing, f"deploy.sh reads files the source tree does not have: {missing}"


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync not installed")
def test_sync_keeps_empty_assets_mountpoint(tmp_path):
    # In the Jellyfin config dir, movies/assets is an empty host-side mountpoint for the
    # read-only poster mount. The collection sync must not --delete it.
    script = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    m = re.search(r"rsync -a --delete (.*?)\"collections/", script, re.DOTALL)
    assert m, "collection rsync not found in deploy.sh"
    filters = re.findall(r"--(?:include|exclude|filter)='[^']*'", m.group(1))
    assert "--filter='protect /assets/'" in filters
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src).mkdir()
    (src / "a.yml").write_text("x: 1\n")
    (dst / "assets").mkdir(parents=True)
    args = [f.replace("'", "") for f in filters]
    subprocess.run(["rsync", "-a", "--delete", *args, f"{src}/", f"{dst}/"], check=True)
    assert (dst / "assets").is_dir()
    assert (dst / "a.yml").is_file()


def _preflight(tmp_path, env_lines, jf_dir=None, members=True):
    plex = tmp_path / "plex"
    (plex / "members").mkdir(parents=True, exist_ok=True)
    if members:
        (plex / "members" / "lb-x.yml").write_text("collections: {}\n")
    env = tmp_path / ".env.jf"
    env.write_text("".join(f"{line}\n" for line in env_lines))
    env.chmod(0o600)
    jf = jf_dir if jf_dir is not None else str(tmp_path / "jf")
    cmd = f'source "{DEPLOY / "jf-preflight.sh"}"; jf_preflight'
    return subprocess.run(
        ["bash", "-c", cmd],
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin", "CONFIG_DIR": str(plex), "CONFIG_DIR_JF": jf, "JF_ENV_FILE": str(env)},
    )


GOOD_ENV = [
    "KOMETA_JELLYFIN_URL=http://jf:8096",
    "KOMETA_JELLYFIN_TOKEN=tok1",
    "KOMETA_TMDB_APIKEY=tmdb1",
    "KOMETA_MDBLIST_APIKEY=mdb1",
    "KOMETA_RADARR_URL=http://radarr:7878",
    "KOMETA_RADARR_TOKEN=rad1",
]


def test_jf_preflight_accepts_good_env(tmp_path):
    r = _preflight(tmp_path, GOOD_ENV)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("sub", ["", "/movies"])
def test_jf_preflight_refuses_plex_config_dir(tmp_path, sub):
    r = _preflight(tmp_path, GOOD_ENV, jf_dir=str(tmp_path / "plex") + sub)
    assert r.returncode == 1
    assert "must be separate" in r.stderr


def test_jf_preflight_refuses_quoted_and_missing_without_values(tmp_path):
    env = ['KOMETA_JELLYFIN_URL="http://jf:8096"', "KOMETA_JELLYFIN_TOKEN=", *GOOD_ENV[2:]]
    r = _preflight(tmp_path, env)
    assert r.returncode == 1
    assert "KOMETA_JELLYFIN_TOKEN" in r.stderr
    r = _preflight(tmp_path, ['KOMETA_JELLYFIN_URL="http://jf:8096"', *GOOD_ENV[1:]])
    assert r.returncode == 1
    assert "quotes the value of: KOMETA_JELLYFIN_URL" in r.stderr
    assert "jf:8096" not in r.stderr and "tmdb1" not in r.stderr


def test_jf_preflight_requires_the_stream_fill_radarr(tmp_path):
    r = _preflight(tmp_path, GOOD_ENV[:4])
    assert r.returncode == 1
    assert "KOMETA_RADARR_URL KOMETA_RADARR_TOKEN" in r.stderr
    assert "radarr:7878" not in r.stderr


def test_jf_preflight_refuses_empty_members(tmp_path):
    r = _preflight(tmp_path, GOOD_ENV, members=False)
    assert r.returncode == 1
    assert "members has no" in r.stderr


def test_jf_once_refuses_no_args():
    text = (DEPLOY / "jf-once.sh").read_text(encoding="utf-8")
    guard = text.index("if [[ $# -eq 0 ]]")
    assert guard < text.index("docker run")


def _times_check(plex, jf, gap=None):
    env = {"PATH": "/usr/bin:/bin", "KOMETA_TIMES": plex, "KOMETA_TIMES_JF": jf}
    if gap is not None:
        env["JF_MIN_GAP_MINUTES"] = str(gap)
    cmd = f'source "{DEPLOY / "jf-preflight.sh"}"; jf_times_check'
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=False, env=env)  # nosec B603 B607


@pytest.mark.parametrize(
    ("plex", "jf", "ok"),
    [
        ("08:00,18:00", "08:00", False),  # 12-10: both at 08:00, Letterboxd refused list loads
        ("08:00,18:00", "06:30", False),  # 90 min before the Plex run still overlaps it
        ("08:00,18:00", "03:00", True),  # the default
        ("08:00,23:30", "01:00", False),  # 90 min after 23:30, across midnight
        ("08:00,18:00", "13:00", True),
    ],
)
def test_jf_times_must_clear_the_plex_runs(plex, jf, ok):
    result = _times_check(plex, jf)
    assert (result.returncode == 0) is ok, result.stderr
    if not ok:
        assert "within 180 min of the Plex run" in result.stderr


def test_jf_times_rejects_malformed_and_honours_gap():
    assert "expected HH:MM" in _times_check("08:00", "3am").stderr
    assert _times_check("08:00", "07:00", gap=30).returncode == 0


def test_deploy_runs_the_times_check():
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    assert "jf_times_check" in text
    assert 'KOMETA_TIMES_JF="${KOMETA_TIMES_JF:-03:00}"' in text
