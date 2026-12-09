import subprocess
import sys
from pathlib import Path

from _load import load_script

sys.modules["masking_gate"] = load_script("scripts/dev/masking_gate.py")
shape_differential = load_script("scripts/dev/shape_differential.py")
_in_shard = shape_differential._in_shard
tree_sha = shape_differential.tree_sha


def test_every_random_index_is_selected_by_exactly_one_shard() -> None:
    random_indices = set(range(1, 18))
    selected = [{index for index in random_indices if _in_shard("random", index, shard, 4)} for shard in range(1, 5)]
    union = set().union(*selected)
    all_pairs = sum(len(shard) for shard in selected)

    assert union == random_indices
    assert all_pairs == len(union)


def test_random_difference_belongs_to_exactly_one_shard() -> None:
    planted_index = 217
    reporting_shards = [shard for shard in (1, 2, 3) if _in_shard("random", planted_index, shard, 3)]

    assert reporting_shards == [planted_index % 3 + 1]


def test_directory_candidate_provenance_marks_dirty_working_tree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.test",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        ],
        check=True,
        capture_output=True,
    )
    (repo / "untracked.txt").write_text("dirty", encoding="utf-8")

    assert tree_sha(str(repo)).endswith("+dirty")
