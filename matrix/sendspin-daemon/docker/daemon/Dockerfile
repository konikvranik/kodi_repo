FROM debian:trixie
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends libasound2 && \
    rm -rf /var/lib/apt/lists/*
COPY sendspin-daemon-x86_64 /usr/local/bin/sendspin-daemon
RUN chmod +x /usr/local/bin/sendspin-daemon
CMD ["/usr/local/bin/sendspin-daemon", "-c", "/config/config.conf"]
