#!/usr/bin/env bash
# Starts a rootless Docker daemon for the current user on an Ubuntu CI runner.
set -euo pipefail
if ! command -v dockerd-rootless-setuptool.sh >/dev/null; then
    sudo apt-get update -q
    sudo apt-get install -y -q uidmap slirp4netns docker-ce-rootless-extras
fi
# Ubuntu 24.04 blocks user namespaces for programs without an AppArmor profile.
sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 || true
# systemd delegates only memory and pids to users by default, and Docker ignores CPU limits without the rest.
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf >/dev/null
sudo systemctl daemon-reload
sudo loginctl enable-linger "$USER"
sudo systemctl restart "user@$(id -u).service"
XDG_RUNTIME_DIR="/run/user/$(id -u)"
export XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
dockerd-rootless-setuptool.sh install --force
export DOCKER_HOST="unix://$XDG_RUNTIME_DIR/docker.sock"
docker info
docker info --format '{{.SecurityOptions}}' | grep -q rootless
