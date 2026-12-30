"""The flat view of a 3D layout: the layout seen from its widest side, as a flat map's 2D places are.

A flat projection is nine numbers: the middle of the 3D places and two directions of length one at right angles to
each other, u and v. A point's flat place is x = (p - middle) . u, y = (p - middle) . v.
"""

import numpy as np

# How far a direction's length may be from one, and the two directions' product from zero.
TOLERANCE = 1e-6


def check_flat_projection(numbers) -> list:
    """The nine numbers of a flat projection as a list of floats; ``ValueError`` where they are not one."""
    given = np.asarray(numbers, dtype=float)
    if given.shape != (9,) or not np.isfinite(given).all():
        raise ValueError("A flat projection is nine finite numbers")
    u, v = given[3:6], given[6:]
    if abs(np.linalg.norm(u) - 1) > TOLERANCE or abs(np.linalg.norm(v) - 1) > TOLERANCE or abs(u @ v) > TOLERANCE:
        raise ValueError("A flat projection's two directions must be of length one and at right angles")
    return given.tolist()


def flat_projection(places) -> list:
    """The flat projection of 3D ``places`` (one row of three numbers a point): their middle and the two directions
    of greatest spread, each with its component largest in size positive. A direction the places do not spread in
    (all equal, or all on one line) is taken from the axes."""
    places = np.asarray(places, dtype=float)
    middle = places.mean(axis=0)
    centred = places - middle
    spread, vectors = np.linalg.eigh(centred.T @ centred / len(places))  # smallest first
    # A spread this small beside the places themselves is their rounding, not a direction.
    least = (TOLERANCE * max(1.0, np.abs(places).max())) ** 2
    directions = [vectors[:, i] for i in (2, 1) if spread[i] > least]
    for axis in np.eye(3):
        if len(directions) == 2:
            break
        rest = axis - sum((axis @ found) * found for found in directions)
        if np.linalg.norm(rest) > TOLERANCE:
            directions.append(rest / np.linalg.norm(rest))
    u, v = (-d if d[np.abs(d).argmax()] < 0 else d for d in directions)
    return check_flat_projection([*middle, *u, *v])
