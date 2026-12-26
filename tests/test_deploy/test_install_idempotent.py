"""T22a: the deploy/ scripts must be idempotent — re-running them (or resuming
after an interrupted run) must leave the machine in the state a clean install
would: no mode flip, no half-finished artifact accepted, nothing reinstalled,
no package version bumps.

Every test here runs a REAL copy of the script with bash inside tmp_path, with
a fake-command directory first on PATH that logs every call. System paths are
replaced by tmp_path paths and every replacement is asserted. HOME is always
inside tmp_path; no test writes outside it; no test touches the network.
"""

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TIMEOUT = 120

INSTALL_SH = REPO / "deploy" / "install.sh"
DOWNLOAD_SH = REPO / "deploy" / "download-models.sh"
LLAMA_SH = REPO / "deploy" / "install_llama_server.sh"
SD_SH = REPO / "deploy" / "install_sd_cover.sh"
WHISPER_SH = REPO / "deploy" / "install_whisper.sh"

LLAMA_COMMIT = "abeada335e2e78bd3fe63febafab7e900ce75810"
VOICE = "es_ES-sharvard-medium"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _write_fake(bin_dir: Path, name: str, body: str) -> None:
    """Create an executable fake command that bash-sources its body."""
    script = bin_dir / name
    script.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    script.chmod(0o755)


def _run(cmd, env, timeout=TIMEOUT):
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)


def _base_env(fakebin: Path, log: Path, home: Path, **extra) -> dict:
    env = {
        "PATH": f"{fakebin}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "FAKE_LOG": str(log),
    }
    env.update(extra)
    return env


# Fake sudo: drop -u <user>, -H and `env VAR=...` assignments, exec the rest.
FAKE_SUDO_BODY = """
echo "CALL: sudo $*" >> "$FAKE_LOG"
args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -u) shift 2 ;;
    -H) shift ;;
    env) shift; while [[ $# -gt 0 && "$1" == *=* ]]; do shift; done ;;
    *) args+=("$1"); shift ;;
  esac
done
exec "${args[@]}"
"""


# ---------------------------------------------------------------------------
# install.sh harness: copy cut just before Step 1, root check disabled,
# /dev/nvidia probe moved into tmp_path.
# ---------------------------------------------------------------------------


def _install_copy(tmp_path: Path):
    """Return (script_path, repo_dir) for the truncated install.sh copy."""
    repo = tmp_path / "repo"
    deploy = repo / "deploy"
    deploy.mkdir(parents=True, exist_ok=True)
    text = INSTALL_SH.read_text(encoding="utf-8")
    cut = text.index("# Step 1:")
    text = text[:cut]
    root_check = "if [[ $EUID -ne 0 ]]; then"
    assert root_check in text, "root check not found in install.sh"
    text = text.replace(root_check, "if false; then")
    assert "/dev/nvidia" in text, "/dev/nvidia probe not found in install.sh"
    text = text.replace("/dev/nvidia", str(tmp_path / "fake-dev" / "nvidia"))
    assert "/dev/nvidia" not in text, "the /dev/nvidia replacement did not apply"
    script = deploy / "install.sh"
    script.write_text(text, encoding="utf-8")
    return script, repo


def _install_env(tmp_path: Path) -> dict:
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    _write_fake(
        fakebin,
        "getent",
        f"""
echo "CALL: getent $*" >> "$FAKE_LOG"
if [[ "${{1:-}}" == "passwd" ]]; then
  echo "story:x:1000:1000::{home}:/bin/bash"
fi
""",
    )
    _write_fake(fakebin, "chown", 'echo "CALL: chown $*" >> "$FAKE_LOG"\n')
    _write_fake(
        fakebin,
        "nvidia-smi",
        """
echo "CALL: nvidia-smi" >> "$FAKE_LOG"
[[ -e "$FAKE_GPU_MARKER" ]] && exit 0
exit 1
""",
    )
    return _base_env(
        fakebin, log, home, FAKE_GPU_MARKER=str(tmp_path / "fake-dev" / "nvidia0")
    )


def _install_run(tmp_path: Path, args=(), env=None):
    script, repo = _install_copy(tmp_path)
    env_file = repo / ".env"
    if not env_file.exists():
        env_file.write_text("INSTALL_USER=ari\n", encoding="utf-8")
    if env is None:
        env = _install_env(tmp_path)
    result = _run(["bash", str(script), *args], env)
    return result, env_file, tmp_path / "calls.log"


def _make_gpu_visible(tmp_path: Path) -> None:
    dev = tmp_path / "fake-dev"
    dev.mkdir(exist_ok=True)
    (dev / "nvidia0").write_text("")


# ---------------------------------------------------------------------------
# Case 1: AI mode is remembered
# ---------------------------------------------------------------------------


