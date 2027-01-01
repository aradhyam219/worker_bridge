"""Session isolation floor for the current open supervisor session only.

One persisted field, ``isolation_image`` (a resolved image ID), pins the
session once an isolated candidate is pending or integrated in it. Closing
the session ends the floor: project policy controls future sessions, and
archived/closed states are never consulted. Missing or contradictory image
data in the open session fails safely.
"""

KEY = 'isolation_image'


def pinned_image(state):
    """The open session's pinned image, inferred if not yet persisted.

    Returns None when there is no open session or no isolated integration
    in it. Raises ValueError on missing/contradictory image data.
    """
    if not isinstance(state, dict) or state.get('closed'):
        return None
    images = set()
    stored = state.get(KEY)
    if stored is not None:
        if not isinstance(stored, str) or not stored:
            raise ValueError('Supervisor session isolation_image is missing or invalid')
        images.add(stored)
    integrated = state.get('integrated') or []
    if not isinstance(integrated, list) or (
            state.get('pending') is not None and not isinstance(state.get('pending'), dict)):
        raise ValueError('Supervisor session integration history is invalid')
    rows = list(integrated)
    if isinstance(state.get('pending'), dict):
        rows.append(state['pending'])
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Supervisor session integration history is invalid')
        if row.get('execution') != 'isolated':
            continue
        image = row.get('image')
        if not isinstance(image, str) or not image:
            raise ValueError('Isolated integration in this session has no recorded image')
        images.add(image)
    if len(images) > 1:
        raise ValueError(
            'Contradictory isolation images in this supervisor session: '
            + ', '.join(sorted(images)))
    return images.pop() if images else None


def refresh(state):
    """Persist the inferred pin into an open session state; True if changed."""
    if not isinstance(state, dict) or state.get('closed'):
        return False
    pinned = pinned_image(state)
    if pinned is None:
        return False
    if state.get(KEY) == pinned:
        return False
    state[KEY] = pinned
    return True


def require(state, execution, image=None, action='execution'):
    """Refuse native/incompatible execution when this session is pinned."""
    pinned = pinned_image(state)
    if pinned is None:
        return None
    if execution != 'isolated':
        raise ValueError(
            f'Isolation floor requires isolated execution for {action}: an isolated '
            'candidate is in this supervisor session. Start or resume an isolated '
            'subagent; native execution is refused')
    if image != pinned:
        raise ValueError(
            f'Incompatible image for {action}: this supervisor session requires '
            f'{pinned!r}, not {image!r}; do not substitute another image or native execution')
    return pinned
