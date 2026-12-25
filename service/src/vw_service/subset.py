"""Which providers a buyer lets bid for a job.

A limit is applied before anybody is asked for a quote, so a provider outside it never learns of the job.
Size, vendor, operator and `direct` narrow the first two answers. `privacy` covers every provider that can
see the prompt: the first two, the mid provider and the trusted one.

`size` and `privacy` are labels the operator gives a provider after checking (admin `set-provider`), never
what a provider says of itself.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import combinations

from .errors import ApiError
from .market_store import PRIVACY, SIZES, ProviderRow


@dataclass(frozen=True)
class Subset:
    sizes: frozenset[str] = frozenset()
    vendors: frozenset[str] = frozenset()  # lower case
    operators: frozenset[str] = frozenset()  # lower case
    direct: bool = False
    privacy: str = ""

    def private_enough(self, row: ProviderRow) -> bool:
        return not self.privacy or (row.privacy in PRIVACY and PRIVACY.index(row.privacy) >= PRIVACY.index(self.privacy))

    def answers(self, row: ProviderRow) -> bool:
        """Whether this provider may give one of the first two answers."""
        return (
            "low_cost" in row.roles
            and self.private_enough(row)
            and (not self.sizes or row.size in self.sizes)
            and (not self.vendors or row.family.lower() in self.vendors)
            and (not self.operators or row.name.lower() in self.operators)
            and (not self.direct or row.kind == "independent")
        )

    def allowed(self, rows: Iterable[ProviderRow]) -> list[ProviderRow]:
        """The rows as this job may use them: a provider with several roles keeps those the limits allow."""
        out = []
        for row in rows:
            judges = tuple(role for role in row.roles if role != "low_cost") if self.private_enough(row) else ()
            roles = (("low_cost",) if self.answers(row) else ()) + judges
            if roles:
                out.append(row if set(roles) == set(row.roles) else row.with_roles(roles))
        return out

    def check(self, rows: Iterable[ProviderRow], cross_family: bool) -> None:
        """Refuses a job these limits leave without the providers it needs, before anything is asked or paid."""
        allowed = self.allowed(rows)
        first = [row for row in allowed if "low_cost" in row.roles]
        vendors = {row.family for row in first}
        if not any(a.may_pair(b, cross_family) for a, b in combinations(first, 2)):
            need = "two providers run by different operators" + (", with models from different vendors" if cross_family else "")
            raise ApiError(
                422, "too_few_providers", f"these limits leave {len(first)} provider(s) for the first two answers; a job needs {need}",
                matching=len(first), vendors=sorted(vendors), operators=sorted({row.operator for row in first if row.operator}),
            )  # fmt: skip
        if not any("trusted" in row.roles for row in allowed):
            raise ApiError(
                422, "no_private_judge", "no trusted provider meets the privacy limit, and a job whose first two answers "
                "differ would need one", matching=len(first),
            )  # fmt: skip


__all__ = ["PRIVACY", "SIZES", "Subset"]
