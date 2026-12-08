""".github/workflows/release.yml: the R2 keys stay away from third-party code.

The build job installs from PyPI and runs the tests; it must never see a
secret. Only the publish job holds the keys, and it installs nothing and
checks the artifact against the sums build recorded. Every action is pinned
to a commit. In CI, yaml is the distro package python3-yaml (build job).
"""

import os
import re

import yaml

WORKFLOW = os.path.join(os.path.dirname(__file__), os.pardir,
                        ".github", "workflows", "release.yml")
PINNED = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")


def _load():
    with open(WORKFLOW, encoding="utf-8") as fh:
        text = fh.read()
    return text, yaml.safe_load(text)


def _dump(node) -> str:
    return yaml.safe_dump(node, sort_keys=True)


def _uses_lines(text):
    return [line.split("uses:", 1)[1].strip()
            for line in text.splitlines()
            if line.strip().startswith(("uses:", "- uses:"))]


def test_only_publish_references_secrets():
    _, wf = _load()
    jobs = wf["jobs"]
    assert set(jobs) == {"build", "publish"}
    assert "secrets." not in _dump(jobs["build"])
    assert "secrets." in _dump(jobs["publish"])
    outside_jobs = {k: v for k, v in wf.items() if k != "jobs"}
    assert "secrets." not in _dump(outside_jobs)


def test_publish_needs_build_and_runs_for_tags_only():
    _, wf = _load()
    publish = wf["jobs"]["publish"]
    assert publish["needs"] == "build"
    assert publish["if"] == "startsWith(github.ref, 'refs/tags/')"


def test_publish_installs_nothing_and_does_not_check_out():
    _, wf = _load()
    steps = wf["jobs"]["publish"]["steps"]
    uses = [s["uses"].split("@")[0] for s in steps if "uses" in s]
    assert uses == ["actions/download-artifact"]
    shell = "\n".join(s.get("run", "") for s in steps)
    for installer in ("pip", "npm", "npx", "apt-get", "venv", "curl", "wget"):
        assert not re.search(rf"\b{installer}\b", shell), installer
    # The ZIP is checked against the recorded sums before any upload.
    names = [s.get("name") for s in steps]
    assert names.index("Check checksums") < names.index("Upload to R2")
    assert "sha256sum --strict -c SHA256SUMS" in shell


def test_every_action_is_pinned_to_a_commit():
    text, _ = _load()
    uses = _uses_lines(text)
    assert len(uses) == 3
    for ref in uses:
        assert PINNED.match(ref), ref


def test_permissions_are_read_only_everywhere():
    _, wf = _load()
    assert wf["permissions"] == {"contents": "read"}
    for name, job in wf["jobs"].items():
        assert job.get("permissions", {"contents": "read"}) == {
            "contents": "read"}, name
    assert wf["jobs"]["publish"]["permissions"] == {"contents": "read"}
