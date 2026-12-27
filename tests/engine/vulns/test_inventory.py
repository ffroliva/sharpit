"""Installed-distribution inventory (spec 8 Vulnerabilities: dedupe/skip rules)."""

import errno
import os
import sys
import zipfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import FrozenInstanceError
from importlib.metadata import distributions
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.collectors.vulns.inventory import Package, read_inventory


class FakeDist:
    def __init__(
        self,
        name: str | None,
        version: str | None,
        where: str | None = "/site",
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.metadata = {"Name": name, **(metadata or {})} if name is not None else {}
        self.version = version
        self._where = where

    def locate_file(self, path: str) -> Path:
        if self._where is None:
            raise NotImplementedError
        if self._where == "boom":
            raise RuntimeError("third-party finder bug")
        return Path(self._where) / path


def inventory(source: Callable[[], Iterable[Any]] = distributions) -> list[Package]:
    return read_inventory(source).packages


# new: spec 8 inventory rules (PEP 503 names, first-on-sys.path dedupe, skip versionless and sharpit)
def test_dedupes_skips_versionless_and_sharpit():
    dists = [
        FakeDist("Jinja2", "3.1.2", "/first"),
        FakeDist("jinja2", "3.1.2", "/second"),  # same normalised name and version -> later copy dropped
        FakeDist("jinja2", "3.1.4", "/second"),  # another version of the same name is a separate entry
        FakeDist("No_Version.Pkg", None),
        FakeDist("SharpIt", "0.1.0"),
        FakeDist(None, "1.0"),
        FakeDist("Typing_Extensions", "4.12.2", None),
    ]

    result = inventory(lambda: dists)

    assert result == [
        Package("jinja2", "3.1.2", str(Path("/first"))),
        Package("jinja2", "3.1.4", str(Path("/second"))),
        Package("typing-extensions", "4.12.2", None),
    ]


# new: one unreadable distribution is counted and does not hide the packages after it
@pytest.mark.parametrize("error", [FileNotFoundError("METADATA"), PermissionError("METADATA"), KeyError("Version")])
def test_a_distribution_that_cannot_be_read_is_counted_and_the_others_are_listed(error: Exception):
    class Unreadable:
        @property
        def metadata(self) -> dict[str, str]:
            raise error

    try:
        read = read_inventory(lambda: [Unreadable(), FakeDist("jinja2", "3.1.2", None)])  # type: ignore[list-item]
    except type(error):
        pytest.fail("one unreadable distribution ended the inventory")
    assert read.unreadable == 1
    assert read.packages == [Package("jinja2", "3.1.2", None)]


# adapted: OsvVulnerabilityScannerTests.deduplicatesIdenticalPackageVersionInputsBeforeQueryingOsv
# (BootUI dedupes package:version before querying; sharpit does it once, in the inventory)
def test_identical_name_version_queried_once():
    dists = [FakeDist("requests", "2.32.3"), FakeDist("Requests", "2.32.3")]

    assert [p.name for p in inventory(lambda: dists)] == ["requests"]


# new: metadata Name is carried in raw_name while name stays PEP 503 normalised and comparison ignores raw_name
def test_inventory_carries_metadata_raw_name():
    dists = [FakeDist("zope.interface", "7.2"), FakeDist("Typing_Extensions", "4.12.2")]

    result = inventory(lambda: dists)

    assert [(p.name, p.raw_name) for p in result] == [
        ("zope-interface", "zope.interface"),
        ("typing-extensions", "Typing_Extensions"),
    ]
    assert result[0] == Package("zope-interface", "7.2", str(Path("/site")))
    assert hash(result[0]) == hash(Package("zope-interface", "7.2", str(Path("/site"))))


# new: any locate_file failure leaves the location unknown instead of aborting the inventory
def test_location_failure_of_any_kind_is_none():
    assert inventory(lambda: [FakeDist("rich", "13.7.1", "boom")]) == [Package("rich", "13.7.1", None)]


def _site(root: Path, name: str) -> Path:
    """A folder of the path with one installed distribution."""
    info = root / name / f"{name}-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n", encoding="utf-8")
    return root / name


def _fail_to_list(monkeypatch: pytest.MonkeyPatch, folder: Path, error: OSError) -> None:
    listdir = os.listdir

    def fail(path: Any = ".") -> list[str]:
        if Path(path) == folder:
            raise error
        return listdir(path)

    monkeypatch.setattr(os, "listdir", fail)


