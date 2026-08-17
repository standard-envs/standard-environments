"""Domain criteria for general-environments.

Importing this package registers every criterion below into rewardkit's global
factory registry. From then on they are reached exactly like built-ins::

    import rewardkit as rk
    import ge_criteria  # noqa: F401 -- import registers the criteria

    rk.sheet_cell_matches("out.xlsx", "B2", op="equals_number", expected=42)

The criteria themselves are not callable directly (rewardkit's ``@criterion``
returns a handle that refuses to run), which is why this module exports names
for introspection rather than for use.

Heavy dependencies -- openpyxl, python-docx, duckdb, jsonschema, pillow -- are
imported inside the functions that need them, not at module scope. That keeps
``import ge_criteria`` cheap and lets a task install only the extra it uses,
while the platform verifier image installs ``[all]`` and pays the cost once at
build time instead of per run.
"""

from __future__ import annotations

# Import order is load-bearing. ``rewardkit.criteria`` ends with
# ``_builtin_names.update(_factory_registry)``, marking everything registered at
# that moment as a built-in. If this package registered first, its criteria
# would be labelled built-ins too -- which suppresses the override warning a
# task author relies on when they shadow one deliberately, and makes a reload
# of our own modules warn about shadowing ourselves. Forcing rewardkit's own
# criteria in first keeps the two sets correctly distinguished no matter what
# order the task's tests/ files import things.
import rewardkit.criteria  # noqa: F401

from ge_criteria import database, documents, images, spreadsheet, structured

__version__ = "0.1.0"

#: Every criterion this package registers, grouped by the module that owns it.
#: Used by the test suite and by ``ng`` to report what a verifier image ships.
CRITERIA: dict[str, tuple[str, ...]] = {
    "spreadsheet": tuple(spreadsheet.__all__),
    "documents": tuple(documents.__all__),
    "database": tuple(database.__all__),
    "structured": tuple(structured.__all__),
    "images": tuple(images.__all__),
}

__all__ = ["CRITERIA", "__version__"]
