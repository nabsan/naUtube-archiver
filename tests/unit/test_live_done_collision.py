from types import SimpleNamespace
import pytest
from nautube_archiver.fileops import move_verified_source_to_done, ArchiveReviewRequired


def test_identical_done_content_is_quarantined(tmp_path):
    layout = SimpleNamespace(root=tmp_path, income=tmp_path / 'income')
    for area in ('income', 'done'):
        path = tmp_path / area / 'category' / 'clip.mov'
        path.parent.mkdir(parents=True)
        path.write_bytes(b'same video')
    result = move_verified_source_to_done(layout, 'category/clip.mov')
    assert result == tmp_path / 'pending/category/clip.mov'
    assert result.read_bytes() == b'same video'
    assert (tmp_path / 'done/category/clip.mov').read_bytes() == b'same video'


def test_different_done_content_keeps_renamed_source(tmp_path):
    layout = SimpleNamespace(root=tmp_path, income=tmp_path / 'income')
    for area, content in (('income', b'new'), ('done', b'old')):
        path = tmp_path / area / 'clip.mov'
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
    with pytest.raises(ArchiveReviewRequired):
        move_verified_source_to_done(layout, 'clip.mov')
    assert (layout.income / 'clip__duplicate-1.mov').read_bytes() == b'new'
    assert (tmp_path / 'done/clip.mov').read_bytes() == b'old'
