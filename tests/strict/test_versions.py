"""Port of 'semver and PEP 440 satisfiability' from Context Kernel's standards-guard.test.ts."""

from __future__ import annotations

from micro_harness.strict.versions import satisfies_pep440, satisfies_semver


def test_semver_satisfiability() -> None:
    assert satisfies_semver("1.4.2", "^1.2.0")
    assert not satisfies_semver("2.0.0", "^1.2.0")
    assert satisfies_semver("0.2.9", "^0.2.3")
    assert not satisfies_semver("0.3.0", "^0.2.3")
    assert satisfies_semver("1.2.9", "~1.2.3")
    assert not satisfies_semver("1.3.0", "~1.2.3")
    assert satisfies_semver("4.1.0", "4.1.0")
    assert not satisfies_semver("4.1.1", "4.1.0")
    assert satisfies_semver("5.9.2", "^5 || ^6")
    assert satisfies_semver("6.0.0", "^5 || ^6")
    assert not satisfies_semver("7.0.0", "^5 || ^6")
    assert satisfies_semver("1.2.3", "*")
    assert not satisfies_semver("1.2.4", "<=1.2.3")
    assert satisfies_semver("2.0.0-alpha", "^2.0.0-alpha")
    assert not satisfies_semver("2.0.0-alpha", "^1.2.3")


def test_semver_extra_cases() -> None:
    assert satisfies_semver("not-a-version", "^1")  # unparsable version: never deny
    assert not satisfies_semver("3.0.0", "1.0.0 - 2.0.0")  # split into atoms: `1.0.0` is exact, `-` a wildcard
    assert satisfies_semver("1.5.0", ">=1.2 <2")
    assert not satisfies_semver("2.0.0", ">=1.2 <2")
    assert not satisfies_semver("2.0.0-rc.1", "^1.0.0 || <2.0.0")  # prereleases need a matching base
    assert satisfies_semver("1.2.7", "1.2.x")
    assert not satisfies_semver("1.3.0", "1.2")
    assert satisfies_semver("3.0.0", "latest")


def test_pep440_satisfiability() -> None:
    assert satisfies_pep440("0.28.5", ">=0.28")
    assert not satisfies_pep440("0.10", ">=0.28")
    assert satisfies_pep440("6.0.2", ">=6")
    assert not satisfies_pep440("5.4.1", ">=6")
    assert satisfies_pep440("1.4.6", "~=1.4.5")
    assert not satisfies_pep440("1.5.0", "~=1.4.5")
    assert satisfies_pep440("1.2.3", "==1.2.*")
    assert not satisfies_pep440("1.3", "==1.2.*")
    assert satisfies_pep440("1.0", ">=1.0,<2.0,!=1.5")
    assert not satisfies_pep440("1.5", ">=1.0,<2.0,!=1.5")


def test_pep440_extra_cases() -> None:
    assert satisfies_pep440("1.0rc1", ">=2")  # prereleases are out of scope: allowed
    assert satisfies_pep440("1.0", '">=1.0"; python_version >= "3.8"')
    assert not satisfies_pep440("0.9", ">=1.0; python_version >= '3.8'")
    assert satisfies_pep440("1.0", "*")
    assert satisfies_pep440("1.0", "===1.0")
