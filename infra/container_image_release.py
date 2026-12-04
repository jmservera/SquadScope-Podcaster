"""Image-only CVE release; no infrastructure reconciliation or provider admission."""

import argparse
import copy
import json
import re
import subprocess
import time
import urllib.error
import urllib.request

import code_only_release as core

TARGETS = (*core.TARGETS, "ui")
OLD_API = "sha256:7a4b2edc8474469dc5de720c94df3ff95f43fa291eaf1f32cec23796546878e3"
OLD_WORKER = "sha256:0d350aa6bc143dd529bc8fa80353986f3ceb07300f94aca0f047439a71099358"
OLD_UI_TAG = "3bc124c0e387"
OLD_UI = "sha256:22de605fe9503b0b706b7e9e87d9caf01ba3544d659f7cff2981eecc19575e33"


def baseline_images():
    return {
        target: {
            f"{core.REGISTRY}/"
            + (
                f"podcaster-api@{OLD_API}"
                if target == "api"
                else f"podcaster-ui@{OLD_UI}"
                if target == "ui"
                else f"podcaster-synthesis@{OLD_WORKER}"
            )
        }
        for target in TARGETS
    }


def require_http_health(resource, target):
    fqdn = resource["properties"]["configuration"]["ingress"]["fqdn"]
    if not re.fullmatch(r"[a-z0-9.-]+\.azurecontainerapps\.io", fqdn):
        raise RuntimeError("Unexpected application health host: " + target)
    paths = ("/healthz",) if target == "api" else ("/", "/env-config.js")
    opener = urllib.request.build_opener(core.NoRedirect())
    deadline = time.monotonic() + 180
    for path in paths:
        while time.monotonic() < deadline:
            try:
                with opener.open(f"https://{fqdn}{path}", timeout=30) as response:
                    body = response.read(1024 * 1024)
                    if time.monotonic() >= deadline:
                        break
                    if response.status == 200 and body:
                        break
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                pass
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        else:
            raise RuntimeError("HTTP smoke deadline exceeded: " + target)
        if time.monotonic() >= deadline:
            raise RuntimeError("HTTP smoke deadline exceeded: " + target)


def release(arm, requested, source, apply=False, sleep=time.sleep):
    if set(requested) != set(TARGETS):
        raise RuntimeError("Expected all seven immutable workload targets")
    baseline = arm.snapshots()
    if set(baseline) != set(TARGETS):
        raise RuntimeError("Expected all seven workload snapshots")
    core.check_holds(baseline)
    allowed = baseline_images()
    allowed["ui"].add(f"{core.REGISTRY}/podcaster-ui:{OLD_UI_TAG}")
    for target in TARGETS:
        if len(core.images(baseline[target])) != 1 or core.images(baseline[target])[0] not in (
            allowed[target] | {requested[target]}
        ):
            raise RuntimeError("Unexpected original or candidate image: " + target)
    workers = core.TARGETS[1:]
    if core.images(baseline["api"]) == [requested["api"]] and any(
        core.images(baseline[target]) != [requested[target]] for target in workers
    ):
        raise RuntimeError("Candidate API precedes worker images")
    print(
        json.dumps(
            core.evidence(
                baseline,
                milestone="before",
                source=source,
                ui_rollback_digest=OLD_UI,
            )
        ),
        flush=True,
    )
    core.require_quiet_jobs()
    sleep(30)
    core.require_unchanged(baseline, arm.snapshots())
    if not apply:
        return baseline
    expected = copy.deepcopy(baseline)
    for target in (*workers, "ui", "api"):
        core.require_quiet_jobs()
        observed = arm.snapshots()
        core.require_unchanged(expected, observed)
        core.check_holds(observed)
        image = requested[target]
        if core.images(observed[target]) != [image]:
            arm.request(
                "PATCH", core.resource_url(target), core.patch_body(observed[target], image)
            )
            core.wait_ready(arm, target, image)
        expected = copy.deepcopy(observed)
        expected[target]["properties"]["template"]["containers"][0]["image"] = image
        observed = arm.snapshots()
        core.require_unchanged(expected, observed)
        core.check_holds(observed)
        expected = observed
        print(json.dumps(core.evidence(observed, milestone="updated", target=target)), flush=True)
    revisions = {}
    for target in ("api", "ui"):
        revisions[target] = core.require_api_health(requested[target], target)
        require_http_health(expected[target], target)
    final = arm.snapshots()
    core.require_unchanged(expected, final)
    for target, revision in revisions.items():
        properties = final[target]["properties"]
        if (
            properties.get("latestReadyRevisionName") != revision
            or properties.get("latestRevisionName") != revision
        ):
            raise RuntimeError("Latest/ready revision differs from healthy image: " + target)
    print(
        json.dumps(core.evidence(final, milestone="complete", healthy_revisions=revisions)),
        flush=True,
    )
    return final


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--api-digest", required=True)
    parser.add_argument("--worker-digest", required=True)
    parser.add_argument("--ui-digest", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", args.source_commit) or args.source_commit != head:
        parser.error("Source must equal the exact reviewed release-procedure checkout")
    for digest in (args.api_digest, args.worker_digest, args.ui_digest):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            parser.error("Expected immutable sha256 digest")
    requested = {
        target: f"{core.REGISTRY}/"
        + (
            f"podcaster-api@{args.api_digest}"
            if target == "api"
            else f"podcaster-ui@{args.ui_digest}"
            if target == "ui"
            else f"podcaster-synthesis@{args.worker_digest}"
        )
        for target in TARGETS
    }
    try:
        release(
            core.Arm(TARGETS),
            requested,
            args.source_commit,
            args.apply,
        )
    except (RuntimeError, KeyError, ValueError, urllib.error.URLError, ConnectionError) as error:
        print(
            json.dumps(
                {
                    "milestone": "stopped",
                    "error_type": type(error).__name__,
                    "reason": str(error) if isinstance(error, RuntimeError) else "details withheld",
                }
            )
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
