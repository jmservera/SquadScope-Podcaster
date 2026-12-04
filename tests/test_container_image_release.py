"""CVE rollouts must include UI without replaying protected configuration."""

import copy
import importlib.util
import sys
from pathlib import Path

import pytest

INFRA = Path(__file__).parents[1] / "infra"
SPEC = importlib.util.spec_from_file_location(
    "container_image_release", INFRA / "container_image_release.py"
)
release = importlib.util.module_from_spec(SPEC)
sys.path.insert(0, str(INFRA))
try:
    SPEC.loader.exec_module(release)
finally:
    sys.path.remove(str(INFRA))

http_health = release.require_http_health
SOURCE = "e" * 40
REQUESTED = {
    target: f"{release.core.REGISTRY}/"
    + (
        "podcaster-ui"
        if target == "ui"
        else "podcaster-api"
        if target == "api"
        else "podcaster-synthesis"
    )
    + "@sha256:"
    + ("a" if target == "api" else "b" if target == "ui" else "c") * 64
    for target in release.TARGETS
}


class Arm:
    def __init__(self):
        baseline = release.baseline_images()
        self.state = {
            target: {
                "location": "eastus2",
                "identity": {"type": "UserAssigned", "userAssignedIdentities": {"existing": {}}},
                "properties": {
                    "provisioningState": "Succeeded",
                    "configuration": {
                        "triggerType": "Schedule" if target == "dsched" else "Event",
                        "registries": [{"server": release.core.REGISTRY, "identity": "existing"}],
                    },
                    "template": {
                        "containers": [
                            {
                                "name": target,
                                "image": next(iter(baseline[target])),
                                "env": [
                                    {"name": key, "value": value}
                                    for key, value in release.core.HOLDS.get(target, {}).items()
                                ]
                                + [{"name": "AUTH", "secretRef": "existing"}],
                                "resources": {"cpu": 0.5, "memory": "1Gi"},
                                "command": ["unchanged"],
                            }
                        ]
                    },
                },
            }
            for target in release.TARGETS
        }
        self.state["ui"]["properties"]["template"]["containers"][0]["image"] = (
            f"{release.core.REGISTRY}/podcaster-ui:{release.OLD_UI_TAG}"
        )
        self.writes = []
        self.drift = False

    def snapshots(self):
        return copy.deepcopy(self.state)

    def request(self, method, url, body=None):
        target = next(item for item in release.TARGETS if release.core.PREFIX + item + "?" in url)
        if method == "PATCH":
            self.writes.append(target)
            self.state[target]["properties"]["template"]["containers"] = copy.deepcopy(
                body["properties"]["template"]["containers"]
            )
            if self.drift:
                self.state["ui"]["identity"]["type"] = "SystemAssigned"
            for app in ("api", "ui"):
                if target == app:
                    self.state[app]["properties"].update(
                        latestReadyRevisionName=app + "-healthy",
                        latestRevisionName=app + "-healthy",
                    )
        return copy.deepcopy(self.state[target])


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(release.core, "require_quiet_jobs", lambda: None)
    monkeypatch.setattr(release, "require_http_health", lambda resource, target: None)
    monkeypatch.setattr(
        release.core, "require_api_health", lambda image, target: target + "-healthy"
    )


def run(arm, apply=True):
    return release.release(arm, REQUESTED, SOURCE, apply=apply, sleep=lambda _: None)


def test_seven_workloads_updated_workers_then_ui_then_api_preserving_configuration():
    arm = Arm()
    before = arm.snapshots()
    final = run(arm)
    assert arm.writes == ["synth", "video", "recorder", "dist", "dsched", "ui", "api"]
    for target in release.TARGETS:
        assert release.core.images(final[target]) == [REQUESTED[target]]
        assert release.core.protected(final[target]) == release.core.protected(before[target])
    assert "/containerApps/" in release.core.resource_url("ui")


def test_ui_drift_after_first_update_stops_without_another_write():
    arm = Arm()
    arm.drift = True
    with pytest.raises(RuntimeError, match="Concurrent drift"):
        run(arm)
    assert arm.writes == ["synth"]


def test_unknown_ui_tag_or_digest_rejected_without_writes():
    arm = Arm()
    arm.state["ui"]["properties"]["template"]["containers"][0]["image"] = (
        f"{release.core.REGISTRY}/podcaster-ui:latest"
    )
    with pytest.raises(RuntimeError, match="Unexpected original or candidate image: ui"):
        run(arm)
    assert not arm.writes


def test_preflight_has_no_writes_and_candidate_api_requires_all_workers():
    arm = Arm()
    run(arm, apply=False)
    assert not arm.writes
    arm.state["api"]["properties"]["template"]["containers"][0]["image"] = REQUESTED["api"]
    with pytest.raises(RuntimeError, match="Candidate API precedes worker images"):
        run(arm)
    assert not arm.writes


def test_partial_rollout_resumes_without_repatching_completed_ui_or_workers():
    arm = Arm()
    for target in ("synth", "video", "ui"):
        arm.state[target]["properties"]["template"]["containers"][0]["image"] = REQUESTED[target]
    arm.state["ui"]["properties"].update(
        latestReadyRevisionName="ui-healthy", latestRevisionName="ui-healthy"
    )
    run(arm)
    assert arm.writes == ["recorder", "dist", "dsched", "api"]


def test_failed_ui_health_never_certifies_release(monkeypatch, capsys):
    arm = Arm()

    def health(resource, target):
        if target == "ui":
            raise RuntimeError("UI smoke failed")

    monkeypatch.setattr(release, "require_http_health", health)
    with pytest.raises(RuntimeError, match="UI smoke failed"):
        run(arm)
    assert '"milestone": "complete"' not in capsys.readouterr().out


def test_source_mismatch_fails_before_azure_auth(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "container_image_release.py",
            "--source-commit",
            "0" * 40,
            "--api-digest",
            REQUESTED["api"].split("@")[1],
            "--worker-digest",
            REQUESTED["synth"].split("@")[1],
            "--ui-digest",
            REQUESTED["ui"].split("@")[1],
        ],
    )
    monkeypatch.setattr(
        release.core, "Arm", lambda *args: pytest.fail("Azure must not authenticate")
    )
    with pytest.raises(SystemExit) as error:
        release.main()
    assert error.value.code == 2


def test_http_readiness_retries_connection_reset_without_weakening_success(monkeypatch):
    calls = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size):
            return b'{"status":"ok"}'

    class Opener:
        def open(self, url, timeout):
            calls.append(url)
            if len(calls) == 1:
                raise ConnectionResetError("startup transport reset")
            return Response()

    monkeypatch.setattr(release.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    resource = {
        "properties": {"configuration": {"ingress": {"fqdn": "api.test.azurecontainerapps.io"}}}
    }
    http_health(resource, "api")
    assert calls == ["https://api.test.azurecontainerapps.io/healthz"] * 2
