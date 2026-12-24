import copy
import re
from typing import Dict, Tuple, Optional, Union
from models import AttackType
from models import ActionCategory
from models import StatRef
from models import Hit, Ability, FieldSequence, Quill
from skill_scalings import CHARACTER_SKILLS


def get_ability_motion_value(character: str, category: str, sub_ability: str,
                             level: int, stacks: Optional[int] = None) -> float:
    """Resolve a hit's motion value at a given talent level (1-13).

    stacks applies to per-stack MVs (Aether's Burst scales with the Frostglow
    stacks it consumes) and defaults to the ability's full stack count.
    """
    skill_entry = CHARACTER_SKILLS[character][category][sub_ability]

    # Percent values are stored whole, so 91.68% becomes 0.9168 here.
    base_value = skill_entry["scaling"][level - 1] / 100.0

    # 1. Fixed modifier on the MV.
    mv_increase = skill_entry.get("mv_increase")
    if mv_increase is not None:
        if isinstance(mv_increase, (int, float)):
            # Aether's Charged Attack: the value is ADDED to the decimal MV.
            return base_value + mv_increase
        if isinstance(mv_increase, list):
            # Aether's Burst: the list already accounts for the full stack count.
            bonus_value = mv_increase[level - 1] / 100.0
            return base_value * (1.0 + bonus_value)
        return base_value

    # 2. Per-stack modifier (full stack count unless the caller passes the
    #    number of stacks the cast actually consumed).
    mv_per_stack = skill_entry.get("mv_per_stack")
    if mv_per_stack is not None:
        n = stacks if stacks is not None else 8
        bonus_value = mv_per_stack[level - 1] / 100.0 * n
        # ADDITIVE: the game adds the stack bonus to the MV itself
        # (117.15% + 8 x 5.86% = 164.08%), it does not scale the base
        # (which would give 172.13%). Aether's Burst is the only user.
        return base_value + bonus_value

    return base_value


def _slug(text: str) -> str:
    """Lower-case, underscore-separated id fragment (shared with the editor)."""
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")


def ability_key(character: str, name: str) -> str:
    """Stable id for one ability, used by the editor and the build format."""
    return _slug(character) + "__" + _slug(name)


def ability_with_hit_delays(ability: Ability, delays) -> Ability:
    """A COPY of *ability* with each hit's relative_delay replaced by *delays*.

    The module-level Ability objects are shared by every preset and every session,
    so a timing override must never edit them in place. This is the one helper that
    applies one, always to a deep copy.
    """
    values = [float(delay) for delay in delays]
    if len(values) != len(ability.hits):
        raise ValueError("Every hit needs one timing.")
    resolved = copy.deepcopy(ability)
    for hit, delay in zip(resolved.hits, values):
        hit.relative_delay = delay
    return resolved


def update_ability_talent_level(ability: Ability, level: int):
    """
    Updates the ability's talent level and recalculates motion_value for all hits
    that have a defined scaling_key in CHARACTER_SKILLS.
    """
    ability.talent_level = level
    for hit in ability.hits:
        if hit.scaling_key:
            char_key, cat_key, sub_key = hit.scaling_key
            hit.motion_value = get_ability_motion_value(char_key, cat_key, sub_key, level)


# ==========================================
# 3. CHARACTER ABILITIES & FIELD SEQUENCES
# ==========================================

# COOLDOWN FAMILIES (`Ability.cooldown_family`): the in-game button an ability
# belongs to. Two forms of one button name the same family, so a cast of either
# starts ONE cooldown (Mizuki's pullout/standard, Diona's tap/hold). The engine keys
# cooldowns on `Ability.cooldown_key` = (character, family), so two characters can
# both have a "skill" family without clashing. Odette's cast and recast are the
# deliberate exception: the recast must stay castable right after the cast.
#
# COOLDOWN VALUES: a 15s skill is entered as 14.25s - the 2-Anemo party buff (-5%
# CD) is HARD-CODED into the data for now, because the app has no party-aware CD
# reducer yet. Aether's charged ability is the exception: it keeps its full 15s.
#
# CHARGES (`Ability.ability_max_charges`): a stocked skill (Sucrose's 2 casts).

