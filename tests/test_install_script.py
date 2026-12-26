"""Phase 21 install script source-assertion tests (DEP-01)."""

import json
import re
from pathlib import Path

import pytest

INSTALL_SCRIPT = Path("deploy/install.sh")
SERVICE_FILE = Path("deploy/storybot.service")


@pytest.fixture(scope="module")
def script_text():
    """Read install.sh once per module."""
    return INSTALL_SCRIPT.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def service_text():
    """Read storybot.service once per module."""
    return SERVICE_FILE.read_text(encoding="utf-8")


class TestInstallFlags:
    """Source-assertion tests for --ai/--no-ai CLI flags (DEP-01, D-01)."""

    def test_ai_flag_case_exists(self, script_text):
        """Script contains '--ai)' case in the argument parser."""
        assert (
            "--ai)" in script_text
        ), "Missing --ai) case in argument parser case block"

    def test_no_ai_flag_case_exists(self, script_text):
        """Script contains '--no-ai)' case in the argument parser."""
        assert (
            "--no-ai)" in script_text
        ), "Missing --no-ai) case in argument parser case block"

    def test_ai_flag_variable_declared(self, script_text):
        """Script declares AI_FLAG variable initialized to empty string."""
        assert re.search(r'AI_FLAG\s*=\s*""', script_text) or re.search(
            r"AI_FLAG\s*=\s*''", script_text
        ), "Missing AI_FLAG variable initialization"


class TestAutoDetect:
    """Source-assertion tests for GPU auto-detection (DEP-01, D-02)."""

    def test_nvidia_smi_probe_exists(self, script_text):
        """Script contains nvidia-smi for GPU detection."""
        assert "nvidia-smi" in script_text, "Missing nvidia-smi GPU detection probe"

    def test_dev_nvidia_fallback_exists(self, script_text):
        """Script contains /dev/nvidia fallback detection."""
        assert "/dev/nvidia" in script_text, "Missing /dev/nvidia* fallback detection"

    def test_ai_mode_variable_set(self, script_text):
        """Script contains AI_MODE=true and AI_MODE=false assignments."""
        assert "AI_MODE=true" in script_text, "Missing AI_MODE=true assignment"
        assert "AI_MODE=false" in script_text, "Missing AI_MODE=false assignment"


class TestEnvFileWrite:
    """Source-assertion tests for .env file writing (DEP-01, D-04)."""

    def test_env_file_write_ai_enabled(self, script_text):
        """Script writes STORYBOT_AI to .env with the AI-enabled value (1)."""
        # T22a: the write goes through set_env_var (safe append/replace),
        # where AI_VALUE is 1 in AI mode.
        assert (
            'set_env_var STORYBOT_AI "$AI_VALUE"' in script_text
        ), "Missing set_env_var STORYBOT_AI write to .env"
        assert "AI_VALUE=1" in script_text, "Missing AI_VALUE=1 (AI-enabled)"

    def test_env_file_write_ai_disabled(self, script_text):
        """Script writes STORYBOT_AI to .env with the AI-disabled value (0)."""
        assert (
            'set_env_var STORYBOT_AI "$AI_VALUE"' in script_text
        ), "Missing set_env_var STORYBOT_AI write to .env"
        assert "AI_VALUE=0" in script_text, "Missing AI_VALUE=0 (AI-disabled)"

    def test_env_file_chown(self, script_text):
        """Script chowns .env file to INSTALL_USER."""
        assert re.search(r"chown.*\.env", script_text) or re.search(
            r"chown.*INSTALL_USER", script_text
        ), "Missing chown of .env to INSTALL_USER"


