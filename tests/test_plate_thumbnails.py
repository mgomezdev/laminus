"""Plate renders written into the 3MFs that the pack routes return."""
import io
import struct
import zipfile
import zlib

import numpy as np

from app import preview_3mf as pv
from tests.test_plate_isolation import _bed, _project


def _alpha(png: bytes) -> np.ndarray:
    """Alpha channel of a PNG written by preview_3mf (RGBA8, unfiltered rows)."""
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    w, h = struct.unpack(">II", png[16:24])
    at, idat = 8, b""
    while at < len(png):
        n = struct.unpack(">I", png[at:at + 4])[0]
        if png[at + 4:at + 8] == b"IDAT":
            idat += png[at + 8:at + 8 + n]
        at += n + 12
    raw = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(h, 1 + w * 4)
    return raw[:, 1:].reshape(h, w, 4)[:, :, 3]


def _two_plates(path):
    _project(path, [[("1", (40, 40, 40), 60, 60)],
                    [("2", (30, 30, 30), 300, 60), ("3", (20, 20, 20), 340, 60)]], _bed(256, 256, 256))


def test_every_plate_gets_an_image(tmp_path):
    p = tmp_path / "a.3mf"
    _two_plates(p)
    pv.add_plate_thumbnails(str(p))
    with zipfile.ZipFile(p) as z:
        one, two = z.read("Metadata/plate_1.png"), z.read("Metadata/plate_2.png")
        assert z.testzip() is None
    assert _alpha(one).max() == 255 and _alpha(two).max() == 255
    assert one != two


def test_large_flat_faces_are_solid(tmp_path):
    """A box is convex, so a transparent pixel between two drawn ones in a row is a hole."""
    p = tmp_path / "a.3mf"
    _two_plates(p)
    drawn = _alpha(pv.plate_images(str(p))[1]) > 0
    assert drawn.sum() > 0.3 * drawn.size
    for row in drawn:
        cols = np.nonzero(row)[0]
        if len(cols):
            assert len(cols) == cols[-1] - cols[0] + 1


def test_each_copy_is_drawn_where_it_sits(tmp_path):
    """Two build items of one object: both must show, not the first one twice."""
    p = tmp_path / "a.3mf"
    _project(p, [[("1", (20, 20, 20), 40, 40)]], _bed(256, 256, 256))
    with zipfile.ZipFile(p) as z:
        files = {n: z.read(n) for n in z.namelist()}
    model, ms = files["3D/3dmodel.model"].decode(), files["Metadata/model_settings.config"].decode()
    item = model[model.index("<item "):model.index("</build>")]
    files["3D/3dmodel.model"] = model.replace(item, item + item.replace(" 40 40 0", " 200 40 0")).encode()
    mi = ms[ms.index("<model_instance>"):ms.index("</plate>")]
    files["Metadata/model_settings.config"] = ms.replace(
        mi, mi + mi.replace('"instance_id" value="0"', '"instance_id" value="1"')).encode()
    with zipfile.ZipFile(p, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    drawn = _alpha(pv.plate_images(str(p))[1]) > 0
    cols = np.nonzero(drawn.any(0))[0]
    assert np.count_nonzero(np.diff(cols) > 1) == 1        # two separate shapes


def test_an_image_already_there_is_kept(tmp_path):
    p = tmp_path / "a.3mf"
    _two_plates(p)
    with zipfile.ZipFile(p, "a") as z:
        z.writestr("Metadata/plate_1.png", b"orca's own")
    pv.add_plate_thumbnails(str(p))
    with zipfile.ZipFile(p) as z:
        assert z.read("Metadata/plate_1.png") == b"orca's own"
        assert z.namelist().count("Metadata/plate_1.png") == 1
        assert "Metadata/plate_2.png" in z.namelist()
