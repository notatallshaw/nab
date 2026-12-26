"""Metadata selection and divergence checks across sibling wheels."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from packaging.markers import Marker
from packaging.version import Version

from nab_provider._provider import metadata_resolver
from nab_provider.errors import MetadataError, SiblingMetadataDivergenceError
from nab_provider.index.files import WheelFile
from nab_provider.policy import DistPolicy, MetadataPolicy
from nab_provider.provider import Provider
from nab_provider.targets.environment import UnevaluableMarkerError
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_coordinator, make_sdist, make_wheel, pkg_override
from nab_provider.yanked.files import mark_yanked

from ..integer_limits import OVER_DIGIT_LIMIT, requires_int_limit

V = Version

_LINUX311 = ResolveTarget.for_declared(
    python_version="3.11", spec=PlatformSpec("linux_x86_64")
)


def _sib_wheel(tag: str, *, has_metadata: bool = True) -> WheelFile:
    """A pkg 1.0 wheel with one URL per tag."""
    return make_wheel(tag=tag, has_metadata=has_metadata)


def _sib_meta(*requires_dist: str, provides_extra: tuple[str, ...] = ()) -> str:
    """A METADATA blob for pkg 1.0 with the given Requires-Dist lines."""
    head = "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
    extras = "".join(f"Provides-Extra: {name}\n" for name in provides_extra)
    body = "".join(f"Requires-Dist: {line}\n" for line in requires_dist)
    return f"{head}{extras}{body}\n"


class TestSiblingMetadataDivergence:
    """A version whose tie-ranked wheels declare different target deps crashes.

    nab reads one wheel's deps per version and treats it as authoritative.
    Two wheels an installer's own rules cannot rank against each other can
    still declare different dependencies, so pinning from one silently
    disagrees with an install of the other.  Exact ties use resident metadata. Distinct
    install choices on different builds also require a comparison.
    """

    _V = V("1.0")

    def test_open_pypy_abis_do_not_hide_resident_dependency_divergence(self) -> None:
        """Native ABI siblings share preference when the target leaves its ABI open."""
        wheels = [
            _sib_wheel(f"pp311-pypy311_{abi}-win_amd64") for abi in ("pp73", "pp80")
        ]
        coordinator = make_coordinator(wheels, package="pkg")
        for wheel, dep in zip(wheels, ("alpha>=1", "beta>=1"), strict=True):
            coordinator.index.store_metadata(
                "pkg", "1.0", _sib_meta(dep), metadata_url=wheel.metadata_url
            )
        target = ResolveTarget.for_declared(
            python_version="3.11",
            spec=PlatformSpec("windows_amd64"),
            implementation="pypy",
        )
        provider = Provider(coordinator, target=target)
        with pytest.raises(
            SiblingMetadataDivergenceError, match="declare different dependencies"
        ):
            provider.get_dependencies("pkg", self._V)

    def test_divergent_tie_siblings_crash(self) -> None:
        """Two resident tie siblings with different deps crash naming both."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("common>=1", "alpha>=1"),
            metadata_url=wheel_a.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("common>=1", "beta>=1"),
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            provider.get_dependencies("pkg", self._V)
        message = str(exc.value)
        assert "pkg-1.0-py2.py3-none-any.whl" in message
        assert "pkg-1.0-py3-none-any.whl" in message
        assert "alpha" in message
        assert "beta" in message
        # A hard crash, not an invalid-metadata candidate drop.
        assert not provider.has_invalid_metadata("pkg", self._V)

        with pytest.raises(SiblingMetadataDivergenceError):
            provider.get_dependencies("pkg", self._V)

    def test_check_issues_no_fetch(self) -> None:
        """The check reads stored text only; it never requests a fetch."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("beta>=1"), metadata_url=wheel_b.metadata_url
        )
        provider = Provider(coordinator, target=_LINUX311)
        with pytest.raises(SiblingMetadataDivergenceError):
            metadata_resolver.check_sibling_metadata_divergence(
                provider,
                [(self._V, wheel_a), (self._V, wheel_b)],
                "pkg",
                self._V,
            )
        assert not coordinator.calls_to("request_metadata")
        assert not coordinator.calls_to("request_range_metadata")

    def test_agreeing_tie_siblings_no_crash(self) -> None:
        """Reordered, whitespace-different siblings project equal, so no crash.

        Three tie wheels (no tag axis) exercise the pick-signature reuse across
        more than one resident sibling.
        """
        wheel_a = _sib_wheel("py3-none-any")
        wheel_b = _sib_wheel("py2.py3-none-any")
        wheel_c = _sib_wheel("cp311-cp311-manylinux_2_17_x86_64")
        coordinator = make_coordinator([wheel_a, wheel_b, wheel_c], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("common>=1", "alpha>=1"),
            metadata_url=wheel_a.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("alpha>=1", "common>=1"),
            metadata_url=wheel_b.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("common >= 1", "alpha >= 1"),
            metadata_url=wheel_c.metadata_url,
        )
        provider = Provider(coordinator, target=None)
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps
        assert "common" in deps

    def test_tie_comparison_observes_optional_patch_boundaries(self) -> None:
        marker = Marker('extra == "dev" and python_full_version >= "3.11.4"')
        first, second = _sib_wheel("py2.py3-none-any"), _sib_wheel("py3-none-any")
        coordinator = make_coordinator([first, second], package="pkg")
        for wheel in (first, second):
            coordinator.index.store_metadata(
                "pkg",
                "1.0",
                _sib_meta(f"alpha; {marker}", provides_extra=("dev",)),
                metadata_url=wheel.metadata_url,
            )
        provider = Provider(coordinator, target=_LINUX311)

        assert provider.get_dependencies("pkg", self._V) == {}
        assert marker in provider.consulted_markers

    def test_benign_marker_variation_no_crash(self) -> None:
        """Markers that both evaluate the same for the target do not diverge."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta('alpha; python_version >= "3"'),
            metadata_url=wheel_a.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta('alpha; python_version >= "2"'),
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps

    def test_non_tie_multiwheel_no_crash(self) -> None:
        """A specific wheel outranks the generic sibling, so divergence is fine."""
        specific = _sib_wheel("cp311-cp311-manylinux_2_17_x86_64")
        generic = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([specific, generic], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("mldep>=1"), metadata_url=specific.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("gendep>=1"), metadata_url=generic.metadata_url
        )
        target = ResolveTarget.for_declared(
            python_version="3.11",
            spec=PlatformSpec("linux_x86_64", runs_on_libc=(2, 17)),
        )
        provider = Provider(coordinator, target=target)

        deps = provider.get_dependencies("pkg", self._V)
        assert "mldep" in deps
        assert "gendep" not in deps

    def test_one_wheel_version_returns_early(self) -> None:
        """A version with a single wheel never reaches the sibling compare."""
        wheel = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel.metadata_url
        )
        provider = Provider(coordinator, target=_LINUX311)
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps

    def test_sdist_pick_returns_early(self) -> None:
        """An sdist pick is not a wheel, so the check returns without reading."""
        provider = Provider(make_coordinator(package="pkg"), target=_LINUX311)
        metadata_resolver.check_sibling_metadata_divergence(
            provider, [(self._V, make_sdist("1.0"))], "pkg", self._V
        )

    def test_no_tag_axis_divergent_siblings_crash(self) -> None:
        """With no tag axis every resident sibling wheel is a real ambiguity."""
        wheel_a = _sib_wheel("cp311-cp311-manylinux_2_17_x86_64")
        wheel_b = _sib_wheel("cp311-cp311-macosx_11_0_arm64")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("beta>=1"), metadata_url=wheel_b.metadata_url
        )
        provider = Provider(coordinator, target=None)
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            provider.get_dependencies("pkg", self._V)
        message = str(exc.value)
        assert "alpha" in message
        assert "beta" in message

    def test_foreign_named_sibling_skipped(self) -> None:
        """A tie sibling declaring another project is not compared at all.

        Its deps differ, but it is not a candidate for pkg 1.0, so the pick's
        deps stand instead of aborting the resolve.
        """
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("beta>=1").replace("Name: pkg", "Name: other"),
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps
        assert "beta" not in deps

    def test_absent_sibling_text_skipped(self) -> None:
        """A tie sibling with no resident text is skipped, not fetched."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        provider = Provider(coordinator, target=_LINUX311)
        metadata_resolver.check_sibling_metadata_divergence(
            provider, [(self._V, wheel_a), (self._V, wheel_b)], "pkg", self._V
        )

    def test_withdrawn_sibling_does_not_conflict_with_live_metadata(self) -> None:
        live = _sib_wheel("py2.py3-none-any")
        yanked = mark_yanked(_sib_wheel("py3-none-any"), reason="bad metadata")
        coordinator = make_coordinator([live, yanked], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("alpha>=1"),
            metadata_url=live.metadata_url,
        )
        assert isinstance(yanked, WheelFile)
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("beta>=1"),
            metadata_url=yanked.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        metadata_resolver.check_sibling_metadata_divergence(
            provider,
            [(self._V, live), (self._V, yanked)],
            "pkg",
            self._V,
        )

    def test_sibling_sdist_origin_skipped(self) -> None:
        """Sdist PKG-INFO never stands in for a tie sibling wheel's own text."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", None, metadata_url=wheel_b.metadata_url
        )
        coordinator.index.store_sdist_metadata("pkg", "1.0", _sib_meta("sdistdep>=1"))
        provider = Provider(coordinator, target=_LINUX311)
        metadata_resolver.check_sibling_metadata_divergence(
            provider, [(self._V, wheel_a), (self._V, wheel_b)], "pkg", self._V
        )

    def test_incompatible_tag_sibling_skipped(self) -> None:
        """A sibling the target cannot install has no rank, so it never ties."""
        pick = _sib_wheel("py3-none-any")
        incompatible = _sib_wheel("cp311-cp311-win_amd64")
        coordinator = make_coordinator([pick, incompatible], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=pick.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("beta>=1"), metadata_url=incompatible.metadata_url
        )
        provider = Provider(coordinator, target=_LINUX311)
        metadata_resolver.check_sibling_metadata_divergence(
            provider, [(self._V, pick), (self._V, incompatible)], "pkg", self._V
        )

    def test_python_incompatible_sibling_skipped(self) -> None:
        """A sibling the target's Python excludes never ties, so no false crash.

        Two pure-python wheels tie on tags, but the py3 sibling's own METADATA
        Requires-Python excludes the 3.9 target, so an installer would reject
        it.  Comparing it would crash on a version an installer resolves fine.
        """
        target = ResolveTarget.for_declared(
            python_version="3.9", spec=PlatformSpec("linux_x86_64")
        )
        pick = _sib_wheel("py2.py3-none-any")
        incompatible = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([pick, incompatible], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            "Requires-Python: >=3.8\nRequires-Dist: alpha>=1\n\n",
            metadata_url=pick.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            "Requires-Python: >=3.11\nRequires-Dist: alpha>=1\n"
            "Requires-Dist: beta>=1\n\n",
            metadata_url=incompatible.metadata_url,
        )
        provider = Provider(coordinator, target=target)
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps
        assert "beta" not in deps

    def test_agreeing_siblings_record_no_markers(self) -> None:
        """Projecting tie siblings touches no provider marker state."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        md = _sib_meta(
            'alpha; python_version >= "3"',
            'gamma; extra == "x"',
            provides_extra=("x",),
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", md, metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", md, metadata_url=wheel_b.metadata_url
        )
        provider = Provider(coordinator, target=_LINUX311)
        metadata_resolver.check_sibling_metadata_divergence(
            provider, [(self._V, wheel_a), (self._V, wheel_b)], "pkg", self._V
        )
        assert provider.consulted_markers == set()
        assert provider.marker_base_cache == {}
        assert provider.marker_extra_cache == {}

    def test_sidecar_vs_range_recovered_sibling_crash(self) -> None:
        """A sidecar pick and a bare rung-4 sibling are compared as equals."""
        sidecar = _sib_wheel("py2.py3-none-any")
        bare = _sib_wheel("py3-none-any", has_metadata=False)
        coordinator = make_coordinator([sidecar, bare], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=sidecar.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("beta>=1"), metadata_url=bare.url
        )
        provider = Provider(coordinator, target=_LINUX311)
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            metadata_resolver.check_sibling_metadata_divergence(
                provider, [(self._V, sidecar), (self._V, bare)], "pkg", self._V
            )
        message = str(exc.value)
        assert "alpha" in message
        assert "beta" in message

    def test_extra_dep_divergence_crash(self) -> None:
        """Divergence confined to an extra's deps still crashes."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta('alpha; extra == "x"', provides_extra=("x",)),
            metadata_url=wheel_a.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta('beta; extra == "x"', provides_extra=("x",)),
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            metadata_resolver.check_sibling_metadata_divergence(
                provider, [(self._V, wheel_a), (self._V, wheel_b)], "pkg", self._V
            )
        assert "extra:x" in str(exc.value)

    def test_url_dep_divergence_crash(self) -> None:
        """A sibling's direct-URL dep is a divergence, bucketed not refused."""
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("dep>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("dep @ https://example.com/dep-1.0-py3-none-any.whl"),
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            metadata_resolver.check_sibling_metadata_divergence(
                provider, [(self._V, wheel_a), (self._V, wheel_b)], "pkg", self._V
            )
        assert "dep" in str(exc.value)

    def test_requires_python_floor_variation_no_crash(self) -> None:
        """Siblings differing only on the Python floor do not diverge.

        A universal py2.py3 wheel and a py3 wheel routinely ship different
        Requires-Python floors while imposing the same dependencies.  Both
        install identically on the target, so the version stays resolvable.
        """
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            "Requires-Python: >=2.7\nRequires-Dist: common>=1\n\n",
            metadata_url=wheel_a.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            "Requires-Python: >=3.6\nRequires-Dist: common>=1\n\n",
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        deps = provider.get_dependencies("pkg", self._V)
        assert "common" in deps

    def test_unparseable_sibling_skipped(self) -> None:
        """A tie sibling whose own METADATA does not parse is dropped, not raised.

        A malformed sibling is an invalid candidate, so it is skipped like any
        other; it must not escape as an uncaught parse error, nor stand in as a
        divergence.
        """
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\n\n",
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(coordinator, target=_LINUX311)
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps

    @requires_int_limit
    @pytest.mark.parametrize(
        "sibling_fields",
        [
            pytest.param(
                "Requires-Python: >=3.{oversized}\nRequires-Dist: beta>=1\n",
                id="requires-python",
            ),
            pytest.param("Requires-Dist: beta>=1.{oversized}\n", id="requires-dist"),
            pytest.param(
                'Requires-Dist: beta>=1; python_full_version >= "3.{oversized}"\n',
                id="marker",
            ),
        ],
    )
    def test_oversized_sibling_clause_version_skipped(
        self, sibling_fields: str
    ) -> None:
        """A tie sibling whose clause version will not convert is skipped too.

        A digit run past the int-from-string limit gets past the specifier and
        marker constructors alike and raises only when something compares it,
        which for a marker is during the sibling's projection.  The sibling is
        dropped like any other invalid candidate instead of aborting the
        resolve.
        """
        oversized = OVER_DIGIT_LIMIT
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")

        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("alpha>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            + sibling_fields.format(oversized=oversized)
            + "\n",
            metadata_url=wheel_b.metadata_url,
        )

        provider = Provider(coordinator, target=_LINUX311)
        assert sorted(provider.get_dependencies("pkg", self._V)) == ["alpha"]

    def test_sibling_signature_conversion_failure_skips_sibling(self) -> None:
        wheel = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("beta>=1"), metadata_url=wheel.metadata_url
        )
        provider = Provider(coordinator, target=_LINUX311)

        with patch.object(
            metadata_resolver, "target_dep_signature", side_effect=ValueError
        ):
            signature = metadata_resolver._tie_sibling_signature(
                provider, coordinator.index, ("pkg", self._V), wheel
            )

        assert signature is None

    def test_unevaluable_sibling_marker_stops_the_run(self) -> None:
        """A tie sibling with an undecidable marker stops the run.

        A quoted left operand makes packaging read the right one as an
        environment key, so the clause fails only when the sibling is
        projected.  Skipping the sibling there would pin the pick's
        ``common`` and lose the ``gamma`` the sibling also declares.
        """
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")

        coordinator.index.store_metadata(
            "pkg", "1.0", _sib_meta("common>=1"), metadata_url=wheel_a.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("common>=1", "gamma>=1", 'beta>=1; "extra" == "gpu"'),
            metadata_url=wheel_b.metadata_url,
        )

        provider = Provider(coordinator, target=_LINUX311)
        with pytest.raises(UnevaluableMarkerError, match='"extra" == "gpu"'):
            provider.get_dependencies("pkg", self._V)

    def test_provides_extra_override_folds_divergence(self) -> None:
        """A provides-extra override is applied to both siblings before compare.

        Two tie wheels share a base dep but declare different Provides-Extra.
        Raw, the extra maps differ and the version crashes; an override that
        normalizes both to the same declared extras reconciles them, matching
        the overridden view the resolver actually pins from.
        """
        wheel_a = _sib_wheel("py2.py3-none-any")
        wheel_b = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([wheel_a, wheel_b], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("alpha>=1", provides_extra=("x",)),
            metadata_url=wheel_a.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _sib_meta("alpha>=1", provides_extra=("y",)),
            metadata_url=wheel_b.metadata_url,
        )
        provider = Provider(
            coordinator,
            target=_LINUX311,
            package_overrides=(pkg_override("pkg", provides_extra=()),),
        )
        deps = provider.get_dependencies("pkg", self._V)
        assert "alpha" in deps

    def test_requires_python_override_admits_sibling(self) -> None:
        """The sibling admission check uses the effective Requires-Python.

        A sibling whose parsed Requires-Python excludes the target would be
        skipped, missing its divergence; a Requires-Python override that admits
        the target puts it back in play, so the divergence crashes.
        """
        target = ResolveTarget.for_declared(
            python_version="3.9", spec=PlatformSpec("linux_x86_64")
        )
        pick = _sib_wheel("py2.py3-none-any")
        sibling = _sib_wheel("py3-none-any")
        coordinator = make_coordinator([pick, sibling], package="pkg")
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            "Requires-Python: >=3.8\nRequires-Dist: alpha>=1\n\n",
            metadata_url=pick.metadata_url,
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
            "Requires-Python: >=3.11\nRequires-Dist: alpha>=1\n"
            "Requires-Dist: beta>=1\n\n",
            metadata_url=sibling.metadata_url,
        )
        provider = Provider(
            coordinator,
            target=target,
            package_overrides=(pkg_override("pkg", requires_python=">=3.8"),),
        )
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            provider.get_dependencies("pkg", self._V)
        assert "beta" in str(exc.value)


