def pages(total: int, size: int) -> int:
    """How many pages are needed to show ``total`` items, ``size`` per page."""
    return total // size
