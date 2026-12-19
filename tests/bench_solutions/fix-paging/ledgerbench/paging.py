def pages(total: int, size: int) -> int:
    """How many pages are needed to show ``total`` items, ``size`` per page."""
    if size < 1 or total < 0:
        raise ValueError("size must be at least 1 and total at least 0")
    return -(-total // size)
