"""The standard-library version contract that replaces the ``packaging`` dependency."""

from __future__ import annotations

import pytest

from meshy_dcc_maya._version_contract import InvalidVersion, StableReleaseRange, Version, canonicalize_name

# Strictly increasing under PEP 440 ordering.
ORDERED = (
    "0.2.0.dev1",
    "0.2.0a1",
    "0.2.0a2.dev1",
    "0.2.0a2",
    "0.2.0b1",
    "0.2.0rc1",
    "0.2.0rc1.post1",
    "0.2.0",
    "0.2.0+a",
    "0.2.0+local.1",
    "0.2.0+local.2",
    "0.2.0+local.10",
    "0.2.0+0",
    "0.2.0.post1.dev1",
    "0.2.0.post1",
    "0.2.1",
    "0.2.10",
    "0.3.0",
    "1.0.0",
    "1!0.1.0",
)


@pytest.mark.parametrize(
    ("raw", "normalized"),
    (
        ("0.2.4", "0.2.4"),
        ("v0.2.4", "0.2.4"),
        (" 0.2.4 \n", "0.2.4"),
        ("0.9.02", "0.9.2"),
        ("1.0.0-alpha.1", "1.0.0a1"),
        ("1.0.0.BETA2", "1.0.0b2"),
        ("1.0.0c1", "1.0.0rc1"),
        ("1.0.0preview3", "1.0.0rc3"),
        ("1.0.0rc", "1.0.0rc0"),
        ("1.0.0-1", "1.0.0.post1"),
        ("1.0.0.rev2", "1.0.0.post2"),
        ("1.0.0.r", "1.0.0.post0"),
        ("1.0.0-dev", "1.0.0.dev0"),
        ("2!1.0", "2!1.0"),
        ("1.0+Ubuntu-01_x", "1.0+ubuntu.1.x"),
    ),
)
def test_versions_normalize_like_pep440(raw, normalized):
    assert str(Version(raw)) == normalized


@pytest.mark.parametrize(
    "raw",
    ("", "unknown", "garbage 0.2.0", "0.2.0garbage", "0..2", "0.2.", ".0.2", "0.2.0+", "0.2.0+a..b", "١.٢"),
)
def test_invalid_versions_raise_invalid_version(raw):
    with pytest.raises(InvalidVersion):
        Version(raw)


@pytest.mark.parametrize("raw", (None, 2, b"0.2.0"))
def test_non_text_values_raise_invalid_version(raw):
    with pytest.raises(InvalidVersion):
        Version(raw)


def test_invalid_version_is_a_value_error():
    assert issubclass(InvalidVersion, ValueError)


def test_pep440_ordering():
    versions = [Version(value) for value in ORDERED]
    for lower, higher in zip(versions, versions[1:]):
        assert lower < higher, "%s should sort before %s" % (lower, higher)
    assert sorted(reversed(versions)) == versions


@pytest.mark.parametrize(
    ("lower", "higher"),
    (
        # Within a local segment, alphanumeric parts sort before numeric ones.
        ("0.2.0+a", "0.2.0+0"),
        ("0.2.0+zzz", "0.2.0+1"),
        ("0.2.0+a.b", "0.2.0+a.1"),
        ("0.2.0+abc", "0.2.0+abd"),
        ("0.2.0+1", "0.2.0+1.a"),
        ("0.2.0+1.2", "0.2.0+1.10"),
    ),
)
def test_local_segment_ordering(lower, higher):
    assert Version(lower) < Version(higher)
    assert not Version(higher) < Version(lower)


def test_trailing_zeros_compare_and_hash_equal():
    assert Version("0.2") == Version("0.2.0") == Version("0.2.0.0")
    assert len({Version("0.2"), Version("0.2.0")}) == 1
    assert Version("0.2.0") != Version("0.2.0+local")
    assert Version("0.2.0") != "0.2.0"


@pytest.mark.parametrize(
    ("raw", "prerelease"),
    (
        ("0.2.0", False),
        ("0.2.0.post1", False),
        ("0.2.0+local", False),
        ("0.2.0a1", True),
        ("0.2.0rc1", True),
        ("0.2.0.dev1", True),
        ("0.2.0.post1.dev1", True),
    ),
)
def test_prerelease_detection(raw, prerelease):
    assert Version(raw).is_prerelease is prerelease


@pytest.mark.parametrize(
    ("value", "inside"),
    (
        ("0.2.0", True),
        ("0.2.0.0", True),
        ("0.2.4", True),
        ("0.2.4+local", True),
        ("0.2.4.post1", True),
        ("0.2.99", True),
        ("0.3.0", True),
        ("0.3.0+local", True),
        ("0.4.0", True),
        ("0.4.0+local", True),
        (Version("0.2.4"), True),
        ("0.1.9", False),
        ("0.2.0rc1", False),
        ("0.2.5a1", False),
        ("0.2.5.dev1", False),
        ("0.2.5.post1.dev1", False),
        ("0.3.0rc1", False),
        ("0.5.0", False),
        ("0.5.0+local", False),
        ("1!0.2.4", False),
        ("garbage", False),
        ("", False),
        (None, False),
    ),
)
def test_stable_release_range_membership(value, inside):
    assert (value in StableReleaseRange("0.2.0", "0.5.0")) is inside


def test_stable_release_range_renders_as_a_specifier():
    assert str(StableReleaseRange("0.2.0", "0.5.0")) == ">=0.2.0,<0.5.0"


@pytest.mark.parametrize(
    ("minimum", "maximum"),
    (("0.3.0", "0.2.0"), ("0.2.0", "0.2.0"), ("0.2.0rc1", "0.3.0"), ("0.2.0", "0.3.0.dev1"), ("0.2.0+x", "0.3.0")),
)
def test_stable_release_range_rejects_unusable_bounds(minimum, maximum):
    with pytest.raises(ValueError):
        StableReleaseRange(minimum, maximum)


@pytest.mark.parametrize(
    ("raw", "canonical"),
    (
        ("meshy-dcc-core", "meshy-dcc-core"),
        ("Meshy_DCC.Core", "meshy-dcc-core"),
        ("meshy__dcc--core", "meshy-dcc-core"),
    ),
)
def test_canonicalize_name(raw, canonical):
    assert canonicalize_name(raw) == canonical


def test_matches_the_reference_implementation_when_it_is_installed():
    """Cross-check against ``packaging`` where a test environment happens to have it.

    The adapter must not need it, so this is skipped rather than failed without it.
    """
    reference = pytest.importorskip("packaging.version")
    specifiers = pytest.importorskip("packaging.specifiers")

    corpus = list(ORDERED) + ["0.2", "0.2.0.0", "v0.2.4", "1.0.0-1", "1.0.0c1", "1.0+Ubuntu-01_x", "0.2.4+abc.5"]
    ours = sorted(corpus, key=Version)
    theirs = sorted(corpus, key=reference.Version)
    assert ours == theirs
    for value in corpus:
        assert str(Version(value)) == str(reference.Version(value))
        assert Version(value).is_prerelease == reference.Version(value).is_prerelease

    reference_range = specifiers.SpecifierSet(">=0.2.0,<0.5.0")
    for value in corpus + ["0.2.5rc1", "0.3.0rc1", "0.2.4.post1", "0.4.0", "0.5.0", "1!0.2.4"]:
        expected = reference_range.contains(value, prereleases=False)
        assert (value in StableReleaseRange("0.2.0", "0.5.0")) is expected, value
