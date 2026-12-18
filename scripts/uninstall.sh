#!/usr/bin/env bash
# Remove what scripts/install.sh and NIKA runs created: labs, Docker images,
# caches, host settings, Containerlab, and gnmic.
# Keeps Docker, a uv installed outside the repo, apt packages, the source tree,
# .env, config/, and results/.
# Usage: ./scripts/uninstall.sh [options]
set -euo pipefail

INOTIFY_CONF=/etc/sysctl.d/99-nika-inotify.conf
NEIGH_CONF=/etc/sysctl.d/99-nika-neigh.conf
VRF_MODULES_CONF=/etc/modules-load.d/nika-vrf.conf
UBLK_MODULES_CONF=/etc/modules-load.d/nika-agentenv-ublk.conf
UBLK_MODPROBE_CONF=/etc/modprobe.d/nika-agentenv-ublk.conf
AGENTENV_CONTAINER="${AGENTENV_CONTAINER:-nika-agentenv}"
SUDOERS_FILE=/etc/sudoers.d/nika-host-tc
GNMIC_BIN=/usr/local/bin/gnmic

ASSUME_YES=0
PRUNE_BUILD_CACHE=0
ORIG_ARGS=("$@")

usage() {
  cat <<EOF
Usage: ./scripts/uninstall.sh [options]

Removes everything NIKA set up on this host:
  - running sessions, Kathara labs, Containerlab labs, the Batfish container,
    and the AgentENV container (${AGENTENV_CONTAINER}) with its sandboxes
  - Docker images NIKA built or pulled (nika/*, kathara/*, k3s, srlinux,
    vendor router images, build parents, legacy tags) unless a non-NIKA
    container still uses them, and the Kathara Docker network plugins
  - the inotify and neighbor table sysctl files (original values restored),
    ${SUDOERS_FILE}, ${VRF_MODULES_CONF}, and the AgentENV ublk_drv module
    files
  - Containerlab (clab_admins group, plus the package and /etc/containerlab
    from older installers) and the ${GNMIC_BIN} older installers added
  - ~/.config/kathara.conf and, in the repo, .venv (with clab and gnmic),
    .nika_cache (with uv and its cache when the installer added them) and
    runtime/ at the main NIKA checkout (including Firecracker
    images, after unmounting runtime/firecracker and removing its /etc/fstab
    entry when the host setup mounted a loop file there)
  - the Firecracker host settings: the userfaultfd udev rule, the huge-pages
    sysctl file (original reservation restored), and the GRUB huge-pages file
    of older manual setups (its huge pages stay reserved until the next reboot)

Keeps Docker and docker group membership, sbx and kvm group membership, a uv
installed outside the repo, apt packages that installers added (btrfs-progs,
and clang and skopeo from older ones), the source tree, .env, config/, and
results/.

Options:
  -y, --yes             Do not ask for confirmation
  --prune-build-cache   Also run 'docker builder prune -af'; the build cache
                        is shared with non-NIKA builds on this host
  -h, --help            Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    -y|--yes) ASSUME_YES=1; shift ;;
    --prune-build-cache) PRUNE_BUILD_CACHE=1; shift ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
# runtime/ and .nika_cache/ live at the main checkout, shared by worktrees.
if common="$(git -C "${ROOT}" rev-parse --git-common-dir 2>/dev/null)" && [[ -n "${common}" ]]; then
  [[ "${common}" == /* ]] || common="${ROOT}/${common}"
  NIKA_STATE="$(cd "$(dirname -- "${common}")" && pwd -P)"
else
  NIKA_STATE="${ROOT}"
fi
NIKA_CACHE="${NIKA_STATE}/.nika_cache"
NIKA_RUNTIME="${NIKA_STATE}/runtime"
VENV_DIR="${UV_PROJECT_ENVIRONMENT:-.venv}"
[[ "${VENV_DIR}" == /* ]] || VENV_DIR="${ROOT}/${VENV_DIR}"
export PATH="${VENV_DIR}/bin:${NIKA_CACHE}/bin:${HOME}/.local/bin:${PATH}"

log() { printf '+ %s\n' "$*"; }
warn() { printf '! %s\n' "$*" >&2; }

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then
  SUDO=sudo
fi

docker_usable() {
  command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

confirm() {
  if [[ "${ASSUME_YES}" -eq 1 ]]; then
    return
  fi
  if [[ ! -r /dev/tty ]]; then
    echo "error: non-interactive uninstall needs --yes" >&2
    exit 2
  fi
  printf 'Remove NIKA labs, images, caches, host settings, Containerlab and gnmic from this host? [y/N] ' >/dev/tty
  local reply
  read -r reply </dev/tty || reply=""
  [[ "${reply}" == [yY] || "${reply}" == [yY][eE][sS] ]] || { echo "Aborted."; exit 1; }
}

nika_cli_available() {
  [[ -x "${VENV_DIR}/bin/nika" ]] && command -v uv >/dev/null 2>&1
}

OWNED_IMAGES=()

stop_labs() {
  if nika_cli_available; then
    log "Closing NIKA sessions and wiping Kathara/Containerlab labs"
    uv run --no-sync nika session wipe -y || warn "nika session wipe failed; removing lab containers directly"
    local owned
    if owned="$(uv run --no-sync nika images list --owned)"; then
      mapfile -t OWNED_IMAGES <<<"${owned}"
    else
      warn "Could not list NIKA images; only nika/* and NIKA-labeled images will be removed"
    fi
  elif command -v clab >/dev/null 2>&1; then
    ${SUDO} "$(command -v clab)" destroy --all --cleanup --yes --log-level error || true
  fi
  docker_usable || return 0

  local ids
  ids="$(
    {
      docker ps -aq --filter label=app=kathara
      docker ps -aq --filter label=containerlab
      docker ps -aq --filter name=nika-batfish-
      docker images -q 'nika/*' | sort -u | while read -r image; do
        docker ps -aq --filter "ancestor=${image}"
      done
    } | sort -u
  )"
  if [[ -n "${ids}" ]]; then
    log "Removing leftover NIKA containers"
    # shellcheck disable=SC2086
    docker rm -f ${ids} >/dev/null
  fi
  local networks
  networks="$(docker network ls -q --filter label=app=kathara)"
  if [[ -n "${networks}" ]]; then
    # shellcheck disable=SC2086
    docker network rm ${networks} >/dev/null || warn "Some Kathara networks are still in use"
  fi
  docker network prune -f --filter label=containerlab >/dev/null || true
}

remove_agentenv() {
  # Its sandboxes go with it; the pulled image stays for a reinstall.
  if docker ps -a --format '{{.Names}}' | grep -qx "${AGENTENV_CONTAINER}"; then
    docker rm -f "${AGENTENV_CONTAINER}" >/dev/null
    log "Removed the AgentENV container ${AGENTENV_CONTAINER}"
  fi
}

remove_images() {
  if ! docker_usable; then
    warn "Docker not usable; skipping image removal"
    return
  fi
  local refs
  mapfile -t refs < <(
    {
      printf '%s\n' "${OWNED_IMAGES[@]}"
      docker images --format '{{.Repository}}:{{.Tag}}' 'nika/*'
      docker images --format '{{.Repository}}:{{.Tag}}' 'kathara/nika-*'
      docker images -aq --no-trunc --filter "label=io.nika.image"
    } | sed '/^$/d; /<none>/d' | sort -u
  )
  # The classic builder keeps unlabeled step images as parents of each NIKA
  # build; walk those chains until an image tagged outside NIKA.
  local -A owned=()
  local ref parent tag foreign ancestors=()
  for ref in "${refs[@]}"; do owned[$ref]=1; done
  for ref in "${refs[@]}"; do
    parent="$(docker image inspect -f '{{.Parent}}' "${ref}" 2>/dev/null || true)"
    while [[ -n "${parent}" && -z "${owned[$parent]:-}" ]]; do
      foreign=0
      for tag in $(docker image inspect -f '{{join .RepoTags " "}}' "${parent}" 2>/dev/null || echo "?"); do
        [[ -n "${owned[$tag]:-}" ]] || foreign=1
      done
      [[ "${foreign}" -eq 0 ]] || break
      owned[$parent]=1
      ancestors+=("${parent}")
      parent="$(docker image inspect -f '{{.Parent}}' "${parent}" 2>/dev/null || true)"
    done
  done
  refs+=("${ancestors[@]}")
  log "Removing NIKA Docker images"
  local pass=0 removed kept
  # Later passes remove parents once their children are gone.
  while [[ ${#refs[@]} -gt 0 ]]; do
    pass=$((pass + 1))
    removed=0
    kept=()
    for ref in "${refs[@]}"; do
      docker image inspect "${ref}" >/dev/null 2>&1 || continue
      if docker image rm "${ref}" >/dev/null 2>&1; then
        removed=$((removed + 1))
      else
        kept+=("${ref}")
      fi
    done
    log "Pass ${pass}: removed ${removed} image reference(s)"
    refs=("${kept[@]}")
    [[ "${removed}" -gt 0 ]] || break
  done
  for ref in "${refs[@]}"; do
    warn "Kept ${ref} (used by a non-NIKA container or image)"
  done

  local plugin
  while read -r plugin; do
    [[ -n "${plugin}" ]] || continue
    log "Removing Docker plugin ${plugin}"
    docker plugin disable -f "${plugin}" >/dev/null 2>&1 || true
    docker plugin rm -f "${plugin}" >/dev/null || warn "Could not remove plugin ${plugin}"
  done < <(docker plugin ls --format '{{.Name}}' | grep '^kathara/katharanp' || true)

  if [[ "${PRUNE_BUILD_CACHE}" -eq 1 ]]; then
    log "Pruning Docker build cache"
    docker builder prune -af >/dev/null
  fi
}

restore_sysctl_conf() {
  # Usage: restore_sysctl_conf CONF LABEL
  local conf="$1" label="$2"
  [[ -f "${conf}" ]] || return 0
  local key original unknown=0
  local -A originals=()
  while IFS='=' read -r key _; do
    [[ -n "${key}" && "${key}" != \#* ]] || continue
    originals[$key]="$(sed -n "s/^# nika-original ${key//./\\.}=//p" "${conf}")"
  done < "${conf}"
  ${SUDO} rm -f "${conf}"
  for key in "${!originals[@]}"; do
    original="${originals[$key]}"
    if [[ "${original}" =~ ^[0-9]+$ ]]; then
      ${SUDO} sysctl -qw "${key}=${original}"
    else
      unknown=1
    fi
  done
  # Re-apply any other host sysctl files that set the same keys.
  ${SUDO} sysctl --system >/dev/null
  if [[ "${unknown}" -eq 1 ]]; then
    warn "Original ${label} were not recorded (older installer); kernel defaults return after reboot"
  fi
  log "Removed ${conf} and restored ${label}"
}

remove_host_tools() {
  if [[ -f "${SUDOERS_FILE}" ]]; then
    ${SUDO} rm -f "${SUDOERS_FILE}"
    log "Removed ${SUDOERS_FILE}"
  fi
  # The loaded vrf module and linux-modules-extra stay; only boot-time loading goes.
  if [[ -f "${VRF_MODULES_CONF}" ]]; then
    ${SUDO} rm -f "${VRF_MODULES_CONF}"
    log "Removed ${VRF_MODULES_CONF}"
  fi
  local conf
  for conf in "${UBLK_MODULES_CONF}" "${UBLK_MODPROBE_CONF}"; do
    if [[ -f "${conf}" ]]; then
      ${SUDO} rm -f "${conf}"
      log "Removed ${conf}"
    fi
  done

  if command -v dpkg >/dev/null 2>&1 && dpkg -s containerlab >/dev/null 2>&1; then
    log "Removing Containerlab package"
    # /etc/containerlab keeps runtime files; it is removed below.
    ${SUDO} dpkg --purge containerlab 2>&1 >/dev/null | grep -v '/etc/containerlab' >&2 || true
    if dpkg -s containerlab >/dev/null 2>&1; then
      warn "dpkg could not remove containerlab"
    fi
  elif command -v rpm >/dev/null 2>&1 && rpm -q containerlab >/dev/null 2>&1; then
    log "Removing Containerlab package"
    ${SUDO} rpm -e containerlab
  elif command -v clab >/dev/null 2>&1 && [[ "$(command -v clab)" != "${VENV_DIR}/bin/clab" ]]; then
    warn "clab at $(command -v clab) was not installed by NIKA; leaving it"
  fi
  if [[ -d /etc/containerlab ]]; then
    ${SUDO} rm -rf /etc/containerlab
  fi
  if getent group clab_admins >/dev/null 2>&1; then
    ${SUDO} groupdel clab_admins
    log "Removed clab_admins group"
  fi

  if [[ -f "${GNMIC_BIN}" ]]; then
    ${SUDO} rm -f "${GNMIC_BIN}"
    log "Removed ${GNMIC_BIN}"
  elif command -v gnmic >/dev/null 2>&1 && [[ "$(command -v gnmic)" != "${VENV_DIR}/bin/gnmic" ]]; then
    warn "gnmic at $(command -v gnmic) was not installed by NIKA; leaving it"
  fi
}

FIRECRACKER_ROOT="${ROOT}/runtime/firecracker"

FIRECRACKER_UDEV_RULE=/etc/udev/rules.d/99-nika-userfaultfd.rules
FIRECRACKER_GRUB_CFG=/etc/default/grub.d/99-nika-hugepages.cfg
HUGEPAGES_CONF=/etc/sysctl.d/99-nika-hugepages.conf

restore_hugepages() {
  # install.sh --with-firecracker; the "# nika-original" line keeps the value
  # before it.
  [[ -f "${HUGEPAGES_CONF}" ]] || return 0
  local original
  original="$(sed -n 's/^# nika-original vm\.nr_hugepages=//p' "${HUGEPAGES_CONF}")"
  ${SUDO} rm -f "${HUGEPAGES_CONF}"
  if [[ "${original}" =~ ^[0-9]+$ ]]; then
    ${SUDO} sysctl -qw "vm.nr_hugepages=${original}"
  fi
  # Re-apply any other host sysctl files that set the same key.
  ${SUDO} sysctl --system >/dev/null
  log "Removed ${HUGEPAGES_CONF} and released its huge pages"
}

stop_firecracker() {
  # Host settings from install.sh --with-firecracker and older manual setups.
  if [[ -f "${FIRECRACKER_UDEV_RULE}" ]]; then
    ${SUDO} rm -f "${FIRECRACKER_UDEV_RULE}"
    ${SUDO} udevadm control --reload-rules 2>/dev/null || true
    log "Removed ${FIRECRACKER_UDEV_RULE}"
  fi
  if [[ -f "${FIRECRACKER_GRUB_CFG}" ]]; then
    ${SUDO} rm -f "${FIRECRACKER_GRUB_CFG}"
    ${SUDO} update-grub >/dev/null 2>&1 || warn "update-grub failed; run it before rebooting"
    log "Removed ${FIRECRACKER_GRUB_CFG} (huge pages stay reserved until the next reboot)"
  fi
  [[ -d "${FIRECRACKER_ROOT}" ]] || return 0
  # Firecracker VMs (image builds, trial copies) and their page servers.
  local pid cwd pids=()
  for pid in $(pgrep -x firecracker 2>/dev/null); do
    cwd="$(readlink "/proc/${pid}/cwd" 2>/dev/null || true)"
    [[ "${cwd}" == "${FIRECRACKER_ROOT}"/* ]] && pids+=("${pid}")
  done
  for pid in $(pgrep -f "nika.firecracker.uffd ${FIRECRACKER_ROOT}/" 2>/dev/null); do
    pids+=("${pid}")
  done
  if [[ ${#pids[@]} -gt 0 ]]; then
    kill -9 "${pids[@]}" 2>/dev/null || true
    for _ in $(seq 50); do  # they hold files open; the unmount waits for them
      kill -0 "${pids[@]}" 2>/dev/null || break
      sleep 0.1
    done
  fi
  # The documented host setup mounts a btrfs loop file here.
  if mountpoint -q "${FIRECRACKER_ROOT}"; then
    ${SUDO} umount "${FIRECRACKER_ROOT}"
    log "Unmounted ${FIRECRACKER_ROOT}"
  fi
  if grep -qF " ${FIRECRACKER_ROOT} " /etc/fstab 2>/dev/null; then
    ${SUDO} sed -i "\\| ${FIRECRACKER_ROOT} |d" /etc/fstab
    log "Removed the ${FIRECRACKER_ROOT} entry from /etc/fstab"
  fi
}

remove_files() {
  local kathara_conf="${HOME}/.config/kathara.conf"
  if [[ -f "${kathara_conf}" ]]; then
    rm -f "${kathara_conf}"
    log "Removed ${kathara_conf}"
  fi
  local path
  local paths=("${NIKA_CACHE}" "${NIKA_RUNTIME}")
  # Leftover checkout state when this tree is a worktree of another checkout.
  if [[ "${NIKA_CACHE}" != "${ROOT}/.nika_cache" ]]; then
    paths+=("${ROOT}/.nika_cache")
  fi
  if [[ "${NIKA_RUNTIME}" != "${ROOT}/runtime" ]]; then
    paths+=("${ROOT}/runtime")
  fi
  # Only a real virtualenv: UV_PROJECT_ENVIRONMENT may point anywhere.
  if [[ -f "${VENV_DIR}/pyvenv.cfg" ]]; then
    paths=("${VENV_DIR}" "${paths[@]}")
  elif [[ -e "${VENV_DIR}" ]]; then
    warn "${VENV_DIR} is not a virtualenv; leaving it"
  fi
  for path in "${paths[@]}"; do
    if [[ -e "${path}" ]]; then
      # Lab runs can leave root-owned files under runtime/.
      rm -rf "${path}" 2>/dev/null || ${SUDO} rm -rf "${path}"
      log "Removed ${path}"
    fi
  done
}

main() {
  if ! docker_usable && command -v sg >/dev/null 2>&1 \
    && [[ -z "${NIKA_UNINSTALL_UNDER_SG:-}" ]] \
    && sg docker -c 'docker info' >/dev/null 2>&1; then
    export NIKA_UNINSTALL_UNDER_SG=1
    exec sg docker -c "$(printf '%q ' "${ROOT}/scripts/uninstall.sh" "${ORIG_ARGS[@]}")"
  fi
  confirm
  stop_labs
  remove_agentenv
  remove_images
  restore_sysctl_conf "${INOTIFY_CONF}" "inotify limits"
  restore_sysctl_conf "${NEIGH_CONF}" "neighbor table limits"
  remove_host_tools
  stop_firecracker
  restore_hugepages
  remove_files
  log "NIKA removed. Kept: Docker, apt packages, source tree, .env, config/, results/"
}

main
