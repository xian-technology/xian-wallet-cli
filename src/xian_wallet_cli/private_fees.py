"""What a private XIAN transaction may cost, and whether the public account can pay for it."""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from xian_py.exception import XianException

from .domain import WalletError

# Enough on a network with the usual costs. A private record is never sent to a node for an
# estimate, so these are measured values. The other Xian wallets use the same ones.
USUAL_CHI = {"deposit": 5_600, "transfer": 44_000, "withdraw": 44_000}
CENT = Decimal("0.01")


@dataclass(frozen=True)
class PublicXian:
    """What the node says about the paying account. None means that it did not answer."""

    balance: Decimal | None
    chi_rate: Decimal | None

    def fee(self, chi: int) -> Decimal | None:
        """The fee in XIAN, rounded up to whole cents so that the text stays short."""
        return (chi / self.chi_rate).quantize(CENT, ROUND_CEILING) if self.chi_rate else None

    def fee_text(self, chi: int) -> str:
        fee = self.fee(chi)
        return f"{chi:,} chi" if fee is None else f"{plain(fee)} XIAN ({chi:,} chi)"

    def require(self, chi: int, amount: str = "0") -> None:
        """Only a hint, before the slow proof: the network still decides about the payment."""
        fee, moved = self.fee(chi), Decimal(amount)
        if fee is None or self.balance is None or self.balance >= moved + fee:
            return
        has = f"Your public account has {plain(self.balance)} XIAN."
        raise WalletError(
            "not_enough_public_xian",
            f"{has} You need {plain(moved)} XIAN, plus up to {plain(fee)} XIAN for network fees."
            if moved
            else f"{has} The network fee can be up to {plain(fee)} XIAN.",
        )


def plain(value: Decimal) -> str:
    return f"{value.normalize():f}"


async def read_public_xian(node, address: str) -> PublicXian:
    try:
        rate = Decimal(str(await node.state("chi_cost", "S", "value")))
        balance = Decimal(await node.balance(address))
    except XianException, OSError, InvalidOperation:
        return PublicXian(None, None)
    return PublicXian(balance, rate)