# One Requires-Python spanning every interpreter a release built for, the
# torch 1.4.0 shape: it admits every sibling wheel, so the Requires-Python
# guard on the tie set never fires and the tags have to do the narrowing.
_SPLIT_RP = ">=2.7, !=3.0.*, !=3.1.*, !=3.2.*, !=3.3.*, !=3.4.*"


def _split_wheel(tag: str) -> WheelFile:
    """A pkg 1.0 wheel for one interpreter, carrying the release's Requires-Python."""
    filename = f"pkg-1.0-{tag}.whl"
    return WheelFile(
        filename=filename,
        url=f"https://example.com/{filename}",
        version="1.0",
        requires_python=_SPLIT_RP,
        has_metadata=True,
        upload_time=None,
    )


def _split_meta(*requires_dist: str) -> str:
    """A METADATA blob carrying the split release's Requires-Python."""
    return (
        f"Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n"
        f"Requires-Python: {_SPLIT_RP}\n"
        + "".join(f"Requires-Dist: {line}\n" for line in requires_dist)
        + "\n"
    )


def _overlay_target() -> ResolveTarget:
    """A declared python 3.7 linux target moved off its tags by a marker overlay."""
    target = ResolveTarget.for_declared(
        python_version="3.7", spec=PlatformSpec("linux_x86_64")
    ).with_marker_overrides({"platform_system": "Windows"})
    assert not target.tags_faithful
    return target


