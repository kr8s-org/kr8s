# SPDX-FileCopyrightText: Copyright (c) 2023-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
import importlib
import json
import queue
import sys
import threading
import uuid
import warnings
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, patch

import anyio
import httpx
import pytest
from packaging.version import parse as parse_version

import kr8s
import kr8s.asyncio
from kr8s._async_utils import anext
from kr8s._constants import (
    KUBERNETES_MAXIMUM_SUPPORTED_VERSION,
    KUBERNETES_MINIMUM_SUPPORTED_VERSION,
)
from kr8s._exceptions import APITimeoutError, ExecError
from kr8s.asyncio.objects import Pod, Service, Table
from kr8s.objects import Pod as SyncPod
from kr8s.objects import Service as SyncService

if sys.version_info < (3, 11):
    from exceptiongroup import BaseExceptionGroup


@pytest.mark.parametrize("httpx_ws_version, unwrap", [("0.8", False), ("0.9", True)])
def test_httpx_ws_exceptions(httpx_ws_version, unwrap):
    api_module = importlib.import_module("kr8s._api")
    error = ExecError("command failed")
    exception_group = BaseExceptionGroup("websocket errors", [error])
    expected = error if unwrap else exception_group

    with patch.object(api_module, "_HTTPX_WS_VERSION", parse_version(httpx_ws_version)):
        with pytest.raises(type(expected)) as exc_info:
            with api_module._httpx_ws_exception_fixer():
                raise exception_group

    assert exc_info.value is expected


@pytest.fixture
async def example_crd(example_crd_spec):
    async with create_delete_crd(example_crd_spec) as example:
        yield example


@asynccontextmanager
async def create_delete_crd(spec):
    example = await kr8s.asyncio.objects.CustomResourceDefinition(spec)

    # Clean up any existing CRD if it exists from a previous failed test run
    if await example.exists():
        await example.delete()
    while await example.exists():
        await anyio.sleep(0.1)

    # Create the CRD
    if not await example.exists():
        await example.create()
    while not await example.exists():
        await anyio.sleep(0.1)
    # Discovery lists the new resource only once the CRD is Established.
    while not any(
        c["type"] == "Established" and c["status"] == "True"
        for c in (example.raw.get("status") or {}).get("conditions") or []
    ):
        await anyio.sleep(0.1)
        await example.refresh()

    # Check that the CRD gets returned
    assert example in [
        crd async for crd in kr8s.asyncio.get("customresourcedefinitions")
    ]
    yield example

    # Clean up the CRD
    await example.delete()
    while await example.exists():
        await anyio.sleep(0.1)


async def test_factory_bypass() -> None:
    with pytest.raises(ValueError, match="kr8s.api()"):
        _ = kr8s.Api()
    _ = kr8s.api()


async def test_api_factory(serviceaccount) -> None:
    k1 = await kr8s.asyncio.api()
    k2 = await kr8s.asyncio.api()
    assert k1 is k2

    k3 = await kr8s.asyncio.api(serviceaccount=serviceaccount)
    k4 = await kr8s.asyncio.api(serviceaccount=serviceaccount)
    assert k1 is not k3
    assert k3 is k4

    p = await Pod({"metadata": {"name": "foo"}})
    assert p.api is k1
    assert p.api is not k3


def test_api_factory_threaded():
    assert len(kr8s.Api._instances) == 0

    q = queue.Queue()

    def run_in_thread(q):
        async def create_api(q):
            k = await kr8s.asyncio.api()
            q.put(k)

        anyio.run(create_api, q)

    t1 = threading.Thread(
        target=run_in_thread,
        args=(q,),
    )
    t2 = threading.Thread(
        target=run_in_thread,
        args=(q,),
    )
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    k1 = q.get()
    k2 = q.get()

    assert k1 is not k2
    assert type(k1) is type(k2)


def test_api_factory_multi_event_loop() -> None:
    assert len(kr8s.Api._instances) == 0

    async def create_api():
        return await kr8s.asyncio.api()

    k1 = anyio.run(create_api)
    k2 = anyio.run(create_api)
    assert k1 is not k2


