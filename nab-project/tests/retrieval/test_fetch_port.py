"""Tests for the fetch port: what it declares, and who satisfies it."""

from __future__ import annotations

import ast
import inspect
import threading
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import nab_project
from nab_index.http.httpx import HttpxAsyncTransport
from nab_project.fetch.coordinator import FetchCoordinator
from nab_provider.fetch_port import (
    BoundedListingPrefetch,
    FetchPort,
    MetadataArtifactHints,
    MetadataPrefetchAdmission,
    MetadataPrefetchDeferral,
    MetadataPrefetchHints,
    RequiredWheelPrefetch,
    ScopedMetadataPrefetchAdmission,
    Waitable,
    WorkspaceMetadataHints,
)
from nab_provider.index.store import sdist_artifact_key
from nab_provider.testing import FakeFetchPort
from nab_test_support.coordinator import make_coordinator

PROJECT_SRC = Path(inspect.getfile(nab_project)).parent
PROVIDER_SRC = Path(inspect.getfile(FetchPort)).parent

PROVIDER_SOURCES = sorted(
    path for path in PROVIDER_SRC.rglob("*.py") if path != PROVIDER_SRC / "testing.py"
)
"""Shipped provider code that can read the port, including nested modules."""

HOST_SOURCES = (
    PROJECT_SRC / "_build" / "remote.py",
    *sorted((PROJECT_SRC / "_sources").rglob("*.py")),
)
"""The host-side halves of source materialisation and the remote build.

They hold the port under the name ``port``, so the census walks them for that
handle rather than for ``coordinator``."""

OPTIONAL_PROTOCOLS = (
    BoundedListingPrefetch,
    MetadataPrefetchHints,
    MetadataArtifactHints,
    MetadataPrefetchAdmission,
    MetadataPrefetchDeferral,
    RequiredWheelPrefetch,
    ScopedMetadataPrefetchAdmission,
    WorkspaceMetadataHints,
)


def declared_members(protocol: type) -> frozenset[str]:
    """The names a protocol declares, ignoring what Protocol itself adds."""
    return frozenset(name for name in vars(protocol) if not name.startswith("_"))


def parameter_shape(
    func: Callable[..., object],
) -> list[tuple[str, str, object]]:
    """The name, kind name and default of each parameter, in declaration order."""
    return [
        (param.name, param.kind.name, param.default)
        for param in inspect.signature(func).parameters.values()
    ]


def is_the_handle(node: ast.expr, handle: str) -> bool:
    """Whether ``node`` evaluates to the handle named ``handle``.

    Two reference forms reach it: the parameter name and the attribute it
    is stored under.
    """
    if isinstance(node, ast.Name):
        return node.id == handle
    return isinstance(node, ast.Attribute) and node.attr == handle


def binding_of(node: ast.AST) -> tuple[ast.expr, Sequence[ast.expr]] | None:
    """The ``(value, targets)`` ``node`` binds, or ``None`` if it binds nothing."""
    if isinstance(node, ast.Assign):
        return node.value, list(node.targets)
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return node.value, [node.target]
    if isinstance(node, ast.NamedExpr):
        return node.value, [node.target]
    return None


