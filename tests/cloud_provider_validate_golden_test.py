#!/usr/bin/env python3
"""Golden test for cloud_providers.validate_registry.

validate_registry returns a list of error messages. Their text and order are the
contract (load_registry joins them into one message that operators read), so this
test records, for a few thousand generated broken copies of a made-up registry,
exactly the list that comes back (or the exception type, where the validator
raises). The recorded lists in cloud_provider_validate_golden.json come from the
validator before it was split into one function per rule group.

  GOLDEN_WRITE=1 python3 tests/cloud_provider_validate_golden_test.py
      records the file again (only for a change meant to alter the messages)

The real registry (registry/cloud-providers.yaml) must stay valid.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import random
import unittest
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "adapters" / "cloud_providers.py"
GOLDEN = Path(__file__).with_name("cloud_provider_validate_golden.json")
SPEC = importlib.util.spec_from_file_location("cloud_providers", MODULE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"Unable to load {MODULE_PATH}")
cloud_providers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cloud_providers)


def provider(pid: str, binary: str | None, paas: bool) -> dict[str, Any]:
    """A valid made-up provider; the first one has every optional part."""
    out: dict[str, Any] = {
        "id": pid,
        "name": f"Name {pid}",
        "category": "edge-storage",
        "cli_binary": binary,
        "auth": {"env": ["MADE_UP_TOKEN"]},
        "optional_env": ["MADE_UP_ACCOUNT"],
        "capabilities": {
            "health": True,
            "inventory": True,
            "usage": False,
            "billing": False,
        },
        "adapter_status": "partial",
        "write_policy": "proposal_only",
        "paas": paas,
        "project_usage": [
            {
                "project": "made-up",
                "uses": ["storage"],
                "status": "integrated",
                "evidence": ["docs/a.md", "infra/b.py"],
                "note": "a note",
            },
            {
                "project": "made-up",
                "uses": ["pages"],
                "status": "planned",
                "evidence": ["docs/c.md"],
            },
        ],
    }
    if binary:
        out["cli_version_command"] = [binary, "--version"]
        out["cli_install"] = {"url": "https://example.test/install"}
        out["auth"]["secret_manager"] = {
            "path": "/made-up",
            "names": ["MADE_UP_TOKEN", "MADE_UP_ACCOUNT"],
        }
        out["auth"]["cli_session"] = {
            "check_command": [binary, "whoami"],
            "token_command": [binary, "token"],
        }
    if paas:
        out["health_check"] = "https://example.test/health"
        out["read_capabilities"] = ["list"]
        out["write_capabilities"] = []
    return out


def base_registry() -> dict[str, Any]:
    return {
        "schema_version": "solo-empire.cloud-providers.v1",
        "read_only_by_default": True,
        "write_entrypoint": "paas:action:propose",
        "write_actions_enabled": False,
        "providers": [
            provider("alpha", "alpha-cli", True),
            provider("beta", None, False),
            provider("gamma", "gam", False),
        ],
    }


BAD_VALUES: list[Any] = [
    None, True, False, 0, 1, 8, 61, -1, 2.5, "", " ", "x", "X_Y", "kebab-case", "Not Kebab", "https://x.test",
    "http://x.test", "/abs", "../up", "a/../b", "version", "--version", [], [""], ["x"], ["X_OK"], ["bad name"],
    ["a", 1], ["alpha-cli", "--version"], ["alpha-cli", "version"], ["alpha-cli"], ["other", "--version"],
    ["alpha-cli", "x"], {}, {"url": "https://x.test"}, {"url": "http://x.test"}, {"a": 1},
    {"health": True, "inventory": True, "usage": True, "billing": True},
    {"health": True, "inventory": True, "usage": True},
    {"health": 1, "inventory": True, "usage": True, "billing": True},
    "partial", "implemented", "planned", "control_only", "proposal_only", "direct", "integrated", "documented",
    "adapter_only", "solo-empire.cloud-providers.v1", "paas:action:propose", "docs/ok.md",
]  # fmt: skip

PROVIDER_KEYS = [
    "id", "name", "category", "cli_binary", "cli_version_command", "cli_version_timeout_seconds", "cli_install",
    "auth", "capabilities", "adapter_status", "write_policy", "paas", "health_check", "read_capabilities",
    "write_capabilities", "optional_env", "project_usage",
]  # fmt: skip
ROOT_KEYS = [
    "schema_version",
    "read_only_by_default",
    "write_entrypoint",
    "write_actions_enabled",
    "providers",
]
NESTED = [
    ("auth", "env"), ("auth", "secret_manager"), ("auth", "secret_manager", "path"),
    ("auth", "secret_manager", "names"), ("auth", "cli_session"), ("auth", "cli_session", "check_command"),
    ("auth", "cli_session", "token_command"), ("cli_install", "url"), ("capabilities", "health"),
    ("capabilities", "billing"), ("cli_version_command", 0), ("cli_version_command", 1),
    ("project_usage", 0), ("project_usage", 0, "project"), ("project_usage", 0, "uses"),
    ("project_usage", 0, "status"), ("project_usage", 0, "evidence"), ("project_usage", 0, "evidence", 1),
    ("project_usage", 0, "note"), ("project_usage", 1, "evidence"), ("project_usage", 1, "status"),
]  # fmt: skip


def at(root: Any, path: tuple[Any, ...]) -> tuple[Any, Any]:
    """The container and key a path points at, or (None, None) when it is not there."""
    node = root
    for key in path[:-1]:
        try:
            node = node[key]
        except (KeyError, IndexError, TypeError):
            return None, None
    return node, path[-1]


def mutate(root: Any, path: tuple[Any, ...], value: Any, delete: bool) -> bool:
    node, key = at(root, path)
    if node is None:
        return False
    try:
        if delete:
            del node[key]
        else:
            node[key] = copy.deepcopy(value)
    except (KeyError, IndexError, TypeError):
        return False
    return True


def paths() -> list[tuple[Any, ...]]:
    found: list[tuple[Any, ...]] = [(k,) for k in ROOT_KEYS]
    for index in range(3):
        found.append(("providers", index))
        found += [("providers", index, k) for k in PROVIDER_KEYS]
        found += [("providers", index, *p) for p in NESTED]
    return found


def label(path: tuple[Any, ...], how: str) -> str:
    return ".".join(str(p) for p in path) + f"|{how}"


def cases() -> dict[str, Any]:
    out: dict[str, Any] = {
        "root=None": None,
        "root=list": [],
        "root=text": "x",
        "root=empty": {},
        "valid": base_registry(),
    }
    for path in paths():
        # every bad value on the first provider (the one with every optional part), a sample on the others
        every = path[0] != "providers" or len(path) < 2 or path[1] == 0
        sample = BAD_VALUES if every else BAD_VALUES[::5]
        values = [("del", None)] + [(f"set{BAD_VALUES.index(v)}", v) for v in sample]
        for how, value in values:
            registry = base_registry()
            if mutate(registry, path, value, how == "del"):
                out[label(path, how)] = registry
    # a provider added twice, a provider that is not a mapping, an empty or missing list
    dup = base_registry()
    dup["providers"].append(copy.deepcopy(dup["providers"][0]))
    out["dup-provider"] = dup
    for i, value in enumerate([None, [], "x", {}, [1, 2], [None], ["x"], [[]]]):
        registry = base_registry()
        registry["providers"] = value
        out[f"providers-set{i}"] = registry
    only_bad = base_registry()
    only_bad["providers"] = [1, None, "x", []]
    out["providers-not-mappings"] = only_bad
    # several faults at once, to pin the order of the messages
    rng = random.Random(20261228)
    all_paths = paths()
    for n in range(600):
        registry = base_registry()
        for _ in range(rng.randint(2, 6)):
            path = rng.choice(all_paths)
            mutate(registry, path, rng.choice(BAD_VALUES), rng.random() < 0.3)
        out[f"combo{n:03d}"] = registry
    return out


def record(registry: Any) -> Any:
    try:
        return cloud_providers.validate_registry(registry)
    except Exception as exc:  # noqa: BLE001 - the validator raises on a few shapes; that is recorded too
        return {"raises": type(exc).__name__}


class ValidateRegistryGoldenTest(unittest.TestCase):
    def test_the_real_registry_is_valid(self):
        self.assertEqual(
            cloud_providers.validate_registry(cloud_providers.load_registry()), []
        )

    def test_the_made_up_registry_is_valid(self):
        self.assertEqual(cloud_providers.validate_registry(base_registry()), [])

    def test_errors_match_the_recorded_ones(self):
        results = {key: record(registry) for key, registry in sorted(cases().items())}
        if os.environ.get("GOLDEN_WRITE") == "1":
            rows = ",\n".join(
                f"{json.dumps(k)}: {json.dumps(v)}" for k, v in sorted(results.items())
            )
            GOLDEN.write_text("{\n" + rows + "\n}\n", encoding="utf-8")
            self.skipTest(f"recorded {len(results)} cases")
        recorded = json.loads(GOLDEN.read_text(encoding="utf-8"))
        self.assertEqual(sorted(recorded), sorted(results))
        for key in sorted(results):
            with self.subTest(key):
                self.assertEqual(recorded[key], results[key])

    def test_the_cases_reach_every_kind_of_outcome(self):
        results = [record(registry) for registry in cases().values()]
        self.assertGreater(len(results), 3000)
        self.assertGreater(
            sum(r == [] for r in results), 20
        )  # changes the validator accepts
        self.assertGreater(
            sum(isinstance(r, list) and len(r) > 2 for r in results), 100
        )  # several messages
        self.assertTrue(
            any(isinstance(r, dict) for r in results)
        )  # shapes it raises on


if __name__ == "__main__":
    unittest.main()
