# Wasabi client from the newest upstream release, or the ref in WASABI_REF.
# Every build resolves "latest" again: CI and the emulator build without a layer
# cache; a manual `docker build` needs --no-cache to pick up a new release.
FROM mcr.microsoft.com/dotnet/sdk:10.0
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1

ARG WASABI_REF=latest
WORKDIR /src
COPY fetch_upstream.sh /src/
RUN ./fetch_upstream.sh "$WASABI_REF" /src/wasabi /src/wasabi-upstream.json

COPY anon_score_target.patch /src/
RUN git -C /src/wasabi apply /src/anon_score_target.patch

WORKDIR /src/wasabi/WalletWasabi.Daemon
# NuGet Audit can flag a transitive dependency pinned by a release, and warnings
# are errors here, so an unchanged rebuild would fail.
RUN dotnet build -c Release -p:NuGetAudit=false -o /src/out

FROM mcr.microsoft.com/dotnet/aspnet:10.0
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
# Needs to be numeric for kubernetes security context
# The Ubuntu-based .NET 10 images ship user "ubuntu" with UID 1000.
RUN if id -u ubuntu >/dev/null 2>&1; then userdel ubuntu && rm -rf /home/ubuntu; fi \
    && useradd -u 1000 -ms /bin/sh wasabi
USER 1000:1000
COPY --from=0 --chown=wasabi:wasabi /src/out /home/wasabi/wasabi/
COPY --from=0 --chown=wasabi:wasabi /src/wasabi-upstream.json /home/wasabi/
COPY --chown=wasabi:wasabi run.sh /home/wasabi/
WORKDIR /home/wasabi
CMD ["./run.sh"]