class TestServiceFile:
    """Source-assertion tests for storybot.service (DEP-01, D-05, D-06)."""

    def test_environment_file_directive_exists(self, service_text):
        """service file contains the templated EnvironmentFile directive."""
        # The service is a template; deploy/install.sh substitutes __INSTALL_DIR__
        # (from INSTALL_USER/INSTALL_DIR in .env) at install time.
        assert (
            "EnvironmentFile=-__INSTALL_DIR__/.env" in service_text
        ), "Missing EnvironmentFile=-__INSTALL_DIR__/.env directive"

    def test_environment_file_has_dash_prefix(self, service_text):
        """EnvironmentFile uses the optional dash prefix for missing-file tolerance."""
        match = re.search(r"EnvironmentFile=-", service_text)
        assert (
            match
        ), "EnvironmentFile directive missing dash (-) prefix for optional file"

    def test_xdg_runtime_dir_is_set(self, service_text):
        """service exports XDG_RUNTIME_DIR so pactl can reach the user PipeWire.

        A system unit with User= does not inherit XDG_RUNTIME_DIR, so every
        pactl call in bt_audio fails with "Connection refused" and BT routing
        silently never happens. %U expands to the UID of the User= account, so
        no install-time substitution is needed.
        """
        assert 'Environment="XDG_RUNTIME_DIR=/run/user/__USER_UID__"' in service_text, (
            "Missing XDG_RUNTIME_DIR=/run/user/__USER_UID__ -- pactl cannot "
            "reach PipeWire"
        )

    def test_xdg_runtime_dir_is_substituted_by_installer(self, script_text):
        """install.sh substitutes __USER_UID__ when rendering storybot.service.

        The %U systemd specifier resolves to 0 (the service manager's UID), NOT
        to the User= account, so it cannot be used here -- the placeholder must
        be filled in at install time like storybot-bt-boot.service does.
        """
        render = re.search(
            r"sed[^\n]*storybot\.service[^\n]*>[^\n]*/etc/systemd/system/storybot\.service",
            script_text,
            re.DOTALL,
        )
        if render is None:
            render = re.search(
                r"sed(?:[^\n]*\\\n)*[^\n]*deploy/storybot\.service[^\n]*", script_text
            )
        assert render, "Could not find the storybot.service render command"
        assert "__USER_UID__" in render.group(
            0
        ), "install.sh renders storybot.service without substituting __USER_UID__"


class TestDetectionOrder:
    """Source-assertion tests for detection ordering (DEP-01)."""

    def test_detection_before_step_1(self, script_text):
        """AI_MODE detection block appears before 'Step 1:' in the script."""
        ai_mode_pos = script_text.find("AI_MODE=true")
        step1_pos = script_text.find("Step 1:")
        assert ai_mode_pos > 0, "AI_MODE=true not found in script"
        assert step1_pos > 0, "Step 1: not found in script"
        assert ai_mode_pos < step1_pos, (
            f"AI_MODE detection at pos {ai_mode_pos} must come before "
            f"Step 1: at pos {step1_pos}"
        )

    def test_env_write_after_detection(self, script_text):
        """STORYBOT_AI= write appears after AI_MODE assignment."""
        ai_mode_pos = script_text.find("AI_MODE=")
        env_write_pos = script_text.find("set_env_var STORYBOT_AI")
        assert ai_mode_pos > 0, "AI_MODE assignment not found"
        assert env_write_pos > 0, "STORYBOT_AI= write not found"
        assert env_write_pos > ai_mode_pos, (
            f"STORYBOT_AI= write at pos {env_write_pos} must come after "
            f"AI_MODE= at pos {ai_mode_pos}"
        )

    def test_ai_mode_in_header_banner(self, script_text):
        """AI mode display appears in the header banner section."""
        banner_pos = script_text.find("StoryBot Installation Script")
        ai_display_pos = script_text.find("AI mode:")
        assert banner_pos > 0, "Header banner not found"
        assert ai_display_pos > 0, "AI mode display not found in header banner"
        assert (
            ai_display_pos > banner_pos
        ), "AI mode display must appear after installation script header"


# ---------------------------------------------------------------------------
# Phase 21 Plan 02: AI-conditional step wrapping, arch gate removal, banner
# (DEP-02, DEP-03)
# ---------------------------------------------------------------------------


def _find_ai_block(text, start_from=0):
    """Return (start, end) of the next ``if [[ "$AI_MODE" == true ]]`` block.

    end is the position just past the matching ``fi``.  Returns (-1, -1) if
    not found.
    """
    idx = text.find('if [[ "$AI_MODE" == true ]]', start_from)
    if idx == -1:
        return -1, -1
    # Walk forward counting if/fi to find the matching fi
    depth = 0
    i = idx
    while i < len(text):
        rest_of_line = text[i:].split("\n", 1)[0].strip()
        if rest_of_line.startswith("if ") or rest_of_line == "if":
            depth += 1
        elif rest_of_line == "fi":
            depth -= 1
            if depth == 0:
                return idx, i + 2  # include "fi"
        i = text.find("\n", i) + 1
        if i == 0:
            break
    return -1, -1


