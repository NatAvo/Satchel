"""Huge TOCs (QuestieDB's baked builds store their database as ## lines) are read only at
the top, where the headers Satchel needs are, so listing AddOns stays quick."""

import zipfile

from satchel import wow
from satchel.store import inspect_zip

HEADERS = "## Interface: 16001\n## Title: BigDB\n## Version: 1.2.3\n## X-Website: https://github.com/a/bigdb\n"
# Well past TOC_HEAD_BYTES, made of ## lines like QuestieDB's, with a header that would
# change the result if it were read.
FILLER = "".join(f"## X-Data-{n}: {'x' * 200}\n" for n in range(3000)) + "## Title: Read too far\n"


def test_toc_head_keeps_small_tocs_whole():
    data = HEADERS.encode()
    assert wow.toc_head(data) == data


def test_toc_head_stops_at_a_line_end_within_the_limit():
    data = (HEADERS + FILLER).encode()
    head = wow.toc_head(data)
    assert len(head) <= wow.TOC_HEAD_BYTES
    assert head.endswith(b"\n")
    assert head.startswith(HEADERS.encode())


def test_read_folder_reads_only_the_top_of_a_huge_toc(tmp_path):
    folder = tmp_path / "BigDB"
    folder.mkdir()
    (folder / "BigDB.toc").write_text(HEADERS + FILLER, "utf-8")
    assert len((folder / "BigDB.toc").read_bytes()) > wow.TOC_HEAD_BYTES
    info = wow.read_folder(folder, 16001)
    assert (info.title, info.version, info.status) == ("BigDB", "1.2.3", wow.STATUS_OK)
    assert ("github", "a/bigdb") in info.links
    assert wow.loads_on_forever(folder)


def test_inspect_zip_reads_only_the_top_of_a_huge_toc(tmp_path):
    path = tmp_path / "bigdb.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("BigDB/BigDB.toc", HEADERS + FILLER)
        archive.writestr("BigDB/core.lua", "-- code")
    info = inspect_zip(path, 16001)["BigDB"]
    assert (info.title, info.version, info.status) == ("BigDB", "1.2.3", wow.STATUS_OK)
