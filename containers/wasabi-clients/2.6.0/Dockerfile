FROM mcr.microsoft.com/dotnet/sdk:8.0
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
RUN apt update && apt install -y patch

RUN useradd -u 1000 -ms /bin/sh wasabi
# Needs to be numeric for kubernetes security context
USER 1000:1000

# get wasabi from the github repo and checkout to the desired branch
RUN mkdir -p /home/wasabi/wasabi-src
WORKDIR /home/wasabi/wasabi-src
RUN git clone --depth 1 --branch v2.6.0 https://github.com/WalletWasabi/WalletWasabi.git .


COPY global.patch /home/wasabi/wasabi-src/global.patch
RUN patch --binary -p1 < global.patch

# Keep the node's reject reason in the log and in the RPC error instead of only
# NBitcoin's generic description of the error code.
COPY broadcast_error.patch /home/wasabi/wasabi-src/broadcast_error.patch
RUN patch --binary -p1 < broadcast_error.patch

# Test a block filter against one snapshot of the wallet's scripts; a key added
# while NBitcoin enumerates them twice crashed the client mid-round.
COPY filter_match.patch /home/wasabi/wasabi-src/filter_match.patch
RUN patch --binary -p1 < filter_match.patch

# Write wallet.json under the key manager's lock; a new block filter and an output
# registration saving the wallet at once raced on wallet.json.new and ended the client.
# Upstream fixed it the same way in v2.8.4 (WalletWasabi commit 0681cae4).
COPY wallet_write_lock.patch /home/wasabi/wasabi-src/wallet_write_lock.patch
RUN patch --binary -p1 < wallet_write_lock.patch

COPY anon_score_target.patch /home/wasabi/wasabi-src/anon_score_target.patch
RUN patch --binary -p1 < anon_score_target.patch

WORKDIR /home/wasabi/wasabi-src/WalletWasabi.Daemon
# NuGet Audit flags NU1903 for a transitive dependency pinned by this release and
# warnings are errors here, so an unchanged rebuild fails. run.sh calls `dotnet
# run`, which rebuilds at container start, so the property has to hold at runtime
# too — MSBuild reads this environment variable as a default property.
ENV NuGetAudit=false
RUN dotnet build

COPY --chown=wasabi:wasabi run.sh /home/wasabi/wasabi-src/WalletWasabi.Daemon
WORKDIR /home/wasabi/wasabi-src/WalletWasabi.Daemon
CMD ["./run.sh"]