def _is_inside_ai_block(text, target):
    """Return True if *target* string falls inside any AI_MODE == true block."""
    search_from = 0
    while True:
        start, end = _find_ai_block(text, search_from)
        if start == -1:
            return False
        pos = text.find(target, start)
        if start <= pos < end:
            return True
        search_from = end


class TestArchGate:
    """DEP-03, D-03: aarch64-only gate is removed from install.sh."""

    def test_aarch64_exit_removed(self, script_text):
        """Script no longer contains the old exit-on-non-aarch64 message."""
        assert (
            "This script is for Jetson (aarch64) only" not in script_text
        ), "Old aarch64-only exit message still present -- should be removed"

    def test_no_architecture_restriction(self, script_text):
        """Script no longer uses uname -m as a hard architecture gate that exits.

        A bare ``uname -m.*exit`` over the whole file (DOTALL) is too broad — it
        matches the legitimate ``uname -m`` that only selects the uv ``jetson``
        extra (followed by uv sync, not exit) paired with an unrelated ``exit``
        far later in the script. Bound the match to an aarch64 comparison that
        exits within the same block instead.
        """
        assert not re.search(
            r"uname\s+-m[^\n]*aarch64[\s\S]{0,80}?\bexit\b", script_text
        ), "uname -m is still used as an architecture gate that exits -- remove it"


class TestAIConditionals:
    """DEP-02, D-07: AI-specific steps wrapped in AI_MODE conditionals."""

    def test_nvidia_jetpack_in_ai_block(self, script_text):
        """nvidia-jetpack apt install is inside an AI_MODE == true block."""
        assert _is_inside_ai_block(script_text, "nvidia-jetpack"), (
            "nvidia-jetpack must appear inside an AI_MODE == true conditional, "
            "not in the common apt-get line"
        )

    def test_sudoers_in_ai_block(self, script_text):
        """sudoers.d/storybot-llama is inside an AI_MODE == true block."""
        assert _is_inside_ai_block(
            script_text, "sudoers.d/storybot-llama"
        ), "sudoers entry for llama-server must be inside an AI_MODE == true block"

    def test_model_download_gated_by_ai(self, script_text):
        """Step 3 model download is gated by AI_MODE (not just DEV_MODE)."""
        assert _is_inside_ai_block(script_text, "download-models.sh"), (
            "TTS model download (download-models.sh) must be inside "
            "an AI_MODE == true conditional block"
        )


class TestKioskConditionals:
    """DEP-03, D-08: kiosk display steps wrapped in AI_MODE conditionals."""

    def test_gdm_autologin_in_ai_block(self, script_text):
        """gdm3/custom.conf reference is inside an AI_MODE == true block."""
        assert _is_inside_ai_block(
            script_text, "gdm3/custom.conf"
        ), "GDM3 autologin (Step 8) must be inside an AI_MODE == true block"

    def test_firefox_kiosk_in_ai_block(self, script_text):
        """storybot-kiosk.desktop is inside an AI_MODE == true block."""
        assert _is_inside_ai_block(script_text, "storybot-kiosk.desktop"), (
            "Firefox kiosk autostart (Step 9) must be inside an "
            "AI_MODE == true block"
        )

    def test_screen_settings_in_ai_block(self, script_text):
        """storybot-screen-setup.desktop is inside an AI_MODE == true block."""
        assert _is_inside_ai_block(script_text, "storybot-screen-setup.desktop"), (
            "Screen-never-blanks (Step 10) must be inside an " "AI_MODE == true block"
        )


class TestKioskReadinessWait:
    """Kiosk Firefox must wait for the backend, not race it with a sleep."""

    def _kiosk_exec_line(self, script_text):
        match = re.search(r"^Exec=.*firefox.*$", script_text, flags=re.MULTILINE)
        assert match, "No Exec= line launching firefox found in install.sh"
        return match.group(0)

    def test_kiosk_waits_for_backend_readiness(self, script_text):
        """Exec line polls the backend with curl until it responds."""
        exec_line = self._kiosk_exec_line(script_text)
        assert "until curl" in exec_line and "/api/system/status" in exec_line, (
            "Kiosk Exec must poll http://localhost/api/system/status with "
            "'until curl' before launching firefox, otherwise Firefox can "
            "load nginx's 502 page before uvicorn binds port 8000"
        )

    def test_kiosk_has_no_fixed_sleep_race(self, script_text):
        """Exec line no longer relies on a fixed sleep before firefox."""
        exec_line = self._kiosk_exec_line(script_text)
        assert not re.search(r"sleep \d+ && firefox", exec_line), (
            "Fixed 'sleep N && firefox' races backend startup; "
            "use the curl readiness loop instead"
        )


