from scripts.dev.shape_differential import _in_shard


def test_random_inputs_are_partitioned_without_changing_the_stream() -> None:
    random_indices = range(600)
    counts = [sum(_in_shard("random", index, shard, 3) for index in random_indices) for shard in (1, 2, 3)]

    assert sum(counts) == 600


def test_random_difference_belongs_to_exactly_one_shard() -> None:
    planted_index = 217
    reporting_shards = [shard for shard in (1, 2, 3) if _in_shard("random", planted_index, shard, 3)]

    assert reporting_shards == [planted_index % 3 + 1]
