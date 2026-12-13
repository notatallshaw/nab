"""Exercise the generic candidate search with integer versions."""

from __future__ import annotations

import sys
from importlib.util import find_spec

from nab_candidates.file_search import CatalogueAdmission, FileSearchProvider
from nab_resolver.ranges import Range

from .catalogue_fixtures import Catalogue, Choice, Data, Pin


def test_shared_provider_resolves_a_grounded_transitive_pin() -> None:
    parent = Choice("app", 1)
    yanked = Choice("dep", 1, yanked=True)
    live = Choice("dep", 2)
    catalogue = Catalogue((parent, live, yanked))
    catalogue.metadata[parent] = Data({"dep": Range.singleton(1)}, (Pin("dep", 1),))
    catalogue.metadata[yanked] = Data({"app": Range.singleton(1)})
    search = CatalogueAdmission(
        catalogue, {"app": Range.full()}, (Pin("other", 1),), {}
    )
    provider = FileSearchProvider(search)

    selected = search.run(provider.run_query)

    assert selected == {"app": parent, "dep": yanked}
    assert search.explain(selected) == {
        "dep": ("app==1 requires Pin(package='dep', version=1)",)
    }
    assert search.stats.rounds > 0
    assert search.remaining < 100_000


if __name__ == "__main__":
    assert "nab_resolver.proofs" not in sys.modules

    for module in ("packaging", "nab_markersets", "nab_provider", "typing_extensions"):
        assert find_spec(module) is None, module

    test_shared_provider_resolves_a_grounded_transitive_pin()
