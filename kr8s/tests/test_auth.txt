# SPDX-FileCopyrightText: Copyright (c) 2023-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
import base64
import json
import os
import ssl
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

import kr8s
from kr8s._async_utils import anext
from kr8s._auth import KubeAuth
from kr8s._config import KubeConfig
from kr8s._testutils import set_env, unset_env

HERE = Path(__file__).parent.resolve()


@pytest.fixture
async def kubeconfig_with_exec(k8s_cluster):
    # Open kubeconfig and extract the certificates
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    user = kubeconfig["users"][0]["user"]

    # Create exec command that produces the certificates
    with set_env(
        KUBE_CLIENT_CERTIFICATE_DATA=user["client-certificate-data"],
        KUBE_CLIENT_KEY_DATA=user["client-key-data"],
    ):
        kubeconfig["users"][0]["user"] = {
            "exec": {
                "apiVersion": "client.authentication.k8s.io/v1beta1",
                "command": sys.executable,
                "args": [str(HERE / "scripts" / "envexec.py")],
            }
        }
        with tempfile.NamedTemporaryFile() as f:
            f.write(yaml.safe_dump(kubeconfig).encode())
            f.flush()
            yield f.name


@pytest.fixture
async def kubeconfig_with_token(k8s_cluster, k8s_token):
    # Open kubeconfig and extract the certificates
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["users"][0]["user"] = {"token": k8s_token}
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        yield f.name


@pytest.fixture
async def kubeconfig_with_tls_skip_verify(k8s_cluster, k8s_token):
    # Open kubeconfig and extract the certificates
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["clusters"][0]["cluster"]["insecure-skip-tls-verify"] = True
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        yield f.name


@pytest.fixture
async def kubeconfig_with_decoded_certs(k8s_cluster):
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["clusters"][0]["cluster"]["certificate-authority-data"] = (
        base64.b64decode(
            kubeconfig["clusters"][0]["cluster"]["certificate-authority-data"]
        )
    ).decode()
    kubeconfig["users"][0]["user"]["client-certificate-data"] = (
        base64.b64decode(kubeconfig["users"][0]["user"]["client-certificate-data"])
    ).decode()
    kubeconfig["users"][0]["user"]["client-key-data"] = (
        base64.b64decode(kubeconfig["users"][0]["user"]["client-key-data"])
    ).decode()
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        yield f.name


@pytest.fixture
async def kubeconfig_with_line_breaks_in_certs(k8s_cluster):
    def insert_every(instring: str, substring: str, interval: int) -> str:
        """Insert a substring every interval characters in instring.

        Example:
            >>> insert_every("abcdefghi", ".", 3)
            "abc.def.ghi"
        """
        return substring.join(
            instring[i : i + interval] for i in range(0, len(instring), interval)
        )

    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["clusters"][0]["cluster"]["certificate-authority-data"] = insert_every(
        kubeconfig["clusters"][0]["cluster"]["certificate-authority-data"], "\n", 64
    )
    kubeconfig["users"][0]["user"]["client-certificate-data"] = insert_every(
        kubeconfig["users"][0]["user"]["client-certificate-data"], "\n", 64
    )
    kubeconfig["users"][0]["user"]["client-key-data"] = insert_every(
        kubeconfig["users"][0]["user"]["client-key-data"], "\n", 64
    )
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        yield f.name


@pytest.fixture
async def kubeconfig_with_second_context(k8s_cluster):
    # Open kubeconfig and extract the certificates
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["contexts"].append(
        {"context": kubeconfig["contexts"][0]["context"], "name": "foo-context"}
    )
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        yield f.name, kubeconfig["contexts"][1]["name"]


@pytest.fixture
async def kubeconfig_with_certs_on_disk(k8s_cluster):
    @contextmanager
    def f(absolute=True):
        # Open kubeconfig and dump certs to disk, then write new kubeconfig with paths to certs
        kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
        user = kubeconfig["users"][0]["user"]
        ca = kubeconfig["clusters"][0]["cluster"].pop("certificate-authority-data")
        with tempfile.TemporaryDirectory() as d:
            kubeconfig["users"][0]["user"] = {
                "client-certificate": f"{d}/client.crt" if absolute else "client.crt",
                "client-key": f"{d}/client.key" if absolute else "client.key",
            }
            kubeconfig["clusters"][0]["cluster"]["certificate-authority"] = (
                f"{d}/ca.crt" if absolute else "ca.crt"
            )
            with open(f"{d}/client.crt", "wb") as f:
                f.write(base64.b64decode(user["client-certificate-data"]))
            with open(f"{d}/client.key", "wb") as f:
                f.write(base64.b64decode(user["client-key-data"]))
            with open(f"{d}/ca.crt", "wb") as f:
                f.write(base64.b64decode(ca))
            with open(f"{d}/config", "wb") as f:
                f.write(yaml.safe_dump(kubeconfig).encode())
                f.flush()
            yield f"{d}/config"

    return f


