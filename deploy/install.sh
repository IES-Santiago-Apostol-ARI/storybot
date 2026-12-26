#!/bin/bash
#
# StoryBot Installation Script
#
# This script sets up a complete StoryBot deployment on any Linux device.
# It auto-detects AI capability (NVIDIA GPU) and adapts the installation.
#
# The service account that owns the install is NOT hardcoded: it is read from
# the INSTALL_USER variable in the project's .env file. Create .env (see
# .env.example) with at least `INSTALL_USER=<user>` before running this script.
# The project can be cloned anywhere owned by that user; the installer resolves
# its location from this script's path.
#
# Usage:
#   sudo bash deploy/install.sh [--dev|--no-dev] [--ai|--no-ai]
#
# Options:
#   --dev      Skip model downloads (for development/testing); remembered
#   --no-dev   Resume model downloads (clears the remembered dev mode)
#   --ai       Force AI mode (LLM + TTS + SD covers)
#   --no-ai    Force stories-only mode (no AI services)
#
set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# Resolve the repo location from this script's path so the installer works
# regardless of where the project was cloned.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$(dirname "$SCRIPT_DIR")"
ENV_FILE="$INSTALL_DIR/.env"

# INSTALL_USER is the service account that owns the install. It is read from
# .env (never hardcoded). Strip surrounding quotes and whitespace.
INSTALL_USER="$(grep -E '^INSTALL_USER=' "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-)"
INSTALL_USER="${INSTALL_USER//\"/}"
INSTALL_USER="${INSTALL_USER//\'/}"
INSTALL_USER="$(echo -n "$INSTALL_USER" | xargs)"

# Read a variable saved in .env by a previous run (last line wins, quotes and
# surrounding whitespace stripped, like INSTALL_USER). Any value the caller
# does not understand is simply reported as empty.
read_env_var() {
    local value
    value="$(grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-)"
    value="${value//\"/}"
    value="${value//\'/}"
    echo -n "$value" | xargs
}
SAVED_AI="$(read_env_var STORYBOT_AI)"
SAVED_DEV="$(read_env_var INSTALL_DEV)"

DEV_MODE=false
DEV_FLAG=""
AI_FLAG=""
REBOOT_REQUIRED=0

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --dev)
            DEV_FLAG="force-on"
            shift
            ;;
        --no-dev)
            DEV_FLAG="force-off"
            shift
            ;;
        --ai)
            AI_FLAG="force-on"
            shift
            ;;
        --no-ai)
            AI_FLAG="force-off"
            shift
            ;;
        *)
            echo "Unknown option: $1"
            exit 1
            ;;
    esac
done

# Check if running as root
if [[ $EUID -ne 0 ]]; then
   echo -e "${RED}ERROR: This script must be run as root${NC}"
   echo "Use: sudo bash deploy/install.sh"
   exit 1
fi

# INSTALL_USER must be defined in .env before running the installer.
if [[ -z "$INSTALL_USER" ]]; then
    echo -e "${RED}ERROR: INSTALL_USER is not set in $ENV_FILE${NC}"
    echo "Add a line like 'INSTALL_USER=ari' to .env (see .env.example) and re-run."
    exit 1
fi

# Resolve the user's home directory (used for uv, autostart, TTS models, etc.)
USER_HOME="$(getent passwd "$INSTALL_USER" | cut -d: -f6)"
if [[ -z "$USER_HOME" ]]; then
    echo -e "${RED}ERROR: system user '$INSTALL_USER' (from .env) does not exist${NC}"
    exit 1
fi

# Detect AI capability
if [[ "$AI_FLAG" == "force-on" ]]; then
    AI_MODE=true
elif [[ "$AI_FLAG" == "force-off" ]]; then
    AI_MODE=false
elif [[ "$SAVED_AI" == "0" || "$SAVED_AI" == "1" ]]; then
    # Keep the mode chosen in a previous run; --ai / --no-ai override it.
    if [[ "$SAVED_AI" == "1" ]]; then AI_MODE=true; else AI_MODE=false; fi
    echo "Keeping AI mode $SAVED_AI saved in .env (change it with --ai / --no-ai)"
else
    # Auto-detect: probe for NVIDIA GPU
    if command -v nvidia-smi &>/dev/null && nvidia-smi &>/dev/null; then
        AI_MODE=true
    elif ls /dev/nvidia* &>/dev/null 2>&1; then
        AI_MODE=true
    else
        AI_MODE=false
    fi
fi

# Dev mode: --dev / --no-dev win; otherwise keep the saved value; default off.
if [[ "$DEV_FLAG" == "force-on" ]]; then
    DEV_MODE=true
elif [[ "$DEV_FLAG" == "force-off" ]]; then
    DEV_MODE=false
elif [[ "$SAVED_DEV" == "0" || "$SAVED_DEV" == "1" ]]; then
    if [[ "$SAVED_DEV" == "1" ]]; then DEV_MODE=true; else DEV_MODE=false; fi
else
    DEV_MODE=false
fi

echo "================================================"
echo "StoryBot Installation Script"
echo "================================================"
echo "Target directory: $INSTALL_DIR"
echo "Service user: $INSTALL_USER"
echo "Dev mode: $DEV_MODE"
echo "AI mode: $AI_MODE"
echo ""

# Write AI mode and dev mode to .env, preserving INSTALL_USER (and any other
# vars). set_env_var replaces the key in place, or appends it — adding a
# newline first when the file does not end with one, so an INSTALL_USER=ari
# line without trailing newline never becomes INSTALL_USER=ariSTORYBOT_AI=0.
set_env_var() {
    local key="$1" value="$2"
    if grep -qE "^${key}=" "$ENV_FILE" 2>/dev/null; then
        sed -i "s|^${key}=.*|${key}=${value}|" "$ENV_FILE"
    else
        if [[ -s "$ENV_FILE" && "$(tail -c1 "$ENV_FILE")" != "" ]]; then
            echo "" >> "$ENV_FILE"
        fi
        echo "${key}=${value}" >> "$ENV_FILE"
    fi
}

if [[ "$AI_MODE" == true ]]; then
    AI_VALUE=1
else
    AI_VALUE=0
fi
set_env_var STORYBOT_AI "$AI_VALUE"

# Only record the dev mode when --dev / --no-dev was actually used.
if [[ -n "$DEV_FLAG" ]]; then
    if [[ "$DEV_MODE" == true ]]; then
        DEV_VALUE=1
    else
        DEV_VALUE=0
    fi
    set_env_var INSTALL_DEV "$DEV_VALUE"
fi
chown "$INSTALL_USER:$INSTALL_USER" "$ENV_FILE"

# Step 1: Install system dependencies
echo ""
echo "Step 1: Installing system dependencies..."
# Finish any package install interrupted by a power cut, or apt refuses to run.
dpkg --configure -a || echo -e "${YELLOW}Some packages could not be configured — continuing${NC}"
# A damaged Mozilla key (download cut by an older installer) makes every
# apt-get update fail, so Step 9 would never get to download it again.
MOZKEY=/etc/apt/keyrings/packages.mozilla.org.asc
if [[ -e "$MOZKEY" ]] && ! grep -q 'END PGP PUBLIC KEY BLOCK' "$MOZKEY"; then
    rm -f "$MOZKEY" /etc/apt/sources.list.d/mozilla.list
fi
apt-get update
apt-get install -y --no-upgrade curl nginx unclutter pcscd pcsc-tools libccid libpcsclite-dev swig uhubctl avahi-daemon avahi-utils

# libccid < 1.6.2 gives the ACR122U only 100 ms to answer its first
# GetSlotStatus; the reader can take up to 1 s, so pcscd fails to add it with
# LIBUSB_ERROR_TIMEOUT and the late reply leaves every later answer one command
# behind (upstream CCID commit 4841404). Ubuntu 24.04 ships 1.5.5, so install
# Debian trixie's 1.6.2 (needs glibc >= 2.38) and hold it.
LIBCCID_MIN=1.6.2
LIBCCID_DEB_VERSION=1.6.2-1
if dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libccid)" lt "$LIBCCID_MIN"; then
    case "$(dpkg --print-architecture)" in
        arm64) LIBCCID_SHA256=9546b767e4d64e215557342e20ae986abc4f360a7b97ac942865d201b19943cb ;;
        amd64) LIBCCID_SHA256=f2a709cec08872e1642a6e0575de9c177e893e332d85c915adafb2b666d137b8 ;;
        *) LIBCCID_SHA256="" ;;
    esac
    if [[ -z "$LIBCCID_SHA256" ]]; then
        echo -e "${YELLOW}No pinned libccid $LIBCCID_MIN for this architecture — the ACR122U may fail at boot${NC}"
    elif dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libc6)" lt 2.38; then
        echo -e "${YELLOW}glibc too old for libccid $LIBCCID_MIN — keeping the distro libccid${NC}"
    else
        LIBCCID_DEB="/tmp/libccid_${LIBCCID_DEB_VERSION}_$(dpkg --print-architecture).deb"
        if curl -fsSL -o "$LIBCCID_DEB" \
            "http://deb.debian.org/debian/pool/main/c/ccid/$(basename "$LIBCCID_DEB")" &&
            echo "$LIBCCID_SHA256  $LIBCCID_DEB" | sha256sum -c --quiet; then
            apt-get install -y "$LIBCCID_DEB"
            apt-mark hold libccid
            echo -e "${GREEN}libccid $LIBCCID_DEB_VERSION installed and held${NC}"
        else
            echo -e "${RED}libccid download or checksum failed — keeping the distro libccid${NC}"
        fi
        rm -f "$LIBCCID_DEB"
    fi