async def test_api_factory_with_kubeconfig(k8s_cluster, serviceaccount) -> None:
    k1 = await kr8s.asyncio.api(kubeconfig=k8s_cluster.kubeconfig_path)
    k2 = await kr8s.asyncio.api(serviceaccount=serviceaccount)
    k3 = await kr8s.asyncio.api()
    assert k1 is not k2
    assert k3 is k1
    assert k3 is not k2

    p = await Pod({"metadata": {"name": "foo"}})
    assert p.api is k1

    p2 = await Pod({"metadata": {"name": "bar"}}, api=k2)
    assert p2.api is k2

    p3 = await Pod({"metadata": {"name": "baz"}}, api=k3)
    assert p3.api is k3
    assert p3.api is not k2


def test_version_sync():
    api = kr8s.api()
    version = api.version()
    assert "major" in version


async def test_version_sync_in_async():
    api = kr8s.api()
    version = api.version()
    assert "major" in version


async def test_version() -> None:
    api = await kr8s.asyncio.api()
    version = await api.version()
    assert "major" in version


def test_helper_version() -> None:
    version = kr8s.version()
    assert "major" in version


@pytest.mark.parametrize("path", ["/readyz", "/livez", "/healthz"])
async def test_call_api_health_endpoint(path) -> None:
    # The API server answers 404 for these paths with a trailing slash.
    api = await kr8s.asyncio.api()
    async with api.call_api("GET", version="", base=path) as response:
        assert response.text == "ok"


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"version": "", "base": "/readyz"}, "/readyz"),
        ({"version": "v1"}, "/api/v1"),
        ({"version": "v1", "url": "pods"}, "/api/v1/pods"),
        (
            {"version": "apps/v1", "namespace": "ns", "url": "deployments"},
            "/apis/apps/v1/namespaces/ns/deployments",
        ),
    ],
)
async def test_construct_url(kwargs, expected) -> None:
    api = await kr8s.asyncio.api()
    assert api._construct_url(**kwargs) == expected


async def test_concurrent_api_creation() -> None:
    async def get_api():
        api = await kr8s.asyncio.api()
        await api.version()

    async with anyio.create_task_group() as tg:
        for _ in range(10):
            tg.start_soon(get_api)


async def test_both_api_creation_methods_together():
    async_api = await kr8s.asyncio.api()
    api = kr8s.api()

    assert await kr8s.asyncio.api() is async_api
    assert kr8s.api() is api
    assert async_api is not api

    assert await async_api.version() == api.version()
    assert await async_api.whoami() == api.whoami()

    assert (await anext(async_api.get("ns")))._asyncio is True
    assert next(api.get("ns"))._asyncio is False


async def test_bad_api_version() -> None:
    api = await kr8s.asyncio.api()
    with pytest.raises(ValueError):
        async with api.call_api("GET", version="foo"):
            pass  # pragma: no cover


@pytest.mark.parametrize("namespace", [kr8s.ALL, "kube-system"])
async def test_get_pods(namespace) -> None:
    pods = [po async for po in kr8s.asyncio.get("pods", namespace=namespace)]
    assert isinstance(pods, list)
    assert len(pods) > 0
    assert isinstance(pods[0], Pod)


async def test_get_custom_resouces(example_crd) -> None:
    async for shirt in kr8s.asyncio.get(example_crd.name):
        assert shirt


async def test_get_pods_as_table() -> None:
    api = await kr8s.asyncio.api()
    async for pods in api.get("pods", namespace="kube-system", as_object=Table):
        assert isinstance(pods, Table)
        assert len(pods.rows) > 0
        assert not await pods.exists()  # Cannot exist in the Kubernetes API


async def test_watch_pods(example_pod_spec, ns) -> None:
    pod = await Pod(example_pod_spec)
    await pod.create()
    while not await pod.ready():
        await anyio.sleep(0.1)
    async for event, obj in kr8s.asyncio.watch("pods", namespace=ns):
        assert event in ["ADDED", "MODIFIED", "DELETED"]
        assert isinstance(obj, Pod)
        if obj.name == pod.name:
            if event == "ADDED":
                await obj.patch({"metadata": {"labels": {"test": "test"}}})
            elif event == "MODIFIED" and "test" in obj.labels and await obj.exists():
                await obj.delete()
                while await obj.exists():
                    await anyio.sleep(0.1)
            elif event == "DELETED":
                break


