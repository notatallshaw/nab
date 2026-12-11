import pytest

from nab_index.http.transport import AsyncHttpTransport
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_provider.index.config import IndexConfig


def test_deprecated_multi_index_import() -> None:
    with pytest.warns(DeprecationWarning, match=r"nab_provider\.index\.config"):
        from nab_index.multi_index import IndexConfig as OldIndexConfig

    assert OldIndexConfig is IndexConfig


def test_deprecated_urllib3_async_transport_import() -> None:
    with pytest.warns(DeprecationWarning, match=r"nab_index\.http\.urllib3"):
        from nab_index.urllib3_async_transport import (
            Urllib3AsyncTransport as OldUrllib3AsyncTransport,
        )

    assert OldUrllib3AsyncTransport is Urllib3AsyncTransport


def test_deprecated_transport_import() -> None:
    with pytest.warns(DeprecationWarning, match=r"nab_index\.http\.transport"):
        from nab_index.transport import AsyncHttpTransport as OldAsyncHttpTransport

    assert OldAsyncHttpTransport is AsyncHttpTransport