async def test_kubeconfig(k8s_cluster):
    api = await kr8s.asyncio.api(kubeconfig=k8s_cluster.kubeconfig_path)
    assert await anext(api.get("pods", namespace=kr8s.ALL))
    assert await api.whoami() == "kubernetes-admin"


async def test_kubeconfig_multi_paths_same(k8s_cluster):
    kubeconfig_multi_str = (
        f"{k8s_cluster.kubeconfig_path}:{k8s_cluster.kubeconfig_path}"
    )
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_multi_str)
    assert await anext(api.get("pods", namespace=kr8s.ALL))
    assert await api.whoami() == "kubernetes-admin"


async def test_kubeconfig_multi_paths_diff(k8s_cluster, tmp_path):
    kubeconfig1 = k8s_cluster.kubeconfig_path
    kubeconfig2 = Path(tmp_path / "kubeconfig").write_bytes(kubeconfig1.read_bytes())
    kubeconfig_multi_str = f"{kubeconfig1}:{kubeconfig2}"
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_multi_str)
    assert await anext(api.get("pods", namespace=kr8s.ALL))
    assert await api.whoami() == "kubernetes-admin"


async def test_kubeconfig_dict(k8s_cluster):
    config = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    assert isinstance(config, dict)
    api = await kr8s.asyncio.api(kubeconfig=config)
    assert await anext(api.get("pods", namespace=kr8s.ALL))
    assert await api.whoami() == "kubernetes-admin"


def test_kubeconfig_dict_sync(k8s_cluster):
    config = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    assert isinstance(config, dict)
    api = kr8s.api(kubeconfig=config)
    assert api.get("pods", namespace=kr8s.ALL)
    assert api.whoami() == "kubernetes-admin"


async def test_kubeconfig_context(kubeconfig_with_second_context):
    kubeconfig_path, context_name = kubeconfig_with_second_context
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_path, context=context_name)
    assert api.auth.active_context == context_name
    assert await anext(api.get("pods", namespace=kr8s.ALL))


@pytest.fixture
async def kubeconfig_without_current_context(k8s_cluster):
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    context_name = kubeconfig["contexts"][0]["name"]
    kubeconfig.pop("current-context", None)
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        yield f.name, context_name


async def test_kubeconfig_context_no_current_context(
    kubeconfig_without_current_context,
):
    kubeconfig_path, context_name = kubeconfig_without_current_context
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_path, context=context_name)
    assert api.auth.active_context == context_name
    assert api.auth.namespace == "default"
    assert await anext(api.get("pods", namespace=kr8s.ALL))


async def test_explicit_context_namespace_without_current_context(
    kubeconfig_without_current_context,
):
    """The explicit context's namespace is used when current-context is unset."""
    kubeconfig_path, context_name = kubeconfig_without_current_context
    with open(kubeconfig_path) as f:
        kubeconfig = yaml.safe_load(f)
    kubeconfig["contexts"][0]["context"]["namespace"] = "kube-system"
    with open(kubeconfig_path, "w") as f:
        yaml.safe_dump(kubeconfig, f)

    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_path, context=context_name)
    assert api.auth.namespace == "kube-system"


async def test_explicit_context_overrides_current_context_namespace(k8s_cluster):
    """An explicit context wins over current-context, including its namespace."""
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    base = kubeconfig["contexts"][0]["context"]
    kubeconfig["contexts"].append(
        {"name": "other", "context": {**base, "namespace": "kube-system"}}
    )
    with tempfile.NamedTemporaryFile() as f:
        f.write(yaml.safe_dump(kubeconfig).encode())
        f.flush()
        api = await kr8s.asyncio.api(kubeconfig=f.name, context="other")
    assert api.auth.active_context == "other"
    assert api.auth.namespace == "kube-system"