class TestCommonSteps:
    """DEP-03, D-09 (with D-08 precedence): common steps NOT in AI blocks."""

    def test_nginx_not_in_ai_block(self, script_text):
        """nginx is NOT inside an AI_MODE conditional (common package)."""
        assert not _is_inside_ai_block(script_text, "nginx"), (
            "nginx should NOT be inside an AI_MODE block -- "
            "it is a common package for all devices"
        )

    def test_storybot_service_not_in_ai_block(self, script_text):
        """cp storybot.service is NOT inside an AI_MODE conditional."""
        assert not _is_inside_ai_block(script_text, "storybot.service"), (
            "storybot.service install should NOT be inside an AI_MODE block -- "
            "it is a common step for all devices"
        )

    def test_uv_sync_not_in_ai_block(self, script_text):
        """uv sync is NOT inside an AI_MODE conditional."""
        assert not _is_inside_ai_block(script_text, "uv sync"), (
            "uv sync should NOT be inside an AI_MODE block -- "
            "it is a common step for all devices"
        )


class TestSuperFirmware:
    """Jetson Super firmware: helper script + install.sh clock-table check."""

    SUPER_SCRIPT = Path("deploy/enable-super-firmware.sh")

    @pytest.fixture(scope="class")
    def super_script_text(self):
        return self.SUPER_SCRIPT.read_text(encoding="utf-8")

    def test_enable_super_firmware_script_exists(self):
        """deploy/enable-super-firmware.sh exists."""
        assert self.SUPER_SCRIPT.exists(), "Missing deploy/enable-super-firmware.sh"

    def test_super_script_stages_capsule(self, super_script_text):
        """Script stages the super capsule for UEFI capsule-on-disk."""
        assert "TEGRA_BL_3767_super.Cap" in super_script_text
        assert "UpdateCapsule" in super_script_text
        assert "OsIndications" in super_script_text

    def test_super_script_requires_super_dtb(self, super_script_text):
        """Script refuses to run unless the super DTB is booted."""
        assert "/proc/device-tree/compatible" in super_script_text

    def test_install_checks_emc_max_rate(self, script_text):
        """install.sh reads the BPMP EMC max_rate to detect old firmware."""
        assert "/sys/kernel/debug/bpmp/debug/clk/emc/max_rate" in script_text

    def test_install_checks_nvpmodel_mode(self, script_text):
        """install.sh queries nvpmodel -q for the active power mode."""
        assert "nvpmodel -q" in script_text

    def test_install_warns_to_run_super_script(self, script_text):
        """install.sh warns (in capitals) to run enable-super-firmware.sh."""
        assert "enable-super-firmware.sh" in script_text
        assert re.search(
            r"WARNING[^a-z]*SUPER", script_text
        ), "Missing capital-letters warning about super firmware"


class TestBootloaderHold:
    """An apt upgrade of nvidia-l4t-bootloader reverts the NVMe cold-boot fix.

    See deploy/jetson-orin-nano-nvme-cold-boot-fix.md Part 3.5. The hold was
    documented but never actually applied, so `apt dist-upgrade` on 2026-08-06
    silently reflashed stock UEFI and the board stopped cold-booting.
    """

    def test_install_holds_nvidia_l4t_bootloader(self, script_text):
        """install.sh pins nvidia-l4t-bootloader so apt cannot reflash QSPI."""
        assert re.search(r"apt-mark\s+hold\s+nvidia-l4t-bootloader", script_text), (
            "install.sh must run 'apt-mark hold nvidia-l4t-bootloader' -- "
            "otherwise a later apt dist-upgrade reverts the patched UEFI and "
            "the device stops booting from NVMe on cold power-on"
        )

    def test_hold_guarded_by_package_presence(self, script_text):
        """The hold only runs where the package exists (Jetson, not x86 dev)."""
        match = re.search(r"apt-mark\s+hold\s+nvidia-l4t-bootloader", script_text)
        assert match, "hold not found"
        preceding = script_text[max(0, match.start() - 500) : match.start()]
        assert "dpkg" in preceding, (
            "The apt-mark hold must be guarded by a dpkg presence check for "
            "nvidia-l4t-bootloader -- install.sh also runs on the x86 dev "
            "machine, where the package does not exist"
        )

    def test_hold_not_gated_by_ai_mode(self, script_text):
        """A stories-only Jetson needs the hold just as much as a kiosk one."""
        assert not _is_inside_ai_block(
            script_text, "apt-mark hold nvidia-l4t-bootloader"
        ), (
            "The bootloader hold must NOT be inside an AI_MODE block -- it "
            "protects the boot chain on every Jetson regardless of AI mode"
        )

    def test_hold_references_cold_boot_doc(self, script_text):
        """Operator can find out why the package is pinned."""
        assert "jetson-orin-nano-nvme-cold-boot-fix.md" in script_text, (
            "install.sh should point at deploy/jetson-orin-nano-nvme-cold-boot-fix.md "
            "so whoever hits the hold later knows why it exists"
        )


