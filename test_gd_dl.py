#!/usr/bin/env python3
"""Unit tests for gd_dl."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import gd_dl


class TestIdentifierParsing(unittest.TestCase):
    def test_details_url_with_track_file(self) -> None:
        url = (
            "https://archive.org/details/"
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16/gd73-11-11d1t01.flac"
        )
        self.assertEqual(
            gd_dl.parse_identifier(url),
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
        )

    def test_details_url_without_track_file(self) -> None:
        url = "https://www.archive.org/details/gd1977-05-08.sbd.hicks.4982.sbeok.shnf?foo=1"
        self.assertEqual(
            gd_dl.parse_identifier(url),
            "gd1977-05-08.sbd.hicks.4982.sbeok.shnf",
        )

    def test_download_url(self) -> None:
        url = "https://archive.org/download/gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16/"
        self.assertEqual(
            gd_dl.parse_identifier(url),
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
        )

    def test_bare_identifier(self) -> None:
        self.assertEqual(
            gd_dl.parse_identifier("gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16"),
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
        )

    def test_rejects_bad_host_and_traversal(self) -> None:
        with self.assertRaises(ValueError):
            gd_dl.parse_identifier("https://example.com/details/gd1973-11-11")
        with self.assertRaises(ValueError):
            gd_dl.parse_identifier("../etc/passwd")
        with self.assertRaises(ValueError):
            gd_dl.parse_identifier("")


class TestMetadataAndNaming(unittest.TestCase):
    def _sample_payload(self) -> dict:
        return {
            "metadata": {
                "identifier": "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
                "title": "Grateful Dead Live at Winterland Arena on 1973-11-11",
                "date": "1973-11-11",
                "venue": "Winterland Arena",
                "coverage": "San Francisco, CA",
            },
            "files": [
                {
                    "name": "gd73-11-11d1t01.flac",
                    "format": "Flac",
                    "size": "19226648",
                    "private": "true",
                },
                {
                    "name": "gd73-11-11d1t10.mp3",
                    "format": "VBR MP3",
                    "title": "Playing in the Band",
                    "size": "1000",
                    "md5": "abc",
                },
                {
                    "name": "gd73-11-11d1t02.mp3",
                    "format": "VBR MP3",
                    "title": "Bertha ->",
                    "size": "2000",
                    "md5": "def",
                },
                {
                    "name": "gd73-11-11d1t01.mp3",
                    "format": "VBR MP3",
                    "title": "The Promised Land ->",
                    "size": "3000",
                    "md5": "ghi",
                },
                {
                    "name": "gd73-11-11d1t99.mp3",
                    "format": "VBR MP3",
                    "title": "Secret Track",
                    "size": "4000",
                    "private": "true",
                },
                {
                    "name": "gd73-11-11d1t01.ogg",
                    "format": "Ogg Vorbis",
                    "size": "5000",
                },
            ],
        }

    def test_extracts_only_public_vbr_mp3_in_natural_order(self) -> None:
        show = gd_dl.parse_show_metadata(
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
            self._sample_payload(),
        )
        self.assertEqual(show.skipped_private_count, 1)
        self.assertEqual(
            [t.name for t in show.tracks],
            ["gd73-11-11d1t01.mp3", "gd73-11-11d1t02.mp3", "gd73-11-11d1t10.mp3"],
        )
        self.assertEqual(show.total_bytes, 6000)

    def test_dirname_and_filenames(self) -> None:
        show = gd_dl.parse_show_metadata(
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
            self._sample_payload(),
        )
        self.assertEqual(
            gd_dl.build_show_dirname(show),
            "1973-11-11 - Winterland Arena [gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16]",
        )
        self.assertEqual(
            gd_dl.build_show_dirname(show, id_only=True),
            "gd1973-11-11.sbd.rolfe-miller.83318.sbeok.flac16",
        )
        self.assertEqual(
            gd_dl.build_track_filenames(show.tracks, rename_by_title=False),
            ["gd73-11-11d1t01.mp3", "gd73-11-11d1t02.mp3", "gd73-11-11d1t10.mp3"],
        )
        self.assertEqual(
            gd_dl.build_track_filenames(show.tracks, rename_by_title=True),
            [
                "01 - The Promised Land.mp3",
                "02 - Bertha.mp3",
                "03 - Playing in the Band.mp3",
            ],
        )


class _FakeHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self._buf = io.BytesIO(payload)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestDownloadVerification(unittest.TestCase):
    def test_download_verifies_md5_and_skips_repeat(self) -> None:
        data = b"fake mp3 audio payload for winterland 1973-11-11"
        digest = hashlib.md5(data).hexdigest()
        track = gd_dl.TrackFile(
            name="gd73-11-11d1t01.mp3",
            size=len(data),
            md5=digest,
            title="The Promised Land",
            track="01",
            length="03:02",
            bitrate="190",
        )

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / track.name
            with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(data)):
                res1 = gd_dl.download_track("gd1973-11-11", track, dest, retries=0)
            self.assertEqual(res1.status, "downloaded")
            self.assertEqual(dest.read_bytes(), data)

            # Second run skips without making a network request.
            with mock.patch("urllib.request.urlopen", side_effect=AssertionError("should skip")):
                res2 = gd_dl.download_track("gd1973-11-11", track, dest, retries=0)
            self.assertEqual(res2.status, "skipped")

    def test_md5_mismatch_fails_and_cleans_part_file(self) -> None:
        data = b"corrupted bytes"
        track = gd_dl.TrackFile(
            name="gd73-11-11d1t01.mp3",
            size=len(data),
            md5="0" * 32,
            title=None,
            track=None,
            length=None,
            bitrate=None,
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / track.name
            with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(data)):
                res = gd_dl.download_track("gd1973-11-11", track, dest, retries=0)
            self.assertEqual(res.status, "failed")
            self.assertIn("MD5 mismatch", res.error or "")
            self.assertFalse(dest.exists())
            self.assertFalse((Path(tmp) / f".{track.name}.part").exists())

    def test_403_does_not_retry(self) -> None:
        track = gd_dl.TrackFile(
            name="gd73-11-11d1t01.mp3",
            size=10,
            md5=None,
            title=None,
            track=None,
            length=None,
            bitrate=None,
        )
        err = urllib.error.HTTPError("https://archive.org/download/x/y", 403, "Forbidden", {}, None)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / track.name
            with mock.patch("urllib.request.urlopen", side_effect=err) as m_open:
                res = gd_dl.download_track("gd1973-11-11", track, dest, retries=3)
            self.assertEqual(res.status, "failed")
            self.assertIn("403", res.error or "")
            self.assertEqual(m_open.call_count, 1)


if __name__ == "__main__":
    unittest.main()
