"""Compare persisted worktree identities without relying on transient device numbers."""


def identity_matches(stored, current):
    if isinstance(stored, list) and isinstance(current, list) and len(stored) == len(current) == 4:
        return all(stored[i] == current[i] for i in (0, 2, 3))
    return stored == current


def audit_identity_matches(stored, current):
    if isinstance(stored, list) and isinstance(current, list) and len(stored) == len(current) == 6:
        return stored[1:] == current[1:]
    return stored == current