# --- Aether ---
aether_n1 = Ability(
    "N1",
    "Aether",
    cooldown_family="normal",
    talent_level=10,
    talent_type = "normal_talent",
    hits=[
        Hit(
            "N1_Hit", 0.000, element="Physical", category=ActionCategory.STANDARD_DMG,
            stat_ref=StatRef.ATK,
            motion_value=get_ability_motion_value("Aether", "Normal Attack", "N1", 10),
            attack_type=AttackType.NORMAL,
            scaling_key=("Aether", "Normal Attack", "N1")
        )
    ]
)

# His charged ability keeps the FULL 15s: the 2-Anemo -5% CD buff is deliberately
# NOT applied to it (every skill below is 15.0 * 0.95 = 14.25).
aether_n1ca = Ability(
    "Charged Attack",
    "Aether",
    cooldown_family="charged",
    cooldown=15.0,
    frostglow_on_cast=2,
    talent_level=10,
    talent_type="normal_talent",
    hits=[
        Hit(
            "N1", 0.000, element="Physical", category=ActionCategory.STANDARD_DMG,
            stat_ref=StatRef.ATK,
            motion_value=get_ability_motion_value("Aether", "Normal Attack", "N1", 10),
            attack_type=AttackType.NORMAL,
            scaling_key=("Aether", "Normal Attack", "N1")
        ),
        Hit(
            "C1_Hit", 0.510, element="Cryo", category=ActionCategory.STELLAR_DMG,
            stat_ref=StatRef.ATK,
            motion_value=get_ability_motion_value("Aether", "Charged Attack", "C1_Hit", 10),
            attack_type=AttackType.CHARGED,
            scaling_key=("Aether", "Charged Attack", "C1_Hit")
        ),
        Hit(
            "C2_Hit", 0.720, element="Cryo", category=ActionCategory.STELLAR_DMG,
            stat_ref=StatRef.ATK,
            motion_value=get_ability_motion_value("Aether", "Charged Attack", "C2_Hit", 10),
            attack_type=AttackType.CHARGED,
            scaling_key=("Aether", "Charged Attack", "C2_Hit")
        )
    ]
)

