#!/bin/bash
# Since 2.7 the client has no backend: it reads block filters from the node over
# RPC and talks only to the coordinator.
# Its JSON-RPC server requires basic authentication since 2.7; the emulator's
# WasabiClientLatest sends the regtest credentials set below.
set -eu

ADDR_BTC_NODE="${ADDR_BTC_NODE:-btc-node}"
ADDR_WASABI_COORDINATOR="${ADDR_WASABI_COORDINATOR:-wasabi-coordinator}"

rm -rf /home/wasabi/.walletwasabi
mkdir -p /home/wasabi/.walletwasabi/client
# Stored with the client data, so a run records which upstream commit it used.
cp /home/wasabi/wasabi-upstream.json /home/wasabi/.walletwasabi/client/
cat /home/wasabi/wasabi-upstream.json

exec dotnet /home/wasabi/wasabi/WalletWasabi.Daemon.dll \
  --network=regtest \
  --CoordinatorUri="http://${ADDR_WASABI_COORDINATOR}:37128/" \
  --UseTor=Disabled \
  --TerminateTorOnExit=true \
  --DownloadNewVersion=false \
  --BitcoinRpcCredentialString=user:password \
  --BitcoinRpcEndPoint="${ADDR_BTC_NODE}:18443" \
  --JsonRpcServerEnabled=true \
  --JsonRpcUser=emulator \
  --JsonRpcPassword=emulator \
  --JsonRpcServerPrefixes="http://*:37128/" \
  --DustThreshold=0.00005 \
  --EnableGpu=false \
  --CoordinatorIdentifier=CoinJoinCoordinatorIdentifier \
  --ExchangeRateProvider=MempoolSpace \
  --FeeRateEstimationProvider=none \
  --ExternalTransactionBroadcaster=MempoolSpace \
  --MaxCoinjoinMiningFeeRate=150 \
  --AbsoluteMinInputCount=2 \
  --LogLevel=trace
