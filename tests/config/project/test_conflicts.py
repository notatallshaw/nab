from __future__ import annotations

from pathlib import Path

import pytest

from nab.config.model import (
    read_pyproject_config,
)
from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSelectionError,
    ConflictSet,
    conflict_exclusion_groups,
    conflict_forks,
    validate_conflict_minimums,
)
from nab_provider.errors import ConfigError

from ..support import write_pyproject


class TestConflictRendering:
    """The ``__str__`` formats are codified in the conflicts guide."""

    def test_member_renders_kind_then_quoted_name(self) -> None:
        member = ConflictMember(ConflictKind.EXTRA, "cpu")
        assert str(member) == "extra 'cpu'"

    def test_group_member_renders_kind_then_quoted_name(self) -> None:
        member = ConflictMember(ConflictKind.GROUP, "black22")
        assert str(member) == "group 'black22'"

    def test_set_renders_policy_then_parenthesised_members(self) -> None:
        s = ConflictSet(
            members=(
                ConflictMember(ConflictKind.EXTRA, "cpu"),
                ConflictMember(ConflictKind.EXTRA, "gpu"),
            ),
            policy=ConflictPolicy.AT_MOST_ONE,
        )
        assert str(s) == "at-most-one (extra 'cpu', extra 'gpu')"