class TestNoTagAxisPythonNarrowing:
    """A disowned tag axis still narrows siblings by the target's Python.

    A marker overlay cannot rebuild the platform tags, so under one the
    provider filters no wheel by tag.  The target still names a Python,
    whichever ``python_version`` and ``implementation_name`` the overlay leaves
    in force, so a wheel built for another interpreter is still a wheel this
    target can never install, and neither the tie set nor the pick may treat it
    as a candidate.  Where the Python axis admits no wheel of a version it
    decides nothing, and both fall back to the whole listing.
    """

    _V = V("1.0")

    def test_other_interpreter_siblings_never_tie(self) -> None:
        """A release split across interpreters resolves under an overlay.

        The divergent wheel is built for another interpreter, so it is no
        ambiguity for this target and the version stays resolvable.
        """
        cp27 = _split_wheel("cp27-cp27m-manylinux1_x86_64")
        cp35 = _split_wheel("cp35-cp35m-manylinux1_x86_64")
        cp37 = _split_wheel("cp37-cp37m-manylinux1_x86_64")
        coordinator = make_coordinator([cp27, cp35, cp37], package="pkg")
        for wheel in (cp27, cp37):
            coordinator.index.store_metadata(
                "pkg", "1.0", _split_meta("common>=1"), metadata_url=wheel.metadata_url
            )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _split_meta("common>=1", "numpy"),
            metadata_url=cp35.metadata_url,
        )
        provider = Provider(coordinator, target=_overlay_target())
        deps = provider.get_dependencies("pkg", self._V)
        assert "common" in deps
        assert "numpy" not in deps

    def test_same_interpreter_divergence_still_crashes(self) -> None:
        """Two wheels for the target's own interpreter remain a real ambiguity.

        Only the platform separates them, and the platform is the axis the
        overlay disowned, so nothing can rank them and the crash must stand.
        """
        linux = _split_wheel("cp37-cp37m-manylinux1_x86_64")
        macos = _split_wheel("cp37-none-macosx_10_9_x86_64")
        coordinator = make_coordinator([linux, macos], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _split_meta("common>=1"), metadata_url=linux.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _split_meta("common>=1", "numpy"),
            metadata_url=macos.metadata_url,
        )
        provider = Provider(coordinator, target=_overlay_target())
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            provider.get_dependencies("pkg", self._V)
        assert "numpy" in str(exc.value)

    def test_the_pick_reads_a_wheel_the_target_could_install(self) -> None:
        """Listing order does not decide which wheel a version's deps come from.

        The interpreter wheels are listed oldest first, as an index serves
        them, so an order-driven pick would read this target's dependencies
        out of a wheel built for another Python.
        """
        cp27 = _split_wheel("cp27-cp27m-manylinux1_x86_64")
        cp35 = _split_wheel("cp35-cp35m-manylinux1_x86_64")
        cp37 = _split_wheel("cp37-cp37m-manylinux1_x86_64")
        coordinator = make_coordinator([cp27, cp35, cp37], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _split_meta("py27dep>=1"), metadata_url=cp27.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _split_meta("py35dep>=1"), metadata_url=cp35.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg", "1.0", _split_meta("py37dep>=1"), metadata_url=cp37.metadata_url
        )
        provider = Provider(coordinator, target=_overlay_target())
        assert (
            metadata_resolver.pick_dist_for_metadata(
                [(self._V, cp27), (self._V, cp35), (self._V, cp37)],
                self._V,
                provider.wheel_tags,
                provider.target,
            )
            is cp37
        )
        assert "py37dep" in provider.get_dependencies("pkg", self._V)

    def test_a_version_built_for_no_admitted_interpreter_keeps_listing_order(
        self,
    ) -> None:
        """Narrowing to no wheel at all decides nothing, so listing order stands."""
        cp27 = _split_wheel("cp27-cp27m-manylinux1_x86_64")
        cp35 = _split_wheel("cp35-cp35m-manylinux1_x86_64")
        assert (
            metadata_resolver.pick_dist_for_metadata(
                [(self._V, cp27), (self._V, cp35)],
                self._V,
                None,
                _overlay_target(),
            )
            is cp27
        )

    def test_a_version_admitting_no_wheel_still_crashes_on_divergence(self) -> None:
        """A pick the target cannot install either leaves every sibling a tie.

        Narrowing to nothing decides nothing, so the pick falls back to listing
        order and the divergence it would read past has to stay loud.
        """
        cp27 = _split_wheel("cp27-cp27m-manylinux1_x86_64")
        cp35 = _split_wheel("cp35-cp35m-manylinux1_x86_64")
        coordinator = make_coordinator([cp27, cp35], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _split_meta("common>=1"), metadata_url=cp27.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _split_meta("common>=1", "numpy"),
            metadata_url=cp35.metadata_url,
        )
        provider = Provider(coordinator, target=_overlay_target())
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            provider.get_dependencies("pkg", self._V)
        assert "numpy" in str(exc.value)

    def test_abi3_sibling_of_an_older_interpreter_still_ties(self) -> None:
        """An abi3 wheel below the target's interpreter is installable, so it ties."""
        pick = _split_wheel("cp37-cp37m-manylinux1_x86_64")
        abi3 = _split_wheel("cp35-abi3-manylinux1_x86_64")
        coordinator = make_coordinator([pick, abi3], package="pkg")
        coordinator.index.store_metadata(
            "pkg", "1.0", _split_meta("common>=1"), metadata_url=pick.metadata_url
        )
        coordinator.index.store_metadata(
            "pkg",
            "1.0",
            _split_meta("common>=1", "numpy"),
            metadata_url=abi3.metadata_url,
        )
        provider = Provider(coordinator, target=_overlay_target())
        with pytest.raises(SiblingMetadataDivergenceError) as exc:
            provider.get_dependencies("pkg", self._V)
        assert "numpy" in str(exc.value)