async def test_no_current_context_and_no_explicit_context(
    kubeconfig_without_current_context,
):
    # Documents current behaviour: with no current-context and no explicit
    # context, kr8s raises a KeyError.
    # TODO: this should raise a clearer error (e.g. ValueError
    # "current-context is not set") to match kubectl, rather than a raw
    # KeyError. Tracked separately.
    kubeconfig_path, _ = kubeconfig_without_current_context
    with pytest.raises(KeyError):
        await kr8s.asyncio.api(kubeconfig=kubeconfig_path)


async def test_default_service_account(k8s_cluster):
    api = await kr8s.asyncio.api(kubeconfig=k8s_cluster.kubeconfig_path)
    assert (
        str(api.auth._serviceaccount) == "/var/run/secrets/kubernetes.io/serviceaccount"
    )


async def test_reauthenticate(k8s_cluster):
    api = await kr8s.asyncio.api(kubeconfig=k8s_cluster.kubeconfig_path)
    await api.reauthenticate()
    assert await anext(api.get("pods", namespace=kr8s.ALL))


def test_reauthenticate_sync(k8s_cluster):
    api = kr8s.api(kubeconfig=k8s_cluster.kubeconfig_path)
    api.reauthenticate()
    assert api.get("pods", namespace=kr8s.ALL)


async def test_bad_auth(serviceaccount):
    (Path(serviceaccount) / "token").write_text("abc123")
    with pytest.raises(kr8s.ServerError, match="Unauthorized"):
        api = await kr8s.asyncio.api(
            serviceaccount=serviceaccount, kubeconfig="/no/file/here"
        )
        await api.version()


async def test_url(kubectl_proxy):
    api = await kr8s.asyncio.api(url=kubectl_proxy)
    assert await anext(api.get("pods", namespace="kube-system"))
    assert api.auth.server == kubectl_proxy

    # Ensure reauthentication works
    api.auth.server = None
    await api.reauthenticate()
    assert await anext(api.get("pods", namespace="kube-system"))
    assert api.auth.server == kubectl_proxy


def test_no_config():
    with pytest.raises(ValueError):
        kr8s.api(kubeconfig="/no/file/here")


def test_kubeconfig_isdir_fail(tmp_path):
    with pytest.raises(IsADirectoryError):
        kr8s.api(kubeconfig=tmp_path)


async def test_service_account(serviceaccount, k8s_token):
    api = await kr8s.asyncio.api(
        serviceaccount=serviceaccount, kubeconfig="/no/file/here"
    )
    await api.version()

    serviceaccount = Path(serviceaccount)
    assert api.auth.server
    assert api.auth.token == (serviceaccount / "token").read_text()
    assert api.auth.token == k8s_token
    assert api.auth.server_ca_file
    assert str(serviceaccount) in str(api.auth.server_ca_file)
    assert "BEGIN CERTIFICATE" in Path(api.auth.server_ca_file).read_text()
    assert api.auth.namespace == (serviceaccount / "namespace").read_text()

    (serviceaccount / "token").write_text("foo")
    await api.reauthenticate()
    assert api.auth.token == "foo"

    (serviceaccount / "token").write_text(k8s_token)


async def test_service_account_dns_fallback_no_env_vars(serviceaccount, k8s_token):
    """When KUBERNETES_SERVICE_HOST and KUBERNETES_SERVICE_PORT are not set,
    _load_service_account should fall back to kubernetes.default.svc:443."""
    with unset_env("KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT"):
        auth = KubeAuth(serviceaccount=serviceaccount, kubeconfig="/no/file/here")
        await auth._load_service_account()

    assert auth.server == "https://kubernetes.default.svc:443"
    assert auth.token == k8s_token


async def test_service_account_dns_fallback_only_host_set(serviceaccount):
    """When only KUBERNETES_SERVICE_HOST is set, port should default to 443."""
    with unset_env("KUBERNETES_SERVICE_PORT"):
        auth = KubeAuth(serviceaccount=serviceaccount, kubeconfig="/no/file/here")
        await auth._load_service_account()

    assert auth.server.endswith(":443")


async def test_service_account_dns_fallback_only_port_set(serviceaccount):
    """When only KUBERNETES_SERVICE_PORT is set, host should default to kubernetes.default.svc."""
    with unset_env("KUBERNETES_SERVICE_HOST"):
        auth = KubeAuth(serviceaccount=serviceaccount, kubeconfig="/no/file/here")
        await auth._load_service_account()

    port = os.environ["KUBERNETES_SERVICE_PORT"]
    assert auth.server == f"https://kubernetes.default.svc:{port}"