async def test_get_deployments() -> None:
    api = await kr8s.asyncio.api()
    deployments = [dply async for dply in api.get("deployments")]
    assert isinstance(deployments, list)


async def test_get_class() -> None:
    api = await kr8s.asyncio.api()
    pods = [pod async for pod in api.get(Pod, namespace=kr8s.ALL)]
    assert isinstance(pods, list)
    assert len(pods) > 0
    assert isinstance(pods[0], Pod)


async def test_api_versions() -> None:
    api = await kr8s.asyncio.api()
    versions = [version async for version in api.api_versions()]
    assert "apps/v1" in versions


def test_api_versions_sync():
    api = kr8s.api()
    versions = [*api.api_versions()]
    assert "apps/v1" in versions


async def test_api_resources() -> None:
    resources = await kr8s.asyncio.api_resources()

    names = [r["name"] for r in resources]
    assert "nodes" in names
    assert "pods" in names
    assert "services" in names
    assert "namespaces" in names

    [pods] = [r for r in resources if r["name"] == "pods"]
    assert pods["namespaced"]
    assert pods["kind"] == "Pod"
    assert pods["version"] == "v1"
    assert "get" in pods["verbs"]

    [deployment] = [d for d in resources if d["name"] == "deployments"]
    assert deployment["namespaced"]
    assert deployment["kind"] == "Deployment"
    assert deployment["version"] == "apps/v1"
    assert "get" in deployment["verbs"]
    assert "deploy" in deployment["shortNames"]


async def test_ns(ns) -> None:
    api = await kr8s.asyncio.api(namespace=ns)
    assert ns == api.namespace

    api.namespace = "foo"
    assert api.namespace == "foo"


async def test_async_get_returns_async_objects() -> None:
    pods = [po async for po in kr8s.asyncio.get("pods", namespace=kr8s.ALL)]
    assert pods[0]._asyncio is True


def test_sync_get_returns_sync_objects() -> None:
    pods = list(kr8s.get("pods", namespace=kr8s.ALL))
    assert pods[0]._asyncio is False
    pods[0].refresh()


def test_sync_api_returns_sync_objects():
    api = kr8s.api()
    pods = api.get("pods", namespace=kr8s.ALL)
    pod = next(pods)
    assert pod._asyncio is False
    pod.refresh()


async def test_api_names(example_pod_spec: dict, ns: str) -> None:
    pod = await Pod(example_pod_spec)
    await pod.create()
    assert pod in [pod async for pod in kr8s.asyncio.get("pods", namespace=ns)]
    assert pod in [pod async for pod in kr8s.asyncio.get("pods/v1", namespace=ns)]
    assert pod in [pod async for pod in kr8s.asyncio.get("Pod", namespace=ns)]
    assert pod in [pod async for pod in kr8s.asyncio.get("pod", namespace=ns)]
    assert pod in [pod async for pod in kr8s.asyncio.get("po", namespace=ns)]
    await pod.delete()

    [role async for role in kr8s.asyncio.get("roles", namespace=ns)]
    [
        role
        async for role in kr8s.asyncio.get(
            "roles.rbac.authorization.k8s.io", namespace=ns
        )
    ]
    [
        role
        async for role in kr8s.asyncio.get(
            "roles.v1.rbac.authorization.k8s.io", namespace=ns
        )
    ]
    [
        role
        async for role in kr8s.asyncio.get(
            "roles.rbac.authorization.k8s.io/v1", namespace=ns
        )
    ]


async def test_whoami() -> None:
    api = await kr8s.asyncio.api()
    assert await kr8s.asyncio.whoami() == await api.whoami()


async def test_whoami_sync() -> None:
    api = kr8s.api()
    assert kr8s.whoami() == api.whoami()