@pytest.mark.parametrize(
    ("platform", "implementation", "preferred", "alternative"),
    [
        (
            "android_arm64_v8a",
            "cpython",
            "cp313-cp313-android_25_arm64_v8a",
            "cp313-cp313-android_24_arm64_v8a",
        ),
        (
            "linux_x86_64",
            "cpython",
            "cp313-cp313-manylinux_2_28_x86_64",
            "cp313-cp313-manylinux2014_x86_64",
        ),
        (
            "linux_x86_64",
            "graalpy",
            "graalpy313-graalpy253_313_native-linux_x86_64",
            "graalpy313-graalpy250_313_native-linux_x86_64",
        ),
        ("windows_amd64", "pypy", "pp313-pypy313_pp80-win_amd64", "py3-none-any"),
    ],
)
def test_unpinned_wheel_choices_must_agree(
    platform: str, implementation: str, preferred: str, alternative: str
) -> None:
    target = ResolveTarget.for_declared(
        python_version="3.13",
        spec=PlatformSpec(platform),
        implementation=implementation,
    )
    first, second = _sib_wheel(preferred), _sib_wheel(alternative)
    assert first.metadata_url
    assert second.metadata_url
    coordinator = make_coordinator(
        [first, second],
        package="pkg",
        metadata_by_url={
            first.metadata_url: _sib_meta("alpha"),
            second.metadata_url: _sib_meta("beta"),
        },
    )
    provider = Provider(coordinator, target=target)

    # A failed speculative read must not leave a successful dependency cache entry.
    for _ in range(2):
        with pytest.raises(SiblingMetadataDivergenceError, match=r"alpha.*beta"):
            provider.get_dependencies("pkg", V("1.0"))

    assert len(coordinator.calls_to("request_metadata")) == 2