async def test_service_account_with_kubeconfig_namespace(serviceaccount):
    kubeconfig = await KubeConfig(
        {
            "apiVersion": "v1",
            "clusters": None,
            "contexts": [
                {
                    "context": {"cluster": "", "namespace": "bar", "user": ""},
                    "name": "foo",
                }
            ],
            "current-context": "foo",
            "kind": "Config",
            "preferences": {},
            "users": None,
        }
    )
    kubeconfig_path = str(Path(serviceaccount) / "kubeconfig")
    await kubeconfig.save(path=kubeconfig_path)
    api = await kr8s.asyncio.api(
        serviceaccount=serviceaccount, kubeconfig=kubeconfig_path
    )

    assert api.auth.server
    assert api.namespace == "bar"


async def test_exec(kubeconfig_with_exec):
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_with_exec)
    assert await anext(api.get("pods", namespace=kr8s.ALL))
    assert api.auth.server
    assert api.auth.server_ca_file

    # Test reauthentication
    api.auth.server = None
    api.auth.server_ca_file = None
    await api.reauthenticate()
    assert api.auth.server
    assert api.auth.server_ca_file


async def test_token(kubeconfig_with_token):
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_with_token)
    assert await api.whoami() == "system:serviceaccount:default:pytest"
    assert await anext(api.get("pods", namespace=kr8s.ALL))


async def test_tls_skip_verify(kubeconfig_with_tls_skip_verify):
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_with_tls_skip_verify)
    assert await anext(api.get("pods", namespace=kr8s.ALL))
    ssl_context = await api.auth.ssl_context()
    assert isinstance(ssl_context, ssl.SSLContext)
    assert not ssl_context.check_hostname
    assert ssl_context.verify_mode == ssl.CERT_NONE


@pytest.mark.parametrize("absolute", [True, False])
async def test_certs_on_disk(kubeconfig_with_certs_on_disk, absolute):
    with kubeconfig_with_certs_on_disk(absolute=absolute) as kubeconfig:
        api = await kr8s.asyncio.api(kubeconfig=kubeconfig)
        assert await anext(api.get("pods", namespace=kr8s.ALL))


async def test_certs_not_encoded(kubeconfig_with_decoded_certs):
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_with_decoded_certs)
    assert await anext(api.get("pods", namespace=kr8s.ALL))


async def test_certs_with_encoded_line_breaks(kubeconfig_with_line_breaks_in_certs):
    api = await kr8s.asyncio.api(kubeconfig=kubeconfig_with_line_breaks_in_certs)
    assert await anext(api.get("pods", namespace=kr8s.ALL))


@pytest.mark.parametrize(
    "host,port,expected",
    [
        ("localhost", "8080", "https://localhost:8080"),
        ("9.9.9.9", "1234", "https://9.9.9.9:1234"),
        ("fd97:3495:4300::1", "443", "https://[fd97:3495:4300::1]:443"),
        ("kubernetes.default.svc", "8080", "https://kubernetes.default.svc:8080"),
    ],
)
def test_url_formatting(host, port, expected):
    assert KubeAuth._format_server_address(host, port) == expected


async def test_proxy_is_read(k8s_cluster, tmp_path):
    proxy_url = "https://localhost:8001"
    config = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    config["clusters"][0]["cluster"]["proxy-url"] = proxy_url
    Path(tmp_path / "kubeconfig").write_text(yaml.safe_dump(config))

    auth_no_proxy = await KubeAuth(kubeconfig=k8s_cluster.kubeconfig_path)
    assert auth_no_proxy.proxy is None

    auth_with_proxy = await KubeAuth(kubeconfig=str(tmp_path / "kubeconfig"))
    assert auth_with_proxy.proxy == proxy_url


async def test_namespace_with_url(k8s_cluster, ns):
    """Test that namespace is loaded from kubeconfig even when URL is provided."""
    # Load the kubeconfig and set a specific namespace
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["contexts"][0]["context"]["namespace"] = ns

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as f:
        yaml.dump(kubeconfig, f)
        f.flush()

        # Get the server URL from kubeconfig
        server_url = kubeconfig["clusters"][0]["cluster"]["server"]

        # Test 1: Without URL - should read namespace from kubeconfig
        auth_without_url = await KubeAuth(kubeconfig=f.name)
        assert auth_without_url.namespace == ns

        # Test 2: With URL - should STILL read namespace from kubeconfig
        auth_with_url = await KubeAuth(kubeconfig=f.name, url=server_url)
        assert auth_with_url.namespace == ns
        assert auth_with_url.server == server_url


