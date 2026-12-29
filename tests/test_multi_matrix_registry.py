"""Registry v1 validation and resolution against the published P0 vectors.

The fixture ``tests/fixtures/multi_matrix/registry_contract_v1.json`` and the
schema ``docs/api/multi-matrix-registry.schema.json`` are read-only inputs; these
tests never write them. Everything runs offline with no device or route.
"""

from __future__ import annotations

import copy
import dataclasses
import itertools
import json
import subprocess
import sys
from pathlib import Path

import pytest

from hub.persistence.multi_matrix_registry import (
    SEMANTIC_RULE_ORDER,
    Observation,
    Registry,
    RegistrySchemaError,
    RegistrySemanticError,
    ResolutionCode,
    ResolutionPath,
    TargetCatalogError,
    TargetDescriptor,
    is_identifier,
    parse_registry,
    parse_target_catalog,
    resolve_default,
    resolve_device,
    resolve_legacy_alias,
    validate_registry,
)

pytestmark = pytest.mark.mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "multi_matrix" / "registry_contract_v1.json"
SCHEMA_PATH = ROOT / "docs" / "api" / "multi-matrix-registry.schema.json"

FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
REGISTRY_CASES = FIXTURE["registry_cases"]
DEFAULT_CASES = FIXTURE["default_cases"]
CASES_BY_ID = {case["id"]: case for case in REGISTRY_CASES}


def _outcome(document: object, targets: object) -> tuple[str, str | None, Registry | None]:
    """Classify one validation as (kind, code, registry)."""
    try:
        registry = validate_registry(document, targets)
    except RegistrySchemaError as exc:
        return ("schema", exc.code, None)
    except TargetCatalogError as exc:
        return ("catalog", exc.code, None)
    except RegistrySemanticError as exc:
        return ("semantic", exc.code, None)
    return ("valid", None, registry)


def _semantic_detail(document: object, targets: object) -> str | None:
    try:
        validate_registry(document, targets)
    except RegistrySemanticError as exc:
        return exc.detail
    except (RegistrySchemaError, TargetCatalogError):
        return None
    return None


def _valid(case_id: str) -> Registry:
    case = CASES_BY_ID[case_id]
    return validate_registry(copy.deepcopy(case["registry"]), copy.deepcopy(case["targets"]))


def _base() -> tuple[dict, list]:
    case = CASES_BY_ID["preserved_legacy_alias_spelling"]
    return copy.deepcopy(case["registry"]), copy.deepcopy(case["targets"])


# =============================================================================
# Fixture inventory
# =============================================================================


def test_fixture_inventory_is_the_published_contract():
    assert FIXTURE["contract_version"] == 1
    assert len(REGISTRY_CASES) == 25
    assert len(DEFAULT_CASES) == 5
    assert len(CASES_BY_ID) == 25
    assert len({case["id"] for case in DEFAULT_CASES}) == 5
    expected_codes = {case["expected"]["semantic_error"] for case in REGISTRY_CASES} - {None}
    assert expected_codes == set(SEMANTIC_RULE_ORDER)


# =============================================================================
# Registry/target cases
# =============================================================================


@pytest.mark.parametrize("case", REGISTRY_CASES, ids=[c["id"] for c in REGISTRY_CASES])
def test_registry_case_matches_expected(case):
    document = copy.deepcopy(case["registry"])
    targets = copy.deepcopy(case["targets"])
    expected = case["expected"]

    if not expected["schema_valid"]:
        assert expected["semantic_error"] is None
        with pytest.raises(RegistrySchemaError) as info:
            parse_registry(document)
        assert info.value.code == "registry_schema_invalid"
        with pytest.raises(RegistrySchemaError):
            validate_registry(document, targets)
        return

    parse_registry(document)  # structurally valid
    if expected["semantic_error"] is None:
        registry = validate_registry(document, targets)
        assert registry.installation_id == document["installation_id"]
        assert registry.default_device_id == document["default_device_id"]
    else:
        with pytest.raises(RegistrySemanticError) as info:
            validate_registry(document, targets)
        assert info.value.code == expected["semantic_error"]


def _orders(items: list) -> list[list]:
    """Every ordering of a small record collection, in a fixed sequence."""
    return [list(order) for order in itertools.permutations(items)]


