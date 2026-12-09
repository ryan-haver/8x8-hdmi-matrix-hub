"""Pure validation and resolution for the multi-matrix registry v1.

This module implements the loader-side rules of
``docs/api/MULTI_MATRIX_REGISTRY_V1.md``: the structural checks that mirror
``docs/api/multi-matrix-registry.schema.json`` and the ordered semantic passes
that the schema cannot express. It also resolves the configured default, an
explicit device and a legacy alias against a validated registry.

Everything here is pure. Nothing reads or writes files, touches the network,
talks to a device, activates a migration or registers a route. The structural
checks are hand-written so the core package keeps running without the
dev-only ``jsonschema`` dependency; the test suite cross-checks them against
the published schema.

Validation happens in three layers, each of which raises a typed error:

1. :class:`RegistrySchemaError` - the registry document breaks the closed v1
   shape (unknown or missing keys, wrong version, lexical formats, tombstone
   binding rule, exact repeated items).
2. :class:`TargetCatalogError` - a target descriptor supplied by the caller is
   malformed. The catalog is the validated candidate or active generation; the
   registry never supplies target ownership itself.
3. :class:`RegistrySemanticError` - one of the seven ordered semantic rules
   fails. Each rule is evaluated across the whole registry before the next, so
   the reported code and detail do not depend on record order.

Resolution never chooses another device. A tombstoned, unbound, unverified,
offline or unobserved device yields a typed failure, and an alias failure never
falls through to the default.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = [
    "BINDING_KINDS",
    "LEGACY_NAMESPACES",
    "LIFECYCLES",
    "REGISTRY_SCHEMA_VERSION",
    "SEMANTIC_RULE_ORDER",
    "Binding",
    "Device",
    "LegacyAlias",
    "MigrationMarker",
    "Observation",
    "Registry",
    "RegistryError",
    "RegistrySchemaError",
    "RegistrySemanticError",
    "Resolution",
    "ResolutionCode",
    "ResolutionPath",
    "TargetCatalogError",
    "TargetDescriptor",
    "check_registry_semantics",
    "is_identifier",
    "parse_registry",
    "parse_target_catalog",
    "resolve_default",
    "resolve_device",
    "resolve_legacy_alias",
    "validate_registry",
]

REGISTRY_SCHEMA_VERSION = 1

LIFECYCLE_REGISTERED = "registered"
LIFECYCLE_TOMBSTONED = "tombstoned"
LIFECYCLES = frozenset({LIFECYCLE_REGISTERED, LIFECYCLE_TOMBSTONED})
BINDING_KINDS = frozenset({"operator", "verified_hardware"})
LEGACY_NAMESPACES = frozenset(
    {
        "profiles",
        "scenes",
        "macros",
        "shortcuts",
        "triggers",
        "unfolded_circle",
        "home_assistant",
    }
)

# Semantic error codes, in the order the passes run.
SEMANTIC_RULE_ORDER = (
    "duplicate_device_id",
    "duplicate_binding_evidence",
    "unknown_default_device",
    "duplicate_legacy_alias",
    "unknown_alias_device",
    "unknown_alias_target",
    "alias_target_device_mismatch",
)

_REGISTRY_KEYS = frozenset(
    {
        "schema_version",
        "installation_id",
        "devices",
        "default_device_id",
        "legacy_aliases",
        "migration",
    }
)
_DEVICE_KEYS = frozenset({"device_id", "model_id", "lifecycle", "binding"})
_BINDING_KEYS = frozenset({"kind", "evidence_id"})
_ALIAS_KEYS = frozenset({"namespace", "external_id", "device_id", "target_id"})
_MIGRATION_KEYS = frozenset({"generation_id", "source_digest"})
_TARGET_KEYS = frozenset({"namespace", "target_id", "installation_id", "generation_id", "device_id"})

# ``re.fullmatch`` anchors at the true end of the string, so a trailing newline
# is rejected exactly as the schema's ``(?![\s\S])`` look-ahead requires.
_IDENTIFIER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


# =============================================================================
# Errors
# =============================================================================


class RegistryError(ValueError):
    """Base class for typed registry failures; ``code`` is machine-readable."""

    code: str = "registry_invalid"

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class RegistrySchemaError(RegistryError):
    """The registry document violates the closed v1 schema shape."""

    def __init__(self, path: str, detail: str) -> None:
        super().__init__("registry_schema_invalid", f"{path}: {detail}")
        self.path = path


class TargetCatalogError(RegistryError):
    """A caller-supplied target descriptor is malformed."""

    def __init__(self, path: str, detail: str) -> None:
        super().__init__("target_catalog_invalid", f"{path}: {detail}")
        self.path = path


class RegistrySemanticError(RegistryError):
    """A semantic rule failed; ``code`` is one of :data:`SEMANTIC_RULE_ORDER`."""

    def __init__(self, code: str, detail: str) -> None:
        if code not in SEMANTIC_RULE_ORDER:
            raise ValueError(f"unknown semantic rule {code!r}")
        super().__init__(code, detail)


# =============================================================================
# Records
# =============================================================================


@dataclass(frozen=True)
class Binding:
    kind: str
    evidence_id: str


@dataclass(frozen=True)
class Device:
    device_id: str
    model_id: str
    lifecycle: str
    binding: Binding | None

    @property
    def tombstoned(self) -> bool:
        return self.lifecycle == LIFECYCLE_TOMBSTONED


@dataclass(frozen=True)
class LegacyAlias:
    namespace: str
    external_id: str
    device_id: str
    target_id: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.namespace, self.external_id)


@dataclass(frozen=True)
class MigrationMarker:
    generation_id: str
    source_digest: str


@dataclass(frozen=True)
class TargetDescriptor:
    """One target of the validated catalog; ``device_id`` None = no single owner."""

    namespace: str
    target_id: str
    installation_id: str
    generation_id: str | None
    device_id: str | None


@dataclass(frozen=True)
class Registry:
    """A parsed registry.

    Devices are held sorted by ``device_id`` and aliases by
    ``(namespace, external_id)``, so record order in the source document has no
    effect on equality. Only :func:`validate_registry` establishes that the
    semantic rules hold; :func:`parse_registry` alone checks shape.
    """

    installation_id: str
    devices: tuple[Device, ...]
    default_device_id: str | None
    legacy_aliases: tuple[LegacyAlias, ...]
    migration: MigrationMarker | None
    schema_version: int = REGISTRY_SCHEMA_VERSION
    # Set only by validate_registry(); not a constructor argument and ignored by
    # equality, so a parsed or hand-built registry can never be resolved.
    _validated: bool = field(default=False, init=False, compare=False, repr=False)

    @property
    def generation_id(self) -> str | None:
        """Committed generation; None for a starting registry with no marker."""
        return None if self.migration is None else self.migration.generation_id

    def device(self, device_id: str) -> Device | None:
        """Return the unique device with this ID, or None.

        On a registry that has not passed the semantic rules this returns None
        for a duplicated ID rather than picking one of the records.
        """
        matches = [d for d in self.devices if d.device_id == device_id]
        return matches[0] if len(matches) == 1 else None

    def legacy_alias(self, namespace: str, external_id: str) -> LegacyAlias | None:
        """Exact (unfolded) alias lookup; None when absent or ambiguous."""
        matches = [a for a in self.legacy_aliases if a.namespace == namespace and a.external_id == external_id]
        return matches[0] if len(matches) == 1 else None


# =============================================================================
# Structural (schema-equivalent) parsing
# =============================================================================


def is_identifier(value: object) -> bool:
    """True for the conservative ASCII internal identifier grammar."""
    return isinstance(value, str) and _IDENTIFIER_RE.fullmatch(value) is not None


def _fail(path: str, detail: str) -> RegistrySchemaError:
    return RegistrySchemaError(path, detail)


def _closed_object(value: object, keys: frozenset[str], path: str, error: type[RegistryError]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise error(path, "must be an object")
    for key in value:
        if not isinstance(key, str):
            raise error(path, f"has a non-string key {key!r}")
    present = set(value)
    missing = sorted(keys - present)
    if missing:
        raise error(path, f"is missing {', '.join(missing)}")
    extra = sorted(present - keys)
    if extra:
        raise error(path, f"has unknown keys {', '.join(extra)}")
    return value


def _identifier(value: object, path: str, error: type[RegistryError]) -> str:
    if not is_identifier(value):
        raise error(path, "must be a lowercase ASCII identifier of 1-64 characters")
    assert isinstance(value, str)
    return value


def _optional_identifier(value: object, path: str, error: type[RegistryError]) -> str | None:
    return None if value is None else _identifier(value, path, error)


def _enum(value: object, allowed: frozenset[str], path: str, error: type[RegistryError]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise error(path, f"must be one of {', '.join(sorted(allowed))}")
    return value


def _array(value: object, path: str) -> list[Any]:
    # JSON arrays only: a tuple, string or mapping is not an array.
    if not isinstance(value, list):
        raise _fail(path, "must be an array")
    return value


def _schema_version(value: object) -> int:
    # JSON Schema ``integer`` admits 1.0 but never a boolean.
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _fail("$.schema_version", "must be the integer 1")
    if value != REGISTRY_SCHEMA_VERSION:
        raise _fail(
            "$.schema_version",
            f"version {value!r} is not supported; it is never downgraded",
        )
    return REGISTRY_SCHEMA_VERSION


def _parse_binding(value: object, path: str) -> Binding | None:
    if value is None:
        return None
    obj = _closed_object(value, _BINDING_KEYS, path, RegistrySchemaError)
    return Binding(
        kind=_enum(obj["kind"], BINDING_KINDS, f"{path}.kind", RegistrySchemaError),
        evidence_id=_identifier(obj["evidence_id"], f"{path}.evidence_id", RegistrySchemaError),
    )


def _parse_device(value: object, path: str) -> Device:
    obj = _closed_object(value, _DEVICE_KEYS, path, RegistrySchemaError)
    device_id = _identifier(obj["device_id"], f"{path}.device_id", RegistrySchemaError)
    model_id = _identifier(obj["model_id"], f"{path}.model_id", RegistrySchemaError)
    lifecycle = _enum(obj["lifecycle"], LIFECYCLES, f"{path}.lifecycle", RegistrySchemaError)
    binding = _parse_binding(obj["binding"], f"{path}.binding")
    if lifecycle == LIFECYCLE_TOMBSTONED and binding is not None:
        raise _fail(f"{path}.binding", "a tombstoned device must have a null binding")
    return Device(device_id, model_id, lifecycle, binding)


def _parse_alias(value: object, path: str) -> LegacyAlias:
    obj = _closed_object(value, _ALIAS_KEYS, path, RegistrySchemaError)
    external_id = obj["external_id"]
    # Preserved verbatim: no case folding, trimming or identifier grammar.
    if not isinstance(external_id, str) or len(external_id) < 1:
        raise _fail(f"{path}.external_id", "must be a non-empty string")
    return LegacyAlias(
        namespace=_enum(obj["namespace"], LEGACY_NAMESPACES, f"{path}.namespace", RegistrySchemaError),
        external_id=external_id,
        device_id=_identifier(obj["device_id"], f"{path}.device_id", RegistrySchemaError),
        target_id=_identifier(obj["target_id"], f"{path}.target_id", RegistrySchemaError),
    )


def _parse_migration(value: object) -> MigrationMarker | None:
    if value is None:
        return None
    obj = _closed_object(value, _MIGRATION_KEYS, "$.migration", RegistrySchemaError)
    digest = obj["source_digest"]
    if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
        raise _fail("$.migration.source_digest", "must be a lowercase SHA-256 digest")
    return MigrationMarker(
        generation_id=_identifier(obj["generation_id"], "$.migration.generation_id", RegistrySchemaError),
        source_digest=digest,
    )


def _reject_repeated_items(items: Iterable[object], path: str) -> None:
    # Schema ``uniqueItems``: exact repeated objects. Items are already parsed
    # into frozen records of strings, so record equality is JSON equality.
    seen: set[object] = set()
    for item in items:
        if item in seen:
            raise _fail(path, "contains an exact repeated item")
        seen.add(item)


def parse_registry(document: object) -> Registry:
    """Check the closed v1 shape and return a registry in canonical order.

    Raises :class:`RegistrySchemaError`. Semantic rules are not checked here.
    """
    obj = _closed_object(document, _REGISTRY_KEYS, "$", RegistrySchemaError)
    _schema_version(obj["schema_version"])
    installation_id = _identifier(obj["installation_id"], "$.installation_id", RegistrySchemaError)
    devices = [
        _parse_device(item, f"$.devices[{index}]") for index, item in enumerate(_array(obj["devices"], "$.devices"))
    ]
    _reject_repeated_items(devices, "$.devices")
    default_device_id = _optional_identifier(obj["default_device_id"], "$.default_device_id", RegistrySchemaError)
    aliases = [
        _parse_alias(item, f"$.legacy_aliases[{index}]")
        for index, item in enumerate(_array(obj["legacy_aliases"], "$.legacy_aliases"))
    ]
    _reject_repeated_items(aliases, "$.legacy_aliases")
    migration = _parse_migration(obj["migration"])
    return Registry(
        installation_id=installation_id,
        devices=tuple(sorted(devices, key=_device_sort_key)),
        default_device_id=default_device_id,
        legacy_aliases=tuple(sorted(aliases, key=_alias_sort_key)),
        migration=migration,
    )


def _device_sort_key(device: Device) -> tuple[str, str, str, str, str]:
    binding = device.binding
    return (
        device.device_id,
        device.model_id,
        device.lifecycle,
        "" if binding is None else binding.kind,
        "" if binding is None else binding.evidence_id,
    )


def _alias_sort_key(alias: LegacyAlias) -> tuple[str, str, str, str]:
    return (alias.namespace, alias.external_id, alias.device_id, alias.target_id)


def parse_target_catalog(entries: object) -> tuple[TargetDescriptor, ...]:
    """Check target descriptor shape; raises :class:`TargetCatalogError`."""
    if not isinstance(entries, list | tuple):
        raise TargetCatalogError("$", "must be an array of target descriptors")
    parsed: list[TargetDescriptor] = []
    for index, entry in enumerate(entries):
        path = f"$[{index}]"
        if isinstance(entry, TargetDescriptor):
            entry = {
                "namespace": entry.namespace,
                "target_id": entry.target_id,
                "installation_id": entry.installation_id,
                "generation_id": entry.generation_id,
                "device_id": entry.device_id,
            }
        obj = _closed_object(entry, _TARGET_KEYS, path, TargetCatalogError)
        parsed.append(
            TargetDescriptor(
                namespace=_enum(
                    obj["namespace"],
                    LEGACY_NAMESPACES,
                    f"{path}.namespace",
                    TargetCatalogError,
                ),
                target_id=_identifier(obj["target_id"], f"{path}.target_id", TargetCatalogError),
                installation_id=_identifier(obj["installation_id"], f"{path}.installation_id", TargetCatalogError),
                generation_id=_optional_identifier(obj["generation_id"], f"{path}.generation_id", TargetCatalogError),
                device_id=_optional_identifier(obj["device_id"], f"{path}.device_id", TargetCatalogError),
            )
        )
    return tuple(parsed)


# =============================================================================
# Semantic passes
# =============================================================================


def _first(values: Iterable[str]) -> str:
    # The smallest offending key keeps the detail independent of record order.
    return min(values)


def _show_key(key: tuple[str, str]) -> str:
    return f"{key[0]}/{key[1]!r}"


def check_registry_semantics(registry: Registry, targets: Iterable[TargetDescriptor]) -> None:
    """Run the seven semantic rules in contract order.

    Each rule runs over the whole registry before the next, and the first
    failing rule raises :class:`RegistrySemanticError`. ``targets`` must already
    be parsed (see :func:`parse_target_catalog`); they alone decide target scope
    and ownership.
    """
    catalog = tuple(targets)
    device_counts = Counter(d.device_id for d in registry.devices)
    device_ids = set(device_counts)

    # 1. Duplicate device ID.
    duplicated = [i for i, n in device_counts.items() if n > 1]
    if duplicated:
        raise RegistrySemanticError("duplicate_device_id", f"device {_first(duplicated)!r} appears more than once")

    # 2. Duplicate live binding evidence, regardless of binding kind.
    evidence_counts = Counter(d.binding.evidence_id for d in registry.devices if d.binding is not None)
    duplicated = [e for e, n in evidence_counts.items() if n > 1]
    if duplicated:
        raise RegistrySemanticError(
            "duplicate_binding_evidence",
            f"evidence {_first(duplicated)!r} binds more than one device",
        )

    # 3. Default outside this registry. A tombstoned default is still inside.
    default = registry.default_device_id
    if default is not None and default not in device_ids:
        raise RegistrySemanticError("unknown_default_device", f"default {default!r} is not a device here")

    # 4. Duplicate alias key: the exact (namespace, external_id) pair.
    alias_counts = Counter(a.key for a in registry.legacy_aliases)
    duplicated_keys = [k for k, n in alias_counts.items() if n > 1]
    if duplicated_keys:
        raise RegistrySemanticError(
            "duplicate_legacy_alias",
            f"alias {_show_key(min(duplicated_keys))} is defined more than once",
        )

    # 5. Alias owner outside this registry.
    unknown_owner = [a for a in registry.legacy_aliases if a.device_id not in device_ids]
    if unknown_owner:
        alias = min(unknown_owner, key=_alias_sort_key)
        raise RegistrySemanticError(
            "unknown_alias_device",
            f"alias {_show_key(alias.key)} names unknown device {alias.device_id!r}",
        )

    # 6. Alias target must resolve to exactly one record in this installation
    #    and committed generation; other installations or generations never count.
    generation = registry.generation_id
    resolved: list[tuple[LegacyAlias, TargetDescriptor]] = []
    unresolved: list[LegacyAlias] = []
    for alias in registry.legacy_aliases:
        matches = [
            t
            for t in catalog
            if t.namespace == alias.namespace
            and t.target_id == alias.target_id
            and t.installation_id == registry.installation_id
            and t.generation_id == generation
        ]
        if len(matches) == 1:
            resolved.append((alias, matches[0]))
        else:
            unresolved.append(alias)
    if unresolved:
        alias = min(unresolved, key=_alias_sort_key)
        raise RegistrySemanticError(
            "unknown_alias_target",
            f"alias {_show_key(alias.key)} target {alias.target_id!r} does not resolve "
            f"to one record in installation {registry.installation_id!r} "
            f"generation {generation!r}",
        )

    # 7. The resolved target needs a single owner equal to the alias device.
    mismatched = [a for a, t in resolved if t.device_id is None or t.device_id != a.device_id]
    if mismatched:
        alias = min(mismatched, key=_alias_sort_key)
        raise RegistrySemanticError(
            "alias_target_device_mismatch",
            f"alias {_show_key(alias.key)} target {alias.target_id!r} is not owned "
            f"solely by device {alias.device_id!r}",
        )


def validate_registry(document: object, targets: object) -> Registry:
    """Validate shape, the target catalog and every semantic rule.

    Raises :class:`RegistrySchemaError`, :class:`TargetCatalogError` or
    :class:`RegistrySemanticError`; there is no partial or repaired result.
    """
    registry = parse_registry(document)
    catalog = parse_target_catalog(targets)
    check_registry_semantics(registry, catalog)
    object.__setattr__(registry, "_validated", True)
    return registry


# =============================================================================
# Resolution
# =============================================================================


class Observation(StrEnum):
    """Runtime observation of a bound device, kept apart from its identity."""

    AVAILABLE = "available"
    OFFLINE = "offline"
    # Runtime revalidation of the persisted evidence or endpoint failed.
    BINDING_UNVERIFIED = "binding_unverified"


class ResolutionCode(StrEnum):
    RESOLVED = "resolved"
    DEFAULT_DEVICE_UNAVAILABLE = "default_device_unavailable"
    DEFAULT_DEVICE_TOMBSTONED = "default_device_tombstoned"
    BINDING_UNVERIFIED = "binding_unverified"
    UNKNOWN_DEVICE = "unknown_device"
    DEVICE_TOMBSTONED = "device_tombstoned"
    DEVICE_UNAVAILABLE = "device_unavailable"


class ResolutionPath(StrEnum):
    DEFAULT = "default"
    DEVICE = "device"
    LEGACY_ALIAS = "legacy_alias"


@dataclass(frozen=True)
class Resolution:
    """Outcome of one lookup.

    ``device_id`` is the persisted identity only when ``resolution`` is
    ``resolved``. ``referenced_device_id`` is the device the request named
    (also on failure, e.g. a retained tombstone) for error reporting; it is
    never a candidate for sending. A resolved identity remains subject to every
    later command guard (authority, scope, freshness, endpoint revalidation).
    """

    resolution: ResolutionCode
    path: ResolutionPath
    device_id: str | None
    referenced_device_id: str | None
    target_id: str | None = None

    @property
    def ok(self) -> bool:
        return self.resolution is ResolutionCode.RESOLVED


def _observe(observations: Mapping[str, Observation | str], device_id: str) -> Observation | None:
    if not isinstance(observations, Mapping):
        raise TypeError("observations must map device IDs to observations")
    value = observations.get(device_id)
    # A missing observation is unknown, and unknown never resolves.
    return None if value is None else Observation(value)


def _require_registry(registry: object) -> Registry:
    if not isinstance(registry, Registry) or not registry._validated:
        raise TypeError("resolution needs a Registry from validate_registry()")
    return registry


def _resolve_known(
    device: Device,
    observations: Mapping[str, Observation | str],
    path: ResolutionPath,
    *,
    tombstoned: ResolutionCode,
    unavailable: ResolutionCode,
    target_id: str | None = None,
) -> Resolution:
    def fail(code: ResolutionCode) -> Resolution:
        return Resolution(code, path, None, device.device_id, target_id)

    if device.tombstoned:
        return fail(tombstoned)
    observation = _observe(observations, device.device_id)
    if device.binding is None or observation is Observation.BINDING_UNVERIFIED:
        return fail(ResolutionCode.BINDING_UNVERIFIED)
    if observation is not Observation.AVAILABLE:
        return fail(unavailable)
    return Resolution(ResolutionCode.RESOLVED, path, device.device_id, device.device_id, target_id)


def resolve_default(registry: Registry, observations: Mapping[str, Observation | str]) -> Resolution:
    """Resolve the configured default; never substitute another device."""
    registry = _require_registry(registry)
    default = registry.default_device_id
    if default is None:
        return Resolution(ResolutionCode.DEFAULT_DEVICE_UNAVAILABLE, ResolutionPath.DEFAULT, None, None)
    device = registry.device(default)
    if device is None:
        # Unreachable on a validated registry; still fail closed.
        return Resolution(ResolutionCode.DEFAULT_DEVICE_UNAVAILABLE, ResolutionPath.DEFAULT, None, default)
    return _resolve_known(
        device,
        observations,
        ResolutionPath.DEFAULT,
        tombstoned=ResolutionCode.DEFAULT_DEVICE_TOMBSTONED,
        unavailable=ResolutionCode.DEFAULT_DEVICE_UNAVAILABLE,
    )


def resolve_device(registry: Registry, device_id: str, observations: Mapping[str, Observation | str]) -> Resolution:
    """Resolve an explicitly named device of this installation."""
    registry = _require_registry(registry)
    device = registry.device(device_id) if isinstance(device_id, str) else None
    if device is None:
        return Resolution(
            ResolutionCode.UNKNOWN_DEVICE,
            ResolutionPath.DEVICE,
            None,
            device_id if isinstance(device_id, str) else None,
        )
    return _resolve_known(
        device,
        observations,
        ResolutionPath.DEVICE,
        tombstoned=ResolutionCode.DEVICE_TOMBSTONED,
        unavailable=ResolutionCode.DEVICE_UNAVAILABLE,
    )


def resolve_legacy_alias(
    registry: Registry,
    namespace: str,
    external_id: str,
    observations: Mapping[str, Observation | str],
) -> Resolution:
    """Resolve a legacy client ID by exact namespace and external spelling.

    An aliased ID resolves only to its owning device and target; a failure on
    that device is returned as-is and never falls through to the default. A
    legacy ID with no alias keeps the established single-device behaviour and
    uses only the configured default.
    """
    registry = _require_registry(registry)
    if not isinstance(namespace, str) or namespace not in LEGACY_NAMESPACES:
        raise ValueError(f"unknown legacy namespace {namespace!r}")
    if not isinstance(external_id, str):
        raise TypeError("external_id must be the original string")
    alias = registry.legacy_alias(namespace, external_id)
    if alias is None:
        return resolve_default(registry, observations)
    device = registry.device(alias.device_id)
    if device is None:
        # Unreachable on a validated registry; still fail closed.
        return Resolution(
            ResolutionCode.UNKNOWN_DEVICE,
            ResolutionPath.LEGACY_ALIAS,
            None,
            alias.device_id,
            alias.target_id,
        )
    return _resolve_known(
        device,
        observations,
        ResolutionPath.LEGACY_ALIAS,
        tombstoned=ResolutionCode.DEVICE_TOMBSTONED,
        unavailable=ResolutionCode.DEVICE_UNAVAILABLE,
        target_id=alias.target_id,
    )
