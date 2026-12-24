# SPDX-FileCopyrightText: Copyright (c) 2023-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
import base64
import ipaddress
import json
import logging
import os
import pathlib
import ssl
from typing import Optional, Union

import anyio

from ._async_utils import NamedTemporaryFile, check_output
from ._config import KubeConfigSet
from ._types import PathType

logger = logging.getLogger(__name__)


class KubeAuth:
    """Load kubernetes auth from kubeconfig, service account, or url."""

    def __init__(
        self,
        kubeconfig: Optional[PathType] = None,
        url: Optional[str] = None,
        serviceaccount: Optional[str] = None,
        namespace: Optional[str] = None,
        context: Optional[str] = None,
    ) -> None:
        self.server: str = ""
        self.client_cert_file: Optional[PathType] = None
        self.client_key_file: Optional[PathType] = None
        self.server_ca_file: Optional[PathType] = None
        self.token: Optional[str] = None
        self._namespace: Optional[str] = namespace
        self.active_context: str = ""
        self.kubeconfig: KubeConfigSet
        self.tls_server_name: Optional[str] = None
        self._url: str = ""
        if url:
            self._url = url
        self._insecure_skip_tls_verify: bool = False
        self._use_context: Optional[str] = context
        self._context: dict = {}
        self._cluster: dict = {}
        self._user: dict = {}
        self._serviceaccount: str = (
            serviceaccount
            if serviceaccount is not None
            else "/var/run/secrets/kubernetes.io/serviceaccount"
        )
        self._kubeconfig_path_or_dict: Union[dict, PathType]
        if kubeconfig:
            self._kubeconfig_path_or_dict = kubeconfig
        else:
            self._kubeconfig_path_or_dict = os.environ.get(
                "KUBECONFIG", "~/.kube/config"
            )

        self.__auth_lock: anyio.Lock = anyio.Lock()

    def __await__(self):
        async def f():
            await self.reauthenticate()
            return self

        return f().__await__()

    async def reauthenticate(self) -> None:
        """Reauthenticate with the server."""
        logger.debug("Reloading credentials")
        async with self.__auth_lock:
            self.server = ""
            if self._url:
                logger.debug("URL specified manually")
                if self._kubeconfig_path_or_dict is not False:
                    await self._load_kubeconfig()
                self.server = self._url
            else:
                if self._kubeconfig_path_or_dict is not False:
                    await self._load_kubeconfig()
                if self._serviceaccount and not self.server:
                    await self._load_service_account()
            if not self.server:
                raise ValueError("Unable to find valid credentials")

    async def ssl_context(self):
        async with self.__auth_lock:
            if (
                not self.client_key_file
                and not self.client_cert_file
                and not self.server_ca_file
                and not self._insecure_skip_tls_verify
            ):
                # If no cert information is provided, fall back to default verification
                return True
            sslcontext = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            if self._insecure_skip_tls_verify:
                sslcontext.check_hostname = False
                sslcontext.verify_mode = ssl.CERT_NONE
            if self.client_key_file and self.client_cert_file:
                sslcontext.load_cert_chain(
                    certfile=self.client_cert_file,
                    keyfile=self.client_key_file,
                    password=None,
                )
            if self.server_ca_file:
                sslcontext.load_verify_locations(cafile=self.server_ca_file)
            return sslcontext

    @property
    def namespace(self) -> str:
        return self._namespace if self._namespace else "default"

    @namespace.setter
    def namespace(self, value: str):
        self._namespace = value

    @property
    def proxy(self) -> Optional[str]:
        if "proxy-url" in self._cluster:
            return self._cluster["proxy-url"]
        return None

    async def _load_kubeconfig(self) -> None:
        """Load kubernetes auth from kubeconfig."""
        logger.debug("Loading kubeconfig")
        if isinstance(self._kubeconfig_path_or_dict, str) or isinstance(
            self._kubeconfig_path_or_dict, pathlib.Path
        ):
            try:
                if os.name != "nt":
                    self.kubeconfig = await KubeConfigSet(
                        *str(self._kubeconfig_path_or_dict).split(":")
                    )
                else:
                    # Windows doesn't support multiple configs in a path
                    self.kubeconfig = await KubeConfigSet(self._kubeconfig_path_or_dict)
            except ValueError:
                return
        else:
            self.kubeconfig = await KubeConfigSet(self._kubeconfig_path_or_dict)
        if self._use_context:
            try:
                self._context = self.kubeconfig.get_context(self._use_context)
                self.active_context = self._use_context
            except ValueError as e:
                raise ValueError(f"No such context {self._use_context}") from e
        elif self.kubeconfig.current_context:
            self._context = self.kubeconfig.get_context(self.kubeconfig.current_context)
            self.active_context = self.kubeconfig.current_context
        else:
            self._context = self.kubeconfig.contexts[0]["context"]
            self.active_context = self.kubeconfig.contexts[0]["name"]

        # Load configuration options from the context
        if self._namespace is None:
            self._namespace = self._context.get("namespace", "default")

        # If no cluster is found in the context, assume it's a service account
        if not self._context["cluster"]:
            return

        self._cluster = self.kubeconfig.get_cluster(self._context["cluster"])
        self._user = self.kubeconfig.get_user(self._context["user"])
        self.server = self._cluster["server"]

        if (
            "insecure-skip-tls-verify" in self._cluster
            and self._cluster["insecure-skip-tls-verify"]
        ):
            self._insecure_skip_tls_verify = True

        if "tls-server-name" in self._cluster:
            self.tls_server_name = self._cluster["tls-server-name"]

        if "certificate-authority" in self._cluster:
            server_ca_path = anyio.Path(self._cluster["certificate-authority"])
            if await server_ca_path.exists():
                self.server_ca_file = self._cluster["certificate-authority"]
            else:
                self.server_ca_file = (
                    anyio.Path(self.kubeconfig.get_path(self._use_context)).parent
                    / server_ca_path
                )
        if "certificate-authority-data" in self._cluster:
            async with NamedTemporaryFile(delete=False) as ca_file:
                if "-----" in self._cluster["certificate-authority-data"]:
                    ca_data = self._cluster["certificate-authority-data"].encode()
                else:
                    ca_data = base64.b64decode(
                        self._cluster["certificate-authority-data"]
                    )

                await ca_file.write_bytes(ca_data)
                self.server_ca_file = str(ca_file)

        if "exec" in self._user:
            if (
                self._user["exec"]["apiVersion"]
                == "client.authentication.k8s.io/v1alpha1"
            ):
                raise ValueError(
                    "client.authentication.k8s.io/v1alpha1 is not supported for exec auth"
                )
            command = self._user["exec"]["command"]
            args = self._user["exec"].get("args") or []
            env = os.environ.copy()
            env.update(
                **{e["name"]: e["value"] for e in self._user["exec"].get("env") or []}
            )
            env["KUBERNETES_EXEC_INFO"] = json.dumps(await self._exec_info())
            data = json.loads(await check_output(command, *args, env=env))["status"]
            if "token" in data:
                self._user["token"] = data["token"]
            elif "clientCertificateData" in data and "clientKeyData" in data:
                self._user["client-certificate-data"] = data["clientCertificateData"]
                self._user["client-key-data"] = data["clientKeyData"]
            else:
                raise KeyError(f"Did not find credentials in {command} output.")

        if "client-key" in self._user:
            client_key_path = anyio.Path(self._user["client-key"])
            if await client_key_path.exists():
                self.client_key_file = self._user["client-key"]
            else:
                self.client_key_file = (
                    anyio.Path(self.kubeconfig.get_path(self._use_context)).parent
                    / client_key_path
                )
        if "client-key-data" in self._user:
            async with NamedTemporaryFile(delete=False) as key_file:
                if "-----" in self._user["client-key-data"]:
                    key_data = self._user["client-key-data"].encode()
                else:
                    key_data = base64.b64decode(self._user["client-key-data"])
                await key_file.write_bytes(key_data)
                self.client_key_file = str(key_file)
        if "client-certificate" in self._user:
            client_cert_path = anyio.Path(self._user["client-certificate"])
            if await client_cert_path.exists():
                self.client_cert_file = self._user["client-certificate"]
            else:
                self.client_cert_file = (
                    anyio.Path(self.kubeconfig.get_path(self._use_context)).parent
                    / client_cert_path
                )
        if "client-certificate-data" in self._user:
            async with NamedTemporaryFile(delete=False) as cert_file:
                if "-----" in self._user["client-certificate-data"]:
                    cert_data = self._user["client-certificate-data"].encode()
                else:
                    cert_data = base64.b64decode(self._user["client-certificate-data"])
                await cert_file.write_bytes(cert_data)
                self.client_cert_file = str(cert_file)
        if "token" in self._user:
            self.token = self._user["token"]
        if "username" in self._user or "password" in self._user:
            raise ValueError(
                "username/password authentication was removed in Kubernetes 1.19, "
                "kr8s doesn't not support this Kubernetes version"
            )
        if "auth-provider" in self._user:
            if p := self._user["auth-provider"]["name"] != "oidc":
                raise ValueError(
                    f"auth-provider {p} was deprecated in Kubernetes 1.21 "
                    "and is not supported by kr8s"
                )
            # TODO: Handle refreshing OIDC token if missing or expired
            self.token = self._user["auth-provider"]["config"]["id-token"]

    async def _exec_info(self) -> dict:
        """Build the ExecCredential that client-go passes to an exec plugin.

        kr8s captures the plugin's output, so it cannot prompt the user;
        ``interactive`` is always false.
        """
        spec: dict = {"interactive": False}
        if self._user["exec"].get("provideClusterInfo"):
            cluster: dict = {"server": self._url or self._cluster["server"]}
            if self._cluster.get("tls-server-name"):
                cluster["tls-server-name"] = self._cluster["tls-server-name"]
            if self._cluster.get("insecure-skip-tls-verify"):
                cluster["insecure-skip-tls-verify"] = True
            if self.server_ca_file:
                ca_data = await anyio.Path(self.server_ca_file).read_bytes()
                if ca_data:
                    cluster["certificate-authority-data"] = base64.b64encode(
                        ca_data
                    ).decode()
            if self._cluster.get("proxy-url"):
                cluster["proxy-url"] = self._cluster["proxy-url"]
            if self._cluster.get("disable-compression"):
                cluster["disable-compression"] = True
            # client-go always sends "config", as null without the extension.
            cluster["config"] = None
            for extension in self._cluster.get("extensions") or []:
                if extension["name"] == "client.authentication.k8s.io/exec":
                    cluster["config"] = extension["extension"]
            spec["cluster"] = cluster
        return {
            "apiVersion": self._user["exec"]["apiVersion"],
            "kind": "ExecCredential",
            "spec": spec,
        }

    async def _load_service_account(self) -> None:
        """Load credentials from service account."""
        logger.debug("Loading service account")
        self._serviceaccount = os.path.expanduser(self._serviceaccount)
        if not os.path.isdir(self._serviceaccount):
            return
        self.server = self._format_server_address(
            os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc"),
            os.environ.get("KUBERNETES_SERVICE_PORT", "443"),
        )
        async with await anyio.open_file(
            os.path.join(self._serviceaccount, "token")
        ) as f:
            old_token = self.token
            self.token = await f.read()
            if old_token != self.token:
                logger.debug("Found new token")
        self.server_ca_file = os.path.join(self._serviceaccount, "ca.crt")
        # Skip the namespace getter to check if the value is still the default
        if self._namespace is None:
            async with await anyio.open_file(
                os.path.join(self._serviceaccount, "namespace")
            ) as f:
                self.namespace = await f.read()

    @staticmethod
    def _format_server_address(host, port):
        try:
            ipaddress.IPv6Address(host)
            return f"https://[{host}]:{port}"
        except ipaddress.AddressValueError:
            return f"https://{host}:{port}"