@pytest.mark.parametrize("text", [None, "broken metadata"])
def test_variant_requires_its_own_metadata(text: str | None) -> None:
    first = _sib_wheel("cp311-cp311-manylinux_2_28_x86_64")
    second = _sib_wheel("cp311-cp311-manylinux2014_x86_64")
    assert first.metadata_url
    assert second.metadata_url
    coordinator = make_coordinator(
        [first, second],
        package="pkg",
        metadata_by_url={first.metadata_url: _sib_meta(), second.metadata_url: text},
    )
    provider = Provider(coordinator, target=_LINUX311)

    with pytest.raises(
        SiblingMetadataDivergenceError if text is None else MetadataError
    ) as error:
        provider.get_dependencies("pkg", V("1.0"))

    assert second.filename in str(error.value)


def test_alternate_wheel_records_its_own_patch_boundary() -> None:
    first = _sib_wheel("cp311-cp311-manylinux_2_28_x86_64")
    second = _sib_wheel("cp311-cp311-manylinux2014_x86_64")
    assert first.metadata_url
    assert second.metadata_url
    marker = Marker('python_full_version >= "3.11.4"')
    coordinator = make_coordinator(
        [first, second],
        package="pkg",
        metadata_by_url={
            first.metadata_url: _sib_meta(),
            second.metadata_url: _sib_meta(f"alpha; {marker}"),
        },
    )
    provider = Provider(coordinator, target=_LINUX311)

    assert provider.get_dependencies("pkg", V("1.0")) == {}
    assert marker in provider.consulted_markers


