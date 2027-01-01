# SPDX-FileCopyrightText: Copyright (c) 2023-2026, Kr8s Developers (See LICENSE for list)
# SPDX-License-Identifier: BSD 3-Clause License
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
import math
import os
import pathlib
import ssl
import time
from typing import Optional, Union
from urllib.parse import urlparse

import anyio
import httpx

from ._async_utils import NamedTemporaryFile, check_output
from ._config import KubeConfigSet
from ._types import PathType

logger = logging.getLogger(__name__)

_OIDC_EXPIRY_DELTA = 10


def _is_jwt_expired(
    token: Optional[str], expiry_delta: int = _OIDC_EXPIRY_DELTA
) -> bool:
    """Return True if a JWT is missing, malformed, or expiring within ``expiry_delta`` seconds."""
    if not isinstance(token, str) or not token:
        return True
    parts = token.split(".")
    if len(parts) != 3:
        return True
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True))
    except (ValueError, binascii.Error):
        return True
    if not isinstance(payload, dict):
        return True
    exp = payload.get("exp")
    if exp is None:
        return False
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return True
    try:
        if not math.isfinite(exp):
            return True
    except OverflowError:
        return True
    return time.time() >= exp - expiry_delta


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

        self._oidc_token_cache: dict[tuple[str, str, str], dict[str, str]] = {}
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
        if "token" in self._user:
            self.token = self._user["token"]
        if "username" in self._user or "password" in self._user:
            raise ValueError(
                "username/password authentication was removed in Kubernetes 1.19, "
                "kr8s doesn't not support this Kubernetes version"
            )
        if "auth-provider" in self._user:
            if (p := self._user["auth-provider"]["name"]) != "oidc":
                raise ValueError(
                    f"auth-provider {p} was deprecated in Kubernetes 1.21 "
                    "and is not supported by kr8s"
                )
            await self._load_oidc_token()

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

    async def _load_oidc_token(self) -> None:
        """Load the OIDC ID token, refreshing it if expired and a refresh token is present."""
        raw_oidc_config = self._user["auth-provider"].get("config")
        if raw_oidc_config is None:
            oidc_config: dict = {}
        elif isinstance(raw_oidc_config, dict):
            oidc_config = raw_oidc_config
        else:
            raise ValueError("OIDC auth-provider 'config' must be a mapping")
        user_name = self._context.get("user")
        issuer_url = oidc_config.get("idp-issuer-url")
        client_id = oidc_config.get("client-id")
        id_token = oidc_config.get("id-token")
        disk_refresh_token = oidc_config.get("refresh-token")
        refresh_token = disk_refresh_token
        cache_key = (
            (user_name, issuer_url, client_id)
            if isinstance(user_name, str)
            and user_name
            and isinstance(issuer_url, str)
            and isinstance(client_id, str)
            else None
        )
        cached = self._oidc_token_cache.get(cache_key) if cache_key else None
        if (
            cached
            and cached.get("source-refresh-token") == refresh_token
            and _is_jwt_expired(id_token)
        ):
            id_token = cached["id-token"]
            refresh_token = cached.get("refresh-token", refresh_token)

        if not refresh_token or not _is_jwt_expired(id_token):
            if not isinstance(id_token, str) or not id_token:
                raise ValueError("OIDC auth-provider config is missing 'id-token'")
            self.token = id_token
            return

        if not issuer_url or not client_id:
            if not isinstance(id_token, str) or not id_token:
                raise ValueError("OIDC auth-provider config is missing 'id-token'")
            self.token = id_token
            return

        parsed_issuer = urlparse(issuer_url) if isinstance(issuer_url, str) else None
        if (
            parsed_issuer is None
            or parsed_issuer.scheme != "https"
            or not parsed_issuer.netloc
            or not parsed_issuer.hostname
            or parsed_issuer.query
            or parsed_issuer.fragment
            or parsed_issuer.username is not None
            or parsed_issuer.password is not None
        ):
            raise ValueError("OIDC 'idp-issuer-url' must be a valid HTTPS URL")
        if not isinstance(client_id, str):
            raise ValueError("OIDC 'client-id' must be a string")
        if not isinstance(refresh_token, str):
            raise ValueError("OIDC 'refresh-token' must be a string")
        client_secret = oidc_config.get("client-secret")
        if client_secret is not None and not isinstance(client_secret, str):
            raise ValueError("OIDC 'client-secret' must be a string")

        ca_temp_path: Optional[str] = None
        verify: Union[bool, ssl.SSLContext] = True
        try:
            ca_data = oidc_config.get("idp-certificate-authority-data")
            if ca_data is not None and not isinstance(ca_data, str):
                raise ValueError(
                    "OIDC 'idp-certificate-authority-data' must be a string"
                )
            if ca_data:
                raw_ca = (
                    ca_data.encode()
                    if "-----" in ca_data
                    else base64.b64decode(ca_data)
                )
                async with NamedTemporaryFile(delete=False) as ca_fh:
                    ca_temp_path = str(ca_fh)
                    await ca_fh.write_bytes(raw_ca)
                verify = ssl.create_default_context(cafile=ca_temp_path)
            elif ca_file := oidc_config.get("idp-certificate-authority"):
                if not isinstance(ca_file, str):
                    raise ValueError(
                        "OIDC 'idp-certificate-authority' must be a string"
                    )
                ca_path = anyio.Path(ca_file)
                if not await ca_path.exists():
                    base_path = self._kubeconfig_path_for_user(user_name)
                    if base_path is None:
                        raise FileNotFoundError(
                            f"OIDC certificate authority file not found: {ca_file}"
                        )
                    ca_path = anyio.Path(base_path).parent / ca_path
                verify = ssl.create_default_context(cafile=str(ca_path))

            expected_issuer = issuer_url.rstrip("/")
            discovery_url = f"{expected_issuer}/.well-known/openid-configuration"
            async with httpx.AsyncClient(verify=verify) as client:
                discovery_resp = await client.get(discovery_url)
                discovery_resp.raise_for_status()
                discovery_data = discovery_resp.json()
                if not isinstance(discovery_data, dict):
                    raise ValueError("OIDC discovery document must be a JSON object")
                discovered_issuer = discovery_data.get("issuer")
                if (
                    not isinstance(discovered_issuer, str)
                    or discovered_issuer.rstrip("/") != expected_issuer
                ):
                    raise ValueError(
                        "OIDC discovery document 'issuer' does not match 'idp-issuer-url'"
                    )
                token_endpoint = discovery_data.get("token_endpoint")
                if not isinstance(token_endpoint, str) or not token_endpoint:
                    raise ValueError(
                        "OIDC discovery document did not contain a valid HTTPS 'token_endpoint'"
                    )
                parsed_token_ep = urlparse(token_endpoint)
                if (
                    parsed_token_ep.scheme != "https"
                    or not parsed_token_ep.netloc
                    or not parsed_token_ep.hostname
                    or parsed_token_ep.fragment
                    or parsed_token_ep.username is not None
                    or parsed_token_ep.password is not None
                ):
                    raise ValueError(
                        "OIDC discovery document did not contain a valid HTTPS 'token_endpoint'"
                    )

                data = {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                }
                if client_secret:
                    data["client_secret"] = client_secret

                token_resp = await client.post(token_endpoint, data=data)
                token_resp.raise_for_status()
                tokens = token_resp.json()
        finally:
            if ca_temp_path is not None:
                try:
                    os.unlink(ca_temp_path)
                except OSError:
                    pass

        new_id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
        if not isinstance(new_id_token, str) or not new_id_token:
            raise ValueError("OIDC token refresh response did not contain 'id_token'")

        oidc_config["id-token"] = new_id_token
        raw_refresh_token = tokens.get("refresh_token")
        new_refresh_token = (
            raw_refresh_token
            if isinstance(raw_refresh_token, str) and raw_refresh_token
            else None
        )
        if new_refresh_token:
            oidc_config["refresh-token"] = new_refresh_token
        if cache_key is not None and isinstance(disk_refresh_token, str):
            self._oidc_token_cache[cache_key] = {
                "id-token": new_id_token,
                "source-refresh-token": disk_refresh_token,
                "refresh-token": new_refresh_token or refresh_token,
            }
        self.token = new_id_token
        await self._save_oidc_tokens(new_id_token, new_refresh_token)

    def _kubeconfig_path_for_user(self, user_name: Optional[str]) -> Optional[PathType]:
        """Return the file path for the winning ``user_name`` entry, if backed by a file."""
        if user_name:
            for config in reversed(self.kubeconfig._configs):
                for entry in reversed(config.users or ()):
                    if entry.get("name") == user_name:
                        return getattr(config, "path", None)
        return getattr(self.kubeconfig._configs[0], "path", None)

    async def _save_oidc_tokens(
        self, id_token: str, refresh_token: Optional[str] = None
    ) -> None:
        """Persist refreshed OIDC tokens to the backing kubeconfig file if applicable."""
        user_name = self._context.get("user")
        if not user_name:
            return
        for config in reversed(self.kubeconfig._configs):
            for entry in reversed(config.users or ()):
                if entry.get("name") == user_name:
                    user_cfg = entry.get("user") or {}
                    auth_provider = user_cfg.get("auth-provider") or {}
                    if auth_provider.get("name") == "oidc":
                        cfg = auth_provider.setdefault("config", {})
                        cfg["id-token"] = id_token
                        if refresh_token:
                            cfg["refresh-token"] = refresh_token
                        if getattr(config, "path", None):
                            try:
                                await config.save()
                            except OSError as exc:
                                logger.warning(
                                    "Could not persist refreshed OIDC token to %s: %s",
                                    config.path,
                                    exc,
                                )
                    return

    @staticmethod
    def _format_server_address(host, port):
        try:
            ipaddress.IPv6Address(host)
            return f"https://[{host}]:{port}"
        except ipaddress.AddressValueError:
            return f"https://{host}:{port}"