@pytest.mark.parametrize("case", REGISTRY_CASES, ids=[c["id"] for c in REGISTRY_CASES])
def test_record_order_never_changes_the_outcome(case):
    document = case["registry"]
    reference_kind, reference_code, reference_registry = _outcome(
        copy.deepcopy(document), copy.deepcopy(case["targets"])
    )
    reference_detail = _semantic_detail(copy.deepcopy(document), copy.deepcopy(case["targets"]))
    checked = 0
    for devices in _orders(document["devices"]):
        for aliases in _orders(document["legacy_aliases"]):
            for targets in _orders(case["targets"]):
                permuted = copy.deepcopy(document)
                permuted["devices"] = copy.deepcopy(devices)
                permuted["legacy_aliases"] = copy.deepcopy(aliases)
                kind, code, registry = _outcome(permuted, copy.deepcopy(targets))
                assert (kind, code) == (reference_kind, reference_code)
                assert registry == reference_registry
                assert _semantic_detail(permuted, copy.deepcopy(targets)) == reference_detail
                checked += 1
    assert checked >= 2


def test_fixture_is_not_mutated_by_validation():
    before = FIXTURE_PATH.read_bytes()
    pristine = json.loads(before.decode("utf-8"))
    for case in REGISTRY_CASES:
        _outcome(case["registry"], case["targets"])
    assert {"registry_cases": REGISTRY_CASES, "default_cases": DEFAULT_CASES} == {
        "registry_cases": pristine["registry_cases"],
        "default_cases": pristine["default_cases"],
    }
    assert FIXTURE_PATH.read_bytes() == before


# =============================================================================
# Semantic pass ordering
# =============================================================================


def _all_rules_broken() -> tuple[dict, list]:
    """A registry that breaks every semantic rule at once."""
    document, targets = _base()
    document["devices"].append(
        {"device_id": "matrix-a", "model_id": "bk404", "lifecycle": "registered", "binding": None}
    )  # rule 1
    document["devices"][1]["binding"]["evidence_id"] = "evidence-a"  # rule 2 (other kind)
    document["default_device_id"] = "matrix-elsewhere"  # rule 3
    document["legacy_aliases"].append(
        {"namespace": "scenes", "external_id": "Scene_OLD.7", "device_id": "matrix-b", "target_id": "scene-7b"}
    )  # rule 4
    document["legacy_aliases"].append(
        {"namespace": "macros", "external_id": "m1", "device_id": "matrix-gone", "target_id": "macro-1"}
    )  # rule 5
    document["legacy_aliases"].append(
        {"namespace": "triggers", "external_id": "t1", "device_id": "matrix-a", "target_id": "trigger-x"}
    )  # rule 6
    document["legacy_aliases"].append(
        {"namespace": "profiles", "external_id": "p1", "device_id": "matrix-b", "target_id": "profile-1"}
    )  # rule 7: owned by matrix-a
    targets += [
        {
            "namespace": "scenes",
            "target_id": "scene-7b",
            "installation_id": "bench-a",
            "generation_id": "generation-1",
            "device_id": "matrix-b",
        },
        {
            "namespace": "macros",
            "target_id": "macro-1",
            "installation_id": "bench-a",
            "generation_id": "generation-1",
            "device_id": "matrix-b",
        },
        {
            "namespace": "profiles",
            "target_id": "profile-1",
            "installation_id": "bench-a",
            "generation_id": "generation-1",
            "device_id": "matrix-a",
        },
    ]
    return document, targets


_FIXES = [
    lambda d: d["devices"].pop(),
    lambda d: d["devices"][1]["binding"].update(evidence_id="binding-b"),
    lambda d: d.update(default_device_id="matrix-a"),
    lambda d: d["legacy_aliases"].pop(2),
    lambda d: d["legacy_aliases"].pop(2),
    lambda d: d["legacy_aliases"].pop(2),
    lambda d: d["legacy_aliases"].pop(2),
]


def test_semantic_rules_report_in_contract_order():
    document, targets = _all_rules_broken()
    seen = []
    for fix in _FIXES:
        kind, code, _ = _outcome(copy.deepcopy(document), copy.deepcopy(targets))
        assert kind == "semantic"
        seen.append(code)
        fix(document)
    assert tuple(seen) == SEMANTIC_RULE_ORDER
    assert _outcome(document, targets)[0] == "valid"