aether_skill = Ability(
    name="Elemental Skill",
    character="Aether",
    cooldown_family="skill",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Skill_Initial", 0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Cast", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Cast")),
        Hit("Skill_Proc1",   3.149, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc2",   3.329, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc3",   6.030, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc4",   6.269, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc5",   8.969, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc6",   9.179, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc7",  11.880, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc8",  12.090, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc9",  14.880, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
        Hit("Skill_Proc10", 15.090, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Skill", "Skill Proc", 10), attack_type=AttackType.SKILL, scaling_key=("Aether", "Skill", "Skill Proc")),
    ]
)

aether_burst_enhanced = Ability(
    name="Elemental Burst",
    character="Aether",
    cooldown_family="burst",
    cooldown=14.25,
    talent_level=13,
    talent_type="burst_talent",
    hits=[
        Hit("Burst_Tick1", 0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
        Hit("Burst_Tick2", 0.550, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
        Hit("Burst_Tick3", 0.550, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
        Hit("Burst_Tick4", 0.660, element="Cryo", elemental_app="1U", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
        Hit("Burst_Tick5", 0.780, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
    ]
)

aether_burst_standard = Ability(
    name="Elemental Burst",
    character="Aether",
    cooldown_family="burst",
    cooldown=14.25,
    talent_level=13,
    talent_type="burst_talent",
    hits=[
        Hit("Burst_Tick1", 0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
        Hit("Burst_Tick2", 0.550, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
        Hit("Burst_Tick3", 0.550, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG", 13), attack_type=AttackType.BURST, scaling_key=("Aether", "Burst (Stellar Swirl)", "Ice Javelin Single Strike DMG")),
    ]
)

# --- Odette ---
# Cast and recast are two halves of one button the player chains immediately, so they
# deliberately do NOT share a family: OdetteEE casts at 0.660s and recasts at 1.170s.
odette_cast = Ability(
    name="Skill Cast",
    character="Odette",
    cooldown_family="skill_cast",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Cast",            0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Skill DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Skill DMG")),
        Hit("Plume_1",         2.220, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_1", 2.220, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_1",          4.080, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_1",  4.080, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_2",         6.180, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_2", 6.180, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_2",          8.010, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_2",  8.010, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_3",        10.110, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_3",10.110, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_3",         11.940, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_3", 11.940, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_4",        14.040, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_4",14.040, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_4",         15.901, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_4", 15.901, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_5",        17.940, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_5",17.940, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_5",         19.800, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_5", 19.800, element="Cryo",                     category=ActionCategory.STELLAR_DMG,  stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
    ]
)

odette_recast = Ability(
    name="Skill Recast",
    character="Odette",
    cooldown_family="skill_recast",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Skill_Recast1", 0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Coda at Dawn's Tolling DoT", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Coda at Dawn's Tolling DoT")),
        Hit("Skill_Recast2", 0.180, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Coda at Dawn's Tolling DoT", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Coda at Dawn's Tolling DoT")),
        Hit("Skill_Recast3", 0.300, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Coda at Dawn's Tolling DoT", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Coda at Dawn's Tolling DoT")),
        Hit("Skill_Stellar", 0.871, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Coda at Dawn's Tolling Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Coda at Dawn's Tolling Stellar Swirl DMG")),
    ]
)

odette_burst = Ability(
    name="Odette Burst",
    character="Odette",
    cooldown_family="burst",
    cooldown=14.25,
    talent_level=10,
    talent_type="burst_talent",
    hits=[
        # The CAST marker is placed at the ability CALL, so the first hit's delay is
        # the cast lead-in (measured in game: 1.119s before the first burst tick).
        # Buff windows anchored on the cast (Snow Swan's Dream) start there.
        Hit("Burst_tick1", 1.119, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Burst", "Slash DMG (Per Hit)", 10), attack_type=AttackType.BURST, scaling_key=("Odette", "Burst", "Slash DMG (Per Hit)")),
        Hit("Burst_tick2", 1.510, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Burst", "Slash DMG (Per Hit)", 10), attack_type=AttackType.BURST, scaling_key=("Odette", "Burst", "Slash DMG (Per Hit)")),
        Hit("Burst_tick3", 1.629, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Burst", "Slash DMG (Per Hit)", 10), attack_type=AttackType.BURST, scaling_key=("Odette", "Burst", "Slash DMG (Per Hit)")),
        Hit("Burst_final_hit", 1.750, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Burst", "Final Slash DMG", 10), attack_type=AttackType.BURST, scaling_key=("Odette", "Burst", "Final Slash DMG")),
        Hit("Plume_1",         2.560, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_1", 2.560, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_1",          3.909, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_1",  3.909, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_2",         5.679, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_2", 5.679, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_2",          7.239, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_2",  7.239, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_3",        9.280, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_3",9.280, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_3",         11.109, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_3", 11.109, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_4",        13.179, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_4",13.179, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_4",         15.009, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_4", 15.009, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
        Hit("Plume_5",        17.079, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Plume Dance Move DMG")),
        Hit("Plume_Stellar_5",17.079, element="Cryo",                     category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Plume Dance Move Stellar Swirl DMG")),
        Hit("Wing_5",         18.940, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Odette", "Skill", "Wing Dance Move DMG")),
        Hit("Wing_Stellar_5", 18.940, element="Cryo",                     category=ActionCategory.STELLAR_DMG,  stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG", 10), scaling_key=("Odette", "Skill", "Wing Dance Move Stellar Swirl DMG")),
    ]
)


# --- Faruzan ---
faruzan_burst = Ability(
    name="Elemental Burst",
    character="Faruzan",
    cooldown_family="burst",
    cooldown=19.0,
    talent_level=13,
    talent_type="burst_talent",
    hits=[
        Hit("Burst_Cast", 0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Faruzan", "Burst", "Skill DMG", 13), attack_type=AttackType.BURST, scaling_key=("Faruzan", "Burst", "Skill DMG"))
    ]
)

faruzan_skill_cast = Ability(
    name="Skill Cast",
    character="Faruzan",
    cooldown_family="skill",
    talent_level=13,
    talent_type="skill_talent",
    hits=[
        Hit(
            "Skill Cast", 
            0.000, 
            element="Anemo", 
            elemental_app="1U", 
            category=ActionCategory.STANDARD_DMG, 
            stat_ref=StatRef.ATK, 
            motion_value=get_ability_motion_value("Faruzan", "Skill", "Skill DMG", 13), 
            attack_type=AttackType.SKILL, 
            # scaling_key is exactly (character, category, sub ability): the talent
            # LEVEL is never part of it (update_ability_talent_level resolves it).
            scaling_key=("Faruzan", "Skill", "Skill DMG")
        )
    ]
)


# TRIGGERED ABILITY. Her skill cast and her Pressurized Collapse are two different
# abilities: the cast is a plain hit that only procs the collapse when the collapse's
# own trigger conditions are met (burst cast / while her C6 window is up, 3.0s CD).
# Triggered abilities are injected by timeline.evaluate_timeline() and are listed in
# ENGINE_INTERNAL_ABILITIES, so they never appear in the field-sequence editor.
# Their FIRST hit's relative_delay IS the trigger delay: the engine always schedules
# them at trigger_time + hit.relative_delay (0.0 is a valid, explicit value).
faruzan_pressurized_collapse = Ability(
    name="Pressurized Collapse",
    character="Faruzan",
    cooldown_family="pressurized_collapse",
    talent_level=13,
    talent_type="skill_talent",
    hits=[
        Hit(
            "Pressurized_Collapse", 
            0.720,   # trigger delay: the collapse lands 0.72s after its trigger
            element="Anemo", 
            elemental_app="1U", 
            category=ActionCategory.STANDARD_DMG, 
            stat_ref=StatRef.ATK, 
            motion_value=get_ability_motion_value("Faruzan", "Skill", "Pressurized Collapse Vortex DMG", 13), 
            attack_type=AttackType.SKILL, 
            scaling_key=("Faruzan", "Skill", "Pressurized Collapse Vortex DMG")
        )
    ]
)

faruzan_a4_quill = Quill(
    name="Faruzan A4 Quill",
    source_character="Faruzan",
    stat="base_atk",
    ratio=0.32,
    flag="faruzan_quill_state"
)

# --- Mizuki ---

mizuki_n1 = Ability(
    name="N1",
    character="Mizuki",
    cooldown_family="normal",
    cooldown=0.0,
    talent_level=10,
    talent_type="normal_talent",
    hits=[
        Hit("N1", 0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Normal Attack", "1-Hit DMG", 10), attack_type=AttackType.NORMAL, scaling_key=("Mizuki", "Normal Attack", "1-Hit DMG"))
    ]
)

mizuki_charged = Ability(
    name="Charged Attack",
    character="Mizuki",
    cooldown_family="charged",
    cooldown=0.0,
    talent_level=10,
    talent_type="normal_talent",
    hits=[
        Hit("Charged Attack", 0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Charged Attack", "Charged Attack DMG", 10), attack_type=AttackType.CHARGED, scaling_key=("Mizuki", "Charged Attack", "Charged Attack DMG"))
    ]
)

# One ability per in-game FORM of her skill. How long she stays on field decides how
# many ticks land (models.interrupted_hit_count): the swap-out cuts the skill, and only
# the tick already in the air survives it. Field-sequence windows therefore replace the
# old "[2/5/9/13 Ticks]" duplicates.
#
# The PULLOUT form: the in-game pull-out technique delays the 3rd tick's Anemo
# application (Tick3 at 2.639s) until after her 2.5s nuke-prep cooldown, which is what
# buys the extra early VBTD nuke. Tick3 is the anomalous 1.020s gap.
# The two FORMS are one in-game button, so they share the "skill" cooldown family:
# casting the standard form inside the pullout form's 14.25s CD is refused.
mizuki_skill_pullout = Ability(
    name="Mizuki Skill [Pullout]",
    character="Mizuki",
    cooldown_family="skill",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    interrupt_on_swap_out=True,
    hits=[
        Hit("Cast",   0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Skill DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Skill DMG")),
        Hit("Tick1",  0.929, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick2",  1.619, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick3",  2.639, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick4",  3.300, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick5",  3.990, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick6",  4.800, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick7",  5.490, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick8",  6.269, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick9",  6.989, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick10", 7.679, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick11", 8.489, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick12", 9.179, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick13", 9.869, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
    ]
)

# The STANDARD form: same skill without the pull-out tech, so the early ticks keep the
# natural cadence the game actually shows (it alternates ~0.69s / ~0.81s gaps). Tick2 is
# unchanged; the 1.020s gap into Tick3 becomes 0.810s (of 0.69 / 0.81 it is the one that
# keeps the whole ability's mean gap closest to the ~0.750s players expect: 9.659 / 13 =
# 0.743 instead of 0.734), and every later tick moves with it so the tail gaps survive.
# Consequence the simulator must reproduce: the 3rd Anemo application now lands at 2.429s
# (before the 2.5s nuke-prep cooldown refreshes), so this form misses the extra early
# VBTD nuke the pullout form gets.
mizuki_skill_standard = Ability(
    name="Mizuki Skill [Standard]",
    character="Mizuki",
    cooldown_family="skill",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    interrupt_on_swap_out=True,
    hits=[
        Hit("Cast",   0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Skill DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Skill DMG")),
        Hit("Tick1",  0.929, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick2",  1.619, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick3",  2.429, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick4",  3.090, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick5",  3.780, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick6",  4.590, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick7",  5.280, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick8",  6.059, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick9",  6.779, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick10", 7.469, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick11", 8.279, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick12", 8.969, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
        Hit("Tick13", 9.659, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Skill", "Continuous Attack DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Mizuki", "Skill", "Continuous Attack DMG")),
    ]
)

mizuki_burst = Ability(
    name="Mizuki Burst",
    character="Mizuki",
    cooldown_family="burst",
    cooldown=14.25,
    talent_level=10,
    talent_type="burst_talent",
    hits=[
        # The cast hit is "Burst_Cast", NOT "Cast": the timeline enters DDS on a "Cast"
        # skill hit, so naming it "Cast" would make her burst switch the skill stance on.
        Hit("Burst_Cast", 0.000, element="Anemo", elemental_app="2U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Skill DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Skill DMG")),
        Hit("Shock 1",  1.800, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 2",  3.300, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 3",  4.800, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 4",  6.300, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 5",  7.800, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 6",  9.300, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 7",  10.800, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
        Hit("Shock 8",  12.300, element="Anemo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Mizuki", "Burst", "Munen Shockwave DMG", 10), attack_type=AttackType.BURST, scaling_key=("Mizuki", "Burst", "Munen Shockwave DMG")),
    ]
)

mizuki_vbtd_quill = Quill(
    name="Mizuki VBTD Quill",
    source_character="Mizuki",
    stat="total_em",
    ratio=10.0,
    flag="vbtd_state"
)

mizuki_c1_quill = Quill(
    name="Mizuki C1 Quill",
    source_character="Mizuki",
    stat="total_em",
    ratio=5.5,
    flag="mizuki_c1_quill_state"
)

# TRIGGERED HIT TEMPLATES (not castable, so they are bare Hits and never enter
# ABILITY_REGISTRY). Their relative_delay IS the delay from the trigger: the timeline
# schedules them at trigger_time + relative_delay, so the value can be tuned here only.
mizuki_nuke_hit = Hit("Mizuki Nuke Hit", 0.500, element="Anemo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.EM, motion_value=10.00)
mizuki_c1_mini_nuke_hit = Hit("Mizuki C1 Mini Nuke", 0.0, element="Anemo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.EM, motion_value=4.00)
# Odette's constellation procs. Both carry a CONSTANT motion value (never a talent
# scaling), so they are bare Hits like the two above.
#   C1: fires right after the recast's "Skill_Stellar" hit (once per recast).
#   C4: fired by ANY party stellar hit while Snow Swan's Dream is up, 3.5s trigger CD
#       (the CD lives in timeline.ODETTE_C4_PROC_CD, not here).
odette_c1_stellar_hit = Hit("Odette C1 Extra Stellar", 0.010, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=4.500)
odette_c4_stellar_hit = Hit("Odette C4 Extra Stellar", 0.010, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=0.990)

#Sucrose

sucrose_n1 = Ability(
    name="N1",
    character="Sucrose",
    cooldown_family="normal",
    cooldown=0.0,
    talent_level=10,
    talent_type="normal_talent",
    hits=[
        Hit("N1", 0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Normal Attack", "1-Hit DMG", 10), attack_type=AttackType.NORMAL, scaling_key=("Sucrose", "Normal Attack", "1-Hit DMG"))
    ]
)

sucrose_n2 = Ability(
    name="N2",
    character="Sucrose",
    cooldown_family="normal",
    cooldown=0.0,
    talent_level=10,
    talent_type="normal_talent",
    hits=[
        Hit("N2", 0.000, element="Anemo", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Normal Attack", "2-Hit DMG", 10), attack_type=AttackType.NORMAL, scaling_key=("Sucrose", "Normal Attack", "2-Hit DMG"))
    ]
)

# She stocks TWO casts of her skill (both full at the start of every trial). Each
# charge returns 14.25s after the FIRST spend, and a Sacrificial proc hands one
# charge back, which is what makes her fast rotations sustain.
sucrose_skill = Ability(
    name="Sucrose Skill",
    character="Sucrose",
    cooldown_family="skill",
    cooldown=14.25,
    ability_max_charges=2,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Cast",  0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Skill", "Skill DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Sucrose", "Skill", "Skill DMG")),
    ]
)

sucrose_burst = Ability(
    name="Sucrose Burst",
    character="Sucrose",
    cooldown_family="burst",
    cooldown=19.0,
    talent_level=10,
    talent_type="burst_talent",
    hits=[
        Hit("DoT",  0.000, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "DoT", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "DoT")),
        Hit("Absorption",  0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "Additional Elemental DMG", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "Additional Elemental DMG")),
        Hit("DoT",  1.889, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "DoT", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "DoT")),
        Hit("Absorption",  1.889, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "Additional Elemental DMG", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "Additional Elemental DMG")),
        Hit("DoT",  3.869, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "DoT", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "DoT")),
        Hit("Absorption",  3.869, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "Additional Elemental DMG", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "Additional Elemental DMG")),
        Hit("DoT",  5.729, element="Anemo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "DoT", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "DoT")),
        Hit("Absorption",  5.729, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Sucrose", "Burst", "Additional Elemental DMG", 10), attack_type=AttackType.BURST, scaling_key=("Sucrose", "Burst", "Additional Elemental DMG")),
    ]
)

# -- Diona ---
# Tap and hold are one button; they share the "skill" family, so whichever form is
# cast starts that family's cooldown and the other waits it out. The durations
# differ (tap 6.0s, hold 14.25s), so the cast that started the CD owns its length.
diona_skill_tap = Ability(
    name="Diona Skill [Tap]",
    character="Diona",
    cooldown_family="skill",
    cooldown=6.0,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Icy Paw [1]",  0.000, element="Cryo", elemental_app="1U",    category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Icy Paw [2]",  0.030, element="Cryo",                        category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
    ]
)

diona_skill_hold = Ability(
    name="Diona Skill [Hold]",
    character="Diona",
    cooldown_family="skill",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Icy Paw [1]",  0.000, element="Cryo", elemental_app="1U",  category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Icy Paw [2]",  0.000, element="Cryo",                      category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Icy Paw [3]",  0.031, element="Cryo",                      category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Icy Paw [4]",  0.031, element="Cryo", elemental_app="1U",  category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Icy Paw [5]",  0.031, element="Cryo",                      category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG"))
    ]
)

diona_burst = Ability(
    name="Diona Burst",
    character="Diona",
    cooldown_family="burst",
    cooldown=20.0,
    talent_level=10,
    talent_type="burst_talent",
    hits=[
        Hit("Burst Cast", 0.000, element="Cryo",    elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Skill DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Skill DMG")),
        Hit("Burst Tick 1", 1.980, element="Cryo",                      category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Continuous Field DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Continuous Field DMG")),
        Hit("Burst Tick 2", 3.931, element="Cryo",  elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Continuous Field DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Continuous Field DMG")),
        Hit("Burst Tick 3", 5.881, element="Cryo",                      category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Continuous Field DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Continuous Field DMG")),
        Hit("Burst Tick 4", 7.831, element="Cryo",  elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Continuous Field DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Continuous Field DMG")),
        Hit("Burst Tick 5", 9.810, element="Cryo",                      category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Continuous Field DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Continuous Field DMG")),
        Hit("Burst Tick 6", 11.730, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Burst", "Continuous Field DMG", 10), attack_type=AttackType.BURST, scaling_key=("Diona", "Burst", "Continuous Field DMG")),
    ]
)

# TRIGGERED ABILITY. Diona's Choice Treasures state is opened by her tap/hold skill
# hits (20s, refreshed) and every Stellar Swirl triggered by ANY character while it is
# up fires this Icy Paw volley 0.270s after the trigger (3.5s CD, measured from the
# trigger). The first hit's relative_delay IS the trigger delay; the following hits are
# their own delays from the SAME trigger. Injected by timeline.evaluate_timeline(),
# never insertable in the field-sequence editor.
diona_choice_treasures = Ability(
    name="Diona Choice Treasures",
    character="Diona",
    cooldown_family="choice_treasures",
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Choice Treasures [Tick 1]", 0.270, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Choice Treasures [Tick 2]", 0.360, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
        Hit("Choice Treasures [Tick 3]", 0.360, element="Cryo",                     category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Diona", "Skill", "Icy Paw DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Diona", "Skill", "Icy Paw DMG")),
    ]
    
)


def configure_field_sequence_talents(field_sequence: FieldSequence, talents: Union[str, Tuple[int, int, int], list]) -> FieldSequence:
    """
    Returns a copy of the field_sequence with ability talent levels updated according to
    the character's talent levels (Normal / Skill / Burst) mapped via talent_type.
    talents can be a string like '1/13/13' or a list/tuple of ints [na, skill, burst].
    """
    if isinstance(talents, str):
        levels = [int(p.strip()) for p in talents.split("/")]
    else:
        levels = list(talents)

    # Map the ordered int/int/int sequence to talent type nicknames
    talent_map = {
        "normal_talent": levels[0],
        "skill_talent": levels[1],
        "burst_talent": levels[2]
    }

    # Deepcopy to avoid modifying the template field_sequence
    new_field_sequence = copy.deepcopy(field_sequence)
    for call in new_field_sequence.calls:
        ability = call.ability
        # Safely obtain the correct value corresponding to the specific ability's talent_type
        target_level = talent_map.get(ability.talent_type, levels[1])
        update_ability_talent_level(ability, target_level)

    return new_field_sequence

#--- Anastasya -------------------------------------------------------------
# One cast hit, then ten Palestar Crown beats; every beat pairs a Cryo hit with its
# Stellar Swirl hit at the same timestamp. The beat timings are still the "dance"
# pattern borrowed from Odette (she is unreleased and hard to test), but the hit list
# is plain literal data like every other character: no generator, no path tuples.
anastasya_tap = Ability(
    name="Skill Tap",
    character="Anastasya",
    cooldown_family="skill",
    cooldown=14.25,
    talent_level=10,
    talent_type="skill_talent",
    hits=[
        Hit("Cast", 0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Instantaneous Tap DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Instantaneous Tap DMG")),
        Hit("Palestar Crown 1", 2.220, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 1", 2.220, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 2", 4.080, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 2", 4.080, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 3", 6.180, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 3", 6.180, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 4", 8.010, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 4", 8.010, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 5", 10.110, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 5", 10.110, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 6", 11.940, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 6", 11.940, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 7", 14.040, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 7", 14.040, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 8", 15.901, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 8", 15.901, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 9", 17.940, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 9", 17.940, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
        Hit("Palestar Crown 10", 19.800, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Cryo DMG", 10), attack_type=AttackType.SKILL, scaling_key=("Anastasya", "Skill", "Palestar Crown Cryo DMG")),
        Hit("Palestar Crown Stellar 10", 19.800, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Skill", "Palestar Crown Stellar Swirl DMG")),
    ],
)

anastasya_burst = Ability(
    name="To the New World",
    character="Anastasya",
    cooldown_family="burst",
    cooldown=17.1,
    talent_level=13,
    talent_type="burst_talent",
    hits=[
        Hit("Burst_Cast", 0.000, element="Cryo", elemental_app="1U", category=ActionCategory.STANDARD_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Burst", "To the New World Instantaneous DMG", 13), attack_type=AttackType.BURST, scaling_key=("Anastasya", "Burst", "To the New World Instantaneous DMG")),
    ],
)

# TRIGGERED ABILITY (never cast by hand). Armed by her burst cast; her next swap-in
# fires it 0.010s later. The minimum gap between that cast and the swap-in is
# ANASTASYA_TRIUMPH_DELAY in timeline.py; the 0.010 is the hit's own delay.
anastasya_triumph = Ability(
    name="Triumph",
    character="Anastasya",
    cooldown_family="triumph",
    talent_level=13,
    talent_type="burst_talent",
    hits=[
        Hit("Triumph", 0.010, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Burst", "Triumph Stellar Swirl DMG", 13), attack_type=AttackType.BURST, scaling_key=("Anastasya", "Burst", "Triumph Stellar Swirl DMG")),
    ],
)

# TRIGGERED ABILITY (never cast by hand). Injected on every stellar beat of her skill
# while her burst buff is up; the hit's relative_delay is measured from that beat.
anastasya_extra_stellar = Ability(
    name="Palestar Crown Extra Stellar",
    character="Anastasya",
    cooldown_family="palestar_extra_stellar",
    talent_level=10,
    talent_type="burst_talent",
    hits=[
        Hit("Palestar Crown Extra Stellar", 0.010, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Burst", "Palestar Crown Extra Stellar Swirl DMG", 10), scaling_key=("Anastasya", "Burst", "Palestar Crown Extra Stellar Swirl DMG")),
    ],
)

# TRIGGERED ABILITY (C6). While her Love is up, EVERY other character's swap-in
# fires this stronger Triumph (2.0x the talent-scaled value); 15s per-character CD.
anastasya_c6_triumph = Ability(
    name="C6 Triumph",
    character="Anastasya",
    cooldown_family="c6_triumph",
    talent_level=13,
    talent_type="burst_talent",
    hits=[
        Hit("Triumph_C6", 0.010, element="Cryo", category=ActionCategory.STELLAR_DMG, stat_ref=StatRef.ATK, motion_value=get_ability_motion_value("Anastasya", "Burst", "C6 Triumph Stellar Swirl DMG", 13), attack_type=AttackType.BURST, scaling_key=("Anastasya", "Burst", "C6 Triumph Stellar Swirl DMG")),
    ],
)

# ---------------------------------------------------------------------------
# Ability registry (read by the editors)
# ---------------------------------------------------------------------------
# Pairs that share a display name on purpose: the engine substitutes the right variant
# (Aether's burst by Frostglow stacks), so a shared name is not a mistake there.
VARIANT_ABILITY_NAMES = {"Elemental Burst"}

# The UI offers exactly what exists in this module: every Ability is collected
# programmatically, so a new ability never has to be registered anywhere else.
# Field sequences are deliberately NOT here: a sequence is composition (which ability,
# cast when, how long you stay), not character data. They live in presets.py, which
# owns FIELD_SEQUENCE_REGISTRY and field_sequences_for().
def _collect_ability_registry():
    abilities = {}
    for value in list(globals().values()):
        if isinstance(value, Ability):
            abilities.setdefault(value.character, {})
            abilities[value.character].setdefault(value.name, value)
    return abilities


ABILITY_REGISTRY = _collect_ability_registry()


def _collect_quill_registry():
    """List of every module-level Quill definition."""
    return [value for value in list(globals().values()) if isinstance(value, Quill)]


QUILL_REGISTRY = _collect_quill_registry()

# Abilities the timeline injects on its own (conditional procs). They stay in
# ABILITY_REGISTRY for completeness, but must never be insertable by hand or they
# would double count.
#
# TRIGGERED vs ACTIVE: an ability that can only happen on a condition (a proc, a
# passive, a state the engine tracks) is a TRIGGERED ability. It lives here and is
# never referenced by a FieldSequence, because a sequence can only hold abilities the
# user actively casts. If one day an ability can happen BOTH ways, add two entries to
# this module: the active one (castable, in presets) and the triggered one (listed
# below), exactly like Faruzan's "Skill Cast" and "Pressurized Collapse".
#
# A triggered ability's delay is its FIRST hit's relative_delay, always read by the
# engine as `trigger_time + hit.relative_delay` (0.0 included, so the delay can be
# changed later without touching timeline.py).
ENGINE_INTERNAL_ABILITIES = {
    "Palestar Crown Extra Stellar",   # injected while Anastasya's burst buff is up
    "Triumph",                        # injected on her next swap-in after the burst
    "C6 Triumph",                     # injected on allies' swap-ins while Love is up
    "Pressurized Collapse",           # Faruzan: burst cast / her C6 window, 3.0s CD
    "Diona Choice Treasures",         # Diona: any Stellar Swirl in her 20s state, 3.5s CD
}


def abilities_for(character: str) -> dict:
    """{ability name: Ability} that *character* can be told to cast in a sequence."""
    return {name: ab for name, ab in ABILITY_REGISTRY.get(character, {}).items()
            if name not in ENGINE_INTERNAL_ABILITIES}