class TestCompletionBanner:
    """D-11: completion banner shows AI vs stories-only mode."""

    def test_banner_has_ai_mode_branch(self, script_text):
        """Banner has conditional text for AI mode."""
        banner_pos = script_text.find("Installation Complete")
        assert banner_pos > 0, "Installation Complete banner not found"
        after_banner = script_text[banner_pos:]
        assert re.search(
            r"AI\s*Mode|Full\s*AI|AI\s*enabled", after_banner, re.IGNORECASE
        ), (
            "Completion banner must show AI mode indicator "
            "(e.g., 'Full AI Mode' or 'AI Mode')"
        )

    def test_banner_has_stories_only_branch(self, script_text):
        """Banner has text for stories-only mode."""
        banner_pos = script_text.find("Installation Complete")
        assert banner_pos > 0, "Installation Complete banner not found"
        after_banner = script_text[banner_pos:]
        assert re.search(
            r"stories.only|Stories\s*Only|B.asico|modo\s*b..sico",
            after_banner,
            re.IGNORECASE,
        ), (
            "Completion banner must show stories-only mode indicator "
            "(e.g., 'Stories-Only Mode')"
        )

    def test_banner_lists_skipped_items(self, script_text):
        """Banner mentions skipped items for non-AI mode."""
        banner_pos = script_text.find("Installation Complete")
        assert banner_pos > 0, "Installation Complete banner not found"
        after_banner = script_text[banner_pos:]
        assert re.search(
            r"[Ss]kipped", after_banner
        ), "Completion banner should list skipped items for stories-only mode"


# ---------------------------------------------------------------------------
# OTA rollback script (ExecStartPre)
# ---------------------------------------------------------------------------

ROLLBACK_SCRIPT = Path("deploy/storybot-rollback.sh")


@pytest.fixture(scope="module")
def rollback_text():
    """Read the OTA rollback script once per module."""
    return ROLLBACK_SCRIPT.read_text(encoding="utf-8")


class TestRollbackScriptUv:
    """The rollback path must find a uv that actually exists."""

    def test_does_not_invoke_hardcoded_venv_uv(self, rollback_text):
        """`.venv/bin/uv` does not exist: install.sh puts uv in ~/.local/bin."""
        assert '"$WORK_DIR/.venv/bin/uv" sync' not in rollback_text, (
            "Rollback hardcodes a uv path that install.sh never creates, so "
            "the dependency rollback silently fails"
        )

    def test_resolves_uv_from_path(self, rollback_text):
        assert (
            "command -v uv" in rollback_text
        ), "Rollback should look for uv on PATH first"

    def test_falls_back_to_home_local_bin(self, rollback_text):
        assert (
            ".local/bin/uv" in rollback_text
        ), "Rollback should fall back to the install.sh uv location"

    def test_syncs_through_resolved_binary(self, rollback_text):
        assert (
            '"$UV_BIN" sync' in rollback_text
        ), "Rollback should sync through the resolved uv binary"