# new: importlib.metadata hides the error of a folder that it cannot list, and leaves out what is installed there
@pytest.mark.parametrize("error", [PermissionError(errno.EACCES, "denied"), OSError(errno.EIO, "mount is gone")])
def test_a_folder_of_the_path_that_cannot_be_listed_is_counted(
    error: OSError, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    good, bad = _site(tmp_path, "good"), _site(tmp_path, "bad")
    monkeypatch.setattr(sys, "path", [str(bad), str(good), str(bad)])
    _fail_to_list(monkeypatch, bad, error)
    read = read_inventory()
    assert [package.name for package in read.packages] == ["good"]
    assert read.unreadable == 1
    assert read.folders == 1


# new: importlib.metadata keeps the empty listing of a failed attempt until the folder changes
@pytest.mark.parametrize("egg", [False, True])
def test_a_folder_that_can_be_listed_again_is_counted_while_its_packages_are_missing(
    egg: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    bad = tmp_path / "old-1.0-py3.egg" if egg else _site(tmp_path, "bad")
    if egg:
        (bad / "EGG-INFO").mkdir(parents=True)
        (bad / "EGG-INFO" / "PKG-INFO").write_text("Name: old\nVersion: 1.0\n", encoding="utf-8")
    monkeypatch.setattr(sys, "path", [str(bad)])
    with monkeypatch.context() as failing:
        _fail_to_list(failing, bad, PermissionError(errno.EACCES, "denied"))
        read_inventory()
    read = read_inventory()
    assert (len(read.packages), read.unreadable) in [(0, 1), (1, 0)]


# the genuine cases: what a path normally holds beside folders with distributions
def test_a_normal_path_has_nothing_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    good = _site(tmp_path, "good")
    (tmp_path / "empty").mkdir()
    (tmp_path / "unpacked" / "EGG-INFO").mkdir(parents=True)  # Python reads this name in a folder.egg only
    (tmp_path / "file.txt").write_text("text", encoding="utf-8")
    with zipfile.ZipFile(tmp_path / "library.zip", "w") as archive:
        archive.writestr("module.py", "")
    names = ("empty", "unpacked", "absent", "file.txt", "library.zip", "library.zip/inside", "not:a*path")
    monkeypatch.setattr(sys, "path", ["", *(str(tmp_path / name) for name in names), str(good)])
    monkeypatch.chdir(tmp_path / "empty")
    read = read_inventory()
    assert [package.name for package in read.packages] == ["good"]
    assert read.unreadable == 0


# new: a folder whose distributions were found was listed, so the large folders are listed once
def test_a_folder_with_distributions_is_not_listed_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    good = _site(tmp_path, "good")
    monkeypatch.setattr(sys, "path", [str(good)])
    listed: list[str] = []
    listdir = os.listdir

    def record(path: Any = ".") -> list[str]:
        listed.append(str(path))
        return listdir(path)

    monkeypatch.setattr(os, "listdir", record)
    read_inventory()
    assert listed.count(str(good)) == 1


# new: Package is a dict key in QueryResult.ids
def test_package_is_frozen_and_hashable():
    pkg = Package("jinja2", "3.1.2", None)
    with pytest.raises(FrozenInstanceError):
        pkg.version = "x"  # type: ignore[misc]
    assert {pkg: 1}[Package("jinja2", "3.1.2", None)] == 1


# new: default source is importlib.metadata.distributions()
def test_default_source_is_importlib_metadata():
    found = inventory()

    assert found, "the test environment has installed distributions"
    assert all(p.name and p.version for p in found)
    assert "sharpit" not in {p.name for p in found}
    assert len({(p.name, p.version) for p in found}) == len(found)


# ported: LocalLicenseEvidenceTests.normalizesOnlyKnownNamesAndKeepsExpressionsAndUnknownIds
def test_inventory_collects_license_metadata_in_contract_order():
    dist = FakeDist(
        "example",
        "1.0",
        metadata={
            "License-Expression": "MIT OR Apache-2.0",
            "License": "UNKNOWN",
            "Classifier": "License :: OSI Approved :: MIT License",
        },
    )

    package = inventory(lambda: [dist])[0]

    assert package.license == {
        "entries": [
            {"value": "MIT OR Apache-2.0", "spdxId": None, "category": "OTHER_UNKNOWN", "source": "License-Expression"},
            {"value": "UNKNOWN", "spdxId": None, "category": "OTHER_UNKNOWN", "source": "License"},
            {"value": "MIT License", "spdxId": "MIT", "category": "PERMISSIVE", "source": "License ::"},
        ],
        "incomplete": True,
    }


# new: source labels stay fixed and credential masking precedes licence value processing
def test_inventory_masks_and_bounds_license_values_without_using_location_as_source():
    dist = FakeDist("example", "1.0", metadata={"License": "password=hunter2 " + "x" * 200})

    package = inventory(lambda: [dist])[0]

    assert package.location == str(Path("/site"))
    assert package.license["entries"][0]["source"] == "License"
    assert len(package.license["entries"][0]["value"]) <= 160
    assert "hunter2" not in package.license["entries"][0]["value"]
    assert package.license["incomplete"] is True


# ported: LocalLicenseEvidenceTests.recognizesLicenceNamesAndUrlsSeenInTheSpringSample
@pytest.mark.parametrize(
    ("value", "spdx_id", "category"),
    [
        ("EPL 2.0", "EPL-2.0", "WEAK_COPYLEFT"),
        ("EDL 1.0", "BSD-3-Clause", "PERMISSIVE"),
        ("GPL-3.0-or-later", "GPL-3.0-or-later", "STRONG_COPYLEFT"),
        ("AGPL-3.0-only", "AGPL-3.0-only", "NETWORK_COPYLEFT"),
        ("GPL", None, "STRONG_COPYLEFT"),
        ("SSPL", None, "NETWORK_COPYLEFT"),
        ("BSD", None, "PERMISSIVE"),
        ("UNKNOWN", None, "OTHER_UNKNOWN"),
    ],
)
def test_license_classifier_maps_known_values_without_promoting_unknown(value: str, spdx_id: str | None, category: str):
    package = inventory(lambda: [FakeDist("example", "1.0", metadata={"License": value})])[0]

    assert package.license["entries"][0]["spdxId"] == spdx_id
    assert package.license["entries"][0]["category"] == category


# new: the classifier umbrella is not evidence by itself
def test_bare_osi_approved_classifier_produces_no_license_entry():
    package = inventory(lambda: [FakeDist("example", "1.0", metadata={"Classifier": "License :: OSI Approved"})])[0]

    assert package.license == {"entries": [], "incomplete": False}


# new: SPDX expression metadata preserves a known single identifier but does not parse compound expressions
def test_license_expression_maps_single_identifier_and_marks_compound_unknown():
    single = inventory(lambda: [FakeDist("one", "1", metadata={"License-Expression": "MIT"})])[0].license
    compound = inventory(lambda: [FakeDist("two", "1", metadata={"License-Expression": "MIT OR Apache-2.0"})])[
        0
    ].license

    assert single["entries"][0]["spdxId"] == "MIT"
    assert single["incomplete"] is False
    assert compound["entries"][0]["spdxId"] is None
    assert compound["entries"][0]["category"] == "OTHER_UNKNOWN"
    assert compound["incomplete"] is True


# new: a cut value stays bounded and signals incomplete evidence
def test_license_value_is_cut_to_160_characters():
    package = inventory(lambda: [FakeDist("example", "1.0", metadata={"License": "x" * 161})])[0]

    assert len(package.license["entries"][0]["value"]) == 160
    assert package.license["incomplete"] is True


# new: metadata too large to mask safely is not evidence; cutting it first could split a secret
def test_oversized_license_field_is_dropped_and_incomplete():
    package = inventory(lambda: [FakeDist("example", "1.0", metadata={"License": "x" * 65_537})])[0]

    assert package.license == {"entries": [], "incomplete": True}


# new: the classifier headers read are bounded
def test_license_classifiers_are_read_only_up_to_the_entry_limit():
    class Headers(dict[str, str]):
        def get_all(self, name: str, default: object = None) -> Iterator[str]:
            for index in range(10):
                yield f"License :: Example {index}"
            raise AssertionError("read past the limit")

    dist = FakeDist("example", "1.0")
    dist.metadata = Headers(Name="example")
    package = inventory(lambda: [dist])[0]

    assert len(package.license["entries"]) == 8
    assert package.license["incomplete"] is True


# new: a licence URL is recognised with either scheme
@pytest.mark.parametrize("scheme", ["http", "https"])
def test_license_url_is_recognised_with_either_scheme(scheme: str):
    url = f"{scheme}://www.apache.org/licenses/LICENSE-2.0.txt"
    package = inventory(lambda: [FakeDist("example", "1.0", metadata={"License": url})])[0]

    assert package.license["entries"][0]["spdxId"] == "Apache-2.0"


# new: only an http or https value is read as a licence URL
@pytest.mark.parametrize(
    "value",
    [
        "www.apache.org/licenses/license-2.0.txt",
        "//www.apache.org/licenses/license-2.0.txt",
        "www.gnu.org/software/classpath/license.html",
    ],
)
def test_license_url_without_a_scheme_is_not_recognised(value: str):
    (package,) = inventory(lambda: [FakeDist("demo", "1.0", metadata={"License": value})])

    assert [(entry["spdxId"], entry["category"]) for entry in package.license["entries"]] == [(None, "OTHER_UNKNOWN")]


def test_a_metadata_file_that_is_not_utf8_is_listed_with_incomplete_license_evidence(tmp_path: Path):
    for name, extra in (("bad", b"License: MIT\nAuthor: Jos\xe9\n"), ("good", b"License-Expression: MIT\n")):
        info = tmp_path / f"{name}-1.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_bytes(b"Metadata-Version: 2.1\nName: %b\nVersion: 1.0\n" % name.encode() + extra)

    packages, raised = [], ""
    try:
        packages = inventory(lambda: distributions(path=[str(tmp_path)]))
    except UnicodeDecodeError as error:
        raised = str(error)
    assert raised == "", "one undecodable METADATA file stops the whole inventory"
    found = {package.name: package for package in packages}

    assert sorted(found) == ["bad", "good"]
    assert found["bad"].version == "1.0"
    assert found["bad"].license["incomplete"] is True
    assert [entry["spdxId"] for entry in found["bad"].license["entries"]] == ["MIT"]
    assert found["good"].license["incomplete"] is False


_LATIN1 = b"Metadata-Version: 2.1\nName: bad\nVersion: 1.0\nAuthor: Jos\xe9\n"


def _egg_info_file(tmp_path: Path) -> str:
    (tmp_path / "bad-1.0.egg-info").write_bytes(_LATIN1)  # distutils installs write one file, not a directory
    return str(tmp_path)


def _zipped(tmp_path: Path) -> str:
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as packed:
        packed.writestr("bad-1.0.dist-info/METADATA", _LATIN1)
    return str(archive)


@pytest.mark.parametrize("layout", [_egg_info_file, _zipped])
def test_an_undecodable_distribution_is_listed_in_every_layout(tmp_path: Path, layout: Callable[[Path], str]):
    entry = layout(tmp_path)

    names = [package.name for package in inventory(lambda: distributions(path=[entry]))]

    assert names == ["bad"]


@pytest.mark.parametrize(
    ("classifier", "spdx_id", "category"),
    [
        ("BSD License", None, "PERMISSIVE"),
        ("Apache Software License", None, "PERMISSIVE"),
        ("ISC License (ISCL)", "ISC", "PERMISSIVE"),
        ("MIT No Attribution License (MIT-0)", "MIT-0", "PERMISSIVE"),
        ("Zero-Clause BSD (0BSD)", "0BSD", "PERMISSIVE"),
        ("The Unlicense (Unlicense)", "Unlicense", "PERMISSIVE"),
        ("zlib/libpng License", "Zlib", "PERMISSIVE"),
        ("CC0 1.0 Universal (CC0 1.0) Public Domain Dedication", "CC0-1.0", "PERMISSIVE"),
        ("Mozilla Public License 1.0 (MPL)", None, "WEAK_COPYLEFT"),
        ("Mozilla Public License 1.1 (MPL 1.1)", "MPL-1.1", "WEAK_COPYLEFT"),
        ("Mozilla Public License 2.0 (MPL 2.0)", "MPL-2.0", "WEAK_COPYLEFT"),
        ("Eclipse Public License 1.0 (EPL-1.0)", "EPL-1.0", "WEAK_COPYLEFT"),
        ("Eclipse Public License 2.0 (EPL-2.0)", "EPL-2.0", "WEAK_COPYLEFT"),
        ("Common Development and Distribution License 1.0 (CDDL-1.0)", "CDDL-1.0", "WEAK_COPYLEFT"),
        ("GNU Lesser General Public License v2 (LGPLv2)", None, "WEAK_COPYLEFT"),
        ("GNU Lesser General Public License v2 or later (LGPLv2+)", None, "WEAK_COPYLEFT"),
        ("GNU Lesser General Public License v3 (LGPLv3)", None, "WEAK_COPYLEFT"),
        ("GNU Lesser General Public License v3 or later (LGPLv3+)", "LGPL-3.0-or-later", "WEAK_COPYLEFT"),
        ("GNU Library or Lesser General Public License (LGPL)", None, "WEAK_COPYLEFT"),
        ("GNU General Public License (GPL)", None, "STRONG_COPYLEFT"),
        ("GNU General Public License v2 (GPLv2)", None, "STRONG_COPYLEFT"),
        ("GNU General Public License v2 or later (GPLv2+)", "GPL-2.0-or-later", "STRONG_COPYLEFT"),
        ("GNU General Public License v3 (GPLv3)", None, "STRONG_COPYLEFT"),
        ("GNU General Public License v3 or later (GPLv3+)", "GPL-3.0-or-later", "STRONG_COPYLEFT"),
        ("GNU Affero General Public License v3", None, "NETWORK_COPYLEFT"),
        ("GNU Affero General Public License v3 or later (AGPLv3+)", "AGPL-3.0-or-later", "NETWORK_COPYLEFT"),
    ],
)
def test_trove_license_classifiers_reach_their_category(classifier: str, spdx_id: str | None, category: str):
    metadata = {"Classifier": f"License :: OSI Approved :: {classifier}"}

    [entry] = inventory(lambda: [FakeDist("example", "1.0", metadata=metadata)])[0].license["entries"]

    assert (entry["spdxId"], entry["category"]) == (spdx_id, category)