class TestConflicts:
    def test_default_is_empty(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\n")
        assert read_pyproject_config(path).conflicts == ()

    def test_explicit_empty_list_is_empty(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nconflicts = []\n")
        assert read_pyproject_config(path).conflicts == ()

    def test_bare_set_defaults_to_at_most_one(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n',
        )
        conflicts = read_pyproject_config(path).conflicts
        assert conflicts == (
            ConflictSet(
                members=(
                    ConflictMember(ConflictKind.EXTRA, "cpu"),
                    ConflictMember(ConflictKind.EXTRA, "gpu"),
                ),
                policy=ConflictPolicy.AT_MOST_ONE,
            ),
        )

    def test_group_members(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = ["
            '[{ group = "black22" }, { group = "black23" }, { group = "black24" }]]\n',
        )
        (conflict_set,) = read_pyproject_config(path).conflicts
        assert conflict_set.members == (
            ConflictMember(ConflictKind.GROUP, "black22"),
            ConflictMember(ConflictKind.GROUP, "black23"),
            ConflictMember(ConflictKind.GROUP, "black24"),
        )

    def test_mixed_extra_and_group_in_one_set(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "cpu" }, { group = "gpu" }]]\n',
        )
        (conflict_set,) = read_pyproject_config(path).conflicts
        assert conflict_set.members == (
            ConflictMember(ConflictKind.EXTRA, "cpu"),
            ConflictMember(ConflictKind.GROUP, "gpu"),
        )

    def test_names_are_canonicalised(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "My_Extra" }, { extra = "other" }]]\n',
        )
        (conflict_set,) = read_pyproject_config(path).conflicts
        assert conflict_set.members[0] == ConflictMember(ConflictKind.EXTRA, "my-extra")

    def test_policy_table_forms(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = [\n"
            '  { members = [{ extra = "cpu" }, { extra = "gpu" }],'
            ' policy = "exactly-one" },\n'
            '  { members = [{ group = "a" }, { group = "b" }],'
            ' policy = "at-least-one" },\n'
            "]\n",
        )
        conflicts = read_pyproject_config(path).conflicts
        assert [c.policy for c in conflicts] == [
            ConflictPolicy.EXACTLY_ONE,
            ConflictPolicy.AT_LEAST_ONE,
        ]

    def test_table_without_policy_defaults_at_most_one(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = ["
            '{ members = [{ extra = "cpu" }, { extra = "gpu" }] }]\n',
        )
        (conflict_set,) = read_pyproject_config(path).conflicts
        assert conflict_set.policy is ConflictPolicy.AT_MOST_ONE

    def test_table_missing_members_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [{ policy = "exactly-one" }]\n',
        )
        with pytest.raises(ConfigError, match="must set 'members'"):
            read_pyproject_config(path)

    def test_snake_wrapping_key_form_rejected(self, tmp_path: Path) -> None:
        # The old ``{ exactly_one = [...] }`` wrapping-key form is gone.
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = ["
            '{ exactly_one = [{ extra = "cpu" }, { extra = "gpu" }] }]\n',
        )
        with pytest.raises(ConfigError, match="unknown conflict-set key"):
            read_pyproject_config(path)

    def test_invalid_policy_value_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = ["
            '{ members = [{ extra = "a" }, { extra = "b" }], policy = "any-two" }]\n',
        )
        with pytest.raises(ConfigError, match="policy must be one of"):
            read_pyproject_config(path)

    def test_policy_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = ["
            '{ members = [{ extra = "a" }, { extra = "b" }], policy = 1 }]\n',
        )
        with pytest.raises(ConfigError, match="policy must be a string"):
            read_pyproject_config(path)

    def test_multiple_independent_sets(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = [\n"
            '  [{ extra = "a" }, { extra = "b" }],\n'
            '  [{ group = "x" }, { group = "y" }],\n'
            "]\n",
        )
        assert len(read_pyproject_config(path).conflicts) == 2

    def test_must_be_array(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nconflicts = "cpu"\n')
        with pytest.raises(ConfigError, match="conflicts must be an array"):
            read_pyproject_config(path)

    def test_set_must_be_array_or_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, "[tool.nab]\nconflicts = [1]\n")
        with pytest.raises(ConfigError, match=r"conflicts\[0\] must be an array"):
            read_pyproject_config(path)

    def test_fewer_than_two_members_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nconflicts = [[{ extra = "cpu" }]]\n'
        )
        with pytest.raises(ConfigError, match="at least 2 members"):
            read_pyproject_config(path)

    def test_duplicate_member_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "cpu" }, { extra = "cpu" }]]\n',
        )
        with pytest.raises(ConfigError, match="more than once"):
            read_pyproject_config(path)

    def test_duplicate_member_after_canonicalisation_rejected(
        self, tmp_path: Path
    ) -> None:
        """``{extra="CPU"}`` and ``{extra="cpu"}`` canonicalise to one name,
        so the dedup check relies on :class:`ConflictMember` comparing under
        canonical form rather than raw text."""
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "CPU" }, { extra = "cpu" }]]\n',
        )
        with pytest.raises(ConfigError, match="more than once"):
            read_pyproject_config(path)

    def test_unknown_set_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [{ any_two = [{ extra = "a" }, { extra = "b" }] }]\n',
        )
        with pytest.raises(ConfigError, match="unknown conflict-set key"):
            read_pyproject_config(path)

    def test_member_must_be_table(self, tmp_path: Path) -> None:
        path = write_pyproject(tmp_path, '[tool.nab]\nconflicts = [["cpu", "gpu"]]\n')
        with pytest.raises(ConfigError, match="must be a table"):
            read_pyproject_config(path)

    def test_member_unknown_key_rejected(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ feature = "cpu" }, { extra = "gpu" }]]\n',
        )
        with pytest.raises(ConfigError, match="unknown member key"):
            read_pyproject_config(path)

    def test_member_must_name_exactly_one_kind(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "cpu", group = "g" }, '
            '{ extra = "gpu" }]]\n',
        )
        with pytest.raises(ConfigError, match="exactly one of"):
            read_pyproject_config(path)

    def test_member_name_must_be_nonempty_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "" }, { extra = "gpu" }]]\n',
        )
        with pytest.raises(ConfigError, match="non-empty string"):
            read_pyproject_config(path)

    def test_member_name_must_be_string(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = [[{ extra = 1 }, { extra = 2 }]]\n",
        )
        with pytest.raises(ConfigError, match="non-empty string"):
            read_pyproject_config(path)

    def test_members_must_be_array(self, tmp_path: Path) -> None:
        path = write_pyproject(
            tmp_path, '[tool.nab]\nconflicts = [{ members = "cpu" }]\n'
        )
        with pytest.raises(ConfigError, match="must be an array of members"):
            read_pyproject_config(path)

    def test_member_in_two_sets_rejected(self, tmp_path: Path) -> None:
        # An overlapping member has no well-defined fork; the cartesian
        # product would otherwise produce a degenerate (cpu, cpu) combo.
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = [\n"
            '  [{ extra = "cpu" }, { extra = "gpu" }],\n'
            '  [{ extra = "cpu" }, { extra = "tpu" }],\n'
            "]\n",
        )
        with pytest.raises(ConfigError, match="more than one set"):
            read_pyproject_config(path)

    def test_same_name_extra_and_group_in_two_sets_allowed(
        self, tmp_path: Path
    ) -> None:
        # An extra and a group sharing a name are distinct members.
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\nconflicts = [\n"
            '  [{ extra = "cpu" }, { extra = "gpu" }],\n'
            '  [{ group = "cpu" }, { group = "tpu" }],\n'
            "]\n",
        )
        assert len(read_pyproject_config(path).conflicts) == 2

    def test_malformed_member_name_rejected(self, tmp_path: Path) -> None:
        # ``...`` canonicalises to ``-``, which is not a valid name.
        path = write_pyproject(
            tmp_path,
            '[tool.nab]\nconflicts = [[{ extra = "..." }, { extra = "gpu" }]]\n',
        )
        with pytest.raises(ConfigError, match="not a valid extra/group name"):
            read_pyproject_config(path)

    def test_default_groups_conflict_with_at_most_one_rejected(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'default-groups = ["black22", "black23"]\n'
            'conflicts = [[{ group = "black22" }, { group = "black23" }]]\n',
        )
        with pytest.raises(ConfigError, match="declared mutually exclusive"):
            read_pyproject_config(path, discover_workspace=False)

    def test_default_groups_conflict_with_exactly_one_rejected(
        self, tmp_path: Path
    ) -> None:
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'default-groups = ["black22", "black23"]\n'
            "conflicts = [{ members = "
            '[{ group = "black22" }, { group = "black23" }], policy = "exactly-one" }]\n',
        )
        with pytest.raises(ConfigError, match="declared mutually exclusive"):
            read_pyproject_config(path, discover_workspace=False)

    def test_default_groups_one_member_allowed(self, tmp_path: Path) -> None:
        # A single default group in an exclusive set is fine.
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'default-groups = ["black22"]\n'
            'conflicts = [[{ group = "black22" }, { group = "black23" }]]\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.default_groups == ("black22",)

    def test_default_groups_skip_at_least_one(self, tmp_path: Path) -> None:
        # at-least-one does not forbid co-selection, so two default
        # groups in such a set are allowed.
        path = write_pyproject(
            tmp_path,
            "[tool.nab]\n"
            'default-groups = ["a", "b"]\n'
            'conflicts = [{ members = [{ group = "a" }, { group = "b" }],'
            ' policy = "at-least-one" }]\n',
        )
        config = read_pyproject_config(path, discover_workspace=False)
        assert config.default_groups == ("a", "b")


