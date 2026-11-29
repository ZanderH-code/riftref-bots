#!/bin/sh
set -eu
if [ ! -e /swapfile-riftref ]; then
  sudo fallocate -l 2G /swapfile-riftref
  sudo chmod 600 /swapfile-riftref
  sudo mkswap /swapfile-riftref >/dev/null
fi
if ! sudo swapon --show=NAME --noheadings | grep -qx /swapfile-riftref; then
  sudo swapon /swapfile-riftref
fi
if ! grep -q '^/swapfile-riftref ' /etc/fstab; then
  echo '/swapfile-riftref none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi
free -h