def test_source_install_does_not_need_alternate_wheel_metadata() -> None:
    first = _sib_wheel("cp311-cp311-manylinux_2_28_x86_64")
    second = _sib_wheel("cp311-cp311-manylinux2014_x86_64")
    assert first.metadata_url
    coordinator = make_coordinator(
        [first, second, make_sdist()],
        package="pkg",
        metadata_by_url={first.metadata_url: _sib_meta("alpha")},
    )
    provider = Provider(
        coordinator,
        target=_LINUX311,
        dist_policy=DistPolicy.SDIST_ONLY,
        metadata_policy=MetadataPolicy.PREFER_WHEEL,
    )

    assert set(provider.get_dependencies("pkg", V("1.0"))) == {"alpha"}
    assert len(coordinator.calls_to("request_metadata")) == 1


def test_source_metadata_cannot_answer_for_an_older_deployment() -> None:
    first = _sib_wheel("cp311-cp311-manylinux_2_28_x86_64")
    second = _sib_wheel("cp311-cp311-manylinux2014_x86_64")
    coordinator = make_coordinator([first, second], package="pkg")
    index = coordinator.index
    index.store_metadata("pkg", "1.0", _sib_meta(), metadata_url=first.metadata_url)
    index.store_metadata("pkg", "1.0", None, metadata_url=second.metadata_url)
    index.store_sdist_metadata("pkg", "1.0", _sib_meta())
    provider = Provider(coordinator, target=_LINUX311)

    with pytest.raises(SiblingMetadataDivergenceError) as error:
        provider.get_dependencies("pkg", V("1.0"))

    assert second.filename in str(error.value)
