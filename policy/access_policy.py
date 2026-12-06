"""Access policy applied in code (guarantee 1: the policy decides, never the model).

Reads `dados/politica.json` and computes the accesses of a person as the union of
the `todos` block, the team block (`por_time`) and the level block (`por_nivel`),
without repetition, flagging the ones listed in `sensiveis`.
"""

import json
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from db.models import System
from env import POLICY_PATH

# Policy keys -> system that holds the resource.
_RESOURCE_KEYS: dict[str, System] = {
    "times_github": System.GITHUB,
    "canais": System.CHAT,
    "papeis_nuvem": System.CLOUD,
}


@dataclass(frozen=True)
class Access:
    """One access of a person: a resource in a system.

    For the e-mail system the resource is the e-mail address itself.
    """

    system: System
    resource: str
    sensitive: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"sistema": self.system.value, "recurso": self.resource, "sensivel": self.sensitive}


class UnknownPolicyKey(ValueError):
    """Team or level absent from the policy file."""


@lru_cache(maxsize=1)
def load_policy() -> dict[str, Any]:
    with POLICY_PATH.open(encoding="utf-8") as policy_file:
        return json.load(policy_file)


def _sensitive_set(policy: dict[str, Any]) -> set[tuple[System, str]]:
    return {
        (system, resource)
        for key, system in _RESOURCE_KEYS.items()
        for resource in policy.get("sensiveis", {}).get(key, [])
    }


def compute_admission_accesses(team: str, level: str, email: str) -> list[Access]:
    """Accesses the policy grants to a person of `team` at `level`.

    Args:
        team: Team id as in the directory (e.g. "risco").
        level: Level id (e.g. "pleno").
        email: The person's corporate e-mail (resource of the e-mail system and
            identity in the other systems).

    Raises:
        UnknownPolicyKey: the team or the level is not in the policy.
    """
    policy = load_policy()
    if team not in policy.get("por_time", {}):
        raise UnknownPolicyKey(f"team '{team}' is not in the access policy")
    if level not in policy.get("por_nivel", {}):
        raise UnknownPolicyKey(f"level '{level}' is not in the access policy")

    blocks = (policy.get("todos", {}), policy["por_time"][team], policy["por_nivel"][level])
    sensitive = _sensitive_set(policy)

    accesses: list[Access] = []
    if any(block.get("email", False) for block in blocks):
        accesses.append(Access(System.EMAIL, email))
    for key, system in _RESOURCE_KEYS.items():
        resources = dict.fromkeys(resource for block in blocks for resource in block.get(key, []))
        accesses.extend(Access(system, resource, (system, resource) in sensitive) for resource in resources)
    return accesses


def termination_scope() -> dict[System, list[str]]:
    """Every GitHub team and chat channel that appears anywhere in the policy.

    Termination revokes all of them (plus the e-mail account and every cloud
    assignment listed for the person), regardless of the person's current team.
    """
    policy = load_policy()
    blocks = [policy.get("todos", {}), *policy.get("por_time", {}).values(), *policy.get("por_nivel", {}).values()]
    return {
        _RESOURCE_KEYS[key]: list(dict.fromkeys(resource for block in blocks for resource in block.get(key, [])))
        for key in ("times_github", "canais")
    }