async def test_namespace_with_url_no_namespace_in_kubeconfig(k8s_cluster):
    """Test that namespace defaults to 'default' when not set in kubeconfig."""
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    # Ensure no namespace is set in context
    if "namespace" in kubeconfig["contexts"][0]["context"]:
        del kubeconfig["contexts"][0]["context"]["namespace"]

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as f:
        yaml.dump(kubeconfig, f)
        f.flush()

        server_url = kubeconfig["clusters"][0]["cluster"]["server"]

        # Both with and without URL should default to 'default' namespace
        auth_without_url = await KubeAuth(kubeconfig=f.name)
        auth_with_url = await KubeAuth(kubeconfig=f.name, url=server_url)

        assert auth_without_url.namespace == "default"
        assert auth_with_url.namespace == "default"


def test_namespace_with_url_sync(k8s_cluster, ns):
    """Test namespace loading with URL using sync API."""
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["contexts"][0]["context"]["namespace"] = ns

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml") as f:
        yaml.dump(kubeconfig, f)
        f.flush()

        server_url = kubeconfig["clusters"][0]["cluster"]["server"]

        # Test with sync kr8s.api()
        api = kr8s.api(kubeconfig=f.name, url=server_url)
        assert api.namespace == ns
        assert api.auth.server == server_url


def _make_jwt(payload: object) -> str:
    """Build an unsigned test JWT with the given payload."""
    header = (
        base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').rstrip(b"=").decode()
    )
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"{header}.{body}.sig"


def _make_oidc_kubeconfig(
    id_token: Optional[str] = None,
    refresh_token: Optional[str] = None,
    client_id: Optional[str] = "test-client",
    issuer_url: Optional[str] = "https://issuer.example.com/",
    client_secret: Optional[str] = None,
    ca_file: Optional[str] = None,
    ca_data: Optional[str] = None,
) -> dict:
    config: dict[str, str] = {}
    if client_id is not None:
        config["client-id"] = client_id
    if issuer_url is not None:
        config["idp-issuer-url"] = issuer_url
    if id_token is not None:
        config["id-token"] = id_token
    if refresh_token is not None:
        config["refresh-token"] = refresh_token
    if client_secret is not None:
        config["client-secret"] = client_secret
    if ca_file is not None:
        config["idp-certificate-authority"] = ca_file
    if ca_data is not None:
        config["idp-certificate-authority-data"] = ca_data
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": "oidc-ctx",
        "clusters": [
            {"name": "oidc-cluster", "cluster": {"server": "https://k8s.example.com"}}
        ],
        "contexts": [
            {
                "name": "oidc-ctx",
                "context": {"cluster": "oidc-cluster", "user": "oidc-user"},
            }
        ],
        "users": [
            {
                "name": "oidc-user",
                "user": {"auth-provider": {"name": "oidc", "config": config}},
            }
        ],
    }