async def test_api_resources_cache(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    api = await kr8s.asyncio.api()
    await api.api_resources()
    assert caplog.text.count('/apis "HTTP/1.1 200 OK"') == 1
    await api.api_resources()
    assert caplog.text.count('/apis "HTTP/1.1 200 OK"') == 1


@contextmanager
def discovery_requests():
    send = httpx.AsyncClient.send
    paths = []

    async def counting_send(self, request, **kwargs):
        if request.url.path in ("/api", "/apis"):
            paths.append(request.url.path)
        return await send(self, request, **kwargs)

    with patch.object(httpx.AsyncClient, "send", counting_send):
        yield paths


async def test_api_resources_concurrent_lookups() -> None:
    api = await kr8s.asyncio.api()
    with discovery_requests() as paths:
        async with anyio.create_task_group() as tg:
            for _ in range(5):
                tg.start_soon(api.lookup_kind, "pods")
    assert paths == ["/api", "/apis"]


async def test_api_resources_cache_per_server() -> None:
    api = await kr8s.asyncio.api()
    other = await kr8s.asyncio.api(namespace="kube-system")
    assert api is not other
    with discovery_requests() as paths:
        for _ in range(2):
            await api.api_resources()
            await other.api_resources()
    assert paths == ["/api", "/apis"]

    # The cache key is the server, so this stands for a second cluster.
    other.auth.server += "/"
    with discovery_requests() as paths:
        for _ in range(2):
            await api.api_resources()
            await other.api_resources()
    assert paths == ["/api", "/apis"]


async def test_api_resources_cache_without_server() -> None:
    api = await kr8s.asyncio.api()
    server = api.auth.server
    fetch = api.async_api_resources_uncached

    async def fetch_during_reauthenticate():
        # reauthenticate() empties the server while it reloads the credentials.
        api.auth.server = ""
        return await fetch()

    with patch.object(api, "async_api_resources_uncached", fetch_during_reauthenticate):
        await api.api_resources()
    assert list(api._api_resources_cache) == [server]
    api._api_resources_cache.clear()

    with discovery_requests() as paths:
        for _ in range(2):
            assert await api.api_resources()
    assert paths == ["/api", "/apis"] * 2
    assert not api._api_resources_cache


async def test_api_resources_cache_between_helper_calls() -> None:
    with discovery_requests() as paths:
        for _ in range(3):
            assert [node async for node in kr8s.asyncio.get("nodes")]
            assert list(kr8s.get("nodes"))
    assert paths == ["/api", "/apis"]


async def test_lookup_kind_miss_fetches_once() -> None:
    api = await kr8s.asyncio.api()
    with discovery_requests() as paths:
        for _ in range(2):
            with pytest.raises(ValueError, match="not found"):
                await api.lookup_kind("nonexistentkind")
    # The first lookup fills the cache and uses that fresh list. The second one fetches again.
    assert paths == ["/api", "/apis"] * 2


async def test_lookup_kind_concurrent_misses() -> None:
    api = await kr8s.asyncio.api()
    await api.api_resources()

    async def lookup_missing():
        with pytest.raises(ValueError, match="not found"):
            await api.lookup_kind("nonexistentkind")

    with discovery_requests() as paths:
        async with anyio.create_task_group() as tg:
            for _ in range(5):
                tg.start_soon(lookup_missing)
    assert paths == ["/api", "/apis"]


async def test_lookup_kind_retry_uses_fetch_started_during_lookup() -> None:
    api = await kr8s.asyncio.api()
    await api.api_resources()
    api_resources = api.async_api_resources

    async def stale_copy_after_fetch():
        # Another caller fetches after this lookup began.
        await api._async_api_resources_since(api._next_api_resources_generation())
        return list(await api_resources())

    with patch.object(api, "async_api_resources", stale_copy_after_fetch):
        with discovery_requests() as paths:
            with pytest.raises(ValueError, match="not found"):
                await api.lookup_kind("nonexistentkind")
    assert paths == ["/api", "/apis"]


async def test_lookup_kind_miss_skips_fetch_started_before() -> None:
    api = await kr8s.asyncio.api()
    await api.api_resources()
    fetch = api.async_api_resources_uncached
    started = anyio.Event()
    appeared = anyio.Event()
    fetches = 0

    async def fetch_then_add_kind():
        nonlocal fetches
        fetches += 1
        resources = await fetch()
        if fetches == 1:
            started.set()
            # This fetch read the server before the new kind existed.
            await appeared.wait()
            return resources
        gizmo = {
            "version": "gizmo.example.com/v1",
            "name": "gizmos",
            "singularName": "gizmo",
            "kind": "Gizmo",
            "namespaced": False,
            "verbs": [],
        }
        return [*resources, gizmo]

    async def lookup_missing():
        with pytest.raises(ValueError, match="not found"):
            await api.lookup_kind("nonexistentkind")

    with patch.object(api, "async_api_resources_uncached", fetch_then_add_kind):
        async with anyio.create_task_group() as tg:
            tg.start_soon(lookup_missing)
            await started.wait()
            # The kind appears while the first fetch runs, before this lookup starts.
            appeared.set()
            assert await api.lookup_kind("gizmos.gizmo.example.com") == (
                "gizmo.gizmo.example.com/v1",
                "gizmos",
                False,
            )
    assert fetches == 2


async def test_lookup_kind_miss_caches_new_kind() -> None:
    api = await kr8s.asyncio.api()
    await api.api_resources()
    group = f"kr8s{uuid.uuid4().hex[:10]}.example.com"
    crd = await kr8s.asyncio.objects.CustomResourceDefinition(
        {
            "metadata": {"name": f"gizmos.{group}"},
            "spec": {
                "group": group,
                "scope": "Cluster",
                "names": {"plural": "gizmos", "singular": "gizmo", "kind": "Gizmo"},
                "versions": [
                    {
                        "name": "v1",
                        "served": True,
                        "storage": True,
                        "schema": {"openAPIV3Schema": {"type": "object"}},
                    }
                ],
            },
        }
    )
    await crd.create()
    try:
        with anyio.fail_after(60):
            while not any(
                r["version"] == f"{group}/v1"
                for r in await api.async_api_resources_uncached()
            ):
                await anyio.sleep(0.5)  # pragma: no cover

        with discovery_requests() as paths:
            for _ in range(2):
                assert await api.lookup_kind(f"gizmos.{group}") == (
                    f"gizmo.{group}/v1",
                    "gizmos",
                    False,
                )
        assert paths == ["/api", "/apis"]
    finally:
        await crd.delete()
        # Other tests read each listed group version, so wait until /apis drops it.
        with anyio.fail_after(60):
            while f"{group}/v1" in [v async for v in api.api_versions()]:
                await anyio.sleep(0.5)  # pragma: no cover


async def test_api_resources_aggregated_discovery() -> None:
    api = await kr8s.asyncio.api()
    send = httpx.AsyncClient.send
    paths = []

    async def counting_send(self, request, **kwargs):
        paths.append(request.url.path)
        return await send(self, request, **kwargs)

    async def legacy_send(self, request, **kwargs):
        request.headers["Accept"] = "application/json"
        return await counting_send(self, request, **kwargs)

    with patch.object(httpx.AsyncClient, "send", counting_send):
        aggregated = await api.async_api_resources_uncached()
    assert paths == ["/api", "/apis"]

    paths.clear()
    with patch.object(httpx.AsyncClient, "send", legacy_send):
        legacy = await api.async_api_resources_uncached()
    assert len(paths) > 2

    # Other tests may add CRDs at the same time, so compare the built-in groups only.
    # The per group version format also has storageVersionHash, aggregated discovery does not.
    def builtin(group):
        return "." not in group or group.endswith(".k8s.io")

    def builtin_resources(resources):
        return [
            {k: v for k, v in r.items() if k != "storageVersionHash"}
            for r in resources
            if builtin(r["version"].rpartition("/")[0])
        ]

    assert builtin_resources(aggregated) == builtin_resources(legacy)
    assert {r["version"] for r in builtin_resources(aggregated)} >= {
        "v1",
        "apps/v1",
        "autoscaling/v1",
        "autoscaling/v2",
    }


def _discovery_response(request, body, content_type="application/json"):
    return httpx.Response(
        200,
        content=json.dumps(body),
        headers={"content-type": content_type},
        request=request,
    )


async def test_api_resources_legacy_discovery() -> None:
    api = await kr8s.asyncio.api()
    bodies = {
        "/api": {"kind": "APIVersions", "versions": ["v1"]},
        "/api/v1": {
            "resources": [
                {"name": "pods", "singularName": "pod", "namespaced": True},
                {"name": "pods/log", "singularName": "", "namespaced": True},
            ]
        },
        "/apis": {
            "kind": "APIGroupList",
            "groups": [
                {
                    "name": "example.com",
                    "versions": [
                        {"groupVersion": "example.com/v1", "version": "v1"},
                        {"groupVersion": "example.com/v2", "version": "v2"},
                    ],
                },
            ],
        },
        "/apis/example.com/v1": {"resources": [{"name": "foos", "namespaced": False}]},
        "/apis/example.com/v2": {"resources": [{"name": "foos", "namespaced": True}]},
    }

    async def send(self, request, **kwargs):
        return _discovery_response(request, bodies[request.url.path])

    with patch.object(httpx.AsyncClient, "send", send):
        resources = await api.async_api_resources_uncached()
    assert resources == [
        {"version": "v1", "name": "pods", "singularName": "pod", "namespaced": True},
        {"version": "example.com/v1", "name": "foos", "namespaced": False},
        {"version": "example.com/v2", "name": "foos", "namespaced": True},
    ]


async def test_api_resources_aggregated_discovery_stale(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger="kr8s")
    api = await kr8s.asyncio.api()
    aggregated = "application/json; g=apidiscovery.k8s.io;as=APIGroupDiscoveryList;v=v2"

    def foos(scope, **extra):
        return {
            "resource": "foos",
            "responseKind": {"group": "", "version": "", "kind": "Foo"},
            "scope": scope,
            "singularResource": "foo",
            "verbs": ["get"],
            **extra,
        }

    bodies = {
        "/api": {"kind": "APIGroupDiscoveryList", "items": []},
        "/apis": {
            "kind": "APIGroupDiscoveryList",
            "items": [
                {
                    "metadata": {"name": "example.com"},
                    "versions": [
                        {
                            "version": "v2",
                            "freshness": "Stale",
                            "resources": [foos("Namespaced")],
                        },
                        {
                            "version": "v1",
                            "freshness": "Current",
                            "resources": [
                                foos("Cluster", shortNames=["fo"], categories=["all"]),
                                {"resource": "bars", "responseKind": {}},
                            ],
                        },
                    ],
                },
            ],
        },
    }

    async def send(self, request, **kwargs):
        return _discovery_response(request, bodies[request.url.path], aggregated)

    with patch.object(httpx.AsyncClient, "send", send):
        resources = await api.async_api_resources_uncached()
    assert "Skipping stale API group version example.com/v2" in caplog.text
    assert resources == [
        {
            "version": "example.com/v1",
            "name": "foos",
            "singularName": "foo",
            "namespaced": False,
            "kind": "Foo",
            "verbs": ["get"],
            "shortNames": ["fo"],
            "categories": ["all"],
        }
    ]


async def test_api_timeout() -> None:
    from httpx import Timeout

    api = await kr8s.asyncio.api()
    api.timeout = 10
    await api.version()
    assert api._session
    assert api._session.timeout.read == 10
    api.timeout = 20
    await api.version()
    assert api._session.timeout.read == 20
    api.timeout = Timeout(30)
    await api.version()
    assert api._session.timeout.read == 30

    api.timeout = 0.00001
    with pytest.raises(APITimeoutError):
        await api.version()


async def test_lookup_kind():
    api = await kr8s.asyncio.api()

    assert await api.lookup_kind("no") == ("node/v1", "nodes", False)
    assert await api.lookup_kind("nodes") == ("node/v1", "nodes", False)
    assert await api.lookup_kind("po") == ("pod/v1", "pods", True)
    assert await api.lookup_kind("pods/v1") == ("pod/v1", "pods", True)
    assert await api.lookup_kind("CSIStorageCapacity") == (
        "csistoragecapacity.storage.k8s.io/v1",
        "csistoragecapacities",
        True,
    )
    assert await api.lookup_kind("role") == (
        "role.rbac.authorization.k8s.io/v1",
        "roles",
        True,
    )
    assert await api.lookup_kind("roles") == (
        "role.rbac.authorization.k8s.io/v1",
        "roles",
        True,
    )
    assert await api.lookup_kind("roles.v1.rbac.authorization.k8s.io") == (
        "role.rbac.authorization.k8s.io/v1",
        "roles",
        True,
    )
    assert await api.lookup_kind("roles.rbac.authorization.k8s.io") == (
        "role.rbac.authorization.k8s.io/v1",
        "roles",
        True,
    )


async def test_nonexisting_resource_type():
    api = await kr8s.asyncio.api()

    with pytest.raises(ValueError):
        async for _ in api.get("foo.bar.baz/v1"):
            pass


@pytest.mark.parametrize(
    "kind",
    [
        "csr",
        "certificatesigningrequest",
        "certificatesigningrequests",
        "certificatesigningrequest.certificates.k8s.io",
        "certificatesigningrequests.certificates.k8s.io",
        "certificatesigningrequest.v1.certificates.k8s.io",
        "certificatesigningrequests.v1.certificates.k8s.io",
        "certificatesigningrequest.certificates.k8s.io/v1",
        "certificatesigningrequests.certificates.k8s.io/v1",
    ],
)
async def test_dynamic_classes(kind, ensure_gc):
    from kr8s.asyncio.objects import get_class

    api = await kr8s.asyncio.api()

    with pytest.raises(KeyError):
        get_class("certificatesigningrequest", "certificates.k8s.io/v1")

    with pytest.raises(KeyError):
        async for _ in api.get(kind, allow_unknown_type=False):
            pass

    async for _ in api.get(kind):
        pass


@pytest.mark.parametrize(
    "kind",
    [
        "ingress.networking.k8s.io",
        "networkpolicies.networking.k8s.io",
        "csistoragecapacities.storage.k8s.io",
        "CSIStorageCapacity",
    ],
)
async def test_get_dynamic_plurals(kind, ensure_gc):
    api = await kr8s.asyncio.api()
    assert isinstance([resource async for resource in api.get(kind)], list)


async def test_two_pods(ns, pause_image):
    gen_kwargs = {
        "generate_name": "example-",
        "image": pause_image,
        "namespace": ns,
    }
    pods = [await Pod.gen(**gen_kwargs), await Pod.gen(**gen_kwargs)]

    async with anyio.create_task_group() as tg:
        for pod in pods:
            tg.start_soon(pod.create)

    async with anyio.create_task_group() as tg:
        for pod in pods:
            tg.start_soon(pod.wait, "condition=Ready")

    pods_api = [
        pod
        async for pod in kr8s.asyncio.get(
            "Pod", pods[0].name, pods[1].name, namespace=ns
        )
    ]
    assert len(pods_api) == 2

    async with anyio.create_task_group() as tg:
        for pod in pods:
            tg.start_soon(pod.delete)


async def test_create(example_pod_spec, example_service_spec):
    pod = await Pod(example_pod_spec)
    service = await Service(example_service_spec)
    resources = [pod, service]
    await kr8s.asyncio.create(resources)
    assert await pod.exists(), "Pod should exist after creation"
    assert await service.exists(), "Service should exist after creation"
    await pod.delete()
    await service.delete()


def test_create_sync(example_pod_spec, example_service_spec):
    pod = SyncPod(example_pod_spec)
    service = SyncService(example_service_spec)
    assert pod._asyncio is False
    assert service._asyncio is False
    resources = [pod, service]
    kr8s.create(resources)
    assert pod.exists(), "Pod should exist after creation"
    assert service.exists(), "Service should exist after creation"
    pod.delete()
    service.delete()


@pytest.mark.parametrize(
    "version",
    [
        "1.27.0",
        "v1.27.0",
        "1.27.0-eks-113cf36",
        "v1.27.0-eks-113cf36",
        f"{KUBERNETES_MAXIMUM_SUPPORTED_VERSION.major}.{KUBERNETES_MAXIMUM_SUPPORTED_VERSION.minor + 1}",
        "asdkjhaskdjhasd",
    ],
)
async def test_bad_kubernetes_version(version):
    api = await kr8s.asyncio.api()
    keep = api.async_version
    api.async_version = AsyncMock(return_value={"gitVersion": version})
    with pytest.warns(UserWarning, match=version):
        await api._check_version()
    api.async_version = keep


@pytest.mark.parametrize(
    "version",
    [
        str(KUBERNETES_MINIMUM_SUPPORTED_VERSION),
        str(KUBERNETES_MAXIMUM_SUPPORTED_VERSION),
        f"{KUBERNETES_MAXIMUM_SUPPORTED_VERSION.major}.{KUBERNETES_MAXIMUM_SUPPORTED_VERSION.minor}.15",
        f"{KUBERNETES_MINIMUM_SUPPORTED_VERSION}-eks-113cf36",
    ],
)
async def test_good_kubernetes_version(version):
    api = await kr8s.asyncio.api()
    keep = api.async_version
    api.async_version = AsyncMock(return_value={"gitVersion": version})
    with warnings.catch_warnings(record=True) as w:
        await api._check_version()
        assert w == []
    api.async_version = keep


async def test_crd_caching(example_crd_spec):
    api = await kr8s.asyncio.api()

    # Populate the cache
    [r async for r in api.get("pods")]

    # Register a new CRD
    async with create_delete_crd(example_crd_spec) as example_crd:
        # Try to get the new CRD (which isn't in the cache, so the cache should be bypassed)
        [r async for r in api.get(example_crd.name)]


async def test_get_raw_basic() -> None:
    """Test getting resources with raw=True returns dictionaries, not APIObject instances."""
    api = await kr8s.asyncio.api()
    pods = [pod async for pod in api.get("pods", namespace="kube-system", raw=True)]
    assert isinstance(pods, list)
    assert len(pods) > 0
    # Should be dictionaries, not Pod objects
    assert isinstance(pods[0], dict)
    assert "metadata" in pods[0]
    assert "name" in pods[0]["metadata"]


async def test_get_raw_false_default() -> None:
    """Test that default behavior (without raw parameter) returns APIObject instances."""
    api = await kr8s.asyncio.api()
    pods = [pod async for pod in api.get("pods", namespace="kube-system")]
    assert isinstance(pods, list)
    assert len(pods) > 0
    # Should be Pod objects, not dictionaries
    assert isinstance(pods[0], Pod)
    assert not isinstance(pods[0], dict)


async def test_get_raw_with_as_object() -> None:
    """Test that when both as_object and raw=True are specified, yields the raw dictionary."""
    api = await kr8s.asyncio.api()
    async for result in api.get(
        "pods", namespace="kube-system", as_object=Table, raw=True
    ):
        # Should be a dictionary, not a Table object
        assert isinstance(result, dict)
        assert "kind" in result
        assert result["kind"] == "Table"
        # When as_object is specified, the API returns a single object (Table format)
        break


async def test_get_raw_with_label_selector() -> None:
    """Test that label selectors work with raw=True."""
    selector = {"component": "kube-apiserver"}
    pods = [
        pod
        async for pod in kr8s.asyncio.get(
            "pods", namespace="kube-system", label_selector=selector, raw=True
        )
    ]
    # Should get dictionaries
    for pod in pods:
        assert isinstance(pod, dict)
        assert "metadata" in pod
        if "labels" in pod["metadata"]:
            # If labels exist, verify the selector matches
            assert pod["metadata"]["labels"].get("component") == "kube-apiserver"


async def test_get_raw_with_field_selector() -> None:
    """Test that field selectors work with raw=True."""
    pods = [
        pod
        async for pod in kr8s.asyncio.get(
            "pods",
            namespace="kube-system",
            field_selector="status.phase=Running",
            raw=True,
        )
    ]
    # Should get dictionaries
    assert len(pods) > 0
    for pod in pods:
        assert isinstance(pod, dict)
        assert pod["status"]["phase"] == "Running"


def test_get_raw_sync() -> None:
    """Test the sync version (kr8s.get()) with raw=True."""
    pods = list(kr8s.get("pods", namespace="kube-system", raw=True))
    assert isinstance(pods, list)
    assert len(pods) > 0
    # Should be dictionaries, not Pod objects
    assert isinstance(pods[0], dict)
    assert "metadata" in pods[0]
    assert not isinstance(pods[0], SyncPod)


async def test_list_raw() -> None:
    """Test the APIObject.list() classmethod with raw=True returns dictionaries."""
    pods = [pod async for pod in Pod.list(namespace="kube-system", raw=True)]
    assert isinstance(pods, list)
    assert len(pods) > 0
    # Should be dictionaries, not Pod objects
    assert isinstance(pods[0], dict)
    assert "metadata" in pods[0]
    assert not isinstance(pods[0], Pod)