fi
# spidev (LED strip) and pyscard (NFC) ship as source only on aarch64, so the
# plain `uv sync` in Step 2 needs a compiler and the Python headers.
apt-get install -y --no-upgrade build-essential python3-dev
# git + cmake build llama.cpp and whisper.cpp (Steps 3c/3d); ffmpeg converts
# uploaded audio to WAV for transcription.
apt-get install -y --no-upgrade git cmake ffmpeg

# AI-specific: NVIDIA JetPack (GPU drivers + CUDA + TensorRT + cuDNN)
if [[ "$AI_MODE" == true ]]; then
    apt-get install -y --no-upgrade nvidia-jetpack
else
    echo -e "${YELLOW}Skipping nvidia-jetpack (stories-only mode)${NC}"
fi
# audio bluetooth:
apt-get -y --no-upgrade install pipewire pipewire-pulse pulseaudio-utils wireplumber libspa-0.2-bluetooth bluez bluez-tools cmake libasound2-dev

# Audio: configure pipewire in the install user's session, not root's.
# `systemctl --user` needs the target user's DBus session — run via sudo -u
# with XDG_RUNTIME_DIR/DBUS_SESSION_BUS_ADDRESS exported. Skip silently if
# the user has no active session (e.g. headless first-boot install).
# Never suspend idle sinks: WirePlumber's 5s idle suspend fires while the LLM
# thinks, and resuming the sink (BT A2DP especially) swallows the first words
# of the story. Lua drop-ins = WirePlumber 0.4 (Ubuntu 22.04/24.04).
for d in main bluetooth; do
    sudo -u "$INSTALL_USER" mkdir -p "$USER_HOME/.config/wireplumber/$d.lua.d"
done
cat > "$USER_HOME/.config/wireplumber/main.lua.d/51-storybot-no-suspend.lua" << 'EOF'
table.insert(alsa_monitor.rules, {
  matches = { { { "node.name", "matches", "alsa_output.*" } } },
  apply_properties = { ["session.suspend-timeout-seconds"] = 0 },
})
EOF
cat > "$USER_HOME/.config/wireplumber/bluetooth.lua.d/51-storybot-no-suspend.lua" << 'EOF'
table.insert(bluez_monitor.rules, {
  matches = { { { "node.name", "matches", "bluez_output.*" } } },
  apply_properties = { ["session.suspend-timeout-seconds"] = 0 },
})
EOF
chown -R "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.config/wireplumber"

USER_UID=$(id -u "$INSTALL_USER")
if [[ -d "/run/user/$USER_UID" ]]; then
    sudo -u "$INSTALL_USER" \
        XDG_RUNTIME_DIR="/run/user/$USER_UID" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$USER_UID/bus" \
        systemctl --user mask pulseaudio || true
    sudo -u "$INSTALL_USER" \
        XDG_RUNTIME_DIR="/run/user/$USER_UID" \
        pulseaudio -k 2>/dev/null || true
    sudo -u "$INSTALL_USER" \
        XDG_RUNTIME_DIR="/run/user/$USER_UID" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$USER_UID/bus" \
        systemctl --user --now enable pipewire pipewire-pulse wireplumber || true
    sudo -u "$INSTALL_USER" \
        XDG_RUNTIME_DIR="/run/user/$USER_UID" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$USER_UID/bus" \
        systemctl --user restart wireplumber || true
else
    echo -e "${YELLOW}No active user session for $INSTALL_USER — skipping pipewire user-unit setup${NC}"
fi

# Step 1b: Jetson A2DP override drop-in (PLAT-04)
# JetPack ships bluetoothd with --noplugin=audio,a2dp,avrcp in NVIDIA's
# nv-bluetooth-service.conf, so without an override NO A2DP sink ever appears
# on Jetson (RESEARCH PLAT-04 — no runtime fallback). Ship an ADDITIVE override
# drop-in that resets ExecStart= and re-sets bluetoothd without --noplugin; this
# survives JetPack updates better than editing NVIDIA's conf in place. Gated on
# the Jetson marker so dev/x86/RPi installs are unaffected.
if [ -f /etc/nv_tegra_release ]; then
    # bluetoothd lives in /usr/libexec on Ubuntu 24.04 (JetPack 7) and in
    # /usr/lib on older images — a wrong path fails the unit with 203/EXEC.
    BLUETOOTHD=""
    for candidate in /usr/libexec/bluetooth/bluetoothd /usr/lib/bluetooth/bluetoothd; do
        if [ -x "$candidate" ]; then BLUETOOTHD="$candidate"; break; fi
    done
    if [ -z "$BLUETOOTHD" ]; then
        echo -e "${RED}bluetoothd not found — is bluez installed?${NC}"
        exit 1
    fi
    BT_DROPIN=/etc/systemd/system/bluetooth.service.d/override-a2dp.conf
    mkdir -p "$(dirname "$BT_DROPIN")"
    cat > "$BT_DROPIN" << EOF
[Service]
ExecStart=
ExecStart=$BLUETOOTHD
EOF
    chmod 0644 "$BT_DROPIN"
    systemctl daemon-reload
    systemctl restart bluetooth
    echo -e "${GREEN}Jetson A2DP override drop-in installed (bluetoothd --noplugin removed)${NC}"
else
    echo -e "${YELLOW}Not a Jetson — skipping A2DP override drop-in${NC}"
fi

# Step 1c: BlueZ permission grant (all platforms)
# The service user must be allowed to call org.bluez pair/connect without a
# password prompt. BlueZ defines no polkit actions; access is granted by its
# D-Bus policy (/usr/share/dbus-1/system.d/bluetooth.conf) to the bluetooth group.
usermod -aG bluetooth "$INSTALL_USER" || true
echo -e "${GREEN}Added $INSTALL_USER to bluetooth group${NC}"
# Remove the obsolete .pkla left by older installs (ignored by polkit >= 0.106)
rm -f /etc/polkit-1/localauthority/50-local.d/10-storybot-bt.pkla

# Step 1d: SPI1 enablement for WS2812B LED strip (Jetson only, idempotent, fail-soft)
# Routes the spi1 function to the 40-pin header (pin 19 = MOSI) via config-by-function.py
# (NOT the hardware-module variant — Pitfall 1). Reboot is required to load the regenerated
# boot entry, so we set REBOOT_REQUIRED for the completion banner.
# Three traps found during on-device bring-up (L4T R39.2.1, Orin Nano Super):
#   - /dev/spidev0.0 is present even when the header pins are NOT muxed to SPI, so the
#     idempotency guard reads the pinmux from the device tree instead of testing the node.
#   - The tool only accepts a DTB in /boot/dtb whose model + compatible match the running
#     board. A board booting the Super DTB from firmware has none there ("No DTB found").
#   - config-by-function.py sets the pin function but leaves the pins in the unused state
#     (tristate=1), so MOSI stays high-impedance. The generated overlay is patched to the
#     values the interactive tool writes for an active pin.
SPI1_HDR_PINS="19 21 23 24 26"
SPI1_OVERLAY=/boot/jetson-io-hdr40-user-custom.dtbo
SPI1_OVERLAY_NODE=/fragment@0/__overlay__/exp-header-pinmux

# True when the running device tree has header pin 19 muxed to spi1 and driven.
spi1_pinmux_live() {
    local node
    node="$(find /sys/firmware/devicetree/base -type d -name hdr40-pin19 2>/dev/null | head -1)"
    [ -n "$node" ] || return 1
    [ "$(tr -d '\0' < "$node/nvidia,function" 2>/dev/null)" = "spi1" ] || return 1
    [ "$(od -An -tu1 "$node/nvidia,gpio-mode" 2>/dev/null | tr -d ' \n')" = "0001" ] || return 1
    [ "$(od -An -tu1 "$node/nvidia,tristate" 2>/dev/null | tr -d ' \n')" = "0000" ]
}