def narrowed_protocol(node: ast.expr, handle: str) -> type | None:
    """Recognize an explicit runtime check of one declared optional capability."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "isinstance"
        and len(node.args) == 2
        and is_the_handle(node.args[0], handle)
        and isinstance(node.args[1], ast.Name)
    ):
        return None
    return next(
        (
            protocol
            for protocol in OPTIONAL_PROTOCOLS
            if protocol.__name__ == node.args[1].id
        ),
        None,
    )


def check_optional_guards(module: ast.Module, handle: str) -> None:
    """Require optional-member reads to stay inside their narrowing branch."""
    parents = {
        id(child): parent
        for parent in ast.walk(module)
        for child in ast.iter_child_nodes(parent)
    }
    for node in ast.walk(module):
        if not (isinstance(node, ast.Attribute) and is_the_handle(node.value, handle)):
            continue
        owners = {
            protocol
            for protocol in OPTIONAL_PROTOCOLS
            if node.attr in declared_members(protocol)
        }
        if not owners:
            continue
        current: ast.AST = node
        while (parent := parents.get(id(current))) is not None:
            if (
                isinstance(parent, ast.If)
                and current in parent.body
                and narrowed_protocol(parent.test, handle) in owners
            ):
                break
            current = parent
        else:
            msg = f"optional member {node.attr} is read without its runtime guard"
            raise AssertionError(msg)


def followable_handles(module: ast.Module, handle: str) -> set[int]:
    """The ``id()`` of every handle occurrence in ``module`` the walk can account for.

    A handle read as ``<handle>.<member>`` is the census's own input.
    ``self.coordinator = coordinator`` stores it under the name the walk already
    looks for, so its later reads stay visible; any other target hides them.
    ``port=port`` passes it on under its own name, keeping the callee's reads
    visible too.
    """
    followable: set[int] = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Attribute) and is_the_handle(node.value, handle):
            followable.add(id(node.value))
            continue
        if isinstance(node, ast.Call):
            if narrowed_protocol(node, handle) is not None:
                followable.add(id(node.args[0]))
            followable.update(
                id(kw.value)
                for kw in node.keywords
                if kw.arg == handle and is_the_handle(kw.value, handle)
            )
            continue
        binding = binding_of(node)
        if binding is None:
            continue
        value, targets = binding
        if is_the_handle(value, handle) and all(
            is_the_handle(t, handle) for t in targets
        ):
            followable.update(id(occurrence) for occurrence in (value, *targets))
    return followable


def members_read_from(path: Path, handle: str = "coordinator") -> set[str]:
    """Every attribute name ``path`` reads off the ``handle`` it holds.

    Refuses any occurrence of the handle the walk cannot account for: an alias
    has too many forms to follow.
    """
    module = ast.parse(path.read_text(encoding="utf-8"))
    check_optional_guards(module, handle)
    followable = followable_handles(module, handle)

    members: set[str] = set()
    for node in ast.walk(module):
        if isinstance(node, (ast.Name, ast.Attribute)):
            if is_the_handle(node, handle) and id(node) not in followable:
                msg = f"{path.name}:{node.lineno} hides the handle from the census"
                raise AssertionError(msg)
            if isinstance(node, ast.Attribute) and is_the_handle(node.value, handle):
                members.add(node.attr)
    return members


def provider_census() -> set[str]:
    """The port's surface as the provider uses it, read from source."""
    return set().union(*(members_read_from(path) for path in PROVIDER_SOURCES))


def host_census() -> set[str]:
    """The port's surface as the host-side helpers use it, read from source."""
    return set().union(
        *(members_read_from(path, handle="port") for path in HOST_SOURCES)
    )


@pytest.fixture
def coordinator() -> FetchCoordinator:
    """A coordinator that is never started, so it makes no request."""
    return FetchCoordinator(transport=HttpxAsyncTransport())


