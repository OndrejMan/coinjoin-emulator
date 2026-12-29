import json
from dataclasses import asdict, dataclass, fields
from dataclasses import field as dataclass_field
from enum import Enum
from itertools import pairwise
from pathlib import Path
from typing import Any

from manager.wasabi_versions import RPC_TARGET_VERSIONS, version_below

MAX_ANON_SCORE_TARGET = 2**31 - 1  # Wasabi parses WASABI_ANON_SCORE_TARGET as System.Int32.


class JoinMarketRole(Enum):
    """JoinMarket participant roles."""
    MAKER = "maker"
    TAKER = "taker"


@dataclass
class FundConfig:
    """Configuration for individual fund when specified as an object."""
    value: int
    delay_blocks: int | None = None
    delay_rounds: int | None = None


def _is_integer(value: Any) -> bool:
    """JSON integers only; ``bool`` is an ``int`` subclass and must not pass."""
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_fee_rate(rate: object, version: str, field: str) -> None:
    if rate is None:
        return
    # Wasabi's send RPC accepts whole sat/vB up to AbsurdlyHighFeeRate.
    if not isinstance(rate, int) or isinstance(rate, bool) or not 1 <= rate <= 10_000:
        raise ValueError(f"{field} must be an integer from 1 to 10000 sat/vB")
    if version == "joinmarket" or version_below(version, "2.6.0"):
        raise ValueError(f"{field} requires Wasabi 2.6.0 or later (got {version})")


COIN_SELECTIONS = ("anon_score", "amount")
# JoinMarket coins carry no anonymity score, so only the overshoot can rank them.
JOINMARKET_COIN_SELECTIONS = ("amount",)


@dataclass
class PostmixSpendConfig:
    """One spend of mixed coins to an address outside the mix.

    Exactly one of ``value`` (spend at least this many satoshis) and ``all``
    (spend every mixed coin) is set. The spend becomes due once both delays
    are reached, like a delayed fund. ``coin_selection`` picks the coins that
    cover ``value``: ``anon_score`` (the most private first) or ``amount``
    (the least overshoot). A JoinMarket wallet has no anonymity score, so it
    has neither ``min_anon_score`` nor the ``anon_score`` selection.
    """
    value: int | None = None
    all: bool = False
    delay_blocks: int | None = None
    delay_rounds: int | None = None
    min_anon_score: float | None = None  # coins at or above count as mixed; default: above 1
    coin_selection: str = "anon_score"


@dataclass
class WasabiConfig:
    """Wasabi-specific wallet settings."""
    anon_score_target: int | str | None = None  # requires version >= 2.0.3
    redcoin_isolation: bool | None = None  # requires version >= 2.0.3
    postmix_spends: list[PostmixSpendConfig] | None = None
    postmix_fee_rate: int | None = None  # sat/vB for this wallet's withdrawals
    postmix_max_wait_rounds: int | None = None
    postmix_target_percent: float | None = None  # share of wallet value, defaults to 100 when waiting


@dataclass
class JoinMarketConfig:
    """JoinMarket-specific wallet settings."""
    role: JoinMarketRole | None = None
    offers: list[dict[str, Any]] | None = None
    tumbler_options: dict[str, Any] | None = None
    time_between_rounds: int | None = None
    coinjoin_timeout_blocks: int | None = None
    fidelity_bond: dict[str, Any] | None = None
    max_coinjoins: int | None = None
    postmix_spends: list[PostmixSpendConfig] | None = None


@dataclass
class WalletConfig:
    """Wallet configuration using composition."""
    funds: list[int | FundConfig]
    
    delay_blocks: int | None = None
    delay_rounds: int | None = None
    stop_blocks: int | None = None
    stop_rounds: int | None = None
    
    version: str | None = None
    
    wasabi: WasabiConfig | None = None
    joinmarket: JoinMarketConfig | None = None


