class JournalError(Exception):
    """A journal was rejected; nothing was posted."""


class EmptyJournal(JournalError):
    pass


class UnknownAccount(JournalError):
    pass


class BadLine(JournalError):
    pass


class Unbalanced(JournalError):
    pass