def _mock_httpx_client(
    token_payload: dict,
    discovery_payload: Optional[dict] = None,
):
    discovery_resp = MagicMock()
    discovery_resp.json.return_value = (
        {
            "issuer": "https://issuer.example.com",
            "token_endpoint": "https://issuer.example.com/oauth/token",
        }
        if discovery_payload is None
        else discovery_payload
    )
    discovery_resp.raise_for_status = MagicMock()

    token_resp = MagicMock()
    token_resp.json.return_value = token_payload
    token_resp.raise_for_status = MagicMock()

    client = AsyncMock()
    client.get = AsyncMock(return_value=discovery_resp)
    client.post = AsyncMock(return_value=token_resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


async def test_oidc_valid_token_no_refresh():
    valid_token = _make_jwt({"exp": time.time() + 3600})
    kc = _make_oidc_kubeconfig(id_token=valid_token, refresh_token="refresh-1")

    with patch("kr8s._auth.httpx.AsyncClient") as mock_client_cls:
        auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == valid_token
    mock_client_cls.assert_not_called()


async def test_oidc_expired_token_without_refresh_token():
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc = _make_oidc_kubeconfig(id_token=expired_token, refresh_token=None)

    with patch("kr8s._auth.httpx.AsyncClient") as mock_client_cls:
        auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == expired_token
    mock_client_cls.assert_not_called()


async def test_oidc_missing_issuer_or_client_id_no_refresh():
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc_no_issuer = _make_oidc_kubeconfig(
        id_token=expired_token, refresh_token="refresh-1", issuer_url=None
    )
    kc_no_client = _make_oidc_kubeconfig(
        id_token=expired_token, refresh_token="refresh-1", client_id=None
    )

    with patch("kr8s._auth.httpx.AsyncClient") as mock_client_cls:
        auth1 = await KubeAuth(kubeconfig=kc_no_issuer)
        auth2 = await KubeAuth(kubeconfig=kc_no_client)

    assert auth1.token == expired_token
    assert auth2.token == expired_token
    mock_client_cls.assert_not_called()


async def test_oidc_refresh_expired_token_persists_to_file(tmp_path):
    expired_token = _make_jwt({"exp": time.time() - 60})
    new_token = _make_jwt({"exp": time.time() + 3600})
    kc_path = tmp_path / "kubeconfig"
    kc_path.write_text(
        yaml.safe_dump(
            _make_oidc_kubeconfig(id_token=expired_token, refresh_token="old-refresh")
        )
    )
    mock_client = _mock_httpx_client(
        {"id_token": new_token, "refresh_token": "new-refresh"}
    )

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        auth = await KubeAuth(kubeconfig=str(kc_path))

    assert auth.token == new_token
    mock_client.get.assert_awaited_once_with(
        "https://issuer.example.com/.well-known/openid-configuration"
    )
    mock_client.post.assert_awaited_once_with(
        "https://issuer.example.com/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": "old-refresh",
            "client_id": "test-client",
        },
    )
    saved = yaml.safe_load(kc_path.read_text())
    saved_cfg = saved["users"][0]["user"]["auth-provider"]["config"]
    assert saved_cfg["id-token"] == new_token
    assert saved_cfg["refresh-token"] == "new-refresh"


async def test_oidc_refresh_persists_to_winning_multi_kubeconfig_and_duplicate_user(
    tmp_path,
):
    expired_token = _make_jwt({"exp": time.time() - 60})
    new_token = _make_jwt({"exp": time.time() + 3600})

    kc1_path = tmp_path / "kc1.yaml"
    kc2_path = tmp_path / "kc2.yaml"
    kc1 = _make_oidc_kubeconfig(id_token=expired_token, refresh_token="r-first")
    kc2 = {
        "apiVersion": "v1",
        "kind": "Config",
        "users": [
            {
                "name": "oidc-user",
                "user": {
                    "auth-provider": {
                        "name": "oidc",
                        "config": {
                            "client-id": "test-client",
                            "idp-issuer-url": "https://issuer.example.com/",
                            "id-token": expired_token,
                            "refresh-token": "r-dup-first",
                        },
                    }
                },
            },
            {
                "name": "oidc-user",
                "user": {
                    "auth-provider": {
                        "name": "oidc",
                        "config": {
                            "client-id": "test-client",
                            "idp-issuer-url": "https://issuer.example.com/",
                            "id-token": expired_token,
                            "refresh-token": "r-dup-last",
                        },
                    }
                },
            },
        ],
    }
    kc1_path.write_text(yaml.safe_dump(kc1))
    kc2_path.write_text(yaml.safe_dump(kc2))
    mock_client = _mock_httpx_client({"id_token": new_token})

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        auth = await KubeAuth(kubeconfig=f"{kc1_path}:{kc2_path}")

    assert auth.token == new_token
    saved1 = yaml.safe_load(kc1_path.read_text())
    saved2 = yaml.safe_load(kc2_path.read_text())
    assert (
        saved1["users"][0]["user"]["auth-provider"]["config"]["id-token"]
        == expired_token
    )
    assert (
        saved2["users"][0]["user"]["auth-provider"]["config"]["id-token"]
        == expired_token
    )
    assert (
        saved2["users"][1]["user"]["auth-provider"]["config"]["id-token"] == new_token
    )


async def test_oidc_refresh_within_expiry_delta():
    expiring_soon = _make_jwt({"exp": time.time() + 5})
    new_token = _make_jwt({"exp": time.time() + 3600})
    kc = _make_oidc_kubeconfig(id_token=expiring_soon, refresh_token="old-refresh")
    mock_client = _mock_httpx_client({"id_token": new_token})

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == new_token
    mock_client.post.assert_awaited_once()
    assert (
        kc["users"][0]["user"]["auth-provider"]["config"]["refresh-token"]
        == "old-refresh"
    )


