# SPDX-FileCopyrightText: Copyright (c) 2023-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
import base64
import os
import ssl
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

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


def write_split_kubeconfig(tmp_path, cluster, user, context_in="first"):
    """Write a cluster and a user to two kubeconfig files in two directories."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    configs = {}
    for d in (first, second):
        d.mkdir()
        configs[d.name] = {"apiVersion": "v1", "kind": "Config"}
    configs["first"]["clusters"] = [{"name": "c", "cluster": cluster}]
    configs["second"]["users"] = [{"name": "u", "user": user}]
    configs[context_in]["contexts"] = [
        {"name": "ctx", "context": {"cluster": "c", "user": "u"}}
    ]
    configs[context_in]["current-context"] = "ctx"
    for d in (first, second):
        (d / "config").write_text(yaml.safe_dump(configs[d.name]))
    return first, second


@pytest.mark.parametrize("decoys", [True, False])
async def test_relative_paths_resolve_against_defining_file(
    tmp_path, monkeypatch, decoys
):
    first, second = write_split_kubeconfig(
        tmp_path,
        cluster={"server": "https://c.invalid", "certificate-authority": "ca.crt"},
        user={
            "client-certificate": os.path.join("certs", "client.crt"),
            "client-key": "client.key",
        },
    )
    cwd = tmp_path / "cwd"
    (cwd / "certs").mkdir(parents=True)
    if decoys:
        for name in ("ca.crt", os.path.join("certs", "client.crt"), "client.key"):
            (cwd / name).write_text("decoy")
    monkeypatch.chdir(cwd)

    auth = await KubeAuth(kubeconfig=f"{first / 'config'}:{second / 'config'}")

    assert str(auth.server_ca_file) == str(first / "ca.crt")
    assert str(auth.client_cert_file) == str(second / "certs" / "client.crt")
    assert str(auth.client_key_file) == str(second / "client.key")


async def test_relative_paths_use_first_definition(tmp_path):
    user = {"client-certificate": "client.crt", "client-key": "client.key"}
    first, second = write_split_kubeconfig(
        tmp_path,
        cluster={"server": "https://c.invalid"},
        user=user,
        context_in="second",
    )
    first_config = yaml.safe_load((first / "config").read_text())
    first_config["users"] = [{"name": "u", "user": user}]
    first_config["current-context"] = "ctx"
    (first / "config").write_text(yaml.safe_dump(first_config))

    auth = await KubeAuth(kubeconfig=f"{first / 'config'}:{second / 'config'}")

    assert str(auth.client_cert_file) == str(first / "client.crt")
    assert str(auth.client_key_file) == str(first / "client.key")


async def test_relative_paths_absolute_and_dict(tmp_path):
    ca = str(tmp_path / "ca.crt")
    auth = await KubeAuth(
        kubeconfig={
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [
                {
                    "name": "c",
                    "cluster": {
                        "server": "https://c.invalid",
                        "certificate-authority": ca,
                    },
                }
            ],
            "users": [{"name": "u", "user": {"client-key": "client.key"}}],
            "contexts": [{"name": "ctx", "context": {"cluster": "c", "user": "u"}}],
            "current-context": "ctx",
        }
    )
    assert auth.server_ca_file == ca
    assert auth.client_key_file == "client.key"


def write_token_command(path, token):
    path.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        f"print(json.dumps({{'status': {{'token': {token!r}}}}}))\n"
    )
    path.chmod(0o755)


@pytest.mark.skipif(os.name == "nt", reason="exec commands are shebang scripts")
async def test_exec_command_resolves_against_defining_file(tmp_path, monkeypatch):
    command = os.path.join(".", "token")
    first, second = write_split_kubeconfig(
        tmp_path,
        cluster={"server": "https://c.invalid"},
        user={
            "exec": {
                "apiVersion": "client.authentication.k8s.io/v1beta1",
                "command": command,
            }
        },
    )
    write_token_command(second / "token", "from-kubeconfig-dir")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    write_token_command(cwd / "token", "from-cwd")
    monkeypatch.chdir(cwd)

    auth = await KubeAuth(kubeconfig=f"{first / 'config'}:{second / 'config'}")

    assert auth.token == "from-kubeconfig-dir"


@pytest.mark.skipif(os.name == "nt", reason="exec commands are shebang scripts")
async def test_exec_bare_command_uses_path(tmp_path, monkeypatch):
    first, second = write_split_kubeconfig(
        tmp_path,
        cluster={"server": "https://c.invalid"},
        user={
            "exec": {
                "apiVersion": "client.authentication.k8s.io/v1beta1",
                "command": "kr8s-test-token",
            }
        },
    )
    write_token_command(second / "kr8s-test-token", "from-kubeconfig-dir")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_token_command(bin_dir / "kr8s-test-token", "from-path")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    auth = await KubeAuth(kubeconfig=f"{first / 'config'}:{second / 'config'}")

    assert auth.token == "from-path"


@pytest.mark.parametrize("absolute", [True, False])
async def test_token_file(k8s_cluster, k8s_token, tmp_path, monkeypatch, absolute):
    (tmp_path / "token").write_text(f"{k8s_token}\n")
    kubeconfig = yaml.safe_load(k8s_cluster.kubeconfig_path.read_text())
    kubeconfig["users"][0]["user"] = {
        "tokenFile": str(tmp_path / "token") if absolute else "token"
    }
    (tmp_path / "config").write_text(yaml.safe_dump(kubeconfig))
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    api = await kr8s.asyncio.api(kubeconfig=str(tmp_path / "config"))
    assert await api.whoami() == "system:serviceaccount:default:pytest"


async def test_token_file_precedence_and_rotation(tmp_path):
    first, second = write_split_kubeconfig(
        tmp_path,
        cluster={"server": "https://c.invalid"},
        user={"token": "inline", "tokenFile": "token"},
    )
    token_file = second / "token"
    token_file.write_text("from-file\n")

    auth = await KubeAuth(kubeconfig=f"{first / 'config'}:{second / 'config'}")
    assert auth.token == "from-file"

    token_file.write_text("rotated")
    await auth.reauthenticate()
    assert auth.token == "rotated"

    token_file.unlink()
    await auth.reauthenticate()
    assert auth.token == "inline"


@pytest.mark.parametrize(
    "user", [{"tokenFile": "token"}, {"token": "", "tokenFile": "token"}]
)
async def test_token_file_unreadable(tmp_path, user):
    first, second = write_split_kubeconfig(
        tmp_path, cluster={"server": "https://c.invalid"}, user=user
    )
    kubeconfig = f"{first / 'config'}:{second / 'config'}"
    with pytest.raises(FileNotFoundError):
        await KubeAuth(kubeconfig=kubeconfig)

    (second / "token").write_text("\n")
    with pytest.raises(ValueError, match="empty token"):
        await KubeAuth(kubeconfig=kubeconfig)


async def test_token_file_empty_is_ignored(tmp_path):
    first, second = write_split_kubeconfig(
        tmp_path, cluster={"server": "https://c.invalid"}, user={"tokenFile": ""}
    )
    auth = await KubeAuth(kubeconfig=f"{first / 'config'}:{second / 'config'}")
    assert auth.token is None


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