def test_each_semantic_stage_is_independent_of_record_order():
    """At every stage of the multi-violation registry, any record order reports
    the same first rule and the same offending record."""
    document, targets = _all_rules_broken()
    for code, fix in zip(SEMANTIC_RULE_ORDER, _FIXES, strict=True):
        expected = _semantic_detail(copy.deepcopy(document), copy.deepcopy(targets))
        device_orders = _orders(document["devices"])
        target_orders = [targets, list(reversed(targets))]
        for index, aliases in enumerate(_orders(document["legacy_aliases"])):
            permuted = copy.deepcopy(document)
            permuted["legacy_aliases"] = copy.deepcopy(aliases)
            permuted["devices"] = copy.deepcopy(device_orders[index % len(device_orders)])
            with pytest.raises(RegistrySemanticError) as info:
                validate_registry(permuted, copy.deepcopy(target_orders[index % 2]))
            assert info.value.code == code
            assert info.value.detail == expected
        fix(document)


def test_evidence_is_unique_regardless_of_binding_kind():
    document, targets = _base()
    document["devices"][1]["binding"] = {"kind": "operator", "evidence_id": "evidence-a"}
    with pytest.raises(RegistrySemanticError) as info:
        validate_registry(document, targets)
    assert info.value.code == "duplicate_binding_evidence"


def test_tombstoned_default_is_inside_the_registry():
    registry = _valid("tombstone_keeps_default_and_aliases")
    assert registry.default_device_id == "matrix-a"
    assert registry.device("matrix-a").tombstoned


def test_ambiguous_target_record_does_not_resolve():
    document, targets = _base()
    targets.append(copy.deepcopy(targets[0]))
    with pytest.raises(RegistrySemanticError) as info:
        validate_registry(document, targets)
    assert info.value.code == "unknown_alias_target"


def test_starting_registry_ignores_committed_generation_targets():
    case = CASES_BY_ID["starting_registry_resolves_same_scope_target"]
    targets = copy.deepcopy(case["targets"])
    for target in targets:
        target["generation_id"] = "generation-1"
    with pytest.raises(RegistrySemanticError) as info:
        validate_registry(copy.deepcopy(case["registry"]), targets)
    assert info.value.code == "unknown_alias_target"


def test_alias_cannot_supply_target_ownership():
    """Target ownership comes only from the catalog, never from the alias."""
    document, targets = _base()
    targets[0]["device_id"] = "matrix-b"
    with pytest.raises(RegistrySemanticError) as info:
        validate_registry(document, targets)
    assert info.value.code == "alias_target_device_mismatch"


# =============================================================================
# Structural layer: parity with the published schema
# =============================================================================