async def test_oidc_refresh_missing_id_token():
    new_token = _make_jwt({"exp": time.time() + 3600})
    kc = _make_oidc_kubeconfig(id_token=None, refresh_token="old-refresh")
    mock_client = _mock_httpx_client({"id_token": new_token})

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == new_token
    mock_client.post.assert_awaited_once()


async def test_oidc_refresh_with_client_secret_and_ca_data():
    expired_token = _make_jwt({"exp": time.time() - 60})
    new_token = _make_jwt({"exp": time.time() + 3600})
    ca_pem = b"-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n"
    ca_b64 = base64.b64encode(ca_pem).decode()
    kc = _make_oidc_kubeconfig(
        id_token=expired_token,
        refresh_token="old-refresh",
        client_secret="top-secret",
        ca_data=ca_b64,
    )
    mock_client = _mock_httpx_client({"id_token": new_token})
    created_ca_files: list[str] = []
    created_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    def fake_ssl_context(*, cafile=None):
        if cafile is not None:
            created_ca_files.append(cafile)
            assert Path(cafile).read_bytes() == ca_pem
        return created_ctx

    with patch(
        "kr8s._auth.httpx.AsyncClient", return_value=mock_client
    ) as mock_client_cls:
        with patch(
            "kr8s._auth.ssl.create_default_context", side_effect=fake_ssl_context
        ):
            auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == new_token
    assert len(created_ca_files) == 1
    assert not Path(created_ca_files[0]).exists()
    mock_client_cls.assert_called_once_with(verify=created_ctx)
    mock_client.post.assert_awaited_once_with(
        "https://issuer.example.com/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": "old-refresh",
            "client_id": "test-client",
            "client_secret": "top-secret",
        },
    )


async def test_oidc_refresh_with_relative_ca_file(tmp_path):
    expired_token = _make_jwt({"exp": time.time() - 60})
    new_token = _make_jwt({"exp": time.time() + 3600})
    ca_path = tmp_path / "idp-ca.pem"
    ca_path.write_text("-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n")
    kc_path = tmp_path / "kubeconfig"
    kc_path.write_text(
        yaml.safe_dump(
            _make_oidc_kubeconfig(
                id_token=expired_token,
                refresh_token="old-refresh",
                ca_file="idp-ca.pem",
            )
        )
    )
    mock_client = _mock_httpx_client({"id_token": new_token})
    created_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    with patch(
        "kr8s._auth.httpx.AsyncClient", return_value=mock_client
    ) as mock_client_cls:
        with patch(
            "kr8s._auth.ssl.create_default_context", return_value=created_ctx
        ) as mock_ssl:
            auth = await KubeAuth(kubeconfig=str(kc_path))

    assert auth.token == new_token
    mock_ssl.assert_called_once_with(cafile=str(ca_path))
    mock_client_cls.assert_called_once_with(verify=created_ctx)


async def test_oidc_refresh_missing_relative_ca_in_dict_kubeconfig():
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc = _make_oidc_kubeconfig(
        id_token=expired_token,
        refresh_token="old-refresh",
        ca_file="missing-idp-ca.pem",
    )

    with pytest.raises(FileNotFoundError, match="missing-idp-ca.pem"):
        await KubeAuth(kubeconfig=kc)


async def test_oidc_refresh_missing_token_endpoint_raises():
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc = _make_oidc_kubeconfig(id_token=expired_token, refresh_token="old-refresh")
    mock_client = _mock_httpx_client(
        {"id_token": "unused"},
        discovery_payload={"issuer": "https://issuer.example.com"},
    )

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="token_endpoint"):
            await KubeAuth(kubeconfig=kc)


async def test_oidc_token_without_exp_no_refresh():
    no_exp_token = _make_jwt({"sub": "alice"})
    kc = _make_oidc_kubeconfig(id_token=no_exp_token, refresh_token="refresh-1")

    with patch("kr8s._auth.httpx.AsyncClient") as mock_client_cls:
        auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == no_exp_token
    mock_client_cls.assert_not_called()


@pytest.mark.parametrize(
    "bad_token",
    [
        "not-a-jwt",
        "a.!!!.c",
        _make_jwt(["not", "a", "dict"]),
        _make_jwt({"exp": True}),
        _make_jwt({"exp": "soon"}),
        _make_jwt({"exp": float("nan")}),
        _make_jwt({"exp": 10**400}),
    ],
)
async def test_oidc_malformed_or_invalid_exp_refreshes(bad_token):
    new_token = _make_jwt({"exp": time.time() + 3600})
    kc = _make_oidc_kubeconfig(id_token=bad_token, refresh_token="old-refresh")
    mock_client = _mock_httpx_client({"id_token": new_token})

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        auth = await KubeAuth(kubeconfig=kc)

    assert auth.token == new_token
    mock_client.post.assert_awaited_once()


