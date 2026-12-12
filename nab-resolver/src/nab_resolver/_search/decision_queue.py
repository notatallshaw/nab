"""A lazy min-heap over the undecided packages' decision sort keys.

``choose_package_to_decide`` needs the smallest sort key in the undecided set,
and a scan moves the keys of only the handful of packages it assigns. The queue
holds the keys in a heap and calls ``sort_key`` again only for the packages a
scan marks stale. When keys need refreshing, it visits packages in undecided
set order so provider calls keep the order of a full scan.
"""

from __future__ import annotations

__lazy_modules__ = ("heapq",)

from heapq import heapify, heappop, heappush
from typing import TYPE_CHECKING, Generic

from ..types import PackageType

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from collections.abc import Set as AbstractSet
    from typing import TypeAlias

    from ..types import DecisionPriority

    DecisionKey: TypeAlias = tuple[int, DecisionPriority, tuple[int, int, str]]

__all__ = ["DecisionQueue"]

# The heap's rebuild threshold never falls below this.
_REBUILD_MINIMUM = 32


class DecisionQueue(Generic[PackageType]):
    """The undecided packages ordered by sort key, refreshed incrementally.

    A key is re-evaluated when the partial solution reports the package's range
    or decided state as moved, when the caller passes a new ``epoch``, and on
    every scan while the package is not ready, since a listing lands without the
    solution seeing it. A caller that supplies a probe narrows that last case
    to the scan the package's key inputs arrive on. Superseded heap entries
    stay in place until they reach the top, or until a rebuild drops the ones
    that never do.
    """

    def __init__(self) -> None:
        """Start empty; every key arrives through :meth:`pick`."""
        self._heap: list[tuple[DecisionKey, int, PackageType]] = []
        self._keys: dict[PackageType, DecisionKey] = {}
        self._unready: set[PackageType] = set()
        self._epoch = 0
        self._pushes = 0
        self._rebuild_at = _REBUILD_MINIMUM

    def clear(self) -> None:
        """Drop every key, for a resolve that starts over."""
        self._heap.clear()
        self._keys.clear()
        self._unready.clear()
        self._epoch = 0
        self._rebuild_at = _REBUILD_MINIMUM

    def pick(
        self,
        undecided: AbstractSet[PackageType],
        sort_key: Callable[[PackageType], DecisionKey],
        changed: set[PackageType],
        epoch: int,
        key_inputs_arrived: Callable[[PackageType], bool] | None = None,
        last_required_package: PackageType | None = None,
    ) -> PackageType:
        """Return the undecided package with the smallest sort key.

        ``undecided`` must be non-empty, and a package entering or leaving it
        must reach ``changed`` on the same scan, which is what gives it a key
        or drops the one it left behind. ``changed`` holds the packages whose
        range or decided state the partial solution moved since the previous
        scan; a new ``epoch`` stands for a move in the counts every key reads,
        so it re-evaluates all of them.

        The caller may supply the actual member it last added to the undecided
        set as ``last_required_package``. Drop this hint if that member could
        have been replaced by a distinct but equal package.

        ``sort_key`` must lead with the ready penalty: a truthy first field
        keeps the package on the re-evaluate list until it clears.

        ``key_inputs_arrived`` answers whether the state behind a package's key
        has landed. A caller that supplies one promises the unready key it
        already gave stands until that answer turns true, which lets the scan
        keep the key instead of building it again.
        """
        # _stale_packages overwrites the stored epoch, so compare before it
        # runs: a new epoch re-evaluates every key, probe or not.
        probe = key_inputs_arrived if epoch == self._epoch else None

        stale = self._stale_packages(undecided, changed, epoch)
        if stale:
            # Only the undecided set supplies the representative of equal keys.
            # A caller that just inserted the sole stale package already has it.
            packages: Iterable[PackageType]
            if (
                last_required_package is not None
                and len(stale) == 1
                and last_required_package in stale
            ):
                packages = (last_required_package,)
            else:
                packages = undecided
            self._refresh(packages, stale, sort_key, changed, probe)
        self._compact()
        return self._live_top()

    def _stale_packages(
        self, undecided: AbstractSet[PackageType], changed: set[PackageType], epoch: int
    ) -> AbstractSet[PackageType]:
        """Return the packages this scan has to evaluate again.

        Also forgets the key of any stale package that has left the undecided set.
        """
        stale = changed | self._unready if self._unready else changed
        departed = stale - undecided
        for package in departed:
            self._keys.pop(package, None)
            self._unready.discard(package)

        if epoch != self._epoch:
            self._epoch = epoch
            return undecided
        return stale - departed if departed else stale

    def _refresh(
        self,
        packages: Iterable[PackageType],
        stale: AbstractSet[PackageType],
        sort_key: Callable[[PackageType], DecisionKey],
        changed: set[PackageType],
        key_inputs_arrived: Callable[[PackageType], bool] | None,
    ) -> None:
        """Re-evaluate the stale keys, pushing an entry for each one that moved.

        Walks multiple stale keys in ``undecided`` order so the stale set
        cannot change the order ``sort_key`` is called in, since a provider can
        fetch while answering one.

        Given ``key_inputs_arrived``, an unready package the solution left
        alone reaches ``sort_key`` only once its key's inputs have landed. The
        probe runs at that package's own place in the walk, so a listing
        landing mid-scan is still seen by the packages after it.
        """
        keys = self._keys
        heap = self._heap
        unready = self._unready
        pushes = self._pushes

        for package in packages:
            if package not in stale:
                continue

            if (
                key_inputs_arrived is not None
                and package in unready
                and package not in changed
                and not key_inputs_arrived(package)
            ):
                continue

            key = sort_key(package)
            if key[0]:
                unready.add(package)
            else:
                unready.discard(package)

            # Keep the tuple the heap entry was pushed with rather than paying
            # for a second entry that sorts the same.
            live = keys.get(package)
            if live is not None and live == key:
                continue

            keys[package] = key
            heappush(heap, (key, pushes, package))
            pushes += 1

        self._pushes = pushes

    def _compact(self) -> None:
        """Rebuild the heap from the live keys once it outgrows ``_rebuild_at``."""
        if len(self._heap) <= self._rebuild_at:
            return

        self._heap[:] = [
            (key, index, package)
            for index, (package, key) in enumerate(self._keys.items(), self._pushes)
        ]
        heapify(self._heap)
        self._pushes += len(self._heap)
        self._rebuild_at = 4 * len(self._keys) + _REBUILD_MINIMUM

    def _live_top(self) -> PackageType:
        """Drop superseded entries until the top holds a package's current key.

        Current is identity rather than equality: ``_refresh`` keeps the tuple
        an entry was pushed with whenever a re-evaluated key compares equal, so
        an entry survives here only while ``_keys`` still points at it.
        """
        keys = self._keys
        heap = self._heap

        while True:
            key, _, package = heap[0]
            if keys.get(package) is key:
                return package
            heappop(heap)