def _mutations() -> list[tuple[str, dict]]:
    base, _ = _base()
    out: list[tuple[str, dict]] = []

    def add(name, fn):
        doc = copy.deepcopy(base)
        fn(doc)
        out.append((name, doc))

    add("unchanged", lambda d: None)
    add("extra_top_key", lambda d: d.update(endpoint="10.0.0.1"))
    add("missing_migration", lambda d: d.pop("migration"))
    add("bool_version", lambda d: d.update(schema_version=True))
    add("float_version", lambda d: d.update(schema_version=1.0))
    add("string_version", lambda d: d.update(schema_version="1"))
    add("zero_version", lambda d: d.update(schema_version=0))
    add("id_64_chars", lambda d: d.update(installation_id="a" * 64))
    add("id_65_chars", lambda d: d.update(installation_id="a" * 65))
    add("id_leading_hyphen", lambda d: d.update(installation_id="-bench"))
    add("id_leading_underscore", lambda d: d.update(installation_id="_bench"))
    add("id_unicode_digit", lambda d: d.update(installation_id="bench-١"))
    add("id_empty", lambda d: d.update(installation_id=""))
    add("id_not_string", lambda d: d.update(installation_id=7))
    add("default_null", lambda d: d.update(default_device_id=None))
    add("default_trailing_newline", lambda d: d.update(default_device_id="matrix-a\n"))
    add("devices_not_array", lambda d: d.update(devices={}))
    add("devices_empty", lambda d: d.update(devices=[]))
    add("device_extra_key", lambda d: d["devices"][0].update(address="10.0.0.1"))
    add("device_missing_binding", lambda d: d["devices"][0].pop("binding"))
    add("device_unknown_lifecycle", lambda d: d["devices"][0].update(lifecycle="retired"))
    add("device_model_uppercase", lambda d: d["devices"][0].update(model_id="BK808"))
    add("binding_unknown_kind", lambda d: d["devices"][0]["binding"].update(kind="label"))
    add("binding_extra_key", lambda d: d["devices"][0]["binding"].update(host="x"))
    add("binding_evidence_newline", lambda d: d["devices"][0]["binding"].update(evidence_id="e\n"))
    add("binding_not_object", lambda d: d["devices"][0].update(binding="evidence-a"))
    add("tombstone_null_binding", lambda d: d["devices"][0].update(lifecycle="tombstoned", binding=None))
    add("tombstone_with_binding", lambda d: d["devices"][0].update(lifecycle="tombstoned"))
    add("exact_duplicate_device", lambda d: d["devices"].append(copy.deepcopy(d["devices"][0])))
    add("exact_duplicate_alias", lambda d: d["legacy_aliases"].append(copy.deepcopy(d["legacy_aliases"][0])))
    add("alias_unknown_namespace", lambda d: d["legacy_aliases"][0].update(namespace="routes"))
    add("alias_empty_external", lambda d: d["legacy_aliases"][0].update(external_id=""))
    add("alias_external_raw_spelling", lambda d: d["legacy_aliases"][0].update(external_id=" Scène OLD/7\n"))
    add("alias_external_not_string", lambda d: d["legacy_aliases"][0].update(external_id=7))
    add("alias_target_uppercase", lambda d: d["legacy_aliases"][0].update(target_id="Scene-7"))
    add("alias_extra_key", lambda d: d["legacy_aliases"][0].update(global_scope=True))
    add("migration_null", lambda d: d.update(migration=None))
    add("migration_digest_uppercase", lambda d: d["migration"].update(source_digest="A" * 64))
    add("migration_digest_short", lambda d: d["migration"].update(source_digest="a" * 63))
    add("migration_digest_newline", lambda d: d["migration"].update(source_digest="a" * 64 + "\n"))
    add("migration_extra_key", lambda d: d["migration"].update(written_at="now"))
    add("migration_bad_generation", lambda d: d["migration"].update(generation_id="Gen 1"))
    return out


SCHEMA_DOCUMENTS = [(c["id"], c["registry"]) for c in REGISTRY_CASES] + _mutations()


def _structurally_valid(document: object) -> bool:
    try:
        parse_registry(copy.deepcopy(document))
    except RegistrySchemaError:
        return False
    return True


@pytest.mark.parametrize("name,document", SCHEMA_DOCUMENTS, ids=[n for n, _ in SCHEMA_DOCUMENTS])
def test_structural_checks_match_published_schema(name, document):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    assert _structurally_valid(document) == validator.is_valid(document)


def test_structural_expectations_without_jsonschema():
    verdicts = {name: _structurally_valid(doc) for name, doc in _mutations()}
    accepted = {
        "unchanged",
        "float_version",
        "id_64_chars",
        "default_null",
        "devices_empty",
        "tombstone_null_binding",
        "alias_external_raw_spelling",
        "migration_null",
    }
    assert {name for name, ok in verdicts.items() if ok} == accepted


def test_future_version_is_rejected_not_downgraded():
    document, _ = _base()
    document["schema_version"] = 2
    with pytest.raises(RegistrySchemaError) as info:
        parse_registry(document)
    assert "never downgraded" in info.value.detail
    assert document["schema_version"] == 2


def test_identifier_grammar():
    assert is_identifier("a")
    assert is_identifier("0-a_b")
    assert not is_identifier("a\n")
    assert not is_identifier("A")
    assert not is_identifier(None)


def test_target_catalog_shape_is_closed():
    document, targets = _base()
    for mutate in (
        lambda t: t.update(owner_hint="matrix-a"),
        lambda t: t.pop("generation_id"),
        lambda t: t.update(namespace="routes"),
        lambda t: t.update(target_id="Scene-7"),
        lambda t: t.update(device_id=""),
    ):
        broken = copy.deepcopy(targets)
        mutate(broken[0])
        with pytest.raises(TargetCatalogError):
            validate_registry(copy.deepcopy(document), broken)
    with pytest.raises(TargetCatalogError):
        parse_target_catalog({"namespace": "scenes"})


def test_schema_errors_precede_catalog_errors():
    document, _ = _base()
    document["schema_version"] = 2
    with pytest.raises(RegistrySchemaError):
        validate_registry(document, "not a catalog")


