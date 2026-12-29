"""Проверка сценариев пула из OpenSpec через agent-spec 1.4 и pytest."""

import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANGE = "channel-pool-contracts"
PLAN = ROOT / "openspec" / "changes" / CHANGE


def run(*args):
    """Выполнить команду из корня проекта."""
    return subprocess.check_output(args, cwd=ROOT, text=True)


def check_tests(key, work):
    """Каждый вызов Cargo запускает назначенные тесты заново, без общего кэша результатов."""
    nodes = json.loads((PLAN / "pytest.json").read_text())[key]
    report = work / f"{key}.xml"
    if not nodes or any(not node.startswith("tests/") or "::" not in node for node in nodes):
        raise ValueError(f"Нет точных тестов для {key}")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-q",
            "-rs",
            f"--junitxml={report}",
            *nodes,
        ],
        cwd=ROOT,
        check=True,
        timeout=600,
    )
    cases = ET.parse(report).findall(".//testcase")
    if not cases or any(
        case.find(tag) is not None for case in cases for tag in ("skipped", "failure", "error")
    ):
        raise ValueError(f"Неполный прогон {key}")
    for node in nodes:
        name = node.split("::")[-1]
        results = [c.attrib["name"] for c in cases if c.attrib["name"].split("[")[0] == name]
        if not results or (
            node.startswith("tests/test_pool_refill.py::")
            and not all(
                any(mode in result for result in results)
                for mode in ("legacy", "dedicated_drainer")
            )
        ):
            raise ValueError(f"Нет обязательных вариантов {node}")


def contracts(model, bindings):
    """Исключить потерю сценариев при переносе требований."""
    cases = {}
    for delta in model["deltas"]:
        req = delta["requirement"]
        if delta["operation"] != "ADDED" or not req["scenarios"]:
            raise ValueError(req["name"])
        for index, scenario in enumerate(req["scenarios"]):
            key = scenario["name"].split()[0]
            if key in cases or not re.fullmatch("[a-z]+", key):
                raise ValueError(key)
            when, then = scenario["rawText"].strip().splitlines()
            if not when.startswith("- **WHEN** ") or not then.startswith("- **THEN** "):
                raise ValueError(key)
            rule = f"### Rule: {key} — {req['name']}\n\n" if index == 0 else ""
            integration = ("tests/test_pool_refill.py::", "tests/test_drainer_integration.py::")
            level = (
                "integration"
                if any(n.startswith(integration) for n in bindings.get(key, ()))
                else "unit"
            )
            cases[key] = (
                f"{rule}Scenario: {key}\n  Test:\n    Filter: pool_{key}_case\n    Level: {level}\n"
                f"  Given {req['text']}\n  When {when.removeprefix('- **WHEN** ')}\n"
                f"  Then {then.removeprefix('- **THEN** ')}\n"
            )
    if not cases or cases.keys() != bindings.keys() or not all(bindings.values()):
        raise ValueError(f"Неполное покрытие: {cases.keys() ^ bindings.keys()}")
    return cases


def verify(work):
    """Проверить все сценарии во временном проекте Cargo."""
    os.environ.update(OPENSPEC_TELEMETRY="0", PYTEST_RABBITMQ_REQUIRE_MANAGEMENT="1")
    print(run("openspec", "validate", CHANGE, "--type", "change", "--strict", "--no-interactive"))
    model = json.loads(run("openspec", "show", CHANGE, "--json"))
    bindings = json.loads((PLAN / "pytest.json").read_text())
    cases = contracts(model, bindings)
    spec = work / "pool.spec.md"
    spec.write_text(
        f'spec: task\nname: "{CHANGE}"\n---\n\n## Intent\n\n'
        "Выдача, восстановление и закрытие каналов AMQP.\n\n"
        "## Completion Criteria\n\n" + "\n".join(cases.values())
    )
    print(run("agent-spec", "lint", spec))
    # Встроенный TestVerifier ищет Cargo.toml и запускает cargo test по Filter.
    (work / "Cargo.toml").write_text(
        '[package]\nname="pool-check"\nversion="0.1.0"\nedition="2021"\n[lib]\npath="lib.rs"\n'
    )
    os.environ.update(BRIDGE_PYTHON=sys.executable, BRIDGE_SCRIPT=str(Path(__file__).resolve()))
    (work / "lib.rs").write_text(
        "".join(
            f"""#[test]
fn pool_{key}_case() {{
    let status = std::process::Command::new(env!("BRIDGE_PYTHON"))
        .args([env!("BRIDGE_SCRIPT"), "{key}"]).status().unwrap();
    assert!(status.success());
}}
"""
            for key in cases
        )
    )
    result = subprocess.run(
        ["agent-spec", "verify", spec, "--code", work, "--format", "json"],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        check=False,
    )
    data = json.loads(result.stdout)
    print(data["summary"])
    for item in data["results"]:
        if item["verdict"] != "pass":
            print(item)
    result.check_returncode()
    if {r["scenario_name"] for r in data["results"] if r["verdict"] == "pass"} != cases.keys():
        raise ValueError("Остались неподтверждённые сценарии")
    for key in cases:
        print(key, len(ET.parse(work / f"{key}.xml").findall(".//testcase")))


if __name__ == "__main__":
    if sys.argv[1:]:
        check_tests(sys.argv[1], Path.cwd())
    else:
        with tempfile.TemporaryDirectory() as directory:
            verify(Path(directory))
