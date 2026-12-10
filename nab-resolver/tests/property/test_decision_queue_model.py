"""Compare incremental decisions with a fresh scan after every state change."""

from __future__ import annotations

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from nab_resolver._search.decision_queue import DecisionQueue

from .strategies import PROPERTY_SETTINGS

pytestmark = pytest.mark.property

PACKAGES = ("a", "b", "c", "d")
PRIORITIES = st.integers(-2, 2)


class DecisionQueueModel(RuleBasedStateMachine):
    """Hold the current keys without the queue's cached state."""

    def __init__(self) -> None:
        super().__init__()
        self.queue = DecisionQueue[str]()
        # A fixed candidate keeps the queue callable when every other package leaves.
        self.keys = {"anchor": (0, 0, (1, 0, "anchor"))}
        self.changed = {"anchor"}
        self.arrived: set[str] = set()
        self.epoch = 0

    @rule(package=st.sampled_from(PACKAGES), ready=st.booleans(), priority=PRIORITIES)
    def require(self, package: str, *, ready: bool, priority: int) -> None:
        self.keys[package] = (int(not ready), priority, (1, 0, package))
        self.changed.add(package)

    @rule(package=st.sampled_from(PACKAGES))
    def remove(self, package: str) -> None:
        self.keys.pop(package, None)
        self.changed.add(package)

    @precondition(lambda self: any(key[0] for key in self.keys.values()))
    @rule(data=st.data(), priority=PRIORITIES)
    def publish_listing(self, data: st.DataObject, priority: int) -> None:
        pending = [package for package, key in self.keys.items() if key[0]]
        package = data.draw(st.sampled_from(pending))
        self.keys[package] = (0, priority, (1, 0, package))
        self.arrived.add(package)

    @rule()
    def reverse_priorities(self) -> None:
        self.keys = {
            package: (penalty, -priority, tiebreak)
            for package, (penalty, priority, tiebreak) in self.keys.items()
        }
        self.epoch += 1

    @rule()
    def restart(self) -> None:
        self.queue.clear()
        self.epoch = 0
        self.changed.update(self.keys)

    @invariant()
    def selection_matches_a_fresh_scan(self) -> None:
        selected = self.queue.pick(
            self.keys.keys(),
            self.keys.__getitem__,
            self.changed,
            self.epoch,
            self.arrived.__contains__,
        )

        assert selected == min(self.keys, key=self.keys.__getitem__)
        self.changed.clear()
        self.arrived.clear()


TestDecisionQueue = DecisionQueueModel.TestCase
TestDecisionQueue.settings = PROPERTY_SETTINGS
