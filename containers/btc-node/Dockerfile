# Bitcoin Core's Debian image is published for amd64 and arm64; its alpine image only for
# amd64. Debian's sh is dash, so the scripts run under bash ([[ ]] and $RANDOM).
FROM bitcoin/bitcoin:29.1
RUN apt-get update && apt-get install -y --no-install-recommends curl jq bc \
    && rm -rf /var/lib/apt/lists/*
# The node runs as 100:101, the alpine image's bitcoin user, with that user's home.
RUN mkdir /home/bitcoin/data && chown 100:101 /home/bitcoin /home/bitcoin/data
ENV HOME=/home/bitcoin
USER 100:101
COPY --chown=100:101 bitcoin.conf /home/bitcoin/.bitcoin/bitcoin.conf
COPY --chown=100:101 mine.sh /home/bitcoin/mine.sh
COPY --chown=100:101 run.sh /home/bitcoin/run.sh
WORKDIR /home/bitcoin
# The base entrypoint is a bash script, where UID is always set: it would run usermod as
# 100 and stop. Alpine's sh left UID unset, so its entrypoint only passed ./run.sh on.
ENTRYPOINT []
CMD ["./run.sh"]