@dataclass
class ScenarioConfig:
    """Main scenario configuration; description and category are display-only metadata.

    ``extra_fields`` holds the top-level keys the emulator does not read, such as the
    report's ``liquidity_groups`` or a generator's arguments, so that the scenario stored
    with the run still carries them.
    """
    name: str
    
    rounds: int  # 0 for unlimited
    blocks: int  # 0 for unlimited
    
    default_version: str
    
    wallets: list[WalletConfig]

    description: str | None = None
    category: str | None = None
    distributor_version: str | None = None
    default_anon_score_target: int | None = None
    default_redcoin_isolation: bool | None = None
    backend: dict[str, Any] | None = None
    extra_fields: dict[str, Any] = dataclass_field(default_factory=dict)
    distributor_fee_rate: int | None = None  # sat/vB for initial and delayed funding

    def __post_init__(self) -> None:
        for wallet_index, wallet in enumerate(self.wallets):
            target = self.wallet_target(wallet)
            if wallet.wasabi is None:
                continue
            percent = wallet.wasabi.postmix_target_percent
            if percent is not None and (isinstance(percent, bool) or not isinstance(percent, (float, int))
                                        or not 0 < percent <= 100):
                raise ValueError("postmix_target_percent must be a number in (0, 100]")
            wait = wallet.wasabi.postmix_max_wait_rounds
            if wait is None:
                continue
            if not _is_integer(wait) or wait <= 0:
                raise ValueError("postmix_max_wait_rounds must be a positive integer")
            if (wallet.version or self.default_version) not in RPC_TARGET_VERSIONS or not isinstance(target, int):
                raise ValueError("postmix_max_wait_rounds requires an explicit Wasabi 2.6.0 or latest anonymity target")
            if not wallet.wasabi.postmix_spends or wallet.stop_blocks or wallet.stop_rounds:
                raise ValueError("postmix_max_wait_rounds requires scheduled withdrawals and no fixed wallet stop")
            if not wallet.funds or any(isinstance(f, FundConfig) and (f.delay_rounds or f.delay_blocks)
                                       for f in wallet.funds):
                raise ValueError("postmix_max_wait_rounds requires all wallet funding up front")
            for index, (previous, spend) in enumerate(pairwise(wallet.wasabi.postmix_spends), start=1):
                path = f"wallets[{wallet_index}].wasabi.postmix_spends[{index}]"
                if (spend.delay_rounds or 0) < (previous.delay_rounds or 0):
                    raise ValueError(f"{path}.delay_rounds must not decrease")
                if (spend.delay_blocks or 0) < (previous.delay_blocks or 0):
                    raise ValueError(f"{path}.delay_blocks must not decrease")

    def wallet_target(self, wallet: WalletConfig) -> int | str | None:
        """Resolve the requested anonymity target before applying client support checks."""
        target = wallet.wasabi.anon_score_target if wallet.wasabi else None
        if (wallet.version or self.default_version) not in RPC_TARGET_VERSIONS:
            # Legacy clients inherit defaults only when the entire Wasabi config is absent.
            return target if wallet.wasabi else self.default_anon_score_target
        if target is None:
            target = self.default_anon_score_target
        if target is None:
            return None
        if isinstance(target, str) and target.isascii() and target.isdecimal():
            target = int(target)
        if isinstance(target, bool) or not isinstance(target, int) or not 2 <= target <= MAX_ANON_SCORE_TARGET:
            raise ValueError(f"Wasabi anon_score_target must be an integer from 2 to {MAX_ANON_SCORE_TARGET}")
        return target

    @classmethod
    def from_json_config(cls, filepath: str | Path) -> "ScenarioConfig":
        """Load scenario configuration from JSON file."""
        with open(filepath) as f:
            data = json.load(f)
        known = {item.name for item in fields(cls)} - {"extra_fields"}

        description = data.get("description")
        if description is not None and not isinstance(description, str):
            raise ValueError("scenario description must be a string")
        category = data.get("category")
        if category is not None and (not isinstance(category, str) or not category.strip()):
            raise ValueError("scenario category must be a non-empty string")
        
        default_version = data["default_version"]
        _validate_fee_rate(
            data.get("distributor_fee_rate"), data.get("distributor_version") or default_version, "distributor_fee_rate"
        )
        wallets = []
        for index, wallet_data in enumerate(data.get("wallets", [])):
            wallet = cls._parse_wallet(wallet_data)
            if wallet.wasabi:
                _validate_fee_rate(
                    wallet.wasabi.postmix_fee_rate, wallet.version or default_version,
                    f"wallets[{index}].wasabi.postmix_fee_rate",
                )
            wallets.append(wallet)
        
        return cls(
            name=data["name"],
            rounds=data["rounds"],
            blocks=data["blocks"],
            default_version=default_version,
            wallets=wallets,
            description=description,
            category=category,
            distributor_version=data.get("distributor_version"),
            distributor_fee_rate=data.get("distributor_fee_rate"),
            default_anon_score_target=data.get("default_anon_score_target"),
            default_redcoin_isolation=data.get("default_redcoin_isolation"),
            backend=data.get("backend"),
            extra_fields={key: value for key, value in data.items() if key not in known},
        )
    
    def validate_for_engine(self, engine: str) -> None:
        """Validate the constraints that depend on the selected CoinJoin engine."""
        if engine != "joinmarket":
            return
        if self.distributor_fee_rate is not None:
            raise ValueError("JoinMarket cannot set distributor_fee_rate")
        wasabi_wallets = [str(index) for index, wallet in enumerate(self.wallets) if wallet.wasabi is not None]
        if wasabi_wallets:
            raise ValueError(
                "Wasabi wallet settings are ignored by the JoinMarket engine; remove them at indexes: "
                + ", ".join(wasabi_wallets)
            )
        missing_roles = [
            str(index)
            for index, wallet in enumerate(self.wallets)
            if wallet.joinmarket is None or wallet.joinmarket.role is None
        ]
        if missing_roles:
            raise ValueError(
                "JoinMarket wallets require an explicit maker/taker role; missing at indexes: "
                + ", ".join(missing_roles)
            )
        if self.rounds > 0 and self.blocks == 0 and any(
            wallet.joinmarket is not None
            and wallet.joinmarket.role == JoinMarketRole.TAKER
            and wallet.joinmarket.tumbler_options
            for wallet in self.wallets
        ):
            raise ValueError(
                "JoinMarket tumbler scenarios with a round limit require blocks > 0: "
                "tumbler rounds have no confirmed round-event counter"
            )

    @classmethod
    def _parse_wallet(cls, wallet_data: dict[str, Any]) -> WalletConfig:
        """Parse wallet configuration from JSON data."""
        # Parse funds (can be int or dict with value/delays)
        funds: list[int | FundConfig] = []
        for fund in wallet_data.get("funds", []):
            if isinstance(fund, int):
                funds.append(fund)
            elif isinstance(fund, dict):
                funds.append(FundConfig(
                    value=fund["value"],
                    delay_blocks=fund.get("delay_blocks"),
                    delay_rounds=fund.get("delay_rounds")
                ))
            else:
                funds.append(fund)  # fallback
        
        legacy_wasabi_fields = {"anon_score_target", "redcoin_isolation", "postmix_fee_rate",
                                "postmix_max_wait_rounds", "postmix_target_percent"}
        if legacy_wasabi_fields.intersection(wallet_data):
            raise ValueError("flat Wasabi wallet settings are unsupported; use the wasabi object")

        nested_wasabi = wallet_data.get("wasabi") or {}
        postmix_spends = nested_wasabi.get("postmix_spends")
        wasabi_fields = {
            "anon_score_target": nested_wasabi.get("anon_score_target"),
            "redcoin_isolation": nested_wasabi.get("redcoin_isolation"),
            "postmix_fee_rate": nested_wasabi.get("postmix_fee_rate"),
            "postmix_max_wait_rounds": nested_wasabi.get("postmix_max_wait_rounds"),
            "postmix_target_percent": nested_wasabi.get("postmix_target_percent"),
            "postmix_spends": None if postmix_spends is None else cls._parse_postmix_spends(postmix_spends, "Wasabi"),
        }
        wasabi_config = None
        if any(v is not None for v in wasabi_fields.values()):
            wasabi_config = WasabiConfig(**wasabi_fields)
        
        legacy_joinmarket_fields = {
            "type",
            "offers",
            "tumbler_options",
            "time_between_rounds",
            "coinjoin_timeout_blocks",
            "fidelity_bond",
            "max_coinjoins",
        }
        if legacy_joinmarket_fields.intersection(wallet_data):
            raise ValueError("flat JoinMarket wallet settings are unsupported; use the joinmarket object")

        nested_joinmarket = wallet_data.get("joinmarket") or {}
        role_value = nested_joinmarket.get("role")
        joinmarket_spends = nested_joinmarket.get("postmix_spends")
        joinmarket_fields = {
            "offers": nested_joinmarket.get("offers"),
            "tumbler_options": nested_joinmarket.get("tumbler_options"),
            "time_between_rounds": nested_joinmarket.get("time_between_rounds"),
            "coinjoin_timeout_blocks": nested_joinmarket.get("coinjoin_timeout_blocks"),
            "fidelity_bond": nested_joinmarket.get("fidelity_bond"),
            "max_coinjoins": nested_joinmarket.get("max_coinjoins"),
            "postmix_spends": (
                None if joinmarket_spends is None else cls._parse_postmix_spends(joinmarket_spends, "JoinMarket")
            ),
        }
        timeout_blocks = joinmarket_fields["coinjoin_timeout_blocks"]
        if timeout_blocks is not None and (not _is_integer(timeout_blocks) or timeout_blocks <= 0):
            raise ValueError("JoinMarket coinjoin_timeout_blocks must be a positive integer")
        joinmarket_config = None
        if role_value is not None or any(value is not None for value in joinmarket_fields.values()):
            try:
                role = None if role_value is None else JoinMarketRole(str(role_value))
            except ValueError as error:
                raise ValueError(f"invalid JoinMarket role {role_value!r}") from error
            joinmarket_config = JoinMarketConfig(role=role, **joinmarket_fields)
        
        return WalletConfig(
            funds=funds,
            delay_blocks=wallet_data.get("delay_blocks"),
            delay_rounds=wallet_data.get("delay_rounds"),
            stop_blocks=wallet_data.get("stop_blocks"),
            stop_rounds=wallet_data.get("stop_rounds"),
            version=wallet_data.get("version"),
            wasabi=wasabi_config,
            joinmarket=joinmarket_config
        )
    
    @staticmethod
    def _parse_postmix_spends(entries: Any, engine: str) -> list[PostmixSpendConfig]:
        """Parse the postmix spend schedule of one ``engine`` ("Wasabi" or "JoinMarket") wallet."""
        if not isinstance(entries, list):
            raise ValueError(f"{engine} postmix_spends must be a list")
        return [ScenarioConfig._parse_postmix_spend(index, entry, engine) for index, entry in enumerate(entries)]

    @staticmethod
    def _parse_postmix_spend(index: int, entry: Any, engine: str) -> PostmixSpendConfig:
        """Parse and validate one postmix spend; ``index`` names it in errors."""
        if not isinstance(entry, dict):
            raise ValueError(f"postmix spend {index} must be an object")
        unknown = set(entry) - {"value", "all", "delay_blocks", "delay_rounds", "min_anon_score", "coin_selection"}
        if unknown:
            raise ValueError(f"postmix spend {index} has unknown fields: {', '.join(sorted(unknown))}")
        value = entry.get("value")
        spend_all = entry.get("all", False)
        if not isinstance(spend_all, bool):
            raise ValueError(f"postmix spend {index} field 'all' must be a boolean")
        if value is not None and (not _is_integer(value) or value <= 0):
            raise ValueError(f"postmix spend {index} value must be a positive integer of satoshis")
        if (value is not None) == spend_all:
            raise ValueError(f"postmix spend {index} must set exactly one of 'value' and 'all'")
        for field in ("delay_blocks", "delay_rounds"):
            delay = entry.get(field)
            if delay is not None and (not _is_integer(delay) or delay < 0):
                raise ValueError(f"postmix spend {index} {field} must be a non-negative integer")
        min_anon_score = entry.get("min_anon_score")
        if min_anon_score is not None and (
            isinstance(min_anon_score, bool) or not isinstance(min_anon_score, (int, float)) or min_anon_score <= 0
        ):
            raise ValueError(f"postmix spend {index} min_anon_score must be a positive number")
        joinmarket = engine == "JoinMarket"
        if joinmarket and min_anon_score is not None:
            raise ValueError(f"JoinMarket postmix spend {index} cannot set min_anon_score: its coins have no anonymity score")
        selections = JOINMARKET_COIN_SELECTIONS if joinmarket else COIN_SELECTIONS
        coin_selection = entry.get("coin_selection", selections[0])
        if coin_selection not in selections:
            raise ValueError(
                f"{engine} postmix spend {index} coin_selection must be one of: {', '.join(selections)}"
            )
        return PostmixSpendConfig(
            value=value,
            all=spend_all,
            delay_blocks=entry.get("delay_blocks"),
            delay_rounds=entry.get("delay_rounds"),
            min_anon_score=min_anon_score,
            coin_selection=coin_selection,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert the scenario configuration to a dictionary for JSON serialization."""
        def unwrap(items: list[tuple[str, Any]]) -> dict[str, Any]:
            # Enums are not JSON serializable; store the value the scenario file uses.
            return {
                key: value.value if isinstance(value, Enum) else value
                for key, value in items
                if value is not None or key not in ("distributor_fee_rate", "postmix_fee_rate",
                                                    "postmix_max_wait_rounds", "postmix_target_percent")
            }

        stored = asdict(self, dict_factory=unwrap)
        extra = stored.pop("extra_fields")
        return {**stored, **extra}


# Type aliases for convenience
FundAmount = int | FundConfig
