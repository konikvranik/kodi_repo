FROM debian:trixie

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      kodi kodi-addons-dev cmake make g++ xvfb alsa-utils dbus-x11 && \
    rm -rf /var/lib/apt/lists/*

# kodi odmita bezet jako root; audio group gid 29 (Debian/Ubuntu konvence)
RUN useradd -m -s /bin/bash kodi && groupadd -g 29 audio || true && \
    usermod -aG audio kodi

# preseed guisettingu: JSON-RPC webserver + ALSA dummy device
COPY guisettings.xml /home/kodi/.kodi/userdata/guisettings.xml
COPY sendspin.strm /home/kodi/.kodi/userdata/sendspin.strm
COPY playercorefactory.xml /home/kodi/.kodi/userdata/playercorefactory.xml

# nas inputstream addon - build proti in-image kodi-addons-dev
COPY inputstream.sendspin /build/inputstream.sendspin
RUN cmake -B /tmp/ad -S /build/inputstream.sendspin \
      -DCMAKE_BUILD_TYPE=Release && \
    make -C /tmp/ad -j"$(nproc)" && \
    mkdir -p /home/kodi/.kodi/addons/inputstream.sendspin && \
    cp /tmp/ad/inputstream.sendspin.so /home/kodi/.kodi/addons/inputstream.sendspin/ && \
    cp /build/inputstream.sendspin/addon.xml /home/kodi/.kodi/addons/inputstream.sendspin/ && \
    chown -R kodi:kodi /home/kodi

COPY start-kodi.sh /usr/local/bin/start-kodi.sh
RUN chmod +x /usr/local/bin/start-kodi.sh

USER kodi
ENV DISPLAY=:99
EXPOSE 8080

CMD ["start-kodi.sh"]