# True when the overlay file has header pin 19 muxed to spi1 and driven.
spi1_overlay_active() {
    local node="$SPI1_OVERLAY_NODE/hdr40-pin19"
    [ -f "$SPI1_OVERLAY" ] || return 1
    [ "$(fdtget -t s "$SPI1_OVERLAY" "$node" nvidia,function 2>/dev/null)" = "spi1" ] || return 1
    [ "$(fdtget -t u "$SPI1_OVERLAY" "$node" nvidia,gpio-mode 2>/dev/null)" = "1" ] || return 1
    [ "$(fdtget -t u "$SPI1_OVERLAY" "$node" nvidia,tristate 2>/dev/null)" = "0" ]
}

# True when the DTB file describes the running board (same model + compatible).
dtb_matches_running_board() {
    local model compat
    model="$(tr -d '\0' < /proc/device-tree/model)"
    compat="$(tr '\0' ' ' < /proc/device-tree/compatible | sed 's/ *$//')"
    [ "$(fdtget -t s "$1" / model 2>/dev/null)" = "$model" ] &&
        [ "$(fdtget -t s "$1" / compatible 2>/dev/null)" = "$compat" ]
}

# Make sure /boot/dtb holds a DTB for the running board, copying it from /boot if needed.
spi1_ensure_board_dtb() {
    local dtb dtb_name
    for dtb in /boot/dtb/*.dtb; do
        if [ -f "$dtb" ] && dtb_matches_running_board "$dtb"; then
            return 0
        fi
    done
    for dtb in /boot/*-nv*.dtb /boot/*.dtb; do
        if [ -f "$dtb" ] && dtb_matches_running_board "$dtb"; then
            mkdir -p /boot/dtb
            dtb_name="$(basename "$dtb")"
            cp "$dtb" "/boot/dtb/kernel_${dtb_name#kernel_}"
            echo -e "${GREEN}Copied $dtb_name into /boot/dtb for the header tool${NC}"
            return 0
        fi
    done
    return 1
}

# Mark the spi1 header pins as active in the generated overlay.
spi1_patch_overlay() {
    local pin node
    [ -f "$SPI1_OVERLAY" ] || return 1
    for pin in $SPI1_HDR_PINS; do
        node="$SPI1_OVERLAY_NODE/hdr40-pin$pin"
        if [ "$(fdtget -t s "$SPI1_OVERLAY" "$node" nvidia,function 2>/dev/null)" = "spi1" ]; then
            fdtput -t u "$SPI1_OVERLAY" "$node" nvidia,gpio-mode 1 || return 1
            fdtput -t u "$SPI1_OVERLAY" "$node" nvidia,tristate 0 || return 1
        fi
    done
    spi1_overlay_active
}

if [ -f /etc/nv_tegra_release ]; then
    if spi1_pinmux_live; then
        echo -e "${GREEN}SPI1 already routed to the 40-pin header — skipping pinmux step${NC}"
    elif spi1_overlay_active && grep -q "$SPI1_OVERLAY" /boot/extlinux/extlinux.conf 2>/dev/null; then
        echo -e "${GREEN}SPI1 header overlay already configured — REBOOT REQUIRED to load it${NC}"
        REBOOT_REQUIRED=1
    elif [ -x /opt/nvidia/jetson-io/config-by-function.py ]; then
        spi1_ensure_board_dtb ||
            echo -e "${YELLOW}No DTB matching the running board found in /boot — the header tool may fail${NC}"
        if sudo /opt/nvidia/jetson-io/config-by-function.py -o dt spi1 && spi1_patch_overlay; then
            echo -e "${GREEN}SPI1 function enabled via jetson-io — REBOOT REQUIRED to load it${NC}"
            REBOOT_REQUIRED=1
        else
            echo -e "${YELLOW}jetson-io config-by-function.py failed on this JetPack — enable SPI1 manually:${NC}"
            echo "  sudo /opt/nvidia/jetson-io/jetson-io.py  → Configure 40-pin header → enable spi1 → Save & reboot"
        fi
    else
        echo -e "${YELLOW}jetson-io not found — enable SPI1 manually (see docs); continuing install${NC}"
        echo "  sudo /opt/nvidia/jetson-io/jetson-io.py  → Configure 40-pin header → enable spi1 → Save & reboot"
    fi
else
    echo -e "${YELLOW}Not a Jetson — skipping SPI1 enablement${NC}"
fi

# Step 1e: SPI access group + udev rule so non-root users can talk to /dev/spidev*
groupadd -f spi
usermod -aG spi "$INSTALL_USER"
# Jetson.GPIO opens /dev/gpiochip* (root:gpio 0660 via NVIDIA's udev rule); the
# first user of a JetPack image is in that group, any other install user is not.
if [ -f /etc/nv_tegra_release ]; then
    groupadd -f gpio
    usermod -aG gpio "$INSTALL_USER"
fi

cat <<'EOF' > /etc/udev/rules.d/99-storybot-spi.rules
# Allow members of the 'spi' group read/write access to spidev devices
SUBSYSTEM=="spidev", GROUP="spi", MODE="0660"
EOF
echo -e "${GREEN}SPI udev rule installed${NC}"

# Step 1f: Jetson performance — 25W "Super" power mode + persistent jetson_clocks
# "Super" mode on the Orin Nano is enabled by the KERNEL DTB, not by nvpmodel:
# the official devkit-super flash config differs from the plain devkit only in
# selecting the *-super.dtb variant (shipped in /boot on JetPack 6.x). Booting
# it (a) makes the device-tree compatible string contain "super", so NVIDIA's
# nvpower.sh links /etc/nvpmodel.conf to the _super conf whose default mode is
# 25W, and (b) exposes the higher clock tables (GPU 624→918 MHz, EMC
# 2133→3199 MHz). Editing the nvpmodel symlink directly does NOT work:
# nvpower.sh force-reverts it at every boot while the DTB is non-super, and
# the clock tables stay capped anyway. LLM decode is memory-bandwidth bound,
# so the EMC bump is a direct speedup. jetson_clocks pins clocks to the active
# mode's maximums but does not survive reboot — a oneshot unit re-applies it.
if [ -f /etc/nv_tegra_release ] && [[ "$AI_MODE" == true ]]; then
    EXTLINUX=/boot/extlinux/extlinux.conf
    FDT_PATH="$(sed -n 's/^[[:space:]]*FDT[[:space:]]\+//p' "$EXTLINUX" 2>/dev/null | head -1)"
    if [[ "$FDT_PATH" == *-super.dtb ]]; then
        echo -e "${GREEN}Super DTB already selected in extlinux.conf${NC}"
    elif [[ -n "$FDT_PATH" ]]; then
        # jetson-io copies the base DTB to dtb/kernel_<name>.dtb; the super
        # variant lives in /boot without the kernel_ prefix.
        FDT_BASE="$(basename "$FDT_PATH" .dtb)"
        SUPER_SRC="/boot/${FDT_BASE#kernel_}-super.dtb"
        SUPER_DST="$(dirname "$FDT_PATH")/${FDT_BASE}-super.dtb"
        if [[ -f "$SUPER_SRC" ]]; then
            cp "$SUPER_SRC" "$SUPER_DST"
            cp "$EXTLINUX" "${EXTLINUX}.pre-super.bak"
            sed -i "s|$FDT_PATH|$SUPER_DST|" "$EXTLINUX"
            REBOOT_REQUIRED=1
            echo -e "${GREEN}Super DTB selected — 25W mode + full clocks after REBOOT${NC}"
        else
            echo -e "${YELLOW}No super DTB variant for $FDT_PATH — leaving boot config unchanged${NC}"
        fi
    else
        echo -e "${YELLOW}No FDT line in $EXTLINUX — enable the Super DTB manually if supported${NC}"
    fi
    cp "$INSTALL_DIR/deploy/jetson-clocks.service" /etc/systemd/system/jetson-clocks.service
    systemctl daemon-reload
    systemctl enable --now jetson-clocks.service
    echo -e "${GREEN}jetson_clocks pinned at boot via jetson-clocks.service${NC}"

    # Devkits originally flashed as non-super carry old QSPI clock tables
    # (EMC capped at 2133 MHz) that the DTB/nvpmodel cannot raise — that
    # migration is a one-time firmware update deliberately kept OUT of this
    # installer (see deploy/enable-super-firmware.sh). Detect and warn only.
    EMC_MAX_RATE="$(cat /sys/kernel/debug/bpmp/debug/clk/emc/max_rate 2>/dev/null || echo 0)"
    POWER_MODE="$(nvpmodel -q 2>/dev/null | sed -n 's/^NV Power Mode: //p')"
    if [[ "$EMC_MAX_RATE" -lt 3199000000 || ( "$POWER_MODE" != "25W" && "$POWER_MODE" != "MAXN_SUPER" ) ]]; then
        echo ""
        echo -e "${YELLOW}=========================================================================${NC}"
        echo -e "${YELLOW}WARNING: SUPER CLOCKS NOT ACTIVE (power mode: ${POWER_MODE:-unknown}, EMC max: ${EMC_MAX_RATE} Hz).${NC}"
        echo -e "${YELLOW}REBOOT FIRST; IF THIS WARNING PERSISTS ON THE NEXT INSTALL RUN, EXECUTE:${NC}"
        echo -e "${YELLOW}    sudo bash deploy/enable-super-firmware.sh [patched-capsule.Cap]${NC}"
        echo -e "${YELLOW}AND REBOOT AGAIN TO APPLY THE SUPER QSPI FIRMWARE.${NC}"
        echo -e "${YELLOW}IF THE SSD NEEDS THE NVMe COLD-BOOT FIX, PASS THE SELF-BUILT PATCHED${NC}"
        echo -e "${YELLOW}CAPSULE — THE STOCK ONE REVERTS/OMITS THAT FIX. BUILD/ARCHIVE INFO:${NC}"
        echo -e "${YELLOW}    deploy/jetson-orin-nano-nvme-cold-boot-fix.md (Part 3)${NC}"
        echo -e "${YELLOW}=========================================================================${NC}"
        echo ""
    fi
else
    echo -e "${YELLOW}Not a Jetson in AI mode — skipping power mode / jetson_clocks setup${NC}"
fi

echo -e "${GREEN}System dependencies installed${NC}"

# Enable pcscd socket (PC/SC daemon for NFC reader)
systemctl enable --now pcscd.socket
systemctl enable --now pcscd
echo -e "${GREEN}pcscd enabled${NC}"

# pcscd authorizes clients via polkit, which only allows active login sessions
# by default — the headless storybot.service would be rejected. Grant plugdev
# (the user joins plugdev in Step 5).
mkdir -p /etc/polkit-1/rules.d
install -m 0644 "$INSTALL_DIR/deploy/50-pcscd.rules" /etc/polkit-1/rules.d/50-pcscd.rules
echo -e "${GREEN}Polkit pcscd rule installed${NC}"

# Blacklist kernel NFC modules that conflict with pcscd/CCID access to ACR122U
cat > /etc/modprobe.d/storybot-nfc.conf << 'EOF'
# Prevent Linux NFC kernel drivers from grabbing the ACR122U before pcscd can claim it
blacklist pn533_usb
blacklist pn533
blacklist nfc
EOF
modprobe -r pn533_usb pn533 nfc 2>/dev/null || true
echo -e "${GREEN}Kernel NFC modules blacklisted${NC}"

# Step 2: Install Python dependencies
echo ""
echo "Step 2: Installing Python dependencies..."
cd "$INSTALL_DIR"

# Check for uv at the location the rest of the script uses (a login PATH does
# not necessarily include ~/.local/bin). It must also answer: a uv
# left empty by a power cut runs as an empty script and exits 0.
if [[ "$(sudo -u "$INSTALL_USER" "$USER_HOME/.local/bin/uv" --version 2>/dev/null)" != "uv "* ]]; then
    echo "Installing uv package manager..."
    sudo -u "$INSTALL_USER" -H bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi

# Create virtualenv (idempotent - skips if exists and usable). A .venv left
# half-created by an interrupted run has no working Python and `uv sync`
# refuses to use it: drop it and start over.
if [[ -d "$INSTALL_DIR/.venv" ]] &&
   ! sudo -u "$INSTALL_USER" "$INSTALL_DIR/.venv/bin/python" -c '' &>/dev/null; then
    echo "Existing .venv has no working Python — recreating it..."
    # Direct rm -rf (we are root): a half-created .venv may hold root-owned
    # files the install user could not delete.
    rm -rf "$INSTALL_DIR/.venv"
fi
echo "Creating virtual environment..."
if [[ ! -d "$INSTALL_DIR/.venv" ]]; then
    sudo -u "$INSTALL_USER" "$USER_HOME/.local/bin/uv" venv "$INSTALL_DIR/.venv"
else
    echo "Virtual environment already exists, skipping..."
fi

# Install dependencies.
# On the real Jetson (aarch64), CUDA/TensorRT/cuDNN come from system apt
# (nvidia-jetpack) - never pip-install them, so always use a plain sync there.
# On an x86 box in AI mode, pull the jetson extra to emulate the AI stack.
echo "Installing Python packages..."
if [[ "$AI_MODE" == true && "$(uname -m)" != "aarch64" ]]; then
    echo "AI mode on x86 - installing jetson extra (dev emulation)..."
    sudo -u "$INSTALL_USER" "$USER_HOME/.local/bin/uv" sync --extra jetson
else
    sudo -u "$INSTALL_USER" "$USER_HOME/.local/bin/uv" sync
fi
echo -e "${GREEN}Python dependencies installed${NC}"

# On the real Jetson, Jetson.GPIO ships as a SYSTEM apt package
# (python3-jetson-gpio under /usr/lib/python3/dist-packages) and is therefore
# NOT installed by the plain `uv sync` above (it lives in the `jetson` extra,
# which we deliberately skip on aarch64). The device is offline, so PyPI is not
# an option. Without it, app.services.gpio_handler.create_gpio_service() falls
# back to the Mock and physical buttons never reach the app. Symlink the system
# package into the venv so the app picks RealGPIOButtonService. Idempotent.
if [[ "$(uname -m)" == "aarch64" ]]; then
    SYS_JETSON="/usr/lib/python3/dist-packages/Jetson"
    if [[ ! -d "$SYS_JETSON" && -f /etc/nv_tegra_release ]]; then
        apt-get install -y --no-upgrade python3-jetson-gpio || true
    fi
    # Ask the venv for its site-packages: the Python minor version differs
    # between JetPack releases, so the path must not be hardcoded.
    VENV_SITE="$("$INSTALL_DIR/.venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])' 2>/dev/null || true)"
    if [[ -d "$SYS_JETSON" && -d "$VENV_SITE" ]]; then
        sudo -u "$INSTALL_USER" ln -sfn "$SYS_JETSON" "$VENV_SITE/Jetson"
        # Do NOT link the dist metadata: with it present `uv sync` sees an
        # unlocked package and uninstalls it, taking the Jetson link with it.
        # Drop links left by earlier installs so the next sync is harmless.
        for egg in "$VENV_SITE"/Jetson.GPIO-*.egg-info; do
            if [[ -L "$egg" ]]; then rm -f "$egg"; fi
        done
        echo -e "${GREEN}Linked system Jetson.GPIO into the venv${NC}"
    else
        echo -e "${YELLOW}System Jetson.GPIO not found - GPIO buttons will be disabled.${NC}"
        echo "  Install it with: sudo apt install python3-jetson-gpio"
    fi
fi

# Step 3: Download TTS models
if [[ "$AI_MODE" == true ]]; then
    if [[ "$DEV_MODE" == false ]]; then
        echo ""
        echo "Step 3: Downloading TTS models..."
        # Fail-soft like Steps 3b-3d: a failed voice download must not abort
        # the whole installation.
        if sudo -u "$INSTALL_USER" bash "$INSTALL_DIR/deploy/download-models.sh" "$USER_HOME/.local/share/piper"; then
            echo -e "${GREEN}Models downloaded${NC}"
        else
            echo -e "${YELLOW}TTS model download failed — narration will be unavailable until retried.${NC}"
            echo "  Retry later with: bash $INSTALL_DIR/deploy/download-models.sh $USER_HOME/.local/share/piper"
        fi
    else
        echo ""
        echo "Step 3: Skipping model downloads (dev mode)..."
    fi
else
    echo ""
    echo "Step 3: Skipping model downloads (stories-only mode)..."
fi

# Step 3b: Stable Diffusion cover stack (torch + diffusers + models)
# Lives in its own venv at ~/sd-cover (see deploy/install_sd_cover.sh): the
# cover worker runs as a separate process, and torch must never land in the
# app venv. The script is idempotent, so re-running the installer is cheap.
# Fail-soft: stories and narration work without covers.
if [[ "$AI_MODE" == true && "$DEV_MODE" == false && -f /etc/nv_tegra_release ]]; then
    echo ""
    echo "Step 3b: Installing the Stable Diffusion cover stack (~/sd-cover)..."
    if sudo -u "$INSTALL_USER" env -u VIRTUAL_ENV HOME="$USER_HOME" \
        PATH="$USER_HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
        bash "$INSTALL_DIR/deploy/install_sd_cover.sh"; then
        echo -e "${GREEN}Cover stack installed${NC}"
    else
        echo -e "${YELLOW}Cover stack install failed — sticker covers will be unavailable.${NC}"
        echo "  Retry later with: bash $INSTALL_DIR/deploy/install_sd_cover.sh"
    fi
else
    echo ""
    echo "Step 3b: Skipping the Stable Diffusion cover stack..."
fi

# Step 3c: llama-server (story generation): llama.cpp built with CUDA, the
# Qwen GGUF model, an 8 GB swapfile and the systemd unit. Runs as root with
# TARGET_USER set; the script drops to the install user for the clone, build
# and download. Fail-soft: pre-recorded stories work without it.
if [[ "$AI_MODE" == true && "$DEV_MODE" == false && -f /etc/nv_tegra_release ]]; then
    echo ""
    echo "Step 3c: Installing llama-server (first build takes a while)..."
    if TARGET_USER="$INSTALL_USER" bash "$INSTALL_DIR/deploy/install_llama_server.sh"; then
        echo -e "${GREEN}llama-server installed${NC}"
    else
        echo -e "${YELLOW}llama-server install failed — AI story generation will be unavailable.${NC}"
        echo "  Retry later with: sudo TARGET_USER=$INSTALL_USER bash $INSTALL_DIR/deploy/install_llama_server.sh"
    fi
else
    echo ""
    echo "Step 3c: Skipping llama-server..."
fi

# Step 3d: whisper.cpp (transcription of audio stories uploaded in /admin).
# CPU-only build in ~/whisper.cpp plus the "small" model; the app finds that
# location by itself. Fail-soft: uploads work without a transcript.
if [[ "$AI_MODE" == true && "$DEV_MODE" == false ]]; then
    echo ""
    echo "Step 3d: Installing whisper.cpp..."
    if sudo -u "$INSTALL_USER" env -u VIRTUAL_ENV HOME="$USER_HOME" \
        PATH="$USER_HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" \
        bash "$INSTALL_DIR/deploy/install_whisper.sh"; then
        echo -e "${GREEN}whisper.cpp installed${NC}"
    else
        echo -e "${YELLOW}whisper.cpp install failed — audio uploads will not be transcribed.${NC}"
        echo "  Retry later with: bash $INSTALL_DIR/deploy/install_whisper.sh"
    fi
else
    echo ""
    echo "Step 3d: Skipping whisper.cpp..."
fi

# Step 4: Create content directories
echo ""
echo "Step 4: Creating content directories..."
sudo -u "$INSTALL_USER" mkdir -p "$INSTALL_DIR/content/stories"
sudo -u "$INSTALL_USER" mkdir -p "$INSTALL_DIR/content/interactive"
sudo -u "$INSTALL_USER" mkdir -p "$INSTALL_DIR/content/images"
sudo -u "$INSTALL_USER" mkdir -p "$INSTALL_DIR/content/generated"
echo -e "${GREEN}Content directories created${NC}"

# Step 5: Configure hardware permissions
echo ""
echo "Step 5: Configuring hardware permissions..."

# Add user to required groups
usermod -aG audio "$INSTALL_USER"
usermod -aG dialout "$INSTALL_USER"
usermod -aG plugdev "$INSTALL_USER" || true
echo -e "${GREEN}Added $INSTALL_USER to audio, dialout, plugdev groups${NC}"

# No custom udev rule needed for ACR122U — pcscd manages it via CCID.
# Drop the autosuspend rule left by older installs.
rm -f /etc/udev/rules.d/99-storybot-nfc.rules

# Create udev rules for Brother printer
cat > /etc/udev/rules.d/99-storybot-printer.rules << 'EOF'
# Brother QL series printers
SUBSYSTEM=="usb", ATTR{idVendor}=="04f9", MODE="0666", GROUP="plugdev"
EOF
echo -e "${GREEN}Created udev rules for printer${NC}"

# Reload udev rules
udevadm control --reload-rules
udevadm trigger
udevadm settle

# Step 6: Install systemd service
echo ""
echo "Step 6: Installing systemd service..."
# storybot.service and storybot-rollback.sh are templates: substitute the
# install user and directory before installing them.
sed -e "s|__INSTALL_USER__|$INSTALL_USER|g" -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" -e "s|__USER_UID__|$USER_UID|g" \
    "$INSTALL_DIR/deploy/storybot.service" > /etc/systemd/system/storybot.service
cp "$INSTALL_DIR/deploy/storybot-nfc-reset.service" /etc/systemd/system/
cp "$INSTALL_DIR/deploy/storybot-reset-nfc.sh" /usr/local/bin/storybot-reset-nfc.sh
chmod +x /usr/local/bin/storybot-reset-nfc.sh
sed -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" \
    "$INSTALL_DIR/deploy/storybot-rollback.sh" > /usr/local/bin/storybot-rollback.sh
chmod +x /usr/local/bin/storybot-rollback.sh
systemctl daemon-reload
systemctl enable storybot.service
systemctl enable storybot-nfc-reset.service

# Install boot-reconnect unit (D-02)
sed -e "s|__INSTALL_USER__|$INSTALL_USER|g" -e "s|__INSTALL_DIR__|$INSTALL_DIR|g" -e "s|__USER_UID__|$USER_UID|g" \
    "$INSTALL_DIR/deploy/storybot-bt-boot.service" > /etc/systemd/system/storybot-bt-boot.service
loginctl enable-linger "$INSTALL_USER" || true

# Disarm old bluetooth-audio unit (Pitfall 5)
if systemctl list-unit-files | grep -q "bluetooth-audio.service"; then
    systemctl disable bluetooth-audio.service 2>/dev/null || true
    if [[ -d "/run/user/$USER_UID" ]]; then
        sudo -u "$INSTALL_USER" XDG_RUNTIME_DIR="/run/user/$USER_UID" \
            DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$USER_UID/bus" \
            systemctl --user disable bluetooth-audio.service 2>/dev/null || true
    fi
fi

systemctl enable storybot-bt-boot.service
echo -e "${GREEN}Systemd service installed${NC}"

# Step 6b: Configure passwordless sudo for llama-server control
# The storybot service runs as $INSTALL_USER and must stop/start llama-server
# during the SD cover swap cycle. Grant NOPASSWD for just those two commands.
echo ""
if [[ "$AI_MODE" == true ]]; then
    echo "Step 6b: Configuring passwordless sudo for llama-server control..."
    cat > /etc/sudoers.d/storybot-llama << EOF
${INSTALL_USER} ALL=(root) NOPASSWD: /bin/systemctl stop llama-server, /bin/systemctl start llama-server
EOF
    chmod 0440 /etc/sudoers.d/storybot-llama
    visudo -c -f /etc/sudoers.d/storybot-llama
    echo -e "${GREEN}Sudoers entry installed${NC}"
else
    echo "Step 6b: Skipping llama-server sudoers (stories-only mode)..."
fi

# Step 6c: Deploy polkit rule for passwordless WiFi management
echo ""
echo "Step 6c: Deploying polkit rule for WiFi management..."
mkdir -p /etc/polkit-1/rules.d
sed -e "s|__INSTALL_USER__|$INSTALL_USER|g" \
    "$INSTALL_DIR/deploy/50-storybot-wifi.rules" > /etc/polkit-1/rules.d/50-storybot-wifi.rules
chmod 0644 /etc/polkit-1/rules.d/50-storybot-wifi.rules
# Remove the obsolete .pkla left by older installs (ignored by polkit >= 0.106)
rm -f /etc/polkit-1/localauthority/50-local.d/10-storybot-wifi.pkla
echo -e "${GREEN}Polkit WiFi rule installed${NC}"

# Step 6d: Configure Ethernet never-default (prevents WiFi routing breakage)
echo ""
echo "Step 6d: Configuring Ethernet never-default..."
# Topology: Ethernet -> TP-Link AP (local kiosk LAN, NO internet);
#           WiFi      -> upstream router (internet, used for OTA updates).
# For internet via WiFi to survive Ethernet being plugged in, three things
# must hold on EVERY Ethernet profile (not just the one active right now):
#   1. never-default  -> Ethernet never installs a default route.
#   2. route-metric    -> if it ever does, WiFi (metric 600) still wins.
#   3. DNS de-priority -> the TP-Link's DNS (no internet) must not be queried
#      first, otherwise lookups fail even when routing is correct.
mapfile -t ETH_CONNS < <(nmcli -t -f NAME,TYPE connection show | grep ':802-3-ethernet$' | cut -d: -f1)
if [[ ${#ETH_CONNS[@]} -gt 0 ]]; then
    for ETH_CONN in "${ETH_CONNS[@]}"; do
        nmcli connection modify "$ETH_CONN" \
            ipv4.never-default yes ipv6.never-default yes \
            ipv4.route-metric 700 ipv6.route-metric 700 \
            ipv4.dns-priority 200 ipv6.dns-priority 200 \
            ipv4.ignore-auto-dns yes ipv6.ignore-auto-dns yes
        echo -e "${GREEN}Ethernet routing/DNS de-prioritised for '$ETH_CONN'${NC}"
    done
    # Re-apply on the active Ethernet connection so it takes effect now
    # rather than only after the next reboot.
    ACTIVE_ETH=$(nmcli -t -f NAME,TYPE connection show --active | grep ':802-3-ethernet$' | cut -d: -f1)
    if [[ -n "$ACTIVE_ETH" ]]; then
        nmcli connection up "$ACTIVE_ETH" >/dev/null 2>&1 || true
    fi
else
    echo -e "${YELLOW}No Ethernet connection profile found -- skipping never-default${NC}"
fi

# Loosen reverse-path filtering so replies on the WiFi interface aren't
# dropped just because the routing table prefers the Ethernet link for
# the matching subnet (classic dual-interface "WiFi internet stops
# working when Ethernet is plugged in" issue).
cat > /etc/sysctl.d/99-storybot-routing.conf << 'EOF'
net.ipv4.conf.all.rp_filter=2
net.ipv4.conf.default.rp_filter=2
EOF
sysctl --system >/dev/null
echo -e "${GREEN}Loose reverse-path filtering configured${NC}"

# Step 6e: Configure passwordless sudo for service restart (OTA updates)
echo ""
echo "Step 6e: Configuring passwordless sudo for OTA service restart..."
cat > /etc/sudoers.d/storybot-updates << EOF
${INSTALL_USER} ALL=(root) NOPASSWD: /bin/systemctl restart storybot
EOF
chmod 0440 /etc/sudoers.d/storybot-updates
visudo -c -f /etc/sudoers.d/storybot-updates
echo -e "${GREEN}Sudoers entry for OTA updates installed${NC}"

# Step 6f: Configure passwordless sudo for the GPIO power button.
# The service runs as ${INSTALL_USER} with no TTY, so system_control.poweroff()
# (sudo /sbin/poweroff) silently fails on every press without this rule.
echo ""
echo "Step 6f: Configuring passwordless sudo for GPIO poweroff button..."
cat > /etc/sudoers.d/storybot-poweroff << EOF
${INSTALL_USER} ALL=(root) NOPASSWD: /sbin/poweroff
EOF
chmod 0440 /etc/sudoers.d/storybot-poweroff
visudo -c -f /etc/sudoers.d/storybot-poweroff
echo -e "${GREEN}Sudoers entry for GPIO poweroff installed${NC}"

# Step 6f2: Hardware power button -> immediate poweroff.
# Separate from the GPIO button above: this is the carrier board's power key,
# which GNOME grabs and answers with a Cancel / Power Off dialog and a 60s
# countdown. See deploy/install-powerkey.sh.
echo ""
echo "Step 6f2: Configuring immediate poweroff for the hardware power button..."
bash "$INSTALL_DIR/deploy/install-powerkey.sh"
echo -e "${GREEN}Hardware power button configured${NC}"

# Step 6g: Configure Avahi (mDNS) so devices on the TP-Link AP can reach
# the device as storybot.local without knowing its IP address.
echo ""
echo "Step 6g: Configuring Avahi mDNS announcement..."
if grep -q "^#host-name=" /etc/avahi/avahi-daemon.conf; then
    sed -i "s/^#host-name=.*/host-name=storybot/" /etc/avahi/avahi-daemon.conf
elif ! grep -q "^host-name=" /etc/avahi/avahi-daemon.conf; then
    sed -i "/^\[server\]/a host-name=storybot" /etc/avahi/avahi-daemon.conf
fi
# Announce on every physical link: the admin phone may reach the device through
# the TP-Link AP (Ethernet) or through the upstream router (WiFi). Restricting
# Avahi to the Ethernet interface made storybot.local invisible over WiFi.
# Skip only the virtual interfaces, whose addresses are unreachable from the LAN.
sed -i "/^allow-interfaces=/d" /etc/avahi/avahi-daemon.conf
AVAHI_DENY="docker0,l4tbr0,tailscale0,usb0,usb1"
if grep -q "^#\?deny-interfaces=" /etc/avahi/avahi-daemon.conf; then
    sed -i "s/^#\?deny-interfaces=.*/deny-interfaces=$AVAHI_DENY/" /etc/avahi/avahi-daemon.conf
else
    sed -i "/^\[server\]/a deny-interfaces=$AVAHI_DENY" /etc/avahi/avahi-daemon.conf
fi
echo -e "${GREEN}Avahi announcing on Ethernet and WiFi (ignoring $AVAHI_DENY)${NC}"

# WiFi power save makes the radio sleep through multicast frames, so mDNS
# queries from phones are dropped and storybot.local resolves only sporadically.
# NetworkManager reads conf.d in lexical order (last wins), and Ubuntu ships
# default-wifi-powersave-on.conf (wifi.powersave = 3) there; a "99-" prefix
# sorts before "default-" and gets overridden, so use a "zz-" prefix.
rm -f /etc/NetworkManager/conf.d/99-storybot-wifi-powersave.conf
cat > /etc/NetworkManager/conf.d/zz-storybot-wifi-powersave.conf << 'EOF'
[connection]
wifi.powersave = 2
EOF
systemctl reload NetworkManager
# Apply it now without bouncing the link (the installer may be running over
# SSH on that very WiFi); the NM setting takes over on the next connect.
for WIFI_IFACE in $(nmcli -t -f DEVICE,TYPE device | grep ':wifi$' | cut -d: -f1); do
    iw dev "$WIFI_IFACE" set power_save off 2>/dev/null || true
done
echo -e "${GREEN}WiFi power save disabled (keeps mDNS reachable over WiFi)${NC}"

cat > /etc/avahi/services/storybot.service << 'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">StoryBot on %h</name>
  <service>
    <type>_http._tcp</type>
    <port>80</port>
  </service>
</service-group>
EOF

systemctl enable --now avahi-daemon
systemctl restart avahi-daemon
echo -e "${GREEN}Avahi configured -- device reachable at http://storybot.local${NC}"

# Step 6h: Keep the clock right. There is no RTC battery, so the device boots
# in 1970 and TLS (git pull, update checks) fails. timesyncd handles networks
# where NTP works and, offline, restores the last saved time at boot; the
# school network blocks UDP 123, so fall back to an HTTP Date header.
echo ""
echo "Step 6h: Configuring clock sync (NTP + HTTP fallback)..."
timedatectl set-ntp true
cp "$INSTALL_DIR/deploy/storybot-http-time.sh" /usr/local/bin/storybot-http-time.sh
chmod +x /usr/local/bin/storybot-http-time.sh
cp "$INSTALL_DIR/deploy/storybot-http-time.service" "$INSTALL_DIR/deploy/storybot-http-time.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now storybot-http-time.timer
echo -e "${GREEN}Clock sync configured (timesyncd + storybot-http-time.timer)${NC}"

# Step 7: Configure Nginx reverse proxy
echo ""
echo "Step 7: Configuring Nginx reverse proxy..."
cp "$INSTALL_DIR/deploy/storybot-nginx.conf" /etc/nginx/sites-available/storybot
ln -sf /etc/nginx/sites-available/storybot /etc/nginx/sites-enabled/storybot
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl enable nginx
systemctl restart nginx
echo -e "${GREEN}Nginx configured${NC}"

# Step 8: Configure GDM3 autologin (AI/kiosk devices only)
echo ""
if [[ "$AI_MODE" == true ]]; then
    echo "Step 8: Configuring GDM3 autologin..."
    cat > /etc/gdm3/custom.conf << GDMEOF
[daemon]
AutomaticLoginEnable=true
AutomaticLogin=$INSTALL_USER

[security]

[xdmcp]

[chooser]

[debug]
GDMEOF
    echo -e "${GREEN}GDM3 autologin configured${NC}"
else
    echo "Step 8: Skipping GDM3 autologin (stories-only mode)..."
fi

# Step 9: Configure GNOME autostart (Firefox kiosk + unclutter) — AI/kiosk only
echo ""
if [[ "$AI_MODE" == true ]]; then
    echo "Step 9: Configuring kiosk autostart..."

    # Install Firefox as a native .deb from Mozilla's APT repo. Ubuntu's own
    # `firefox` package is only a transitional wrapper around the snap: on a
    # fresh image without the snap, /usr/bin/firefox just prints "requires the
    # firefox snap" and exits, leaving the kiosk on the bare desktop. The snap
    # would not work here anyway: its confinement cannot read the hidden
    # ~/.storybot-kiosk-profile directory. Pin priority 1000 lets apt replace
    # the transitional package (epoch 1:) with Mozilla's lower version string.
    install -d -m 0755 /etc/apt/keyrings
    if [[ ! -s "$MOZKEY" ]]; then
        # Download to a fixed .part name and mv: a curl cut mid-transfer must
        # never leave a partial key that the -s check above would accept as
        # good. No mktemp: it would create the key 0600 and apt (user _apt)
        # could not read it — chmod 0644 before moving it into place.
        MOZKEY_TMP="$MOZKEY.part"
        if ! curl -fsSL -o "$MOZKEY_TMP" https://packages.mozilla.org/apt/repo-signing-key.gpg; then
            rm -f "$MOZKEY_TMP"
            echo -e "${RED}ERROR: Mozilla APT signing key download failed${NC}"
            exit 1
        fi
        chmod 0644 "$MOZKEY_TMP"
        mv "$MOZKEY_TMP" "$MOZKEY"
    fi
    cat > /etc/apt/sources.list.d/mozilla.list << 'MOZLISTEOF'
deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main
MOZLISTEOF
    cat > /etc/apt/preferences.d/mozilla << 'MOZPINEOF'
Package: *
Pin: origin packages.mozilla.org
Pin-Priority: 1000
MOZPINEOF
    if ! dpkg-query -W -f='${Version}' firefox 2>/dev/null | grep -q '~build'; then
        apt-get update
        apt-get install -y --allow-downgrades firefox
    fi
    if ! firefox --version > /dev/null 2>&1; then
        echo -e "${RED}ERROR: firefox is not runnable after install${NC}"
        exit 1
    fi
    echo -e "${GREEN}Firefox (Mozilla .deb) installed: $(firefox --version)${NC}"

    sudo -u "$INSTALL_USER" mkdir -p "$USER_HOME/.config/autostart"
    # Pre-create the Firefox kiosk profile directory. Launching firefox with
    # -profile pointing at a non-existent path fails with "Your Firefox profile
    # cannot be loaded. It may be missing or inaccessible."
    sudo -u "$INSTALL_USER" mkdir -p "$USER_HOME/.storybot-kiosk-profile"

    # Allow audio autoplay without a user gesture. Stories are triggered by NFC
    # taps, which arrive over SSE (a network event, not a click/touch), so
    # Firefox's default autoplay block makes audioElement.play() throw
    # NotAllowedError and the UI snaps back to idle. 0 = allow audio & video.
    # Also suppress every Firefox-level popup that could appear over the kiosk
    # (update nags, default-browser check, welcome/whatsnew screens, crash
    # restore, and web-page notification permission prompts). Kiosk users have
    # no keyboard/mouse, so any of these would soft-lock the UX.
    sudo -u "$INSTALL_USER" tee "$USER_HOME/.storybot-kiosk-profile/user.js" > /dev/null << 'AUTOPLAYEOF'
user_pref("media.autoplay.default", 0);
user_pref("media.autoplay.blocking_policy", 0);

// Kiosk: suppress all Firefox-level popups/notifications over the UI
user_pref("app.update.auto", false);
user_pref("app.update.enabled", false);
user_pref("app.update.service.enabled", false);
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("startup.homepage_welcome_url", "");
user_pref("startup.homepage_welcome_url.additional", "");
user_pref("browser.aboutwelcome.enabled", false);
user_pref("browser.messaging-system.whatsNewPanel.enabled", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("datareporting.healthreport.uploadEnabled", false);
user_pref("browser.discovery.enabled", false);
user_pref("browser.crashReports.unsubmittedCheck.autoSubmit2", false);
user_pref("browser.tabs.crashReporting.sendReport", false);
user_pref("browser.sessionstore.resume_from_crash", false);
// Block web push permission prompts (the kiosk app needs no notifications)
user_pref("dom.webnotifications.enabled", false);
user_pref("permissions.default.desktop-notification", 2);
// First-run "Welcome to Firefox" Terms of Use modal: shown while
// acceptedVersion < termsofuse.minimumVersion, independent of about:welcome.
user_pref("termsofuse.acceptedVersion", 999);
user_pref("termsofuse.acceptedDate", "1735689600000");
user_pref("termsofuse.bypassNotification", true);
user_pref("trailhead.firstrun.didSeeAboutWelcome", true);
AUTOPLAYEOF

    # Enterprise policies are applied before the first window opens, so they
    # reliably skip the first-run onboarding and Terms of Use screens that
    # user.js prefs alone have not always suppressed. The Mozilla .deb reads
    # them from its distribution dir; the file is not package-owned, so it
    # survives Firefox upgrades.
    install -d -m 0755 /usr/lib/firefox/distribution
    cat > /usr/lib/firefox/distribution/policies.json << 'POLICIESEOF'
{
  "policies": {
    "SkipTermsOfUse": true,
    "OverrideFirstRunPage": "",
    "OverridePostUpdatePage": "",
    "DontCheckDefaultBrowser": true,
    "DisableAppUpdate": true,
    "DisableTelemetry": true,
    "DisableProfileImport": true,
    "UserMessaging": {
      "SkipOnboarding": true,
      "ExtensionRecommendations": false,
      "FeatureRecommendations": false,
      "UrlbarInterventions": false,
      "MoreFromMozilla": false,
      "Locked": true
    }
  }
}
POLICIESEOF
    chmod 0644 /usr/lib/firefox/distribution/policies.json

    cat > "$USER_HOME/.config/autostart/storybot-kiosk.desktop" << 'KIOSKEOF'
[Desktop Entry]
Type=Application
Name=StoryBot Kiosk
Comment=Launch Firefox kiosk for StoryBot
Exec=bash -c "unclutter -idle 0.5 & until curl -sf -o /dev/null http://localhost/api/system/status; do sleep 1; done; firefox --kiosk --purgecaches --no-remote -profile $HOME/.storybot-kiosk-profile http://localhost/"
Hidden=false
NoDisplay=false
X-GNOME-Autostart-enabled=true
KIOSKEOF
    chown "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.config/autostart/storybot-kiosk.desktop"

    # Rotate the kiosk display 180 degrees at login. mutter's monitors.xml
    # persistence is unreliable on this JetPack build, so a login autostart
    # applies the rotation via the same D-Bus interface mutter uses (idempotent).
    sudo -u "$INSTALL_USER" mkdir -p "$USER_HOME/.local/bin"
    cat > "$USER_HOME/.local/bin/storybot-rotate.sh" << 'ROTEOF'
#!/usr/bin/env bash
# Rotate the StoryBot kiosk display 180 degrees on GNOME/Wayland login.
set -u
DEST=org.gnome.Mutter.DisplayConfig
OBJ=/org/gnome/Mutter/DisplayConfig
CONNECTOR=DP-1
TRANSFORM=2          # 0=normal 1=90 2=180 3=270
for _ in $(seq 1 30); do
  state=$(gdbus call --session --dest "$DEST" --object-path "$OBJ" \
    --method "$DEST".GetCurrentState 2>/dev/null) && [ -n "$state" ] && break
  sleep 1
done
[ -n "${state:-}" ] || { echo "DisplayConfig not available" >&2; exit 1; }
serial=$(printf '%s' "$state" | sed -n 's/^(uint32 \([0-9]*\),.*/\1/p')
mode=$(printf '%s' "$state" \
  | grep -oE "'[0-9]+x[0-9]+@[0-9.]+'[^{]*\{'is-current': <true>" \
  | grep -oE "^'[0-9]+x[0-9]+@[0-9.]+'" | tr -d "'" | head -1)
[ -n "$mode" ] || mode=1024x600@60.05108642578125
gdbus call --session --dest "$DEST" --object-path "$OBJ" \
  --method "$DEST".ApplyMonitorsConfig \
  "$serial" 1 \
  "[(0, 0, 1.0, uint32 $TRANSFORM, true, [('$CONNECTOR', '$mode', @a{sv} {})])]" \
  "@a{sv} {}"
ROTEOF
    chmod +x "$USER_HOME/.local/bin/storybot-rotate.sh"
    chown "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.local/bin/storybot-rotate.sh"
    cat > "$USER_HOME/.config/autostart/storybot-rotate.desktop" << ROTDESKEOF
[Desktop Entry]
Type=Application
Name=StoryBot Display Rotate
Comment=Rotate the kiosk display 180 degrees at login
Exec=$USER_HOME/.local/bin/storybot-rotate.sh
Hidden=false
NoDisplay=false
X-GNOME-Autostart-enabled=true
ROTDESKEOF
    chown "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.config/autostart/storybot-rotate.desktop"

    # Rotate touch input 180° to match the rotated display. Mutter rotates the
    # video output but not this external USB touchscreen's coordinates, so a
    # libinput calibration matrix flips it (x'=1-x, y'=1-y).
    cat <<'EOF' > /etc/udev/rules.d/99-storybot-touch.rules
# 180° touch coordinate flip to match the kiosk display rotation
SUBSYSTEM=="input", ENV{ID_INPUT_TOUCHSCREEN}=="1", ENV{LIBINPUT_CALIBRATION_MATRIX}="-1 0 1 0 -1 1"
EOF
    udevadm control --reload-rules
    udevadm trigger
    echo -e "${GREEN}Touchscreen rotation udev rule installed${NC}"
    echo -e "${GREEN}Kiosk autostart configured${NC}"
else
    echo "Step 9: Skipping Firefox kiosk autostart (stories-only mode)..."
fi

# Step 10: Configure screen-never-blocks + silence desktop notifications (AI/kiosk only)
echo ""
if [[ "$AI_MODE" == true ]]; then
    echo "Step 10: Configuring screen settings..."
    # gsettings here must run in the user's GNOME D-Bus session, so they are
    # applied via a one-shot login autostart (same pattern as screen blanking):
    #   - show-banners / show-in-lock-screen: kill GNOME notification banners
    #   - update-notifier: kill the "pending updates" / Ubuntu Pro nags
    # A kiosk user has no keyboard/mouse, so any banner over the UI is a dead end.
    cat > "$USER_HOME/.config/autostart/storybot-screen-setup.desktop" << 'SCREENEOF'
[Desktop Entry]
Type=Application
Name=StoryBot Screen Setup
Comment=Disable screen blanking and desktop notifications (runs once)
Exec=bash -c "gsettings set org.gnome.desktop.session idle-delay 0 && gsettings set org.gnome.desktop.screensaver lock-enabled false && gsettings set org.gnome.desktop.notifications show-banners false && gsettings set org.gnome.desktop.notifications show-in-lock-screen false && gsettings set com.ubuntu.update-notifier no-show-notifications true && rm -f ~/.config/autostart/storybot-screen-setup.desktop"
Hidden=false
NoDisplay=false
X-GNOME-Autostart-enabled=true
SCREENEOF
    chown "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.config/autostart/storybot-screen-setup.desktop"

    # Mask the OS notifier autostarts per-user (overrides /etc/xdg/autostart
    # without touching system files). These are the processes that actually pop
    # the "updates available", Ubuntu Pro/ESM, print, disk, and calendar-alarm
    # banners. A Hidden=true stub in the user's autostart suppresses each one.
    for notifier in update-notifier ubuntu-advantage-notification \
                    org.gnome.SettingsDaemon.PrintNotifications \
                    org.gnome.Evolution-alarm-notify \
                    org.gnome.SettingsDaemon.DiskUtilityNotify; do
        printf '[Desktop Entry]\nType=Application\nHidden=true\n' \
            > "$USER_HOME/.config/autostart/${notifier}.desktop"
        chown "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.config/autostart/${notifier}.desktop"
    done
    echo -e "${GREEN}Screen settings + notification suppression configured${NC}"
else
    echo "Step 10: Skipping screen settings (stories-only mode)..."
fi

# Step 11: Fix file ownership
echo ""
echo "Step 11: Fixing file ownership..."
chown -R "$INSTALL_USER:$INSTALL_USER" "$INSTALL_DIR"
if [[ -d "$USER_HOME/.config/autostart" ]]; then
    chown -R "$INSTALL_USER:$INSTALL_USER" "$USER_HOME/.config/autostart"
fi
echo -e "${GREEN}File ownership fixed${NC}"

# Step 11b: Pin nvidia-l4t-bootloader.
# Upgrading this package stages a stock QSPI capsule that reverts the patched
# UEFI carrying the NVMe cold-boot fix, after which the board only boots from a
# warm reset. Applies to every Jetson regardless of AI mode; the package is
# absent on the x86 dev machine, so the hold is skipped there.
echo ""
echo "Step 11b: Pinning Jetson bootloader package..."
if dpkg -s nvidia-l4t-bootloader >/dev/null 2>&1; then
    apt-mark hold nvidia-l4t-bootloader >/dev/null
    echo -e "${GREEN}nvidia-l4t-bootloader held (protects the NVMe cold-boot fix)${NC}"
    echo "  Unhold only when deliberately taking a bootloader update, then"
    echo "  re-apply the patched capsule — see Part 3.5 of"
    echo "  deploy/jetson-orin-nano-nvme-cold-boot-fix.md"
else
    echo "  nvidia-l4t-bootloader not installed — skipping (not a Jetson)"
fi

# Step 12: Print TP-Link WiFi setup instructions
echo ""
echo "================================================"
echo "WiFi Access Point Setup (MANUAL)"
echo "================================================"
echo ""
echo "The TP-Link TL-WR802N must be configured manually:"
echo ""
echo "1. Connect the TP-Link to the Jetson via Ethernet"
echo "2. Connect to the TP-Link's default WiFi (see device label)"
echo "3. Open browser to http://192.168.0.1 (login: admin/admin)"
echo "4. Wireless Settings:"
echo "   - SSID: StoryBot"
echo "5. Wireless Security:"
echo "   - WPA/WPA2-Personal"
echo "   - Set a secure password"
echo "6. Leave Network > LAN and DHCP on the TP-Link defaults"
echo "   (AP at 192.168.0.1, DHCP server enabled)"
echo "7. Reboot the AP"
echo ""
echo "Leave the Jetson's Ethernet on DHCP (the default): Step 6d already keeps"
echo "it from taking over the default route or DNS. Optionally reserve its"
echo "address in the TP-Link's DHCP > Address Reservation page."
echo ""
echo "Teachers access the admin panel via mDNS: http://storybot.local/admin"
echo "Fallback: the Jetson's IP from the TP-Link's DHCP client list"
echo "  (e.g. http://192.168.0.101/admin)"
echo ""

# Completion summary
echo ""
echo "================================================"
if [[ "$AI_MODE" == true ]]; then
    echo -e "${GREEN}Installation Complete! (Full AI Mode)${NC}"
else
    echo -e "${GREEN}Installation Complete! (Stories-Only Mode)${NC}"
fi
echo "================================================"
echo ""
echo "Installed:"
echo "  - Python dependencies (uv sync)"
echo "  - Nginx reverse proxy (port 80 -> 8000)"
echo "  - StoryBot systemd service"
echo "  - Polkit WiFi rule"
echo "  - Avahi mDNS (http://storybot.local)"
if [[ "$AI_MODE" == true ]]; then
    echo "  - NVIDIA JetPack (GPU + CUDA)"
    if [[ "$DEV_MODE" == false ]]; then
        echo "  - Piper TTS models at $USER_HOME/.local/share/piper"
    fi
    echo "  - GDM3 autologin for user $INSTALL_USER"
    echo "  - Firefox kiosk autostart"
    echo "  - Screen-never-blocks (activates on first login)"
    echo "  - Desktop notifications silenced (banners + update/Pro nags)"
    echo "  - Cursor hiding (unclutter)"
    echo "  - Llama-server sudoers entry"
else
    echo -e "${YELLOW}Skipped (stories-only mode):${NC}"
    echo "  - nvidia-jetpack"
    echo "  - TTS model downloads"
    echo "  - GDM3 autologin"
    echo "  - Firefox kiosk autostart"
    echo "  - Screen-never-blocks"
    echo "  - Llama-server sudoers"
    echo ""
    echo "  Access admin panel at: http://localhost/admin"
fi
echo ""
echo "To start StoryBot:"
echo "  sudo systemctl start storybot"
echo ""
echo "To check status:"
echo "  sudo systemctl status storybot"
echo "  sudo journalctl -u storybot -f"
echo ""
if [[ "$AI_MODE" == true ]]; then
    echo "After reboot:"
    echo "  - StoryBot service starts automatically (systemd)"
    echo "  - Firefox opens in kiosk mode (GNOME autostart)"
    echo "  - Screen stays on, cursor hides automatically"
else
    echo "After reboot:"
    echo "  - StoryBot service starts automatically (systemd)"
    echo "  - Access admin panel at http://localhost/admin"
fi
echo ""
