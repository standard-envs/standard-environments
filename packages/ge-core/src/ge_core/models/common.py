"""Shared field types for the domain models.

Two things are defined once here because letting them drift is expensive.

`Digest` is Harbor's `sha256:<64 hex>` form, validated the same way
`DatasetTaskRef` validates it. A digest that our system accepts and Harbor
rejects is a task we cannot run (SPEC 2, 7.1).

`UsdCents` is how money is stored. Everything a party is owed -- listings,
ledger entries, RFQ price bands -- is an integer count of cents, never a float.
Model spend inherited from Harbor stays a float (`cost_usd`, SPEC 5.5) because
it is a measurement; an obligation is an exact amount, and float cents produce
settlement errors that no amount of rounding at the edges fixes.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints

DIGEST_PATTERN = r"^sha256:[a-f0-9]{64}$"

Digest = Annotated[str, StringConstraints(pattern=DIGEST_PATTERN)]

UsdCents = Annotated[int, Field(ge=0)]
