"""Substat roll snapping: displayed value -> the game's exact roll value.

Every substat roll is 70%, 80%, 90% or 100% of the stat's max roll, and a
5-star piece holds 1..6 rolls of a stat, so a piece's total for one stat is
always a 10% step from 70% to 600% -- except 110% / 120% / 130%, which no
number of rolls can produce.

`snap_substat()` turns the value the user sees into that exact grid value: it
divides by the stat's max roll to get the percentage, takes the nearest
reachable percentage, and multiplies back. Values that do not land on the grid
(custom inputs outside the game's rules) are returned untouched.
"""

from decimal import Decimal, ROUND_HALF_UP


# The 100% roll value of every 5-star substat.
MAX_ROLL_VALUES = {
    "hp_percent": 5.83,
    "atk_percent": 5.83,
    "def_percent": 7.29,
    "em": 23.31,
    "er": 6.48,
    "crit_rate": 3.89,
    "crit_dmg": 7.77,
    "hp_flat": 298.75,
    "atk_flat": 19.45,
    "def_flat": 23.15,
}

# 1 roll: 70-100% (4 values), 2 rolls: 140-200% (7), 3-6 rolls: 210-600% (40).
ROLL_PERCENTS = tuple(p for p in range(70, 601, 10) if p not in (110, 120, 130))

# How the game DISPLAYS each stat: % stats show one decimal, EM and the flat
# stats show whole numbers.
_DISPLAY_DECIMALS = {
    "hp_percent": 1, "atk_percent": 1, "def_percent": 1,
    "er": 1, "crit_rate": 1, "crit_dmg": 1,
    "em": 0, "hp_flat": 0, "atk_flat": 0, "def_flat": 0,
}


def snap_substat(stat_key, value):
    """Displayed substat -> (snapped value, roll percent or None).

    The snapped value is the exact total of the rolls the game would display
    as `value`; `None` means the nearest roll total is more than half of the
    last displayed digit away (or the stat has no roll table), in which case
    `value` is returned unchanged so custom numbers keep working.
    """
    try:
        displayed = float(value)
    except (TypeError, ValueError):
        return value, None
    max_roll = MAX_ROLL_VALUES.get(stat_key)
    if max_roll is None or displayed <= 0.0:
        return value, None

    # Nearest reachable percentage; a tie goes up, like the game's rounding.
    # A value just under 70% (or over 600%) is fine as long as it rounds into
    # the grid: 16 flat DEF is 69.1%, which is the 70% roll (16.21).
    percent = displayed / max_roll * 100.0
    nearest = min(ROLL_PERCENTS, key=lambda p: (abs(p - percent), -p))
    # Decimal keeps 0.7 * 23.15 == 16.205 exact, so it rounds to 16.21 where
    # binary floats would give 16.20.
    snapped = Decimal(nearest) * Decimal(str(max_roll)) / 100
    snapped = float(snapped.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    # Reject a snap the user could not have read off the piece screen. The
    # tolerance is half of the last displayed digit, so 16 matches the flat DEF
    # 70% roll (16.205) while 15 does not, and 5.2 still matches 5.247 (the
    # game shows 5.2, but re-rounding the stored 5.25 would give 5.3).
    decimals = _DISPLAY_DECIMALS.get(stat_key, 1)
    if abs(displayed - snapped) > 0.5 * 10.0 ** -decimals + 1e-9:
        return value, None
    return snapped, nearest
