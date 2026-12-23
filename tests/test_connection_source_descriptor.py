import json

import pytest

from bat_agent_connector.connection_source_descriptor import build_source_descriptor, source_digest


def inputs():
    return {"kind": "bat_profile", "profile_reference": "profile-a",
        "association": {"url": "wss://bat.example:9876/", "fingerprint": "A" * 64},
        "availability_reason": "SOURCE_AVAILABLE", "source_state": {"directory": "b" * 64, "index": "c" * 64, "credential": "d" * 64}}


def test_descriptor_exact_shape_and_canonical_digest():
    args = inputs()
    descriptor = build_source_descriptor(**args)
    assert descriptor == {"reference": "source_" + source_digest(**args), "kind": "bat_profile", "policy_version": 1,
        "source_digest": source_digest(**args), "profile_reference": "profile-a", "association": args["association"],
        "availability_reason": "SOURCE_AVAILABLE"}
    reordered = {**args, "source_state": dict(reversed(list(args["source_state"].items())))}
    assert build_source_descriptor(**reordered) == descriptor
    assert "directory" not in json.dumps(descriptor)
    args["association"]["url"] = "wss://other.example:9876/"
    assert descriptor["association"]["url"] == "wss://bat.example:9876/"


@pytest.mark.parametrize("field", ["kind", "profile_reference", "association", "availability_reason", "source_state"])
def test_every_source_binding_changes_digest(field):
    args = inputs()
    original = source_digest(**args)
    args[field] = {"kind": "staged_secret", "profile_reference": "profile-b",
        "association": {"url": "wss://bat.example:9876/", "fingerprint": "B" * 64},
        "availability_reason": "PROFILE_UNAVAILABLE", "source_state": {"index": "e" * 64}}[field]
    assert source_digest(**args) != original


@pytest.mark.parametrize("patch", [{"kind": "arbitrary"}, {"profile_reference": "x" * 257},
    {"association": {"url": "wss://bat.example:9876/?token=secret", "fingerprint": "A" * 64}},
    {"availability_reason": "private path"}, {"source_state": {"token": "raw-secret"}}])
def test_descriptor_rejects_unbounded_or_untyped_inputs(patch):
    with pytest.raises(ValueError):
        build_source_descriptor(**{**inputs(), **patch})


def test_existing_source_digests_are_stable():
    assert source_digest(**inputs()) == "1a9995dae65dd5461c31b7fe667e3ae7bd9e3e4de93e6ae9f72dc75fe3d387aa"
    staged = {**inputs(), "kind": "staged_secret", "profile_reference": None,
              "source_state": {"reference": "b" * 64, "metadata": "c" * 64, "credential": "d" * 64}}
    assert source_digest(**staged) == "e028ace3d4d87acbd4a0e77bea9643c15b471f694e65d8654b277b1900418c11"


def local_inputs(**patch):
    return {"kind": "bat_local_host", "profile_reference": None,
        "association": {"url": "wss://127.0.0.1:9876/", "fingerprint": "A" * 64},
        "availability_reason": "SOURCE_AVAILABLE", "source_state": {"directory": "b" * 64}, **patch}


@pytest.mark.parametrize("port", [1, 9876, 65535])
def test_this_computer_descriptor_accepts_the_resolved_form(port):
    url = f"wss://127.0.0.1:{port}/"
    descriptor = build_source_descriptor(**local_inputs(association={"url": url, "fingerprint": "A" * 64}))
    assert descriptor["association"]["url"] == url


@pytest.mark.parametrize("patch", [{"profile_reference": "profile-a"}, *(
    {"association": {"url": url, "fingerprint": "A" * 64}} for url in (
        "wss://bat.example:9876/", "wss://127.0.0.2:9876/", "wss://localhost:9876/", "wss://[::1]:9876/",
        "wss://127.0.0.1:0/", "wss://127.0.0.1:65536/", "wss://127.0.0.1:09876/", "wss://127.0.0.1/"))])
def test_this_computer_descriptor_refuses_other_sources(patch):
    with pytest.raises(ValueError):
        source_digest(**local_inputs(**patch))