def test_catalog_accepts_parsed_descriptors():
    document, targets = _base()
    parsed = parse_target_catalog(targets)
    assert all(isinstance(t, TargetDescriptor) for t in parsed)
    assert validate_registry(document, list(parsed)) == validate_registry(document, targets)


# =============================================================================
# Default resolution
# =============================================================================


@pytest.mark.parametrize("case", DEFAULT_CASES, ids=[c["id"] for c in DEFAULT_CASES])
def test_default_case_matches_expected(case):
    registry = _valid(case["registry_case"])
    # Every other device is available, so any fallback would be visible.
    observations = {device.device_id: Observation.AVAILABLE for device in registry.devices}
    if registry.default_device_id is not None:
        observations[registry.default_device_id] = case["availability"]
    result = resolve_default(registry, observations)
    assert result.device_id == case["expected"]["device_id"]
    assert result.resolution == case["expected"]["resolution"]
    assert result.path is ResolutionPath.DEFAULT
    assert result.ok == (case["expected"]["resolution"] == "resolved")


def test_default_without_observation_fails_closed():
    registry = _valid("preserved_legacy_alias_spelling")
    result = resolve_default(registry, {"matrix-b": "available"})
    assert result.resolution is ResolutionCode.DEFAULT_DEVICE_UNAVAILABLE
    assert result.device_id is None
    assert result.referenced_device_id == "matrix-a"


def test_default_with_failed_revalidation_is_unverified():
    registry = _valid("preserved_legacy_alias_spelling")
    result = resolve_default(registry, {"matrix-a": "binding_unverified", "matrix-b": "available"})
    assert result.resolution is ResolutionCode.BINDING_UNVERIFIED
    assert result.device_id is None


def test_tombstoned_default_ignores_any_observation():
    registry = _valid("tombstone_keeps_default_and_aliases")
    result = resolve_default(registry, {"matrix-a": "available", "matrix-b": "available"})
    assert result.resolution is ResolutionCode.DEFAULT_DEVICE_TOMBSTONED
    assert result.referenced_device_id == "matrix-a"


def test_invalid_observation_value_is_rejected():
    registry = _valid("preserved_legacy_alias_spelling")
    with pytest.raises(ValueError):
        resolve_default(registry, {"matrix-a": "online"})


def test_resolution_requires_a_validated_registry():
    with pytest.raises(TypeError):
        resolve_default(CASES_BY_ID["preserved_legacy_alias_spelling"]["registry"], {})
    # Shape-only parsing skips the semantic rules, e.g. an alias whose target
    # belongs to another device, so it must not be resolvable.
    case = CASES_BY_ID["alias_target_owned_by_other_device"]
    parsed = parse_registry(copy.deepcopy(case["registry"]))
    for call in (
        lambda r: resolve_default(r, ALL_AVAILABLE),
        lambda r: resolve_device(r, "matrix-a", ALL_AVAILABLE),
        lambda r: resolve_legacy_alias(r, "scenes", "Scene_OLD.7", ALL_AVAILABLE),
    ):
        with pytest.raises(TypeError):
            call(parsed)
    validated = _valid("preserved_legacy_alias_spelling")
    with pytest.raises(TypeError):
        resolve_default(dataclasses.replace(validated, default_device_id="matrix-b"), ALL_AVAILABLE)
    assert resolve_default(validated, ALL_AVAILABLE).ok


# =============================================================================
# Explicit device resolution
# =============================================================================


def test_explicit_device_resolution():
    registry = _valid("tombstone_keeps_default_and_aliases")
    available = {"matrix-a": "available", "matrix-b": "available"}
    assert resolve_device(registry, "matrix-b", available).device_id == "matrix-b"
    tombstoned = resolve_device(registry, "matrix-a", available)
    assert tombstoned.resolution is ResolutionCode.DEVICE_TOMBSTONED
    assert tombstoned.device_id is None
    unknown = resolve_device(registry, "Matrix-B", available)
    assert unknown.resolution is ResolutionCode.UNKNOWN_DEVICE
    assert unknown.device_id is None
    offline = resolve_device(registry, "matrix-b", {"matrix-b": "offline"})
    assert offline.resolution is ResolutionCode.DEVICE_UNAVAILABLE


def test_explicit_device_pending_binding():
    registry = _valid("registered_pending_binding")
    result = resolve_device(registry, "matrix-a", {"matrix-a": "available"})
    assert result.resolution is ResolutionCode.BINDING_UNVERIFIED
    assert result.device_id is None


