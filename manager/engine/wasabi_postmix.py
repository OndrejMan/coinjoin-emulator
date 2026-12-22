"""Check Wasabi wallet targets before the shared schedule attempts withdrawals."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import requests

from manager.engine.configuration import ScenarioConfig
from manager.engine.postmix_spends import FundingNode, PostmixSpendSchedule, PostmixTarget
from manager.wasabi_clients.wasabi_client_base import WasabiCoin


class TargetWallet(Protocol):
    """The Wasabi RPC calls needed to decide when to stop mixing."""

    name: str
    delay: tuple[int, int]

    def list_unspent_coins(self) -> list[WasabiCoin]: ...

    def get_wallet_info(self, *, timeout: int) -> dict[str, object]: ...


@dataclass(frozen=True)
class WasabiPostmix:
    """One poll of all wallets at the same block and round."""

    schedule: PostmixSpendSchedule
    node: FundingNode
    scenario: ScenarioConfig
    block: int
    current_round: int

    def update(self, clients: Sequence[TargetWallet], *, at_limit: bool) -> None:
        for index, target in self.schedule.targets.items():
            try:
                self._update_target(index, clients[index], target, at_limit)
            except (KeyError, ValueError, TypeError, RuntimeError, requests.RequestException) as error:
                target.status = "error"
                target.error = str(error)
                print(f"- wallet {index} postmix target check failed: {error}")
        self.schedule.update(self.node, self.block, self.current_round, at_limit=at_limit)

    def _update_target(self, index: int, client: TargetWallet, target: PostmixTarget, at_limit: bool) -> None:
        if target.status not in {"waiting", "settling"}:
            return
        if at_limit:
            target.status = "horizon"
            return
        if self.current_round < target.start_round:
            return

        if target.status == "waiting":
            self._check_for_stop(client, target)
        else:
            self._check_settlement(index, client, target)

    def _check_for_stop(self, client: TargetWallet, target: PostmixTarget) -> None:
        """Stop at the deadline even if the last outputs are still pending."""
        coins = client.list_unspent_coins()
        if (
            self.block >= client.delay[0]
            and target.qualifies(coins)
            and self._inventory_current(target, client.get_wallet_info(timeout=5), coins)
        ):
            target.first_eligible_round = self.current_round
        elif self.current_round < target.deadline:
            return

        target.stop_requested_round = self.current_round
        target.status = "settling"

    def _check_settlement(self, index: int, client: TargetWallet, target: PostmixTarget) -> None:
        """Poll once so other wallets can keep mixing while this one settles."""
        info = client.get_wallet_info(timeout=5)
        if info["coinjoinStatus"] != "Idle":
            return
        coins = client.list_unspent_coins()
        if not self._inventory_current(target, info, coins):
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
        return all(c["confirmed"] and self.node.is_unspent(c["txid"], c["index"]) for c in coins)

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
