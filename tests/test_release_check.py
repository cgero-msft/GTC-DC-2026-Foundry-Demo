from zipfile import ZipFile

import pytest

from tools.release_check import build_archive, scan


def test_private_state_is_excluded_and_values_are_never_returned(tmp_path):
    (tmp_path / "README.md").write_text("Public guide", "utf-8")
    (tmp_path / ".azure").mkdir()
    (tmp_path / ".azure" / ".env").write_text("A fake test secret, never copied", "utf-8")
    (tmp_path / ".env").write_text("Do not distribute environment files", "utf-8")
    files, findings = scan(tmp_path)
    assert {path.name for path in files} == {"README.md", ".env"}
    assert findings == [{"file": ".env", "kind": "private_or_generated_file"}]


def test_literal_credentials_and_author_paths_block_release_without_echoing_them(tmp_path):
    private = "A" * 40
    (tmp_path / "bad.py").write_text('API_KEY="' + private + '"\n' + 'PATH="C:' + "\\Users\\" + 'example-person\\file"', "utf-8")
    _, findings = scan(tmp_path)
    assert {item["kind"] for item in findings} == {"literal_secret_assignment", "private_windows_home"}
    assert private not in str(findings) and "example-person" not in str(findings)


def test_png_images_are_accepted_only_under_docs_images(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"synthetic image bytes \xff\xfe"
    (tmp_path / "docs" / "images").mkdir(parents=True)
    (tmp_path / "docs" / "images" / "diagram.png").write_bytes(png)
    (tmp_path / "docs" / "images" / "not-an-image.png").write_bytes(b"plain bytes \xff\xfe")
    (tmp_path / "stray.png").write_bytes(png)
    files, findings = scan(tmp_path)
    assert {path.name for path in files} == {"diagram.png", "not-an-image.png", "stray.png"}
    assert sorted((item["file"], item["kind"]) for item in findings) == [
        ("docs/images/not-an-image.png", "unexpected_binary"), ("stray.png", "unreviewed_file_type")]


def test_release_zip_is_source_only_and_never_overwrites(tmp_path):
    (tmp_path / "README.md").write_text("Public guide", "utf-8")
    (tmp_path / ".runtime").mkdir()
    (tmp_path / ".runtime" / "cache.log").write_text("ignored", "utf-8")
    target = tmp_path / ".runtime" / "release.zip"
    assert build_archive(tmp_path, target) == 1
    with ZipFile(target) as archive:
        assert archive.namelist() == ["README.md"]
    with pytest.raises(FileExistsError):
        build_archive(tmp_path, target)
    with pytest.raises(ValueError):
        build_archive(tmp_path, tmp_path.parent / "outside.zip")