class TestAiModeRemembered:
    def test_no_ai_then_rerun_with_gpu_stays_off(self, tmp_path):
        result, env_file, _ = _install_run(tmp_path, ["--no-ai"])
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=0" in env_file.read_text()
        _make_gpu_visible(tmp_path)
        result = _install_run(tmp_path, env=_install_env(tmp_path))[0]
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=0" in env_file.read_text()

    def test_ai_then_rerun_without_gpu_stays_on(self, tmp_path):
        result, env_file, _ = _install_run(tmp_path, ["--ai"])
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=1" in env_file.read_text()
        result = _install_run(tmp_path, env=_install_env(tmp_path))[0]
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=1" in env_file.read_text()

    def test_ai_after_no_ai_switches_to_on(self, tmp_path):
        result, env_file, _ = _install_run(tmp_path, ["--no-ai"])
        assert result.returncode == 0, result.stderr
        result = _install_run(tmp_path, ["--ai"], env=_install_env(tmp_path))[0]
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=1" in env_file.read_text()

    def test_weird_saved_value_is_ignored_and_autodetected(self, tmp_path):
        script, repo = _install_copy(tmp_path)
        env_file = repo / ".env"
        env_file.write_text("INSTALL_USER=ari\nSTORYBOT_AI=yes\n")
        env = _install_env(tmp_path)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=0" in env_file.read_text()
        _make_gpu_visible(tmp_path)
        env_file.write_text("INSTALL_USER=ari\nSTORYBOT_AI=yes\n")
        result = _run(["bash", str(script)], _install_env(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "STORYBOT_AI=1" in env_file.read_text()

    def test_saved_value_is_announced(self, tmp_path):
        script, repo = _install_copy(tmp_path)
        (repo / ".env").write_text("INSTALL_USER=ari\nSTORYBOT_AI=0\n")
        result = _run(["bash", str(script)], _install_env(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "--ai / --no-ai" in result.stdout


# ---------------------------------------------------------------------------
# Case 2: dev mode is remembered
# ---------------------------------------------------------------------------


class TestDevModeRemembered:
    def test_dev_then_rerun_stays_in_dev(self, tmp_path):
        result, env_file, _ = _install_run(tmp_path, ["--dev"])
        assert result.returncode == 0, result.stderr
        assert "INSTALL_DEV=1" in env_file.read_text()
        assert "Dev mode: true" in result.stdout
        result = _install_run(tmp_path, env=_install_env(tmp_path))[0]
        assert result.returncode == 0, result.stderr
        assert "Dev mode: true" in result.stdout
        assert "INSTALL_DEV=1" in env_file.read_text()

    def test_no_dev_clears_it(self, tmp_path):
        result, env_file, _ = _install_run(tmp_path, ["--dev"])
        assert result.returncode == 0, result.stderr
        result = _install_run(tmp_path, ["--no-dev"], env=_install_env(tmp_path))[0]
        assert result.returncode == 0, result.stderr
        assert "INSTALL_DEV=0" in env_file.read_text()
        assert "Dev mode: false" in result.stdout

    def test_never_used_means_no_install_dev_line(self, tmp_path):
        result, env_file, _ = _install_run(tmp_path)
        assert result.returncode == 0, result.stderr
        assert "INSTALL_DEV" not in env_file.read_text()


# ---------------------------------------------------------------------------
# Case 3: env file without trailing newline
# ---------------------------------------------------------------------------


class TestEnvFileSafeWrite:
    def test_no_trailing_newline_keeps_install_user_and_is_stable(self, tmp_path):
        script, repo = _install_copy(tmp_path)
        env_file = repo / ".env"
        env_file.write_text("INSTALL_USER=ari\nOTHER=xyz")  # sin salto final
        env = _install_env(tmp_path)
        result = _run(["bash", str(script), "--no-ai"], env)
        assert result.returncode == 0, result.stderr
        first = env_file.read_bytes()
        assert b"INSTALL_USER=ari\n" in first, "INSTALL_USER was corrupted"
        assert b"OTHER=xyz" in first, "foreign lines were lost"
        assert b"STORYBOT_AI=0" in first
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert env_file.read_bytes() == first, "two runs must give an identical file"


# ---------------------------------------------------------------------------
# Case 4: download-models.sh
# ---------------------------------------------------------------------------

FAKE_CURL_BODY = """
echo "CALL: curl $*" >> "$FAKE_LOG"
dest=""
url=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -o) dest="$2"; shift 2 ;;
    -fL|-f|-s|-S|-L) shift ;;
    http*) url="$1"; shift ;;
    *) shift ;;
  esac
done
[[ -n "${FAKE_CURL_FAIL:-}" ]] && exit 22
case "$url" in
  *.onnx.json)
    printf '{"name":"es_ES-sharvard-medium","language":{"code":"es_ES"}}\\n' > "$dest"
    ;;
  *.onnx)
    if [[ "${FAKE_CURL_ONNX:-ok}" == "short" ]]; then
      printf 'not-a-model' > "$dest"
    else
      truncate -s "${FAKE_CURL_ONNX_BYTES:-2000}" "$dest"
    fi
    ;;
esac
"""


def _download_harness(tmp_path: Path):
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()
    _write_fake(fakebin, "curl", FAKE_CURL_BODY)
    script = tmp_path / "download-models.sh"
    script.write_text(DOWNLOAD_SH.read_text(encoding="utf-8"), encoding="utf-8")
    dest = tmp_path / "piper"
    env = _base_env(fakebin, log, tmp_path, MIN_ONNX_BYTES="1000")
    return script, dest, log, env


def _valid_json(dest: Path) -> None:
    dest.write_text('{"name":"es_ES-sharvard-medium"}\n', encoding="utf-8")


class TestDownloadModelsIdempotent:
    def test_http_error_leaves_no_final_files(self, tmp_path):
        script, dest, log, env = _download_harness(tmp_path)
        env["FAKE_CURL_FAIL"] = "1"
        result = _run(["bash", str(script), str(dest)], env)
        assert result.returncode != 0
        assert not (dest / f"{VOICE}.onnx").exists()
        assert not (dest / f"{VOICE}.onnx.json").exists()
        assert not list(dest.glob("*.part"))

    def test_error_page_with_exit_zero_is_rejected(self, tmp_path):
        script, dest, log, env = _download_harness(tmp_path)
        env["FAKE_CURL_ONNX"] = "short"
        result = _run(["bash", str(script), str(dest)], env)
        assert result.returncode != 0
        assert not (dest / f"{VOICE}.onnx").exists()
        assert not list(dest.glob("*.part"))

    def test_existing_short_onnx_is_redownloaded(self, tmp_path):
        script, dest, log, env = _download_harness(tmp_path)
        dest.mkdir(parents=True)
        (dest / f"{VOICE}.onnx").write_bytes(b"x" * 500)
        _valid_json(dest / f"{VOICE}.onnx.json")
        result = _run(["bash", str(script), str(dest)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert calls.count("CALL: curl") == 1
        assert f"{VOICE}.onnx " in calls or calls.rstrip().endswith(f"{VOICE}.onnx")
        assert (dest / f"{VOICE}.onnx").stat().st_size == 2000

    def test_both_valid_means_no_curl(self, tmp_path):
        script, dest, log, env = _download_harness(tmp_path)
        dest.mkdir(parents=True)
        (dest / f"{VOICE}.onnx").write_bytes(b"x" * 2000)
        _valid_json(dest / f"{VOICE}.onnx.json")
        result = _run(["bash", str(script), str(dest)], env)
        assert result.returncode == 0, result.stderr
        assert "CALL: curl" not in log.read_text()

    def test_only_missing_json_is_downloaded(self, tmp_path):
        script, dest, log, env = _download_harness(tmp_path)
        dest.mkdir(parents=True)
        (dest / f"{VOICE}.onnx").write_bytes(b"x" * 2000)
        result = _run(["bash", str(script), str(dest)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert calls.count("CALL: curl") == 1
        assert f"{VOICE}.onnx.json" in calls
        assert (dest / f"{VOICE}.onnx.json").exists()


# ---------------------------------------------------------------------------
# install_llama_server.sh harness
# ---------------------------------------------------------------------------


def _llama_harness(tmp_path: Path):
    home = tmp_path / "subst-home"
    home.mkdir(exist_ok=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()
    text = LLAMA_SH.read_text(encoding="utf-8")
    # Substituted paths deliberately avoid containing the original strings as
    # substrings, so "old not in text" proves every replacement applied.
    subs = {
        "/home/$TARGET_USER": str(tmp_path / "subst-home"),
        "/var/swapfile": str(tmp_path / "subst-var-swapfile"),
        "/etc/fstab": str(tmp_path / "subst-etc-fstab"),
        "/etc/systemd/system": str(tmp_path / "subst-etc-systemd-system"),
    }
    for old, new in subs.items():
        assert old in text, f"expected {old} in install_llama_server.sh"
        text = text.replace(old, new)
    for old in subs:
        assert old not in text, f"the {old} replacement did not apply"
    script = tmp_path / "install_llama_server.sh"
    script.write_text(text, encoding="utf-8")

    _write_fake(fakebin, "id", 'echo "CALL: id $*" >> "$FAKE_LOG"\necho 0\n')
    _write_fake(fakebin, "sudo", FAKE_SUDO_BODY)
    _write_fake(
        fakebin,
        "swapon",
        """
echo "CALL: swapon $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--show" ]]; then
  [[ -e "$FAKE_SWAP_STATE" ]] && cat "$FAKE_SWAP_STATE"
  exit 0
fi
echo "$1" >> "$FAKE_SWAP_STATE"
""",
    )
    _write_fake(
        fakebin,
        "swaplabel",
        """
echo "CALL: swaplabel $*" >> "$FAKE_LOG"
grep -q "swap-signature" "$1" 2>/dev/null
""",
    )
    _write_fake(
        fakebin,
        "fallocate",
        """
echo "CALL: fallocate $*" >> "$FAKE_LOG"
file=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -l) shift 2 ;;
    *) file="$1"; shift ;;
  esac
done
: > "$file"
""",
    )
    _write_fake(
        fakebin,
        "mkswap",
        'echo "CALL: mkswap $*" >> "$FAKE_LOG"\necho "swap-signature fake" >> "$1"\n',
    )
    _write_fake(
        fakebin,
        "git",
        """
echo "CALL: git $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "clone" ]]; then
  dir="${!#}"
  # Like the real git: clone refuses a destination that exists and is not empty.
  if [[ -d "$dir" && -n "$(ls -A "$dir" 2>/dev/null)" ]]; then
    exit 128
  fi
  mkdir -p "$dir/.git"
  exit 0
fi
if [[ "${1:-}" == "-C" ]]; then
  sub="${3:-}"
  if [[ "$sub" == "rev-parse" ]]; then
    if [[ "${4:-}" == "--verify" ]]; then
      [[ "${FAKE_GIT_REVPARSE_RC:-0}" == "0" ]] || exit 128
    fi
    echo "${FAKE_GIT_HEAD:-0000}"
    exit 0
  fi
  if [[ "$sub" == "checkout" ]]; then
    exit "${FAKE_GIT_CHECKOUT_RC:-0}"
  fi
fi
exit 0
""",
    )
    _write_fake(
        fakebin,
        "cmake",
        """
echo "CALL: cmake $*" >> "$FAKE_LOG"
bdir=""
prev=""
for a in "$@"; do
  [[ "$prev" == "-B" ]] && bdir="$a"
  prev="$a"
done
if [[ -n "$bdir" ]]; then
  mkdir -p "$bdir/bin"
  # Like the real make: an existing binary looks up to date and is NOT
  # relinked, so a broken one must be deleted by the script before building.
  if [[ -e "$bdir/bin/llama-server" ]]; then
    exit 0
  fi
  cat > "$bdir/bin/llama-server" <<'EOS'
#!/bin/bash
echo "CALL: llama-server $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--help" ]]; then
  echo "--port PORT"
  echo "--load-mode MODE"
  exit "${FAKE_LLAMA_HELP_RC:-0}"
fi
exit 0
EOS
  chmod +x "$bdir/bin/llama-server"
fi
""",
    )
    _write_fake(
        fakebin,
        "uvx",
        """
echo "CALL: uvx $*" >> "$FAKE_LOG"
prev=""
dir=""
for a in "$@"; do
  [[ "$prev" == "--local-dir" ]] && dir="$a"
  prev="$a"
done
if [[ -n "$dir" ]]; then
  mkdir -p "$dir"
  for a in "$@"; do
    [[ "$a" == *.gguf ]] && truncate -s 2100000000 "$dir/$a"
  done
fi
exit 0
""",
    )
    _write_fake(
        fakebin,
        "systemctl",
        """
echo "CALL: systemctl $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "is-active" ]]; then
  exit 1
fi
exit 0
""",
    )
    _write_fake(
        fakebin,
        "install",
        """
echo "CALL: install $*" >> "$FAKE_LOG"
src="${@: -2:1}"
dst="${@: -1}"
mkdir -p "$(dirname "$dst")"
cp "$src" "$dst"
""",
    )
    _write_fake(
        fakebin,
        "nvpmodel",
        'echo "CALL: nvpmodel $*" >> "$FAKE_LOG"\necho "NV Power Mode: MAXN"\n',
    )
    env = _base_env(
        fakebin,
        log,
        home,
        TARGET_USER="story",
        FAKE_SWAP_STATE=str(tmp_path / "swap.state"),
    )
    return script, env, log, home


def _llama_paths(tmp_path: Path) -> dict:
    """The tmp_path stand-ins for the system paths the harness substitutes."""
    return {
        "home": tmp_path / "subst-home",
        "swapfile": tmp_path / "subst-var-swapfile",
        "fstab": tmp_path / "subst-etc-fstab",
        "unit_dir": tmp_path / "subst-etc-systemd-system",
    }


WORKING_LLAMA_STUB = """#!/bin/bash
echo "CALL: llama-server $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--help" ]]; then
  echo "--port PORT"
  echo "--load-mode MODE"
  exit 0
fi
exit 0
"""


def _llama_good_state(home: Path) -> None:
    """A fully-installed llama dir: clone at the pinned commit, working binary,
    model big enough. Only the step under test should do anything."""
    llama = home / "llama.cpp"
    (llama / ".git").mkdir(parents=True)
    bin_dir = llama / "build" / "bin"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "llama-server"
    stub.write_text(WORKING_LLAMA_STUB, encoding="utf-8")
    stub.chmod(0o755)
    model_dir = llama / "models" / "Qwen3.5-4B-GGUF"
    model_dir.mkdir(parents=True)
    with open(model_dir / "Qwen3.5-4B-Q4_K_M.gguf", "wb") as fh:
        fh.truncate(2100000000)


class TestSwapIdempotent:
    def test_file_without_signature_is_recreated(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        paths = _llama_paths(tmp_path)
        swapfile = paths["swapfile"]
        swapfile.write_text("garbage, no signature")
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: fallocate" in calls
        assert "CALL: mkswap" in calls
        assert "swap-signature" in swapfile.read_text()
        assert not Path(str(swapfile) + ".new").exists()
        assert "Swapfile created and activated" in result.stdout

    def test_file_with_signature_is_not_recreated(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        swapfile = _llama_paths(tmp_path)["swapfile"]
        swapfile.write_text("swap-signature ok")
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: fallocate" not in calls
        assert "CALL: mkswap" not in calls

    def test_active_swap_without_fstab_line_gets_one(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        paths = _llama_paths(tmp_path)
        swapfile = paths["swapfile"]
        swapfile.write_text("swap-signature ok")
        (tmp_path / "swap.state").write_text(f"{swapfile} none swap sw 0 0\n")
        fstab = paths["fstab"]
        fstab.write_text("# some comment\n")
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert f"{swapfile} none swap sw 0 0" in fstab.read_text()

    def test_two_runs_give_a_single_fstab_line(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        paths = _llama_paths(tmp_path)
        swapfile = paths["swapfile"]
        swapfile.write_text("swap-signature ok")
        (tmp_path / "swap.state").write_text(f"{swapfile} none swap sw 0 0\n")
        fstab = paths["fstab"]
        fstab.write_text("")
        assert _run(["bash", str(script)], env).returncode == 0
        assert _run(["bash", str(script)], env).returncode == 0
        fstab_text = fstab.read_text()
        assert fstab_text.count(f"{swapfile} none swap sw 0 0") == 1

    def test_fstab_without_trailing_newline_does_not_glue_lines(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        paths = _llama_paths(tmp_path)
        swapfile = paths["swapfile"]
        swapfile.write_text("swap-signature ok")
        (tmp_path / "swap.state").write_text(f"{swapfile} none swap sw 0 0\n")
        fstab = paths["fstab"]
        fstab.write_text("UUID=abc / ext4 defaults 0 1")  # sin salto final
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert fstab.read_text().splitlines() == [
            "UUID=abc / ext4 defaults 0 1",
            f"{swapfile} none swap sw 0 0",
        ]

    def test_existing_fstab_entry_leaves_file_byte_identical(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        paths = _llama_paths(tmp_path)
        swapfile = paths["swapfile"]
        swapfile.write_text("swap-signature ok")
        (tmp_path / "swap.state").write_text(f"{swapfile} none swap sw 0 0\n")
        fstab = paths["fstab"]
        # Entry already present, no trailing newline: nothing must be touched.
        fstab.write_text(f"{swapfile} none swap sw 0 0")
        before = fstab.read_bytes()
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert (
            fstab.read_bytes() == before
        ), "fstab must stay byte-identical when the entry already exists"


class TestLlamaIdempotent:
    def test_broken_clone_is_moved_aside_and_recloned(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        llama = home / "llama.cpp"
        (llama / ".git").mkdir(parents=True)
        env["FAKE_GIT_REVPARSE_RC"] = "128"
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert (home / "llama.cpp.broken").exists()
        assert (llama / ".git").exists()
        calls = log.read_text()
        assert "CALL: git clone" in calls
        assert "CALL: cmake" in calls

    def test_clone_at_other_commit_without_binary_checks_out(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        llama = home / "llama.cpp"
        (llama / ".git").mkdir(parents=True)
        env["FAKE_GIT_HEAD"] = "1111111111111111111111111111111111111111"
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: git clone" not in calls
        assert LLAMA_COMMIT in calls
        assert "CALL: cmake" in calls

    def test_broken_binary_is_rebuilt(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        llama = home / "llama.cpp"
        (llama / ".git").mkdir(parents=True)
        bin_dir = llama / "build" / "bin"
        bin_dir.mkdir(parents=True)
        stub = bin_dir / "llama-server"
        stub.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        env["FAKE_GIT_HEAD"] = LLAMA_COMMIT
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert not (home / "llama.cpp.broken").exists()
        assert "CALL: cmake" in log.read_text()

    def test_broken_binary_removed_before_build(self, tmp_path):
        # make sees an existing binary as up to date and does not relink it,
        # so the script must delete the broken one before building. The fake
        # cmake never overwrites an existing binary, like the real one.
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        env["FAKE_GIT_HEAD"] = LLAMA_COMMIT
        stub = home / "llama.cpp" / "build" / "bin" / "llama-server"
        stub.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert "CALL: cmake" in log.read_text()
        check = _run([str(stub), "--help"], env)
        assert check.returncode == 0, "binary was not rebuilt"

    def test_help_and_rev_parse_run_as_user(self, tmp_path):
        # The binary belongs to the target user: running --help (or git) as
        # root without its LD_LIBRARY_PATH fails. Every call must go through
        # sudo -u, visible in the log. The binary is broken so the script
        # reaches the rev-parse HEAD comparison too.
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        env["FAKE_GIT_HEAD"] = LLAMA_COMMIT
        stub = home / "llama.cpp" / "build" / "bin" / "llama-server"
        stub.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert re.search(r"CALL: sudo .*llama-server --help", calls), calls
        assert re.search(r"CALL: sudo .*rev-parse HEAD", calls), calls
        # Step 7 must reuse the same shared help function, not call the
        # binary directly.
        text = LLAMA_SH.read_text(encoding="utf-8")
        assert '"$("$SERVER_BIN" --help' not in text

    def test_all_good_does_nothing(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        env["FAKE_GIT_HEAD"] = LLAMA_COMMIT
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: git clone" not in calls
        assert "CALL: cmake" not in calls
        assert "CALL: uvx" not in calls

    def test_long_help_picks_load_mode(self, tmp_path):
        script, env, log, home = _llama_harness(tmp_path)
        _llama_good_state(home)
        env["FAKE_GIT_HEAD"] = LLAMA_COMMIT
        # More than 200 KB of help with the match on the FIRST line: with
        # `set -o pipefail`, `--help | grep -q` dies with SIGPIPE and the
        # script would wrongly fall back to --no-mmap.
        stub = home / "llama.cpp" / "build" / "bin" / "llama-server"
        stub.write_text(
            """#!/bin/bash
echo "CALL: llama-server $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--help" ]]; then
  echo "--port 8080"
  echo "--load-mode none"
  head -c 210000 /dev/zero | tr '\\0' 'x'
  exit 0
fi
exit 0
""",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        (tmp_path / "llama-server.service").write_text(
            (REPO / "deploy" / "llama-server.service").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        unit = _llama_paths(tmp_path)["unit_dir"] / "llama-server.service"
        assert unit.exists()
        unit_text = unit.read_text()
        # The template's header comment mentions --no-mmap; check the flag as
        # it appears in the rendered ExecStart (followed by --cache-ram).
        assert "--load-mode none --cache-ram" in unit_text
        assert "--no-mmap --cache-ram" not in unit_text


# ---------------------------------------------------------------------------
# install_whisper.sh harness
# ---------------------------------------------------------------------------

WORKING_WHISPER_STUB = """#!/bin/bash
echo "CALL: whisper-cli $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--help" ]]; then
  echo "  --model FILE"
  exit 0
fi
exit 0
"""


def _whisper_harness(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()
    script = tmp_path / "install_whisper.sh"
    script.write_text(WHISPER_SH.read_text(encoding="utf-8"), encoding="utf-8")
    _write_fake(
        fakebin,
        "git",
        """
echo "CALL: git $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "clone" ]]; then
  dir="${!#}"
  # Like the real git: clone refuses a destination that exists and is not empty.
  if [[ -d "$dir" && -n "$(ls -A "$dir" 2>/dev/null)" ]]; then
    exit 128
  fi
  mkdir -p "$dir/.git" "$dir/models"
  cat > "$dir/models/download-ggml-model.sh" <<'EOS'
#!/bin/bash
echo "CALL: download-ggml-model $*" >> "$FAKE_LOG"
dir="$(cd "$(dirname "$0")/.." && pwd)"
truncate -s "${FAKE_WHISPER_MODEL_BYTES:-487601967}" "$dir/models/ggml-$1.bin"
EOS
  chmod +x "$dir/models/download-ggml-model.sh"
  exit 0
fi
if [[ "${1:-}" == "-C" ]]; then
  if [[ "${3:-}" == "rev-parse" ]]; then
    [[ "${FAKE_GIT_REVPARSE_RC:-0}" == "0" ]] || exit 128
  fi
fi
exit 0
""",
    )
    _write_fake(
        fakebin,
        "cmake",
        """
echo "CALL: cmake $*" >> "$FAKE_LOG"
bdir=""
prev=""
for a in "$@"; do
  [[ "$prev" == "-B" ]] && bdir="$a"
  prev="$a"
done
if [[ -n "$bdir" ]]; then
  mkdir -p "$bdir/bin"
  cat > "$bdir/bin/whisper-cli" <<'EOS'
#!/bin/bash
echo "CALL: whisper-cli $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--help" ]]; then
  echo "  --model FILE"
  exit "${FAKE_WHELP_RC:-0}"
fi
exit 0
EOS
  chmod +x "$bdir/bin/whisper-cli"
fi
""",
    )
    env = _base_env(fakebin, log, home)
    return script, env, log, home


def _whisper_good_state(home: Path, model_bytes: int = 487601967) -> None:
    w = home / "whisper.cpp"
    (w / ".git").mkdir(parents=True)
    (w / "models").mkdir(exist_ok=True)
    # The fake git clone ships this downloader; a pre-existing clone needs it
    # too so the re-download path works.
    dl = w / "models" / "download-ggml-model.sh"
    dl.write_text(
        "#!/bin/bash\n"
        'echo "CALL: download-ggml-model $*" >> "$FAKE_LOG"\n'
        'dir="$(cd "$(dirname "$0")/.." && pwd)"\n'
        'truncate -s "${FAKE_WHISPER_MODEL_BYTES:-487601967}" "$dir/models/ggml-$1.bin"\n',
        encoding="utf-8",
    )
    dl.chmod(0o755)
    bin_dir = w / "build" / "bin"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "whisper-cli"
    stub.write_text(WORKING_WHISPER_STUB, encoding="utf-8")
    stub.chmod(0o755)
    with open(w / "models" / "ggml-small.bin", "wb") as fh:
        fh.truncate(model_bytes)


class TestWhisperIdempotent:
    def test_broken_clone_is_moved_aside_and_recloned(self, tmp_path):
        script, env, log, home = _whisper_harness(tmp_path)
        w = home / "whisper.cpp"
        (w / ".git").mkdir(parents=True)
        env["FAKE_GIT_REVPARSE_RC"] = "128"
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert (home / "whisper.cpp.broken").exists()
        calls = log.read_text()
        assert "CALL: git clone" in calls
        assert "CALL: cmake" in calls
        assert "CALL: download-ggml-model" in calls

    def test_leftover_tmp_dir_does_not_break_clone(self, tmp_path):
        # A $WHISPER_DIR.tmp left by an interrupted run must not make git
        # clone fail forever: clone_fresh removes it first.
        script, env, log, home = _whisper_harness(tmp_path)
        leftover = home / "whisper.cpp.tmp"
        leftover.mkdir(parents=True)
        (leftover / "junk").write_text("x", encoding="utf-8")
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert (home / "whisper.cpp" / ".git").exists()
        assert not leftover.exists()

    def test_dir_without_git_is_moved_aside(self, tmp_path):
        # $WHISPER_DIR existing WITHOUT .git: a plain mv would put the fresh
        # clone INSIDE it. It must be moved aside to .broken like a broken
        # clone.
        script, env, log, home = _whisper_harness(tmp_path)
        w = home / "whisper.cpp"
        w.mkdir(parents=True)
        (w / "stray").write_text("x", encoding="utf-8")
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert (home / "whisper.cpp.broken").exists()
        assert (w / ".git").exists()
        assert not (w / "whisper.cpp.tmp").exists()

    def test_broken_binary_is_rebuilt(self, tmp_path):
        script, env, log, home = _whisper_harness(tmp_path)
        _whisper_good_state(home)
        stub = home / "whisper.cpp" / "build" / "bin" / "whisper-cli"
        stub.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        env["FAKE_WHELP_RC"] = "1"
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert not (home / "whisper.cpp.broken").exists()
        assert "CALL: cmake" in log.read_text()

    def test_450mb_model_is_redownloaded(self, tmp_path):
        script, env, log, home = _whisper_harness(tmp_path)
        _whisper_good_state(home, model_bytes=450000000)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        assert "CALL: download-ggml-model" in log.read_text()
        model = home / "whisper.cpp" / "models" / "ggml-small.bin"
        assert model.stat().st_size == 487601967

    def test_all_good_does_nothing(self, tmp_path):
        script, env, log, home = _whisper_harness(tmp_path)
        _whisper_good_state(home)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: git clone" not in calls
        assert "CALL: cmake" not in calls
        assert "CALL: download-ggml-model" not in calls


# ---------------------------------------------------------------------------
# install_sd_cover.sh harness
# ---------------------------------------------------------------------------

SD_MODEL_FILES = [
    "model_index.json",
    "scheduler/scheduler_config.json",
    "tokenizer/vocab.json",
    "tokenizer/merges.txt",
    "text_encoder/config.json",
    "text_encoder/model.safetensors",
    "unet/config.json",
    "unet/diffusion_pytorch_model.safetensors",
    "vae/config.json",
    "vae/diffusion_pytorch_model.safetensors",
]


def _sd_harness(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    log.touch()
    script = tmp_path / "install_sd_cover.sh"
    script.write_text(SD_SH.read_text(encoding="utf-8"), encoding="utf-8")
    _write_fake(fakebin, "sudo", FAKE_SUDO_BODY)
    _write_fake(fakebin, "apt-get", 'echo "CALL: apt-get $*" >> "$FAKE_LOG"\n')
    _write_fake(fakebin, "dpkg", 'echo "CALL: dpkg $*" >> "$FAKE_LOG"\nexit 1\n')
    _write_fake(fakebin, "wget", 'echo "CALL: wget $*" >> "$FAKE_LOG"\n')
    _write_fake(fakebin, "git", 'echo "CALL: git $*" >> "$FAKE_LOG"\n')
    _write_fake(
        fakebin,
        "uv",
        """
echo "CALL: uv $*" >> "$FAKE_LOG"
if [[ "${1:-}" == "--version" ]]; then
  echo "uv 0.5.0"
  exit 0
fi
if [[ "${1:-}" == "venv" ]]; then
  dir="$2"
  mkdir -p "$dir/bin"
  printf '#!/bin/bash\\nexit 0\\n' > "$dir/bin/python"
  chmod +x "$dir/bin/python"
  exit 0
fi
""",
    )
    _write_fake(
        fakebin,
        "uvx",
        """
echo "CALL: uvx $*" >> "$FAKE_LOG"
prev=""
dir=""
for a in "$@"; do
  [[ "$prev" == "--local-dir" ]] && dir="$a"
  prev="$a"
done
if [[ -n "$dir" ]]; then
  mkdir -p "$dir"
  touch "$dir/dummy.safetensors"
fi
""",
    )
    env = _base_env(fakebin, log, home)
    return script, env, log, home


def _sd_good_state(
    home: Path,
    *,
    skip_sd_files=(),
    lora_empty: bool = False,
    broken_venv: bool = False,
) -> None:
    sd = home / "sd-cover"
    models = sd / "models"
    sd_model = models / "stable-diffusion-v1-5"
    for rel in SD_MODEL_FILES:
        if rel in skip_sd_files:
            continue
        path = sd_model / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    lcm = models / "lcm-lora-sdv1-5"
    lcm.mkdir(parents=True, exist_ok=True)
    if not lora_empty:
        (lcm / "pytorch_lora_weights.safetensors").write_text("x", encoding="utf-8")
    lineart = models / "lineart-loras"
    for name in ("coloringbook-redmond-sd15", "sketch-sd15"):
        d = lineart / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "lora.safetensors").write_text("x", encoding="utf-8")
    fused = models / "sd15-storybot-fused"
    fused.mkdir(parents=True, exist_ok=True)
    (fused / "model_index.json").write_text("{}", encoding="utf-8")
    venv_bin = sd / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    py = venv_bin / "python"
    py.write_text("#!/bin/bash\nexit 1\n" if broken_venv else "#!/bin/bash\nexit 0\n")
    py.chmod(0o755)


class TestSdCoverIdempotent:
    def test_empty_lora_folder_is_downloaded(self, tmp_path):
        script, env, log, home = _sd_harness(tmp_path)
        _sd_good_state(home, lora_empty=True)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: uvx" in calls
        assert "lcm-lora-sdv1-5" in calls

    def test_missing_vae_is_downloaded(self, tmp_path):
        script, env, log, home = _sd_harness(tmp_path)
        _sd_good_state(home, skip_sd_files=("vae/diffusion_pytorch_model.safetensors",))
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: uvx" in calls
        assert "stable-diffusion-v1-5" in calls

    def test_all_present_skips_uvx_and_recreates_broken_venv(self, tmp_path):
        script, env, log, home = _sd_harness(tmp_path)
        _sd_good_state(home, broken_venv=True)
        result = _run(["bash", str(script)], env)
        assert result.returncode == 0, result.stderr
        calls = log.read_text()
        assert "CALL: uvx" not in calls
        assert "CALL: uv venv" in calls


# ---------------------------------------------------------------------------
# Case 9: source-level checks on install.sh
# ---------------------------------------------------------------------------


class TestInstallScriptText:
    def test_every_apt_get_install_has_no_upgrade(self):
        text = INSTALL_SH.read_text(encoding="utf-8")
        exceptions = 0
        for line in text.splitlines():
            if not re.search(r"\bapt-get\b.*\binstall\b", line):
                continue
            if "--no-upgrade" in line:
                continue
            if "LIBCCID_DEB" in line or "firefox" in line:
                exceptions += 1
                continue
            raise AssertionError(
                f"apt-get install without --no-upgrade: {line.strip()}"
            )
        assert exceptions == 2, (
            "expected exactly the two documented exceptions "
            "(libccid .deb and firefox --allow-downgrades)"
        )

    def test_dpkg_configure_before_first_apt_get_update(self):
        text = INSTALL_SH.read_text(encoding="utf-8")
        dpkg_pos = text.find("dpkg --configure -a")
        update_pos = text.find("apt-get update")
        assert dpkg_pos != -1, "missing 'dpkg --configure -a'"
        assert update_pos != -1, "missing 'apt-get update'"
        assert dpkg_pos < update_pos

    def test_mozilla_key_part_file_is_readable_by_apt(self):
        # mktemp creates the key 0600 and apt (user _apt) cannot read it: the
        # download must go to a fixed .part name, chmod 0644, then mv.
        text = INSTALL_SH.read_text(encoding="utf-8")
        assert 'MOZKEY_TMP="$MOZKEY.part"' in text
        assert 'curl -fsSL -o "$MOZKEY_TMP"' in text
        assert 'chmod 0644 "$MOZKEY_TMP"' in text
        assert (
            "$(mktemp" not in text
        ), "mktemp would create the key 0600, unreadable for _apt"

    def test_damaged_mozilla_key_is_dropped_before_apt_update(self, tmp_path):
        # A damaged key makes apt-get update fail before Step 9 can fix it.
        text = INSTALL_SH.read_text(encoding="utf-8")
        start = text.index("MOZKEY=/etc/apt/keyrings/")
        end = text.index("apt-get update", start)
        assert text.find("apt-get update\n") > start, "must run before any update"
        key = tmp_path / "packages.mozilla.org.asc"
        source = tmp_path / "mozilla.list"
        block = (
            text[start:end]
            .replace("/etc/apt/keyrings", str(tmp_path))
            .replace("/etc/apt/sources.list.d", str(tmp_path))
        )
        assert "/etc/" not in block
        good = "-----BEGIN PGP PUBLIC KEY BLOCK-----\nx\n-----END PGP PUBLIC KEY BLOCK-----\n"
        for content, kept in ((good, True), (good[:40], False), ("", False)):
            key.write_text(content)
            source.write_text("deb x")
            assert (
                _run(["bash", "-ec", block], {"PATH": "/usr/bin:/bin"}).returncode == 0
            )
            assert key.exists() is kept
            assert source.exists() is kept

    def test_uv_check_needs_a_real_answer(self, tmp_path):
        # A uv left empty by a power cut exists, and sudo runs it as an empty
        # script that exits 0: only its output tells it from a working one.
        text = INSTALL_SH.read_text(encoding="utf-8")
        line = next(
            ln for ln in text.splitlines() if ln.startswith("if ") and "/uv" in ln
        )
        fakebin = tmp_path / "fakebin"
        fakebin.mkdir()
        _write_fake(fakebin, "sudo", 'shift 2\n[[ -x "$1" ]] && /bin/sh "$@"\n')
        uv = tmp_path / ".local" / "bin" / "uv"
        uv.parent.mkdir(parents=True)
        env = {
            "PATH": f"{fakebin}:/usr/bin:/bin",
            "USER_HOME": str(tmp_path),
            "INSTALL_USER": "ari",
        }
        script = line + " echo INSTALL; else echo KEEP; fi"
        for content, expected in (
            (None, "INSTALL"),
            ("", "INSTALL"),
            ("echo uv 0.11.14\n", "KEEP"),
        ):
            if content is not None:
                uv.write_text(content)
                uv.chmod(0o755)
            result = _run(["bash", "-ec", script], env)
            assert result.stdout.strip() == expected, content
