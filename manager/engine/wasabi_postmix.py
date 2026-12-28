"""Check Wasabi wallet targets before the shared schedule attempts withdrawals."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

import backoff
import requests

from manager.engine.configuration import ScenarioConfig
from manager.engine.postmix_spends import FundingNode, PostmixSpendSchedule, PostmixTarget
from manager.wasabi_clients.wasabi_client_base import WasabiCoin


class TargetWallet(Protocol):
    """The Wasabi RPC calls needed to decide when to stop mixing."""

    name: str
    delay: tuple[int, int]

    def list_unspent_coins(self) -> list[WasabiCoin]: ...

    def get_wallet_info(self, *, timeout: int, repeat: int) -> dict[str, object]: ...

    def stop_coinjoin(self) -> object: ...


@dataclass
class WasabiPostmix:
    """Evaluate target wallets before the shared schedule can block on payments."""

    schedule: PostmixSpendSchedule
    node: FundingNode
    scenario: ScenarioConfig
    block: int
    current_round: int
    position: Callable[[], tuple[int, int] | None]

    def _refresh(self) -> bool:
        position = self.position()
        if position is None:
            return False
        self.block, self.current_round = position
        return True

    def update_targets(self, clients: Sequence[TargetWallet]) -> None:
        for index, target in self.schedule.targets.items():
            try:
                self._update_target(index, clients[index], target)
            except (KeyError, ValueError, TypeError, RuntimeError, requests.RequestException) as error:
                target.status = "error"
                target.error = str(error)
                print(f"- wallet {index} postmix target check failed: {error}")

    def _update_target(self, index: int, client: TargetWallet, target: PostmixTarget) -> None:
        if target.status not in {"waiting", "settling"}:
            return
        if self.current_round < target.start_round:
            return

        if target.status == "waiting":
            self._check_for_stop(client, target)
        else:
            self._check_settlement(index, client, target)

    def _eligible(self, client: TargetWallet, target: PostmixTarget) -> bool:
        coins = client.list_unspent_coins()
        return (
            self.block >= client.delay[0]
            and target.qualifies(coins)
            and self._inventory_current(target, client.get_wallet_info(timeout=5, repeat=3), coins)
        )

    def _check_for_stop(self, client: TargetWallet, target: PostmixTarget) -> None:
        """At the deadline, request the stop before waiting on any wallet reads."""
        at_deadline = self.current_round >= target.deadline
        if not at_deadline and not self._eligible(client, target):
            return
        if not self._refresh():
            return

        target.stop_requested_round = self.current_round
        client.stop_coinjoin()
        target.status = "settling"
        if not at_deadline or (self._eligible(client, target) and self._refresh()):
            target.first_eligible_round = self.current_round

    def _check_settlement(self, index: int, client: TargetWallet, target: PostmixTarget) -> None:
        """Poll once so other wallets can keep mixing while this one settles."""
        info = client.get_wallet_info(timeout=5, repeat=3)
        if info["coinjoinStatus"] != "Idle":
            return
        coins = client.list_unspent_coins()
        if not self._inventory_current(target, info, coins) or not self._refresh():
            return

        # A final round can lower the share. Resume only while there is time to mix.
        if self.current_round < target.deadline and not target.qualifies(coins):
            target.status = "waiting"
            target.stop_requested_round = target.first_eligible_round = None
            return

        enough = target.measure(coins, self.block, self.current_round)
        if target.stop_requested_round is None:
            raise RuntimeError("Settling wallet has no stop request")
        if not enough or target.stop_requested_round > target.deadline or self.block < client.delay[0]:
            target.status = "timeout"
            target.first_eligible_round = None
            return

        if target.first_eligible_round is None:
            target.first_eligible_round = self.current_round
        target.status = "ready" if self._schedule_fits(index) else "too_late"
        print(f"- {client.name}: {target.eligible_sats}/{target.total_sats} sats at score "
              f"{target.score} in round {target.round}, {target.status}")

    def _inventory_current(self, target: PostmixTarget, info: dict[str, object], coins: list[WasabiCoin]) -> bool:
        if info["anonScoreTarget"] != target.score:
            raise RuntimeError("Anonymity target changed before withdrawal")
        if not coins or info["balance"] != sum(c["amount"] for c in coins):
            return False
        return all(c["confirmed"] and self._unspent(c) for c in coins)

    @backoff.on_exception(backoff.constant, (requests.Timeout, requests.ConnectionError), max_tries=3, jitter=None)
    def _unspent(self, coin: WasabiCoin) -> bool:
        """Only retry the failed gettxout read, never the entire stop or withdrawal."""
        return self.node.is_unspent(coin["txid"], coin["index"])

    def _schedule_fits(self, index: int) -> bool:
        """Every withdrawal must fall strictly before both scenario limits."""
        for spend in self.schedule.spends:
            if spend.wallet_index != index:
                continue
            if self.scenario.rounds and self.current_round + spend.delay_rounds >= self.scenario.rounds:
                return False
            if self.scenario.blocks and self.block + spend.delay_blocks >= self.scenario.blocks:
                return False
        return True
