"""Which cards on a machine are free for one more run."""


def free_indices(gpu_count: int, taken: set[int]) -> list[int]:
    """Card indices not currently held by a live run, lowest first."""
    return [index for index in range(gpu_count) if index not in taken]
