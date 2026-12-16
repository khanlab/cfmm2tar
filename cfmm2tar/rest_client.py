"""
Search and download through the CFMM DICOMweb REST API.
"""

import fnmatch
import logging
import os
import re
import shutil
import tempfile
import time
import zipfile
from dataclasses import dataclass, field

import pydicom
import requests
from requests.auth import AuthBase

DEFAULT_REST_URL = "https://dicom.cfmm.uwo.ca/dcm4chee-arc/aets/CFMMARC/rs"

STUDY_TAGS = {
    "0020000D": "StudyInstanceUID",
    "00100010": "PatientName",
    "00100020": "PatientID",
    "00080020": "StudyDate",
    "00081030": "StudyDescription",
}
SERIES_TAGS = {
    "0020000D": "StudyInstanceUID",
    "0020000E": "SeriesInstanceUID",
    "00200011": "SeriesNumber",
    "0008103E": "SeriesDescription",
    "00080060": "Modality",
    "00201209": "NumberOfSeriesRelatedInstances",
}

_UID = re.compile(r"[0-9]+(\.[0-9]+)*")
_TAG = re.compile(r"[0-9A-F]{8}")


class RestError(RuntimeError):
    """A request to the DICOMweb server failed."""


class IncompleteDownload(RestError):
    """A series download was cut short or did not match what the server listed."""


@dataclass
class SeriesFilter:
    """
    Which series of a study to use. Every field that is given must match; a field with
    several values matches any of them. Descriptions are case-insensitive and allow * and ?.
    """

    uids: list[str] = field(default_factory=list)
    numbers: list[int] = field(default_factory=list)
    descriptions: list[str] = field(default_factory=list)
    modalities: list[str] = field(default_factory=list)

    def __bool__(self):
        return bool(self.uids or self.numbers or self.descriptions or self.modalities)

    def matches(self, series):
        if self.uids and series["SeriesInstanceUID"] not in self.uids:
            return False
        if self.numbers and series["SeriesNumber"] not in {str(n) for n in self.numbers}:
            return False
        if self.modalities and series["Modality"].upper() not in {
            m.upper() for m in self.modalities
        }:
            return False
        description = series["SeriesDescription"].lower()
        return not self.descriptions or any(
            fnmatch.fnmatchcase(description, p.lower()) for p in self.descriptions
        )