@pytest.mark.parametrize(
    "token_payload",
    [
        {"access_token": "only-access"},
        {"id_token": 123},
        ["not-a-dict"],
    ],
)
async def test_oidc_refresh_invalid_token_response_raises(token_payload):
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc = _make_oidc_kubeconfig(id_token=expired_token, refresh_token="old-refresh")
    mock_client = _mock_httpx_client(token_payload)

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="id_token"):
            await KubeAuth(kubeconfig=kc)


async def test_oidc_refresh_ignores_null_users_in_later_kubeconfig(tmp_path):
    expired_token = _make_jwt({"exp": time.time() - 60})
    new_token = _make_jwt({"exp": time.time() + 3600})
    kc1_path = tmp_path / "kc1.yaml"
    kc2_path = tmp_path / "kc2.yaml"
    kc1_path.write_text(
        yaml.safe_dump(
            _make_oidc_kubeconfig(id_token=expired_token, refresh_token="old-refresh")
        )
    )
    kc2_path.write_text(
        yaml.safe_dump({"apiVersion": "v1", "kind": "Config", "users": None})
    )
    mock_client = _mock_httpx_client({"id_token": new_token})

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        auth = await KubeAuth(kubeconfig=f"{kc1_path}:{kc2_path}")

    assert auth.token == new_token
    saved1 = yaml.safe_load(kc1_path.read_text())
    assert (
        saved1["users"][0]["user"]["auth-provider"]["config"]["id-token"] == new_token
    )


async def test_oidc_refresh_rejects_non_https_issuer_and_token_endpoint():
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc_http_issuer = _make_oidc_kubeconfig(
        id_token=expired_token,
        refresh_token="old-refresh",
        issuer_url="http://issuer.example.com",
    )
    with pytest.raises(ValueError, match="HTTPS"):
        await KubeAuth(kubeconfig=kc_http_issuer)

    kc_http_token_ep = _make_oidc_kubeconfig(
        id_token=expired_token, refresh_token="old-refresh"
    )
    mock_client = _mock_httpx_client(
        {"id_token": "unused"},
        discovery_payload={
            "issuer": "https://issuer.example.com",
            "token_endpoint": "http://issuer.example.com/oauth/token",
        },
    )
    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="HTTPS"):
            await KubeAuth(kubeconfig=kc_http_token_ep)


async def test_oidc_refresh_rejects_mismatched_discovery_issuer():
    expired_token = _make_jwt({"exp": time.time() - 60})
    kc = _make_oidc_kubeconfig(id_token=expired_token, refresh_token="old-refresh")
    mock_client = _mock_httpx_client(
        {"id_token": "unused"},
        discovery_payload={
            "issuer": "https://evil.example.com",
            "token_endpoint": "https://evil.example.com/oauth/token",
        },
    )
    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="issuer"):
            await KubeAuth(kubeconfig=kc)


async def test_oidc_missing_id_token_without_refresh_token_raises():
    kc = _make_oidc_kubeconfig(id_token=None, refresh_token=None)
    with pytest.raises(ValueError, match="id-token"):
        await KubeAuth(kubeconfig=kc)


async def test_oidc_refresh_tolerates_readonly_kubeconfig(tmp_path):
    expired_token = _make_jwt({"exp": time.time() - 60})
    new_token = _make_jwt({"exp": time.time() + 3600})
    kc_path = tmp_path / "kubeconfig"
    kc_path.write_text(
        yaml.safe_dump(
            _make_oidc_kubeconfig(id_token=expired_token, refresh_token="old-refresh")
        )
    )
    mock_client = _mock_httpx_client(
        {"id_token": new_token, "refresh_token": "rotated-refresh"}
    )

    with patch("kr8s._auth.httpx.AsyncClient", return_value=mock_client) as mock_cls:
        with patch(
            "kr8s._config.KubeConfig.save", side_effect=PermissionError("read-only")
        ):
            auth = await KubeAuth(kubeconfig=str(kc_path))
            await auth.reauthenticate()

    assert auth.token == new_token
    assert mock_cls.call_count == 1
