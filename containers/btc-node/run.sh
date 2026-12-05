#!/bin/bash
./mine.sh &
bitcoind -conf=/home/bitcoin/.bitcoin/bitcoin.conf -datadir=/home/bitcoin/data -printtoconsole -regtest -maxconnections=1024 "$@"
