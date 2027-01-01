import shutil
import subprocess

import pytest
from conftest import make_video
from PIL import Image

from valid_social_cli.errors import UsageProblem
from valid_social_cli.media import (
    ImageRule,
    VideoRule,
    inspect,
    prepare_image,
    prepare_video,
    video_problem,
)

JPEG = ImageRule(("image/jpeg",), 200_000, max_side=1000, ratio=(0.8, 1.91))


def test_good_image_is_left_alone(picture, tmp_path):
    path = picture()
    assert prepare_image(path, "alt", JPEG, tmp_path).path == path


def test_image_is_converted_shrunk_and_padded(tmp_path):
    source = tmp_path / "wide.png"
    Image.effect_noise((3000, 900), 90).convert("RGBA").save(source)
    made = prepare_image(source, "", JPEG, tmp_path)
    assert made.info.mime == "image/jpeg"
    assert made.info.size <= 200_000
    assert max(made.info.width, made.info.height) <= 1000
    assert made.info.width / made.info.height <= 1.92
    assert source.exists()


def test_location_data_is_removed_and_rotation_kept(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6  # turned on its side
    exif.get_ifd(0x8825)[1] = "N"
    source = tmp_path / "phone.jpg"
    Image.new("RGB", (400, 300)).save(source, exif=exif)
    made = prepare_image(source, "", ImageRule(("image/jpeg",), 1_000_000), tmp_path)
    with Image.open(made.path) as result:
        assert not result.getexif()
        assert result.size == (300, 400)


def test_video_header_is_read(tmp_path):
    info = inspect(make_video(tmp_path / "a.mp4", seconds=90))
    assert (info.kind, info.seconds, info.width, info.height) == ("video", 90, 1280, 720)
    assert "limit is 60 seconds" in (video_problem(info, VideoRule(10**9, max_seconds=60)) or "")


@pytest.mark.parametrize("content", [b"", b"not an image", b"\x89PNG\r\n\x1a\nbroken"])
def test_unreadable_files_are_explained(tmp_path, content):
    path = tmp_path / "x.png"
    path.write_bytes(content)
    with pytest.raises(UsageProblem, match="not an image or video"):
        inspect(path)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
def test_video_is_converted_with_ffmpeg(tmp_path):
    source = tmp_path / "clip.webm"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=65x49:d=1", source],
        check=True,
    )
    made = prepare_video(source, "", VideoRule(10**7), tmp_path)
    assert made.info.mime == "video/mp4"
    assert made.info.width == 64
