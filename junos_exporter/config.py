import os
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from importlib.resources import files
from logging import getLogger
from typing import Literal

import pygxml
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

logger = getLogger("uvicorn.error")


class General(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prefix: str = "junos"
    timeout: int = 60
    timeout_socket: int = 15
    timeout_forward: int = Field(1, ge=1)
    probe_cache_ttl: int = Field(0, ge=0)
    query_rate_limit: int = Field(0, ge=0)


class Cluster(BaseModel):
    model_config = ConfigDict(extra="forbid")

    peers: list[str] = Field(default_factory=list)

    @field_validator("peers", mode="after")
    @classmethod
    def check_peers(cls, peers: list[str]) -> list[str]:
        peers = [peer.rstrip("/") for peer in peers]
        for peer in peers:
            if not re.fullmatch(r"https?://[^/?#]+(/[^?#]*)?", peer):
                raise ValueError(f"peer({peer}) is not a http(s) URL")
        if len(set(peers)) != len(peers):
            raise ValueError("peers are duplicated")
        if len(peers) == 1:
            raise ValueError("peers must list every exporter, including itself")
        return peers


class ProxyJump(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    port: int = 22
    credential: str


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str
    password: str = ""
    private_key: str = ""
    private_key_passphrase: str = ""
    proxy_jump: ProxyJump | None = None


class Module(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential: str
    probes: list[str] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)

    @field_validator("credential")
    @classmethod
    def check_exist_credential(cls, credential: str, info: ValidationInfo) -> str:
        if isinstance(info.context, dict) and credential not in info.context.get(
            "credentials", dict()
        ):
            raise ValueError(f"credential({credential}) is not defined in credentials")
        return credential

    @field_validator("probes")
    @classmethod
    def check_exist_probes(cls, probes: list[str], info: ValidationInfo) -> list[str]:
        if isinstance(info.context, dict):
            defined = info.context.get("probes", dict())
            for probe in probes:
                if probe not in defined:
                    raise ValueError(f"probe({probe}) is not defined in probes")
        return probes

    @field_validator("queries")
    @classmethod
    def check_exist_queries(cls, queries: list[str], info: ValidationInfo) -> list[str]:
        if isinstance(info.context, dict):
            defined = info.context.get("queries", dict())
            for query in queries:
                if query not in defined:
                    raise ValueError(f"query({query}) is not defined in queries")
        return queries


class PathSpec(BaseModel):
    model_config = ConfigDict(coerce_numbers_to_str=True, extra="forbid")

    path: list[str] = Field(default_factory=list)
    exists: bool = False

    @field_validator("path", mode="before")
    @classmethod
    def to_list(cls, path: str | list[str]) -> list[str]:
        return path if isinstance(path, list) else [path]

    @field_validator("path", mode="after")
    @classmethod
    def check_pygxml_path(cls, path: list[str]) -> list[str]:
        for p in path:
            try:
                pygxml.compile(p.removeprefix("^"))
            except ValueError as e:
                reason = str(e).splitlines()[0]
                raise ValueError(
                    f"path({p}) is not a valid pygxml path: {reason}"
                ) from None
        return path

    @model_validator(mode="after")
    def check_exists(self) -> "PathSpec":
        if self.exists and len(self.path) > 1:
            raise ValueError("exists cannot be used with fallback paths")
        return self

    @property
    def key(self) -> str:
        return self.path[0]


def dedup_specs(specs: Sequence[PathSpec]) -> dict[str, PathSpec]:
    deduped: dict[str, PathSpec] = {}
    for spec in specs:
        if not spec.path:
            continue
        found = deduped.setdefault(spec.key, spec)
        if found.path != spec.path or found.exists != spec.exists:
            raise ValueError(f"path({spec.key}) has conflicting definitions")
    return deduped


class Label(PathSpec):
    name: str
    regex: re.Pattern | None = None

    @field_validator("regex", mode="before")
    @classmethod
    def to_re_pattern(cls, regex: str) -> re.Pattern:
        if not isinstance(regex, str):
            raise ValueError(f"regex({regex}) is not a str")
        return re.compile(regex)

    @model_validator(mode="after")
    def check_path(self) -> "Label":
        if not self.path:
            raise ValueError("path is required")
        return self


def to_yaml_str(value: object) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


class Metric(PathSpec):
    name: str
    value: float | None = None
    type_: Literal["untyped", "counter", "gauge"] = Field("untyped", alias="type")
    help_: str = Field("", alias="help")
    regex: re.Pattern | None = None
    value_transform: defaultdict[str, float] | None = None
    to_unixtime: bool = False

    @field_validator("regex", mode="before")
    @classmethod
    def to_re_pattern(cls, regex: str) -> re.Pattern:
        if not isinstance(regex, str):
            raise ValueError(f"regex({regex}) is not a str")
        return re.compile(regex)

    @field_validator("value_transform", mode="before")
    @classmethod
    def to_defaultdict(cls, value_transform: dict) -> dict:
        mapping = {to_yaml_str(k): v for k, v in value_transform.items()}
        default = float(mapping.get("_", "NaN"))
        return defaultdict(lambda: default, mapping)

    @model_validator(mode="after")
    def check_source(self) -> "Metric":
        if bool(self.path) is (self.value is not None):
            raise ValueError("either path or value is required")
        return self


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rpc: str
    args: dict[str, str | bool] = Field(default_factory=dict)
    container: str = ""
    item: list[str]
    recursive: bool = False
    metrics: list[Metric] = Field(default_factory=list)
    labels: list[Label] = Field(default_factory=list)

    @field_validator("item", mode="before")
    @classmethod
    def to_list(cls, item: str | list[str]) -> list[str]:
        return [item] if isinstance(item, str) else item

    @model_validator(mode="after")
    def check_specs(self) -> "Probe":
        dedup_specs([*self.metrics, *self.labels])
        return self

    @property
    def specs(self) -> list[PathSpec]:
        return list(dedup_specs([*self.metrics, *self.labels]).values())


class QueryField(Label):
    help_: str = Field("", alias="help")
    value_transform: dict[str, str] | None = None

    @field_validator("value_transform", mode="before")
    @classmethod
    def to_str_dict(cls, value_transform: dict) -> dict[str, str]:
        if not isinstance(value_transform, dict):
            raise ValueError(f"value_transform({value_transform}) is not a dict")
        return {to_yaml_str(k): to_yaml_str(v) for k, v in value_transform.items()}


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rpc: str
    args: dict[str, str | bool | None] = Field(default_factory=dict)
    params: dict[str, str] = Field(default_factory=dict)
    container: str = ""
    item: list[str]
    recursive: bool = False
    fields: list[QueryField] = Field(default_factory=list)

    @field_validator("item", mode="before")
    @classmethod
    def to_list(cls, item: str | list[str]) -> list[str]:
        return [item] if isinstance(item, str) else item

    @model_validator(mode="after")
    def check_fields(self) -> "Query":
        names = [field.name for field in self.fields]
        if duplicated := {name for name in names if names.count(name) > 1}:
            raise ValueError(f"field({', '.join(sorted(duplicated))}) is duplicated")
        dedup_specs(self.fields)
        return self

    @model_validator(mode="after")
    def check_params(self) -> "Query":
        targets = list(self.params.values())
        if missing := sorted(set(targets) - self.args.keys()):
            raise ValueError(f"params target({', '.join(missing)}) is not in args")
        if duplicated := sorted({t for t in targets if targets.count(t) > 1}):
            raise ValueError(f"params target({', '.join(duplicated)}) is duplicated")
        if clashed := sorted(self.params.keys() & (self.args.keys() - set(targets))):
            raise ValueError(f"params({', '.join(clashed)}) clashes with args")
        return self

    @property
    def arg_names(self) -> dict[str, str]:
        renamed = {key: name for name, key in self.params.items()}
        return {renamed.get(key, key): key for key in self.args}

    @property
    def specs(self) -> list[PathSpec]:
        return list(dedup_specs(self.fields).values())


SECTIONS = ("general", "cluster", "credentials", "modules", "probes", "queries")

CLUSTER_SELF_ENV = "JUNOS_EXPORTER_CLUSTER_SELF"

OVERLAY_LOCATIONS = ("config.yml", "~/.junos-exporter/config.yml")


def load(path: str) -> dict:
    try:
        with open(path) as f:
            config = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        sys.exit(f"failed to load config file({path}).\n{e}")

    if not isinstance(config, dict):
        sys.exit(f"failed to load config file({path}).\nroot is not a mapping.")

    for section, value in config.items():
        if section not in SECTIONS:
            sys.exit(
                f"failed to load config file({path}).\nsection({section}) is unknown."
            )
        if value is not None and not isinstance(value, dict):
            sys.exit(
                f"failed to load config file({path}).\nsection({section}) is not a mapping."
            )
    return config


def merge(base: dict, overlay: dict) -> dict:
    merged = {section: dict(value or {}) for section, value in base.items()}
    for section, value in overlay.items():
        if value:
            merged.setdefault(section, {}).update(value)
    return merged


def find_overlay() -> str:
    found = [
        path
        for path in (os.path.expanduser(p) for p in OVERLAY_LOCATIONS)
        if os.path.isfile(path)
    ]
    if not found:
        logger.warning(
            f"Config file({' or '.join(OVERLAY_LOCATIONS)}) is not found. "
            "Running with the bundled default settings"
        )
        return ""
    for path in found[1:]:
        logger.info(f"Config file({path}) is ignored because {found[0]} is used")
    return found[0]


class Config:
    def __init__(self) -> None:
        config = load(str(files("junos_exporter").joinpath("config.yml")))
        if overlay := find_overlay():
            config = merge(config, load(overlay))

        try:
            self.general = General(**config["general"])
            self.peers = Cluster(**(config.get("cluster") or {})).peers
            self.cluster_self = os.environ.get(CLUSTER_SELF_ENV, "").rstrip("/")
            if (self.peers or self.cluster_self) and (
                self.cluster_self not in self.peers
            ):
                sys.exit(
                    f"failed to load config file.\n--cluster-self({self.cluster_self}) is not in cluster peers({', '.join(self.peers)})"
                )
            self.credentials = {
                name: Credential.model_validate(credential)
                for name, credential in config["credentials"].items()
            }
            for name, credential in self.credentials.items():
                if credential.proxy_jump is None:
                    continue
                jump = self.credentials.get(credential.proxy_jump.credential)
                if jump is None:
                    sys.exit(
                        f"failed to load config file.\ncredential({name})\nproxy_jump credential({credential.proxy_jump.credential}) is not defined in credentials"
                    )
                if jump.proxy_jump is not None:
                    sys.exit(
                        f"failed to load config file.\ncredential({name})\nproxy_jump credential({credential.proxy_jump.credential}) must not have proxy_jump"
                    )
            self.modules: dict[str, Module] = {}
            for name, module in config["modules"].items():
                try:
                    self.modules[name] = Module.model_validate(
                        module,
                        context={
                            "credentials": self.credentials,
                            "probes": config["probes"],
                            "queries": config.get("queries") or {},
                        },
                    )
                except ValidationError as e:
                    sys.exit(f"failed to load config file.\nmodule({name})\n{e}")
            self.probes: dict[str, Probe] = {}
            for name, probe in config["probes"].items():
                try:
                    self.probes[name] = Probe(**probe)
                except ValidationError as e:
                    sys.exit(f"failed to load config file.\nprobe({name})\n{e}")
            self.queries: dict[str, Query] = {}
            for name, query in (config.get("queries") or {}).items():
                try:
                    self.queries[name] = Query(**query)
                except ValidationError as e:
                    sys.exit(f"failed to load config file.\nquery({name})\n{e}")
        except ValidationError as e:
            sys.exit(f"failed to load config file.\n{e}")
        except KeyError as e:
            sys.exit(f"failed to load config file.\nsection({e}) is not found.")

    @property
    def prefix(self) -> str:
        return self.general.prefix

    @property
    def timeout(self) -> int:
        return self.general.timeout

    @property
    def timeout_socket(self) -> int:
        return self.general.timeout_socket

    @property
    def timeout_forward(self) -> int:
        return self.general.timeout_forward

    @property
    def probe_cache_ttl(self) -> int:
        return self.general.probe_cache_ttl

    @property
    def query_rate_limit(self) -> int:
        return self.general.query_rate_limit