class TestPortDeclaration:
    def test_declares_exactly_the_members_its_consumers_use(self) -> None:
        """The port is a census, so recompute it rather than restate it here."""
        optional = set().union(
            *(declared_members(protocol) for protocol in OPTIONAL_PROTOCOLS)
        )
        assert (
            provider_census() | host_census() == declared_members(FetchPort) | optional
        )

    @pytest.mark.parametrize("protocol", OPTIONAL_PROTOCOLS)
    def test_census_allows_an_explicit_optional_guard(
        self, tmp_path: Path, protocol: type
    ) -> None:
        member = next(iter(declared_members(protocol)))
        path = tmp_path / "guarded.py"
        path.write_text(
            f"if isinstance(provider.coordinator, {protocol.__name__}):\n"
            f"    provider.coordinator.{member}(hint)\n"
        )
        assert members_read_from(path) == declared_members(protocol)

    @pytest.mark.parametrize(
        "source",
        [
            "provider.coordinator.set_metadata_prefetch_filters({})\n",
            "if isinstance(provider.coordinator, MetadataPrefetchHints):\n    pass\nelse:\n    provider.coordinator.set_metadata_prefetch_filters({})\n",
            "if isinstance(provider.coordinator, FetchPort):\n    provider.coordinator.set_metadata_prefetch_filters({})\n",
        ],
    )
    def test_census_rejects_unguarded_optional_reads(
        self, tmp_path: Path, source: str
    ) -> None:
        path = tmp_path / "unguarded.py"
        path.write_text(source)
        with pytest.raises(AssertionError, match="without its runtime guard"):
            members_read_from(path)

    @pytest.mark.parametrize(
        "source",
        [
            "provider.coordinator.set_metadata_prefetch_selector(hint)\n",
            "if isinstance(provider.coordinator, MetadataArtifactHints):\n    pass\nelse:\n    provider.coordinator.set_metadata_prefetch_selector(hint)\n",
            "if isinstance(provider.coordinator, MetadataPrefetchHints):\n    provider.coordinator.set_metadata_prefetch_selector(hint)\n",
        ],
    )
    def test_census_rejects_unguarded_artifact_hints(
        self, tmp_path: Path, source: str
    ) -> None:
        path = tmp_path / "unguarded.py"
        path.write_text(source)
        with pytest.raises(AssertionError, match="without its runtime guard"):
            members_read_from(path)

    @pytest.mark.parametrize(
        "source",
        [
            "provider.coordinator.set_metadata_prefetch_deferral(hint)\n",
            "if isinstance(provider.coordinator, MetadataPrefetchDeferral):\n    pass\nelse:\n    provider.coordinator.set_metadata_prefetch_deferral(hint)\n",
            "if isinstance(provider.coordinator, MetadataPrefetchHints):\n    provider.coordinator.set_metadata_prefetch_deferral(hint)\n",
        ],
    )
    def test_census_rejects_unguarded_deferral_hints(
        self, tmp_path: Path, source: str
    ) -> None:
        path = tmp_path / "unguarded.py"
        path.write_text(source)
        with pytest.raises(AssertionError, match="without its runtime guard"):
            members_read_from(path)

    @pytest.mark.parametrize(
        "source",
        [
            "provider.coordinator.set_metadata_prefetch_admission(hint)\n",
            "if isinstance(provider.coordinator, MetadataPrefetchHints):\n    provider.coordinator.set_metadata_prefetch_admission(hint)\n",
        ],
    )
    def test_census_rejects_unguarded_admission_hints(
        self, tmp_path: Path, source: str
    ) -> None:
        path = tmp_path / "unguarded.py"
        path.write_text(source)
        with pytest.raises(AssertionError, match="without its runtime guard"):
            members_read_from(path)

    @pytest.mark.parametrize(
        "source",
        [
            "port = provider.coordinator\nport.request_listing('a')\n",
            "self._port = coordinator\nself._port.request_listing('a')\n",
            "ports = [coordinator]\nports[0].request_listing('a')\n",
            "run(provider.coordinator)\n",
        ],
        ids=["local-name", "attribute", "container", "argument"],
    )
    def test_the_census_refuses_a_handle_it_cannot_follow(
        self, tmp_path: Path, source: str
    ) -> None:
        path = tmp_path / "aliased.py"
        path.write_text(source, encoding="utf-8")
        with pytest.raises(AssertionError, match="hides the handle"):
            members_read_from(path)

    def test_the_census_allows_the_constructor_binding(self, tmp_path: Path) -> None:
        """Storing the handle under its own name keeps every later read visible."""
        path = tmp_path / "stored.py"
        path.write_text(
            "self.coordinator = coordinator\nself.coordinator.request_listing('a')\n",
            encoding="utf-8",
        )
        assert members_read_from(path) == {"request_listing"}

    def test_the_census_allows_a_keyword_pass_under_its_own_name(
        self, tmp_path: Path
    ) -> None:
        """Passing the handle as ``port=port`` keeps the callee's reads visible."""
        path = tmp_path / "passed.py"
        path.write_text(
            "build(request, port=port)\nport.request_direct_archive('a', 'b', 'c')\n",
            encoding="utf-8",
        )
        assert members_read_from(path, handle="port") == {"request_direct_archive"}

    def test_waitable_declares_only_a_bare_wait(self) -> None:
        assert declared_members(Waitable) == {"wait"}

        assert parameter_shape(Waitable.wait) == [
            (
                "self",
                inspect.Parameter.POSITIONAL_OR_KEYWORD.name,
                inspect.Parameter.empty,
            )
        ]

    def test_a_threading_event_is_waitable(self) -> None:
        assert isinstance(threading.Event(), Waitable)


class TestRequestSignatures:
    """Both implementations take the port's parameters, defaults included.

    A runtime protocol check verifies that the methods exist. Compare their
    defaults too, so callers can omit the same arguments on either implementation.
    """

    @pytest.mark.parametrize(
        "implementation", [FetchCoordinator, FakeFetchPort], ids=["coordinator", "fake"]
    )
    @pytest.mark.parametrize(
        "name",
        sorted(
            name for name in declared_members(FetchPort) if name.startswith("request_")
        ),
    )
    def test_matches_the_port(self, implementation: type, name: str) -> None:
        assert parameter_shape(getattr(implementation, name)) == parameter_shape(
            getattr(FetchPort, name)
        )


