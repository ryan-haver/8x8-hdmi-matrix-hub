"""May this caller cause these effects on this installation? A pure check (P4).

It reads only its arguments: no device, storage, clock or transport. Permission
is not permission to send; the command gate still checks binding, freshness and
ownership before each write. Existing PIN and single-matrix rules are untouched.

The rules are in ``docs/api/MULTI_MATRIX_SCENE_PERMISSIONS_V1.md``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal

Mode = Literal["standalone", "delegated", "unknown"]
Outcome = Literal["permitted", "installation_mismatch", "authority_unknown", "authority_conflict", "policy_rejected"]
#: Indexes from the root of the request's effects down to one node.
EffectPath = tuple[int, ...]

EFFECT_KINDS = frozenset({"route", "select_audio", "output_setting", "power", "cec"})


@dataclass(frozen=True)
class Authority:
    """Who owns writes now, and since which change of ownership."""

    mode: Mode
    epoch: int


@dataclass(frozen=True)
class Principal:
    """A verified caller and the only devices it may affect. No devices means no effects."""

    installation_id: str
    principal_id: str
    device_ids: frozenset[str]
    revoked: bool = False


@dataclass(frozen=True)
class Effect:
    """One change to one device. An all-outputs selector is expanded before it gets here."""

    kind: str
    device_id: str


@dataclass(frozen=True)
class EffectGroup:
    """The effects of a nested action, such as a macro inside a scene."""

    effects: tuple[EffectNode, ...]


EffectNode = Effect | EffectGroup


@dataclass(frozen=True)
class PermissionRequest:
    installation_id: str
    authority_epoch: int
    effects: tuple[EffectNode, ...]


@dataclass(frozen=True)
class Decision:
    """The outcome, and where the refused effects are when effects caused the refusal."""

    outcome: Outcome
    rejected_effects: tuple[EffectPath, ...] = ()

    @property
    def permitted(self) -> bool:
        return self.outcome == "permitted"


def check_scene_permission(
    installation_id: str, authority: Authority, principal: Principal, request: PermissionRequest
) -> Decision:
    """Permit every effect of the request, or refuse it whole. The first failing rule decides."""
    if request.installation_id != installation_id or principal.installation_id != installation_id:
        return Decision("installation_mismatch")
    if principal.revoked:  # before the authority checks, which would tell the caller about the installation
        return Decision("policy_rejected")
    if authority.mode not in ("standalone", "delegated"):
        return Decision("authority_unknown")
    if request.authority_epoch != authority.epoch:
        return Decision("authority_conflict")

    leaves = list(_leaves(request.effects))
    rejected = tuple(
        path
        for path, effect in leaves
        if effect.kind not in EFFECT_KINDS or effect.device_id not in principal.device_ids
    )
    if rejected or not leaves:
        return Decision("policy_rejected", rejected)
    return Decision("permitted")


def _leaves(effects: tuple[EffectNode, ...]) -> Iterator[tuple[EffectPath, Effect]]:
    """Every single effect with its path, in document order, however deeply it is nested."""
    stack: list[tuple[EffectPath, EffectNode]] = [((i,), node) for i, node in reversed(list(enumerate(effects)))]
    while stack:
        path, node = stack.pop()
        if isinstance(node, EffectGroup):
            stack.extend(((*path, i), child) for i, child in reversed(list(enumerate(node.effects))))
        else:
            yield path, node
