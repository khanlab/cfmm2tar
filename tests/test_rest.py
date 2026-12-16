"""Tests for the REST backend, using a fake server (no network, no real token)."""

import io
import os
import sys
import tarfile
import zipfile

import pydicom
import pytest
import requests
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, generate_uid

from cfmm2tar import api, auth, cli, rest_client, retrieve_cfmm_tar
from cfmm2tar.rest_client import IncompleteDownload, RestClient, RestError, SeriesFilter

STUDY = "1.2.3"
PIXELS = bytes(range(128))


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("CFMM_TOKEN", "CFMM_CLIENT_ID", "CFMM_ISSUER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(auth, "_env_token", None)
    monkeypatch.setattr(auth, "_device_logins", {})
    monkeypatch.setattr(rest_client.time, "sleep", lambda s: None)


def dicom(series, number, study=STUDY):
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID = MRImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID = generate_uid()
    ds.StudyInstanceUID, ds.SeriesInstanceUID = study, series
    ds.PatientName, ds.StudyDescription, ds.StudyDate = "sub01", "Khan^Test", "20240101"
    ds.StudyID, ds.Modality = "1", "MR"
    ds.SeriesNumber, ds.InstanceNumber = int(series[-1]), number
    ds.ProtocolName = ds.SeriesDescription = "x"
    ds.ContentDate = "20240101"
    ds.Rows = ds.Columns = 8
    ds.add_new(0x7FE00010, "OW", PIXELS)
    f = io.BytesIO()
    ds.save_as(f, enforce_file_format=True)
    return f.getvalue()


def zipped(files):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as z:
        for i, data in enumerate(files):
            z.writestr(f"../../evil/{i}", data)
        z.writestr("DICOMDIR", b"index")
    return f.getvalue()


class Reply:
    def __init__(self, status=200, body=b"", data=None):
        self.status_code, self._body, self._data = status, body, data

    def json(self):
        return self._data

    def iter_content(self, size):
        for i in range(0, len(self._body), 1000):
            yield self._body[i : i + 1000]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def attr(value):
    return {"vr": "LO", "Value": [value]}


def series_item(uid, n, desc="x", modality="MR", count=2):
    return {
        "0020000E": attr(uid),
        "00200011": attr(n),
        "0008103E": attr(desc),
        "00080060": attr(modality),
        "00201209": attr(count),
    }


class Server:
    """Stands in for requests.Session."""

    def __init__(self):
        self.calls, self.overrides, self.page = [], [], 100
        self.studies = [{"0020000D": attr(STUDY), "00100010": attr({"Alphabetic": "A^B^^"})}]
        self.series = [series_item("1.2.3.1", 1, "T1w"), series_item("1.2.3.2", 2, "BOLD_run1")]
        self.zips = {s: zipped([dicom(s, 1), dicom(s, 2)]) for s in ("1.2.3.1", "1.2.3.2")}

    def get(self, url, params=None, headers=None, auth=None, **kw):
        assert kw["allow_redirects"] is False
        prepared = requests.Request("GET", url, auth=auth).prepare()
        self.calls.append((url, params, headers, prepared.headers["Authorization"]))
        if self.overrides:
            reply = self.overrides.pop(0)
            if isinstance(reply, Exception):
                raise reply
            if reply is not None:
                return reply
        last = url.rsplit("/", 1)[1]
        if last in self.zips:
            return Reply(body=self.zips[last])
        items = self.studies if last == "studies" else self.series
        page = items[params["offset"] :][: min(self.page, params["limit"])]
        return Reply(data=page) if page else Reply(204)


class Tokens:
    def __init__(self, *tokens):
        self.tokens = list(tokens)

    def get_token(self):
        return self.tokens[0]

    def refresh(self, stale):
        if len(self.tokens) > 1:
            self.tokens.pop(0)
            return True
        return False


@pytest.fixture
def server():
    return Server()


def make(server, *tokens):
    return RestClient(Tokens(*(tokens or ("t",))), session=server)


# ---- search ----


def test_query_studies(server):
    (study,) = make(server).query_studies("Khan^*", "20240101-", "*")
    assert study["PatientName"] == "A^B" and study["StudyDate"] == ""
    params = server.calls[0][1]
    assert params["StudyDescription"] == "Khan^*" and params["StudyDate"] == "20240101-"
    assert "PatientName" not in params
    assert server.calls[0][3] == "Bearer t"


def test_paging_when_server_uses_smaller_pages(server):
    server.page = 2
    server.studies = [{"0020000D": attr(f"1.{i}")} for i in range(5)]
    assert len(make(server).query_studies()) == 5


def test_paging_stops_if_offset_is_ignored(server):
    server.overrides = [Reply(data=server.studies)] * 10
    assert len(make(server).query_studies()) == 1
    assert len(server.calls) == 2


def test_bad_tag_and_uid_rejected(server):
    with pytest.raises(ValueError):
        make(server).query_studies(additional_tags={"nope": "x"})
    with pytest.raises(ValueError):
        make(server).query_series("1.2/../3")
    assert not server.calls


@pytest.mark.parametrize(
    "kw, expected",
    [
        ({"numbers": [2]}, ["1.2.3.2"]),
        ({"descriptions": ["bold*"]}, ["1.2.3.2"]),
        ({"descriptions": ["T1w", "BOLD*"], "numbers": [1]}, ["1.2.3.1"]),
        ({"uids": ["1.2.3.1"]}, ["1.2.3.1"]),
        ({"modalities": ["ct"]}, []),
        ({}, ["1.2.3.1", "1.2.3.2"]),
    ],
)
def test_series_filter(server, kw, expected):
    found = make(server).query_series(STUDY, SeriesFilter(**kw))
    assert [s["SeriesInstanceUID"] for s in found] == expected


# ---- errors ----


def test_expired_token_is_renewed_once(server):
    server.overrides = [Reply(401)]
    assert make(server, "old", "new").query_studies()
    assert [c[3] for c in server.calls[:2]] == ["Bearer old", "Bearer new"]


@pytest.mark.parametrize("status", [401, 403, 404, 302, 406])
def test_errors_stop_at_once(server, status):
    server.overrides = [Reply(status)]
    with pytest.raises(RestError, match=str(status)):
        make(server).query_studies()
    assert len(server.calls) == 1


def test_retries_busy_server_then_gives_up(server):
    server.overrides = [Reply(503), requests.ConnectionError()]
    assert make(server).query_studies()
    server.overrides = [Reply(503)] * 3
    with pytest.raises(RestError, match="503"):
        make(server).query_studies()


def test_https_only():
    with pytest.raises(ValueError):
        RestClient(Tokens("t"), "http://example.com")


# ---- download ----


def test_retrieve_study(server, tmp_path):
    folder, series = make(server).retrieve_study(STUDY, tmp_path / "t")
    files = sorted(p for p in (tmp_path / "t").rglob("*") if p.is_file())
    assert len(files) == 4 and len(series) == 2
    assert all(str(p).startswith(folder) and p.suffix == ".dcm" for p in files)
    assert pydicom.dcmread(files[0]).PixelData == PIXELS
    assert os.listdir(tmp_path) == ["t"]  # names inside the ZIP were not used


def test_interrupted_download_is_retried(server, tmp_path):
    cut = Reply(body=server.zips["1.2.3.1"][:500])
    # the two search pages, then a truncated ZIP
    server.overrides = [None, None, cut]
    folder, _ = make(server).retrieve_study(STUDY, tmp_path)
    assert sum(len(f) for _, _, f in os.walk(folder)) == 4


def test_missing_files_fail_and_leave_nothing(server, tmp_path):
    server.series = [series_item("1.2.3.1", 1, count=3)]
    with pytest.raises(IncompleteDownload, match="Got 2"):
        make(server).retrieve_study(STUDY, tmp_path)
    assert os.listdir(tmp_path) == []


def test_wrong_series_rejected(server, tmp_path):
    server.zips["1.2.3.1"] = zipped([dicom("1.2.3.9", 1), dicom("1.2.3.9", 2)])
    with pytest.raises(RestError, match="different series"):
        make(server).retrieve_study(STUDY, tmp_path)
    assert os.listdir(tmp_path) == []


# ---- tar ----


def run_main(server, tmp_path, **kw):
    out, temp = tmp_path / "out", tmp_path / "temp"
    out.mkdir(exist_ok=True)
    retrieve_cfmm_tar.main(
        None, None, "", "*", str(temp), False, str(out), "-", "*", STUDY, "", "",
        str(out / "study_metadata.tsv"), rest_client=make(server), **kw,
    )  # fmt: skip
    assert os.listdir(temp) == []
    return sorted(p.name for p in out.glob("*.tar*"))


def test_full_tar(server, tmp_path):
    (name,) = run_main(server, tmp_path)
    with tarfile.open(tmp_path / "out" / name) as t:
        assert len(t.getnames()) == 4
        data = pydicom.dcmread(io.BytesIO(t.extractfile(t.getnames()[0]).read()))
    assert data.PixelData == PIXELS


@pytest.mark.parametrize("gz", [False, True])
def test_partial_tar_does_not_replace_full(server, tmp_path, gz):
    (full,) = run_main(server, tmp_path, use_gzip=gz)
    names = run_main(server, tmp_path, use_gzip=gz, series_filter=SeriesFilter(numbers=[2]))
    assert len(names) == 2 and full in names
    (part,) = set(names) - {full}
    assert "_series-" in part and part.endswith(".tar.gz" if gz else ".tar")
    with tarfile.open(tmp_path / "out" / part) as t:
        assert len(t.getnames()) == 2
    assert not [p for p in os.listdir(tmp_path / "out") if p.startswith(".")]


def test_no_matching_series(server, tmp_path):
    (tmp_path / "temp").mkdir()
    assert run_main(server, tmp_path, series_filter=SeriesFilter(numbers=[99])) == []


# ---- tokens ----


def test_env_token_removed_but_reusable(monkeypatch):
    monkeypatch.setenv("CFMM_TOKEN", "Bearer abc")
    assert auth.get_provider().get_token() == "abc"
    assert "CFMM_TOKEN" not in os.environ
    assert auth.get_provider().get_token() == "abc"


def test_no_token():
    with pytest.raises(auth.AuthError):
        auth.get_provider()


# ---- command line and API ----


def run_cli(monkeypatch, server, *args):
    monkeypatch.setenv("CFMM_TOKEN", "t")
    monkeypatch.setattr(rest_client.requests, "Session", lambda: server)
    monkeypatch.setattr(sys, "argv", ["cfmm2tar", *map(str, args)])
    try:
        cli.main()
    except SystemExit as e:
        return e.code
    return 0


def test_cli_download_and_list(monkeypatch, server, tmp_path):
    common = ("--backend", "rest", "--temp-dir", tmp_path / "t")
    assert not run_cli(monkeypatch, server, *common, "--series-number", 1, tmp_path / "o")
    assert len(list((tmp_path / "o").glob("*_series-*.tar"))) == 1
    assert not run_cli(monkeypatch, server, *common, "--list-series", tmp_path / "o")
    assert len((tmp_path / "o" / "series_metadata.tsv").read_text().splitlines()) == 3
    assert not run_cli(monkeypatch, server, *common, "-m", tmp_path / "o")


def test_cli_rejects_series_options_with_dcm4che(monkeypatch, server, tmp_path):
    assert run_cli(monkeypatch, server, "--series-number", 1, tmp_path) == 2
    assert run_cli(monkeypatch, server, "--list-series", tmp_path) == 2


def test_cli_reports_errors(monkeypatch, server, tmp_path, capsys):
    server.overrides = [Reply(401)]
    assert run_cli(monkeypatch, server, "--backend", "rest", "-m", tmp_path) == 1
    assert "401" in capsys.readouterr().err


def test_api(monkeypatch, server, tmp_path):
    monkeypatch.setenv("CFMM_TOKEN", "t")
    monkeypatch.setattr(rest_client.requests, "Session", lambda: server)
    assert len(api.query_metadata(backend="rest")) == 1
    assert len(api.query_series(STUDY)) == 2
    api.download_studies(str(tmp_path / "o"), backend="rest", temp_dir=str(tmp_path / "t"))
    assert len(list((tmp_path / "o").glob("*.tar"))) == 1
    api.download_studies_from_metadata(
        str(tmp_path / "o"), [{"StudyInstanceUID": STUDY}], backend="rest",
        temp_dir=str(tmp_path / "t"), series_filter=SeriesFilter(numbers=[1]),
    )  # fmt: skip
    assert len(list((tmp_path / "o").glob("*.tar"))) == 2
    with pytest.raises(ValueError):
        api.download_studies(str(tmp_path), series_filter=SeriesFilter(numbers=[1]))