def _extras_set(policy: ConflictPolicy, *names: str) -> ConflictSet:
    """Build an extras-only ConflictSet for tests."""
    return ConflictSet(
        members=tuple(ConflictMember(ConflictKind.EXTRA, n) for n in names),
        policy=policy,
    )


class TestConflictExclusionGroups:
    def test_drops_at_least_one_keeps_others(self) -> None:
        groups = conflict_exclusion_groups(
            (
                _extras_set(ConflictPolicy.AT_MOST_ONE, "a", "b"),
                _extras_set(ConflictPolicy.AT_LEAST_ONE, "c", "d"),
                _extras_set(ConflictPolicy.EXACTLY_ONE, "e", "f"),
            )
        )
        assert groups == (
            frozenset({("extra", "a"), ("extra", "b")}),
            frozenset({("extra", "e"), ("extra", "f")}),
        )
        flat = {member for group in groups for member in group}
        assert ("extra", "c") not in flat
        assert ("extra", "d") not in flat


class TestValidateConflictMinimums:
    _set = staticmethod(_extras_set)

    def test_exactly_one_empty_raises(self) -> None:
        with pytest.raises(ConflictSelectionError, match="exactly one"):
            validate_conflict_minimums(
                (self._set(ConflictPolicy.EXACTLY_ONE, "cpu", "gpu"),), (), ()
            )

    def test_at_least_one_empty_raises(self) -> None:
        with pytest.raises(ConflictSelectionError, match="at least one"):
            validate_conflict_minimums(
                (self._set(ConflictPolicy.AT_LEAST_ONE, "cpu", "gpu"),), (), ()
            )

    def test_at_most_one_empty_does_not_raise(self) -> None:
        validate_conflict_minimums(
            (self._set(ConflictPolicy.AT_MOST_ONE, "cpu", "gpu"),), (), ()
        )

    def test_does_not_reject_co_selection(self) -> None:
        # The minimum check never forbids two active members.
        validate_conflict_minimums(
            (self._set(ConflictPolicy.EXACTLY_ONE, "cpu", "gpu"),),
            ("cpu", "gpu"),
            (),
        )

    def test_selection_canonicalised(self) -> None:
        # An active member spelled differently still satisfies the minimum.
        validate_conflict_minimums(
            (self._set(ConflictPolicy.EXACTLY_ONE, "fast-io", "gpu"),),
            ("Fast_IO",),
            (),
        )

    def test_at_least_one_message_lists_members_not_policy(self) -> None:
        # The message renders the members and cites the policy and key
        # once; no duplicate ``at_least_one`` prefix from ConflictSet.__str__.
        with pytest.raises(ConflictSelectionError) as info:
            validate_conflict_minimums(
                (self._set(ConflictPolicy.AT_LEAST_ONE, "cpu", "gpu"),), (), ()
            )
        message = str(info.value)
        assert "at least one of extra 'cpu', extra 'gpu' must be selected" in message
        assert "declared at-least-one in [tool.nab].conflicts" in message
        # No double policy word.
        assert message.count("at-least-one") == 1

    def test_exactly_one_message_lists_members_not_policy(self) -> None:
        with pytest.raises(ConflictSelectionError) as info:
            validate_conflict_minimums(
                (self._set(ConflictPolicy.EXACTLY_ONE, "cpu", "gpu"),), (), ()
            )
        message = str(info.value)
        assert "exactly one of extra 'cpu', extra 'gpu' must be selected" in message
        assert "declared exactly-one in [tool.nab].conflicts" in message


class TestConflictForks:
    def test_exactly_one_co_selection_forks_per_member(self) -> None:
        cs = ConflictSet(
            members=(
                ConflictMember(ConflictKind.EXTRA, "cpu"),
                ConflictMember(ConflictKind.EXTRA, "gpu"),
            ),
            policy=ConflictPolicy.EXACTLY_ONE,
        )
        forks = conflict_forks(("cpu", "gpu"), (), (cs,))
        assert [f.selection for f in forks] == [
            (("extra", "cpu"),),
            (("extra", "gpu"),),
        ]
        assert [f.active_extras for f in forks] == [("cpu",), ("gpu",)]