class _Bearer(AuthBase):
    # An explicit auth object also stops requests from using a matching ~/.netrc entry
    def __init__(self, token):
        self._token = token

    def __call__(self, request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        return request


def _check_uid(uid):
    uid = uid.strip().strip("'\"")
    if not _UID.fullmatch(uid):
        raise ValueError(f"Not a valid DICOM UID: {uid!r}")
    return uid


def _value(item, tag):
    """Text of one DICOM JSON attribute ('' if missing)."""
    parts = []
    for v in item.get(tag, {}).get("Value", []):
        if isinstance(v, dict):
            v = v.get("Alphabetic", "").rstrip("^")
        parts.append("" if v is None else str(v))
    return "\\".join(parts)


class RestClient:
    MAX_ATTEMPTS = 3
    PAGE_SIZE = 200
    TIMEOUT = (30, 300)  # seconds to connect, and between chunks of data

    def __init__(self, token_provider, base_url=DEFAULT_REST_URL, session=None):
        if not base_url.startswith("https://"):
            raise ValueError("The REST address must start with https://, to protect the token")
        self.logger = logging.getLogger(__name__)
        self._tokens = token_provider
        self._base = base_url.rstrip("/")
        self._session = session or requests.Session()

    # ---- requests ----

    def _get(self, path, accept, params=None, stream=False):
        """GET with one token renewal, and retries if the server is unreachable or busy."""
        renewed = False
        attempt = 1
        while True:
            token = self._tokens.get_token()
            problem = None
            try:
                r = self._session.get(
                    self._base + path,
                    params=params,
                    headers={"Accept": accept},
                    auth=_Bearer(token),
                    stream=stream,
                    timeout=self.TIMEOUT,
                    allow_redirects=False,  # a redirect means a login page, not data
                )
            except (requests.ConnectionError, requests.Timeout) as e:
                problem = type(e).__name__
            else:
                if r.status_code in (200, 204):
                    return r
                r.close()
                status = r.status_code
                if status == 401 and not renewed and self._tokens.refresh(token):
                    renewed = True
                    continue
                if status == 401:
                    raise RestError("The token was not accepted (HTTP 401). Get a new one.")
                if status == 403:
                    raise RestError("Your account is not allowed to do this (HTTP 403).")
                if status == 404:
                    raise RestError("Not found on the server (HTTP 404).")
                if status not in (429, 500, 502, 503, 504):
                    raise RestError(f"Unexpected reply from the server (HTTP {status}).")
                problem = f"HTTP {status}"
            if attempt >= self.MAX_ATTEMPTS:
                raise RestError(f"The server could not be reached ({problem}).")
            self.logger.warning(f"{problem}; trying again")
            time.sleep(2**attempt)
            attempt += 1

    def _search(self, path, params, key):
        """All results of a search, one page at a time."""
        found = {}
        offset = 0
        while True:
            page_params = {**params, "limit": self.PAGE_SIZE, "offset": offset}
            r = self._get(path, "application/dicom+json", page_params)
            try:
                page = [] if r.status_code == 204 else r.json()
            except ValueError:
                raise RestError("The server's search reply was not valid JSON.") from None
            before = len(found)
            for item in page:
                found.setdefault(_value(item, key), item)
            # The server may use smaller pages than asked, so only stop at an empty one.
            # A page with nothing new means it ignored the offset.
            if not page or len(found) == before:
                return list(found.values())
            offset += len(page)

    # ---- search ----

    def query_studies(
        self, study_description="*", study_date="-", patient_name="*", additional_tags=None
    ):
        tags = dict(STUDY_TAGS)
        for tag, name in (additional_tags or {}).items():
            tag = tag.upper().replace(" ", "")
            if not _TAG.fullmatch(tag):
                raise ValueError(f"Not a valid DICOM tag: {tag!r}")
            tags[tag] = name
        params = {"includefield": list(tags)}
        if study_description not in ("", "*"):
            params["StudyDescription"] = study_description
        if study_date not in ("", "-", "*"):
            params["StudyDate"] = study_date
        if patient_name not in ("", "*"):
            params["PatientName"] = patient_name
        items = self._search("/studies", params, "0020000D")
        studies = [{name: _value(i, tag) for tag, name in tags.items()} for i in items]
        return [s for s in studies if s["StudyInstanceUID"]]

    def query_series(self, study_uid, series_filter=None):
        study_uid = _check_uid(study_uid)
        items = self._search(
            f"/studies/{study_uid}/series", {"includefield": list(SERIES_TAGS)}, "0020000E"
        )
        series = [{name: _value(i, tag) for tag, name in SERIES_TAGS.items()} for i in items]
        for s in series:
            s["StudyInstanceUID"] = s["StudyInstanceUID"] or study_uid
        if series_filter:
            series = [s for s in series if series_filter.matches(s)]
        return sorted(series, key=lambda s: (int(s["SeriesNumber"] or 0), s["SeriesInstanceUID"]))

    # ---- download ----

    def retrieve_study(self, study_uid, output_dir, series_filter=None):
        """
        Download a study, or the series of it that match, into a new folder in output_dir.

        Returns (folder, series downloaded). Raises, leaving no files behind, unless every
        series is complete. Returns (None, []) if no series match.
        """
        study_uid = _check_uid(study_uid)
        series = self.query_series(study_uid, series_filter)
        if not series:
            return None, []
        os.makedirs(output_dir, exist_ok=True)
        # A new private folder each time, so files from another run can't get into the tar
        folder = tempfile.mkdtemp(prefix=f"rest_{study_uid}_", dir=output_dir)
        try:
            for i, s in enumerate(series):
                self.logger.info(f"Downloading series {i + 1} of {len(series)}")
                self._retrieve_series(study_uid, s, os.path.join(folder, f"{i:04d}"))
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return folder, series

    def _retrieve_series(self, study_uid, series, folder):
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                return self._retrieve_series_once(study_uid, series, folder)
            except IncompleteDownload as e:
                shutil.rmtree(folder, ignore_errors=True)
                if attempt == self.MAX_ATTEMPTS:
                    raise
                self.logger.warning(f"{e}; trying again")
                time.sleep(2**attempt)

    def _retrieve_series_once(self, study_uid, series, folder):
        series_uid = _check_uid(series["SeriesInstanceUID"])
        path = f"/studies/{study_uid}/series/{series_uid}"
        os.makedirs(folder)
        with tempfile.TemporaryFile(dir=folder) as f:
            with self._get(path, "application/zip;transfer-syntax=*", stream=True) as r:
                try:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
                except requests.RequestException as e:
                    raise IncompleteDownload(f"Download interrupted ({type(e).__name__})") from None
            f.seek(0)
            try:
                count = self._unpack(f, folder, study_uid, series_uid)
            except (zipfile.BadZipFile, EOFError):
                raise IncompleteDownload("The download was not a complete ZIP file") from None
        expected = series["NumberOfSeriesRelatedInstances"]
        if not count or (expected and count != int(expected)):
            raise IncompleteDownload(f"Got {count} files, but the server lists {expected or '?'}")

    @staticmethod
    def _unpack(f, folder, study_uid, series_uid):
        """Extract the DICOM files under names we choose, never the names in the ZIP."""
        seen = set()
        with zipfile.ZipFile(f) as z:
            for info in z.infolist():
                if info.is_dir() or os.path.basename(info.filename).upper() == "DICOMDIR":
                    continue
                target = os.path.join(folder, f"{len(seen):06d}.dcm")
                # Reading to the end also checks the ZIP's checksum
                with z.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                try:
                    ds = pydicom.dcmread(
                        target,
                        stop_before_pixels=True,
                        specific_tags=["SOPInstanceUID", "StudyInstanceUID", "SeriesInstanceUID"],
                    )
                except pydicom.errors.InvalidDicomError:
                    os.remove(target)  # e.g. an index or readme file
                    continue
                if ds.get("StudyInstanceUID") != study_uid or (
                    ds.get("SeriesInstanceUID") != series_uid
                ):
                    raise RestError("The server sent a file from a different series.")
                if ds.get("SOPInstanceUID") in seen:
                    os.remove(target)
                    continue
                seen.add(ds.get("SOPInstanceUID"))
        return len(seen)