class TestRollbackScriptGpioRelink:
    """`uv sync` prunes the Jetson.GPIO symlink; the rollback must restore it."""

    def test_relinks_system_jetson_gpio(self, rollback_text):
        assert (
            "dist-packages/Jetson" in rollback_text
        ), "Rollback should relink the system Jetson.GPIO after uv sync"
        assert (
            "ln -sfn" in rollback_text
        ), "Rollback should recreate the venv symlink (as install.sh does)"

    def test_venv_site_packages_not_hardcoded(self, rollback_text):
        """The venv's Python minor version varies by JetPack release."""
        install_text = Path("deploy/install.sh").read_text()
        for name, text in (("rollback", rollback_text), ("install", install_text)):
            assert (
                "python3.10/site-packages" not in text
            ), f"{name} script must not hardcode the venv Python version"
            assert (
                'sysconfig.get_paths()["purelib"]' in text
            ), f"{name} script should ask the venv for its site-packages"

    def test_egg_info_not_linked(self, rollback_text):
        """Linking the dist metadata is what makes `uv sync` prune the package."""
        install_text = Path("deploy/install.sh").read_text()
        for name, text in (("rollback", rollback_text), ("install", install_text)):
            assert (
                "dist-packages/Jetson.GPIO-" not in text
            ), f"{name} script must not link the system Jetson.GPIO egg-info"


class TestSdCoverStack:
    """install.sh provisions the isolated cover venv via install_sd_cover.sh."""

    def test_installer_runs_sd_cover_script_as_install_user(self):
        text = Path("deploy/install.sh").read_text()
        assert "deploy/install_sd_cover.sh" in text
        step = text[text.index("# Step 3b:") : text.index("# Step 4")]
        assert 'sudo -u "$INSTALL_USER"' in step, "must not create ~/sd-cover as root"
        assert "env -u VIRTUAL_ENV" in step, "the script aborts inside an active venv"
        assert "exit" not in step, "cover stack failure must not abort the install"

    def test_sd_cover_script_supports_cuda13_stack(self):
        text = Path("deploy/install_sd_cover.sh").read_text()
        assert "https://download.pytorch.org/whl/cu132" in text
        assert 'PY_VERSION="3.12"' in text
        assert "runwayml/stable-diffusion-v1-5" not in text, "repo moved on the Hub"

    def test_sd_cover_script_builds_fused_checkpoint(self):
        text = Path("deploy/install_sd_cover.sh").read_text()
        assert "scripts/fuse_sd_loras.py" in text
        assert "sd15-storybot-fused" in text


class TestLlamaAndWhisperSteps:
    """install.sh provisions llama-server and whisper.cpp via their scripts."""

    @staticmethod
    def _step(marker: str, end: str) -> str:
        text = Path("deploy/install.sh").read_text()
        return text[text.index(marker) : text.index(end)]

    def test_llama_step_passes_install_user_and_is_fail_soft(self):
        step = self._step("# Step 3c:", "# Step 3d:")
        assert 'TARGET_USER="$INSTALL_USER" bash' in step
        assert "deploy/install_llama_server.sh" in step
        assert "exit" not in step, "llama failure must not abort the install"

    def test_whisper_step_runs_as_install_user_and_is_fail_soft(self):
        step = self._step("# Step 3d:", "# Step 4")
        assert 'sudo -u "$INSTALL_USER"' in step
        assert "deploy/install_whisper.sh" in step
        assert "exit" not in step, "whisper failure must not abort the install"

    def test_build_tools_and_ffmpeg_installed(self):
        text = Path("deploy/install.sh").read_text()
        # T22a: repo packages are installed with --no-upgrade so re-running
        # the installer never bumps package versions.
        assert "apt-get install -y --no-upgrade git cmake ffmpeg" in text

    def test_llama_script_prefers_explicit_target_user(self):
        """Under install.sh, $SUDO_USER is whoever typed sudo, not the service user."""
        text = Path("deploy/install_llama_server.sh").read_text()
        assert text.index('if [[ -n "${TARGET_USER:-}" ]]') < text.index(
            'elif [[ -n "${SUDO_USER:-}" ]]'
        )

    def test_llama_script_does_not_force_power_mode(self):
        """nvpmodel mode 0 is 15W on the Orin Nano Super, not MAXN."""
        text = Path("deploy/install_llama_server.sh").read_text()
        assert "nvpmodel -m" not in text

    def test_whisper_script_builds_cpu_only_and_leaves_config_alone(self):
        text = Path("deploy/install_whisper.sh").read_text()
        assert "GGML_CUDA" not in text, "the app runs whisper-cli with --no-gpu"
        assert "download-ggml-model.sh" in text
        assert (
            "config.json" not in text.split("set -euo pipefail", 1)[1]
        ), "an OTA update resets tracked files, so the script must not edit them"

    def test_shipped_config_has_no_machine_specific_whisper_paths(self):
        config = json.loads(Path("content/config.json").read_text())
        assert "whisper_bin" not in config
        assert "whisper_model" not in config