# =============================================================================
# Legacy alias resolution
# =============================================================================


ALL_AVAILABLE = {"matrix-a": "available", "matrix-b": "available"}


def test_alias_resolves_exact_spelling_to_owner_and_target():
    registry = _valid("two_case_distinct_external_aliases")
    upper = resolve_legacy_alias(registry, "scenes", "Scene_OLD.7", ALL_AVAILABLE)
    lower = resolve_legacy_alias(registry, "scenes", "scene_old.7", ALL_AVAILABLE)
    assert (upper.device_id, upper.target_id, upper.path) == ("matrix-a", "scene-7", ResolutionPath.LEGACY_ALIAS)
    assert (lower.device_id, lower.target_id, lower.path) == ("matrix-b", "scene-7b", ResolutionPath.LEGACY_ALIAS)


def test_alias_spelling_is_never_folded():
    registry = _valid("preserved_legacy_alias_spelling")
    for spelling in ("scene_old.7", "SCENE_OLD.7", "Scene_OLD.7 ", "SceneOLD7", "scene-7"):
        result = resolve_legacy_alias(registry, "scenes", spelling, ALL_AVAILABLE)
        assert result.path is ResolutionPath.DEFAULT
        assert result.target_id is None
    # The namespace is part of the key.
    other = resolve_legacy_alias(registry, "macros", "Scene_OLD.7", ALL_AVAILABLE)
    assert other.path is ResolutionPath.DEFAULT


def test_unaliased_legacy_id_uses_only_the_configured_default():
    registry = _valid("no_default_configured")
    result = resolve_legacy_alias(registry, "profiles", "Living Room", ALL_AVAILABLE)
    assert result.path is ResolutionPath.DEFAULT
    assert result.resolution is ResolutionCode.DEFAULT_DEVICE_UNAVAILABLE
    assert result.device_id is None


def test_alias_to_tombstone_never_falls_through():
    registry = _valid("tombstone_keeps_default_and_aliases")
    result = resolve_legacy_alias(registry, "scenes", "Scene_OLD.7", ALL_AVAILABLE)
    assert result.resolution is ResolutionCode.DEVICE_TOMBSTONED
    assert result.path is ResolutionPath.LEGACY_ALIAS
    assert result.device_id is None
    assert result.referenced_device_id == "matrix-a"
    assert result.target_id == "scene-7"


def test_alias_with_unavailable_owner_never_uses_the_default():
    document, targets = _base()
    document["default_device_id"] = "matrix-b"
    registry = validate_registry(document, targets)
    offline = resolve_legacy_alias(registry, "shortcuts", "user.AB09", {"matrix-a": "offline", "matrix-b": "available"})
    assert offline.resolution is ResolutionCode.DEVICE_UNAVAILABLE
    assert offline.device_id is None
    missing = resolve_legacy_alias(registry, "shortcuts", "user.AB09", {"matrix-b": "available"})
    assert missing.resolution is ResolutionCode.DEVICE_UNAVAILABLE
    unverified = resolve_legacy_alias(
        registry, "shortcuts", "user.AB09", {"matrix-a": Observation.BINDING_UNVERIFIED, "matrix-b": "available"}
    )
    assert unverified.resolution is ResolutionCode.BINDING_UNVERIFIED
    assert unverified.device_id is None


def test_alias_with_pending_binding_is_unverified():
    registry = _valid("registered_pending_binding")
    result = resolve_legacy_alias(registry, "scenes", "Scene_OLD.7", ALL_AVAILABLE)
    assert result.resolution is ResolutionCode.BINDING_UNVERIFIED
    assert result.device_id is None


def test_alias_rejects_unknown_namespace():
    registry = _valid("preserved_legacy_alias_spelling")
    with pytest.raises(ValueError):
        resolve_legacy_alias(registry, "routes", "Scene_OLD.7", ALL_AVAILABLE)


# =============================================================================
# Purity
# =============================================================================


def test_module_imports_without_jsonschema():
    src = ROOT / "src"
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(src)!r})\n"
        "class Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'jsonschema' or name.startswith('jsonschema.'):\n"
        "            raise ImportError('jsonschema blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, Block())\n"
        "import hub.persistence.multi_matrix_registry as m\n"
        "assert 'jsonschema' not in sys.modules\n"
        "print(m.REGISTRY_SCHEMA_VERSION)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, timeout=60, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "1"
