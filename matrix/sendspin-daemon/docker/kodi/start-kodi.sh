#!/bin/sh
# Kodi pod Xvfb v kontejneru - realny PAPlayer + JSON-RPC 8080.
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
Xvfb :99 -screen 0 1280x720x24 &
sleep 2
export DISPLAY=:99
exec kodi --standalone --debug 2>&1