class TestCoordinatorSatisfiesThePort:
    def test_instance_check_passes(self, coordinator: FetchCoordinator) -> None:
        assert isinstance(coordinator, FetchPort)
        assert isinstance(coordinator, BoundedListingPrefetch)
        assert isinstance(coordinator, MetadataPrefetchHints)
        assert isinstance(coordinator, MetadataArtifactHints)
        assert isinstance(coordinator, MetadataPrefetchAdmission)
        assert isinstance(coordinator, ScopedMetadataPrefetchAdmission)
        assert isinstance(coordinator, WorkspaceMetadataHints)
        assert isinstance(coordinator, MetadataPrefetchDeferral)

    def test_optional_listing_prefetch_signature(self) -> None:
        assert parameter_shape(FetchCoordinator.prefetch_listing) == parameter_shape(
            BoundedListingPrefetch.prefetch_listing
        )

    def test_optional_hint_signature(self) -> None:
        assert parameter_shape(
            FetchCoordinator.set_metadata_prefetch_filters
        ) == parameter_shape(MetadataPrefetchHints.set_metadata_prefetch_filters)

    def test_optional_artifact_signature(self) -> None:
        assert parameter_shape(
            FetchCoordinator.set_metadata_prefetch_selector
        ) == parameter_shape(MetadataArtifactHints.set_metadata_prefetch_selector)

    def test_optional_deferral_signature(self) -> None:
        assert parameter_shape(
            FetchCoordinator.set_metadata_prefetch_deferral
        ) == parameter_shape(MetadataPrefetchDeferral.set_metadata_prefetch_deferral)

    def test_optional_admission_signature(self) -> None:
        assert parameter_shape(
            FetchCoordinator.set_metadata_prefetch_admission
        ) == parameter_shape(MetadataPrefetchAdmission.set_metadata_prefetch_admission)

    def test_workspace_metadata_signature(self) -> None:
        assert parameter_shape(
            FetchCoordinator.workspace_metadata_while_waiting
        ) == parameter_shape(WorkspaceMetadataHints.workspace_metadata_while_waiting)

    def test_scoped_admission_signature(self) -> None:
        assert parameter_shape(
            FetchCoordinator.set_scoped_metadata_prefetch_admission
        ) == parameter_shape(
            ScopedMetadataPrefetchAdmission.set_scoped_metadata_prefetch_admission
        )


class TestFakeSatisfiesThePort:
    def test_instance_check_passes(self) -> None:
        assert isinstance(make_coordinator(), FetchPort)

    def test_a_name_the_port_does_not_have_raises(self) -> None:
        """A mock answers a name nobody defined; a class does not."""
        port = make_coordinator()
        with pytest.raises(AttributeError):
            port.request_listings("pkg")  # type: ignore[attr-defined]

    def test_an_archive_request_needs_its_arguments(self) -> None:
        """A request that stores bytes must refuse a call that omits them."""
        port = make_coordinator()

        with pytest.raises(TypeError):
            port.request_sdist_archive("pkg")  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            port.request_direct_archive("pkg")  # type: ignore[call-arg]

    def test_a_request_hands_back_a_waitable(self) -> None:
        assert isinstance(make_coordinator().request_listing("pkg"), Waitable)

    def test_the_archive_requests_serve_what_they_were_given(self) -> None:
        """Both archive requests write bytes to the index and set the event."""
        port = make_coordinator(sdist_archive=b"archive-bytes")

        port.request_sdist_archive("pkg", "1.0", "https://ex.com/pkg-1.0.tar.gz")
        assert (
            port.index.get_sdist_archive(
                "pkg", sdist_artifact_key("1.0", "https://ex.com/pkg-1.0.tar.gz")
            )
            == b"archive-bytes"
        )

        digest = "a" * 64
        port.request_direct_archive("pkg", digest, "https://ex.com/pkg-1.0.tar.gz")
        assert port.index.get_sdist_archive("pkg", digest) == b"archive-bytes"


class TestFakeCallRecord:
    def test_calls_are_recorded_in_order(self) -> None:
        port = make_coordinator()
        port.request_listing("a")
        port.request_listing("b")

        assert port.calls_to("request_listing") == [("a", False), ("b", False)]

    def test_reset_forgets_them(self) -> None:
        port = make_coordinator()
        port.request_listing("a")
        port.reset()

        assert not port.calls_to("request_listing")

    def test_reset_keeps_the_overrides(self) -> None:
        """A test installs an override, then resets so it counts only later calls."""
        port = make_coordinator()
        served = threading.Event()
        port.override("request_listing", lambda _package, _speculative: served)
        port.reset()

        assert port.request_listing("a") is served

    def test_an_override_replaces_the_answer_and_is_still_recorded(self) -> None:
        port = make_coordinator()
        served = threading.Event()
        port.override("request_listing", lambda _package, _speculative: served)

        assert port.request_listing("a") is served
        assert port.calls_to("request_listing") == [("a", False)]

    def test_reading_a_name_that_is_not_a_request_raises(self) -> None:
        with pytest.raises(KeyError, match="not a fetch request"):
            make_coordinator().calls_to("request_listings")

    def test_overriding_a_name_that_is_not_a_request_raises(self) -> None:
        with pytest.raises(KeyError, match="not a fetch request"):
            make_coordinator().override("request_listings", threading.Event)
