FROM debian:trixie
RUN apt-get update \
 && apt-get install -y --no-install-recommends live-build debootstrap xorriso squashfs-tools \
      mtools dosfstools cpio ca-certificates wget gnupg debian-archive-keyring \
 && rm -rf /var/lib/apt/lists/*
COPY config /livemcp/config
COPY builder/lb-build.sh /livemcp/lb-build.sh
RUN chmod 755 /livemcp/lb-build.sh
WORKDIR /build
CMD ["/livemcp/lb-build.sh"]
