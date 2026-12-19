from dataclasses import dataclass
import hashlib
import json
import logging
import os
import threading
import time

import requests

import devtools.ya.core.config
from yalibrary.fetcher.uri_parser import parse_http_uri

logger = logging.getLogger(__name__)

_REGISTRY_CFG_PATH = "tools/internal"
_REGISTRY_ENV_NAME = "YA_TOOL_REGISTRY_NAME"
_REQUEST_TIMEOUT = 10


@dataclass(kw_only=True, frozen=True)
class Resource:
    resource_id: str | None
    integrity: str
    url: str
    version: str | None = None


def is_enabled(bottle_name=None) -> bool:
    return _get_tool_registry().is_enabled(bottle_name)


def get_identity(bottle_name: str) -> str | None:
    return _get_tool_registry().get_identity(bottle_name)


def find_resource(bottle_name, query, platforms, *, deadline: float | None = None) -> Resource | None:
    return _get_tool_registry().find_resource(bottle_name, query, platforms, deadline=deadline)


def get_resource(resource_id, *, deadline: float | None = None) -> Resource | None:
    return _get_tool_registry().get_resource(resource_id, deadline=deadline)


def owns_cached_resource(bottle_name: str, query: dict, platforms: list[str], resource_id: int, url: str) -> bool:
    registry = _get_tool_registry()
    return url == registry.url(registry.resource_path(resource_id)) or any(
        url == registry.url(path) for path in registry.bottle_paths(bottle_name, query, platforms)
    )


class _ToolRegistry:
    _CFG_BASE_URL = "base_url"
    _CFG_RESOURCE_PATH_TEMPLATE = "resource_path_template"
    _CFG_BOTTLE_PATH_TEMPLATE = "bottle_path_template"
    _CFG_BOTTLES = "bottles"

    _INTEGRITY_HEADER = "x-amz-meta-integrity"
    _RESOURCE_ID_HEADER = "x-amz-meta-resource-id"

    def __init__(self):
        self._name = os.environ.get(_REGISTRY_ENV_NAME)
        if not self._name:
            self._enabled = False
            return
        registry_cfg_path = _REGISTRY_CFG_PATH + "/" + self._name + ".json"
        logger.debug("Try to read registry config: %s", registry_cfg_path)
        self._config = devtools.ya.core.config.get_tool_config(registry_cfg_path)
        logger.debug("Registry config is read successfully: %s", registry_cfg_path)

        self._base_url = self._config[self._CFG_BASE_URL]
        self._resource_path_template = self._config[self._CFG_RESOURCE_PATH_TEMPLATE]
        self._default_bottle_template = self._config[self._CFG_BOTTLE_PATH_TEMPLATE]
        self._enabled = True

    def get_identity(self, bottle_name: str) -> str | None:
        if not self.is_enabled(bottle_name):
            return None
        source = (bottle_name, self.url(self._resource_path_template), self.url(self._bottle_template(bottle_name)))
        digest = hashlib.sha256(json.dumps(source, separators=(',', ':')).encode()).hexdigest()
        return f"{self._name}:sha256:{digest}"

    def is_enabled(self, bottle_name=None) -> bool:
        if not self._enabled:
            return False
        return bottle_name is None or bottle_name in self._config.get(self._CFG_BOTTLES, {})

    def _bottle_template(self, bottle_name: str) -> str:
        config = self._config[self._CFG_BOTTLES][bottle_name]
        return config.get(self._CFG_BOTTLE_PATH_TEMPLATE) or self._default_bottle_template

    def bottle_paths(self, bottle_name: str, query: dict, platforms: list[str]):
        assert self.is_enabled(bottle_name)
        template = self._bottle_template(bottle_name)
        attributes = query.get("attributes", {}).copy()
        attributes.setdefault("version", "latest")
        for platform in platforms or ("any",):
            yield template.format(
                bottle=bottle_name, release=query.get("releases", "stable"), platform=platform, **attributes
            )

    def find_resource(self, bottle_name, query, platforms, *, deadline: float | None = None) -> Resource | None:
        for path in self.bottle_paths(bottle_name, query, platforms):
            if (result := self._get_resource_info(path, deadline=deadline)) is not None:
                if result.resource_id is None:
                    return result
                return self.get_resource(result.resource_id, deadline=deadline)
        return None

    def url(self, path: str) -> str:
        return "/".join([self._base_url.rstrip("/"), path.lstrip("/")])

    def resource_path(self, resource_id):
        return self._resource_path_template.format(resource_id=resource_id)

    def get_resource(self, resource_id, *, deadline: float | None = None) -> Resource | None:
        assert self._enabled
        return self._get_resource_info(
            self.resource_path(resource_id), expected_resource_id=str(resource_id), deadline=deadline
        )

    def _get_resource_info(
        self, path: str, expected_resource_id=None, *, deadline: float | None = None
    ) -> Resource | None:
        url = self.url(path)
        timeout = _REQUEST_TIMEOUT if deadline is None else min(_REQUEST_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            raise requests.Timeout('S3 registry installation deadline expired before HEAD')
        try:
            response = requests.head(url, timeout=timeout)
        except requests.ConnectionError as error:
            raise type(error)("Cannot connect to tool registry object '{}': {}".format(url, error)) from error
        if response.status_code in (requests.codes.unauthorized, requests.codes.forbidden):
            raise requests.HTTPError(
                "Access to tool registry object '{}' is denied (HTTP {})".format(url, response.status_code),
                response=response,
            )
        if response.status_code == requests.codes.not_found:
            logger.debug("Resource is not found at '%s'", url)
            return None
        response.raise_for_status()

        integrity = response.headers.get(self._INTEGRITY_HEADER)
        parse_http_uri('{}#integrity={}'.format(url, integrity or ''))

        resource_id = response.headers.get(self._RESOURCE_ID_HEADER)
        if expected_resource_id is not None and resource_id != expected_resource_id:
            raise ValueError(
                "Resource id metadata mismatch for '{}': expected {}, got {}".format(
                    url, expected_resource_id, resource_id
                )
            )

        return Resource(
            resource_id=resource_id, integrity=integrity, url=url, version=response.headers.get('x-amz-meta-version')
        )


_tool_registry = None
_tool_registry_lock = threading.Lock()


def _get_tool_registry() -> _ToolRegistry:
    global _tool_registry
    if _tool_registry is not None:
        return _tool_registry
    with _tool_registry_lock:
        if _tool_registry is None:
            _tool_registry = _ToolRegistry()
        return _tool_registry
