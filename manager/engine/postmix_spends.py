"""Scheduled postmix spends: Wasabi and JoinMarket wallets move mixed coins out of the pool once due."""

import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from typing import Protocol

from manager.engine.configuration import PostmixSpendConfig, WalletConfig
from manager.wasabi_clients.wasabi_client_base import WasabiCoin

POSTMIX_SPENDS_FILE = "postmix_spends.json"
POSTMIX_SPENDS_SCHEMA_VERSION = "1.0"
POSTMIX_RETRY_SECONDS = 30


@dataclass
class PostmixTarget:
    """Evidence for a withdrawal schedule whose delays start at the verified wallet target."""

    score: int
    start_round: int
    max_wait_rounds: int
    target_percent: float = 100
    status: str = "waiting"
    stop_requested_round: int | None = None
    first_eligible_round: int | None = None
    block: int | None = None
    round: int | None = None
    eligible_sats: int = 0
    total_sats: int = 0
    achieved_percent: float | None = None
    coins: list[WasabiCoin] = field(default_factory=list)
    error: str | None = None

    @property
    def deadline(self) -> int:
        return self.start_round + self.max_wait_rounds

    def _share(self, coins: list[WasabiCoin]) -> tuple[int, int, bool]:
        total = sum(c["amount"] for c in coins)
        eligible = sum(c["amount"] for c in coins if c["anonymityScore"] >= self.score)
        required = Fraction(str(self.target_percent))
        enough = bool(total) and 100 * eligible * required.denominator >= total * required.numerator
        return total, eligible, enough

    def qualifies(self, coins: list[WasabiCoin]) -> bool:
        """Check the exact value share without recording a provisional wallet view."""
        return self._share(coins)[2]

    def measure(self, coins: list[WasabiCoin], block: int, current_round: int) -> bool:
        """Publish the complete settled snapshot only after all fields have been read."""
        snapshot = [
            WasabiCoin(txid=c["txid"], index=c["index"], amount=c["amount"],
                       anonymityScore=c["anonymityScore"], confirmed=c["confirmed"])
            for c in coins
        ]
        total, eligible, enough = self._share(snapshot)
        percent = 100 * eligible / total if total else None
        self.block, self.round = block, current_round
        self.coins, self.total_sats, self.eligible_sats = snapshot, total, eligible
        self.achieved_percent = percent
        return enough

    def elapsed(self, block: int, current_round: int) -> tuple[int, int] | None:
        if self.status != "ready" or self.block is None or self.round is None:
            return None
        return block - self.block, current_round - self.round


class FundingNode(Protocol):
    """The node RPC that provides a destination outside every mixing wallet."""

    def get_new_address(self) -> str:
        """Return a fresh address of the funding wallet."""

    def is_unspent(self, txid: str, index: int) -> bool:
        """Whether the output is unspent, counting spends still in the mempool."""


class SpendingClient(Protocol):
    """The wallet calls a postmix spend needs; JoinMarket ignores ``min_anon_score``."""

    name: str

    def stop_coinjoin(self) -> object:
        """Stop mixing so no coin is registered in a running round."""

    def check_mixed_coins(
        self,
        value: int | None = None,
        min_anon_score: float | None = None,
        unspent: Callable[[str, int], bool] | None = None,
    ) -> None:
        """Raise when the wallet's mixed coins cannot cover ``value`` yet."""

    def send_mixed_coins(
        self,
        destination: str,
        value: int | None = None,
        min_anon_score: float | None = None,
        unspent: Callable[[str, int], bool] | None = None,
        coin_selection: str = "anon_score",
    ) -> dict[str, object] | None:
        """Pay mixed coins to ``destination`` without change and describe the transaction.

        JoinMarket never merges mixdepths, so it may describe one transaction per
        mixdepth under ``txids``; ``txid`` is then the first of them. None means
        that the run ended before the wallet could send.
        """


@dataclass
class PostmixSpend:
    """One scheduled spend with the outcome of its attempts."""

    wallet: str
    wallet_index: int
    value: int | None
    all: bool
    delay_blocks: int
    delay_rounds: int
    min_anon_score: float | None
    coin_selection: str = "anon_score"
    status: str = "not_due"
    attempts: int = 0
    last_error: str | None = None
    next_attempt_at: float = 0.0
    sent: dict[str, object] = field(default_factory=dict)

    @classmethod
    def from_config(cls, wallet: str, wallet_index: int, config: PostmixSpendConfig) -> "PostmixSpend":
        return cls(
            wallet=wallet,
            wallet_index=wallet_index,
            value=config.value,
            all=config.all,
            delay_blocks=config.delay_blocks or 0,
            delay_rounds=config.delay_rounds or 0,
            min_anon_score=config.min_anon_score,
            coin_selection=config.coin_selection,
        )

    def due(self, current_block: int, current_round: int) -> bool:
        return (
            self.status != "sent"
            and self.delay_blocks <= current_block
            and self.delay_rounds <= current_round
            and self.next_attempt_at <= time.time()
        )

    def mark_failed(self, error: Exception) -> None:
        self.status = "failed"
        self.last_error = str(error)
        self.next_attempt_at = time.time() + POSTMIX_RETRY_SECONDS

    def mark_sent(self, sent: dict[str, object]) -> None:
        self.status = "sent"
        self.last_error = None
        self.sent = sent

    def record(self) -> dict[str, object]:
        """The stored form: schedule and outcome in one flat object."""
        record = asdict(self)
        del record["next_attempt_at"], record["sent"]
        return record | self.sent


