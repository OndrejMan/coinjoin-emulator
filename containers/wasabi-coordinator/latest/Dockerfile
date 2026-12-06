# Wasabi coordinator from the newest upstream release, or the ref in WASABI_REF.
# Every build resolves "latest" again: CI and the emulator build without a layer
# cache; a manual `docker build` needs --no-cache to pick up a new release.
FROM mcr.microsoft.com/dotnet/sdk:10.0
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
RUN apt-get update && apt-get install -y patch && rm -rf /var/lib/apt/lists/*

ARG WASABI_REF=latest
WORKDIR /src
COPY fetch_upstream.sh /src/
RUN ./fetch_upstream.sh "$WASABI_REF" /src/wasabi /src/wasabi-upstream.json

WORKDIR /src/wasabi
# MiningFeeRate in Config.json fixes the round fee rate; regtest has no fee estimate.
COPY mining_fee_rate.patch /src/wasabi/
RUN patch --binary -p1 < mining_fee_rate.patch

WORKDIR /src/wasabi/WalletWasabi.Coordinator
# NuGet Audit can flag a transitive dependency pinned by a release, and warnings
# are errors here, so an unchanged rebuild would fail.
RUN dotnet build -c Release -p:NuGetAudit=false -o /src/out

FROM mcr.microsoft.com/dotnet/aspnet:10.0
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
# The default host builder watches appsettings.json through inotify, and every
# container running as UID 1000 shares that user's instance limit (128 by
# default) with the host. When it is spent, Build() fails before the logger is
# set up and the service exits 0 without a line of output. Nothing reloads it.
ENV DOTNET_hostBuilder__reloadConfigOnChange=false
RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*
# The Ubuntu-based .NET 10 images ship user "ubuntu" with UID 1000.
RUN if id -u ubuntu >/dev/null 2>&1; then userdel ubuntu && rm -rf /home/ubuntu; fi \
    && useradd -u 1000 -ms /bin/sh wasabi
# Needs to be numeric for kubernetes security context
USER 1000:1000
COPY --from=0 --chown=wasabi:wasabi /src/out /home/wasabi/
COPY --from=0 --chown=wasabi:wasabi /src/wasabi-upstream.json /home/wasabi/
COPY --chown=wasabi:wasabi appsettings.json /home/wasabi/
COPY --chown=wasabi:wasabi run.sh /home/wasabi/
WORKDIR /home/wasabi
CMD ["./run.sh"]