def wallet_postmix_spends(wallet: WalletConfig, engine: str) -> list[PostmixSpendConfig]:
    """The spends of the ``engine`` ("wasabi" or "joinmarket") settings; the other engine's are ignored."""
    settings = wallet.joinmarket if engine == "joinmarket" else wallet.wasabi
    return (settings.postmix_spends if settings else None) or []


class PostmixSpendSchedule:
    """The postmix spends of every wallet with the outcome of each spend."""

    def __init__(self, clients: Sequence[SpendingClient], wallets: list[WalletConfig], engine: str):
        self.clients = clients
        self.targets: dict[int, PostmixTarget] = {}
        self.spends = [
            PostmixSpend.from_config(client.name, index, spend)
            for index, (client, wallet) in enumerate(zip(clients, wallets))
            for spend in wallet_postmix_spends(wallet, engine)
        ]
        if self.spends:
            print(f"- scheduled {len(self.spends)} postmix spends")

    def finish_targets(self) -> None:
        """Close pending observations without dispatching payments."""
        for target in self.targets.values():
            if target.status in {"waiting", "settling"}:
                target.status = "horizon"

    def update(
        self, node: FundingNode, current_block: int, current_round: int, *,
        at_limit: bool = False, position: Callable[[], tuple[int, int] | None] | None = None,
    ) -> None:
        """Send every due postmix spend; a failed one is retried after a pause."""
        blocked: set[int] = set()
        for spend in self.spends:
            target = self.targets.get(spend.wallet_index)
            if target:
                # Never let a later withdrawal overtake an earlier failed payment.
                if at_limit or spend.wallet_index in blocked or spend.status == "sent":
                    continue
                blocked.add(spend.wallet_index)
                elapsed = target.elapsed(current_block, current_round)
                if elapsed is None or not spend.due(*elapsed):
                    continue
            elif not spend.due(current_block, current_round):
                continue
            # Another wallet may have used up the remaining time.
            now = position() if target and position else (current_block, current_round)
            if now is None:
                at_limit = True
                continue
            self._send(spend, node, *now)

    def _send(self, spend: PostmixSpend, node: FundingNode, current_block: int, current_round: int) -> None:
        """Attempt one spend and record its outcome."""
        client = self.clients[spend.wallet_index]
        try:
            sent = self._pay_out(client, spend, node)
        except Exception as error:  # pylint: disable=broad-exception-caught
            spend.attempts += 1
            spend.mark_failed(error)
            print(f"- postmix spend of {client.name} failed (attempt {spend.attempts}): {error}")
            return
        if sent is None:
            return
        spend.attempts += 1
        spend.mark_sent({"round": current_round, "block": current_block} | sent)
        print(f"- {client.name} spent {sent['amount_sats']} sats of mixed coins in {sent['txid']}")

    @staticmethod
    def _pay_out(client: SpendingClient, spend: PostmixSpend, node: FundingNode) -> dict[str, object] | None:
        """Pay the spend's mixed coins to a fresh funding-wallet address."""
        value = None if spend.all else spend.value
        # Stopping cancels the wallet's round, so a wallet still short of mixed coins
        # would never mix more if every retry stopped it.
        # The node, unlike the wallet, already knows which coins a coinjoin spent.
        client.check_mixed_coins(value, spend.min_anon_score, node.is_unspent)
        # A coin registered in a running round cannot be spent safely.
        client.stop_coinjoin()
        destination = node.get_new_address()
        result = client.send_mixed_coins(
            destination, value, spend.min_anon_score, node.is_unspent, spend.coin_selection
        )
        return result | {"destination": destination} if result is not None else None

    def store(self, data_path: str) -> None:
        """Write the schedule with the outcome of each spend."""
        data: dict[str, object] = {
            "schema_version": POSTMIX_SPENDS_SCHEMA_VERSION,
            "spends": [spend.record() for spend in self.spends],
        }
        if self.targets:
            data["targets"] = {str(index): asdict(target) for index, target in self.targets.items()}
        with open(os.path.join(data_path, POSTMIX_SPENDS_FILE), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        print(f"- stored {len(self.spends)} postmix spends")
