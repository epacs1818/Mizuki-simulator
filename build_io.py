"""Build documents — the save/load format for a full simulator configuration.

A "build document" is a plain JSON dict describing everything the user configured:
the four party slots (character, level, constellation, weapon + refinement, talents,
artifact set and every piece's main stat / rarity / substats), the enemy, the selected
trial and the custom field sequences / rotations / trials.

Keeping the file layout in one framework-free module means:

  * the Streamlit UI saves and restores a build without knowing the format,
  * a loaded file stays EDITABLE — the importer also writes the widget state, so the
    artifact editors show the imported pieces instead of empty boxes, and the party
    composition can be changed afterwards,
  * the same document is written by every "Save file" button (Tab 1 and the
    bottom of the Trial Editor), so a saved file can always be loaded and edited.

Nothing here imports Streamlit: the functions take any mutable mapping (a Streamlit
`session_state` or a plain dict), which keeps them unit-testable.
"""

import copy
import datetime
import json

from abilities import ABILITY_REGISTRY, ability_key, ability_with_hit_delays
from characters import get_character_element
from models import FieldSequence, Rotation, Trial
from presets import (
    FIELD_SEQUENCE_REGISTRY,
    STANDARD_FIELD_SEQUENCES,
    STANDARD_TRIALS,
)
from stats_calc import (
    apply_weapon_party_stats,
    build_initial_stats,
    compute_card_stats,
)
from substat_rolls import snap_substat
from substats_standards import CARRIES, build_kqm_build, build_recommended_subs

APP_NAME = "Yumemizuki Mizuki's Rotation Damage Calculator"

SCHEMA_VERSION = "1.1"

PIECES = ("Flower", "Feather", "Sands", "Goblet", "Circlet")
LOCKED_MAIN_PIECES = ("Flower", "Feather")

# Order matters: it is the key order used by the Enemy tab's signature tuple.
ELEMENTS = ("pyro", "cryo", "hydro", "electro", "anemo", "geo", "dendro", "physical")

SUBSTAT_STANDARDS = ("Manual", "100% RV (Crit Value)", "KQM Standards (40 rolls)")

# Mapping from UI display names to standardized backend keys
STAT_KEY_MAP = {
    "Flat HP": "hp_flat",
    "Flat ATK": "atk_flat",
    "Flat DEF": "def_flat",
    "HP%": "hp_percent",
    "ATK%": "atk_percent",
    "DEF%": "def_percent",
    "EM": "em",
    "ER%": "er",
    "Crit Rate%": "crit_rate",
    "Crit Damage%": "crit_dmg",
    # Crit Value is a Manual-only convenience entry: the user types the CV in
    # points (CV = 2*CR + CD) instead of separate CR / CD substats.
    "Crit Value": "crit_value",
    "Healing Bonus%": "healing_bonus",
    "Physical Bonus%": "physical_bonus",
    "Pyro Bonus%": "pyro_bonus",
    "Hydro Bonus%": "hydro_bonus",
    "Geo Bonus%": "geo_bonus",
    "Anemo Bonus%": "anemo_bonus",
    "Electro Bonus%": "electro_bonus",
    "Dendro Bonus%": "dendro_bonus",
    "Cryo Bonus%": "cryo_bonus",
}

# Substats that are stored as percentages and must be divided by 100.
PERCENT_KEYS = ("hp_percent", "atk_percent", "def_percent", "crit_rate", "crit_dmg", "er")

# A 5★ / 4★ artifact piece at +20 contributes exactly one maxed main stat.
STANDARD_MAIN_STATS = {
    "hp_flat": 4780, "atk_flat": 311, "hp_percent": 0.466, "atk_percent": 0.466,
    "def_percent": 0.583, "em": 186.5, "er": 0.518, "crit_rate": 0.311,
    "crit_dmg": 0.622, "healing_bonus": 0.359, "physical_bonus": 0.583,
    "pyro_bonus": 0.466, "hydro_bonus": 0.466, "geo_bonus": 0.466,
    "anemo_bonus": 0.466, "electro_bonus": 0.466, "dendro_bonus": 0.466, "cryo_bonus": 0.466
}

STANDARD_4STAR_MAIN_STATS = {
    "hp_flat": 3571, "atk_flat": 232, "hp_percent": 0.348, "atk_percent": 0.348,
    "def_percent": 0.435, "em": 139.3, "er": 0.387, "crit_rate": 0.232,
    "crit_dmg": 0.464, "healing_bonus": 0.268, "physical_bonus": 0.435,
    "pyro_bonus": 0.348, "hydro_bonus": 0.348, "geo_bonus": 0.348,
    "anemo_bonus": 0.348, "electro_bonus": 0.348, "dendro_bonus": 0.348, "cryo_bonus": 0.348
}


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------

def parse_stat_value(val) -> float:
    """'40' / '3.5%' -> 40.0 / 3.5 (anything unparseable becomes 0.0)."""
    if val is None:
        return 0.0
    text = str(val).strip()
    if not text:
        return 0.0
    try:
        return float(text.replace("%", ""))
    except ValueError:
        return 0.0


def constellation_int(value) -> int:
    """0 / 'C2' / 'c6' -> 0 / 2 / 6."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "").strip().upper().replace("C", "")
    try:
        return int(text)
    except ValueError:
        return 0


def refinement_int(value) -> int:
    """1 / 'R5' -> 1 / 5."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value) if int(value) > 0 else 1
    text = str(value or "").strip().upper().replace("R", "")
    try:
        return int(text) or 1
    except ValueError:
        return 1


def talent_levels_from_text(text) -> list:
    """'1/13/13' -> [1, 13, 13]; anything else falls back to [1, 1, 1]."""
    parts = [part.strip() for part in str(text or "").split("/")]
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        levels = [int(part) for part in parts]
        if all(1 <= level <= 13 for level in levels):
            return levels
    return [1, 1, 1]


# ---------------------------------------------------------------------------
# Gear -> stats
# ---------------------------------------------------------------------------

def _stats_or_empty(value):
    return value if isinstance(value, dict) else {}


def _as_list(value):
    return value if isinstance(value, list) else []


def _iter_payloads(value, name_key="name"):
    """Yield dict payloads from either a list (2.0) or a {key: dict} mapping (1.0)."""
    if isinstance(value, dict):
        for key, payload in value.items():
            if isinstance(payload, dict):
                merged = dict(payload)
                merged.setdefault(name_key, key)
                yield merged
    else:
        for payload in _as_list(value):
            if isinstance(payload, dict):
                yield payload


def stat_name_is_valid(name) -> bool:
    return bool(name) and name != "None"


def pieces_use_crit_value(pieces) -> bool:
    """True when any manual piece carries a non-zero "Crit Value" substat.

    A CV entry only makes sense under the Crit Value crit model, so the party
    entry switches to it automatically (see `assemble_party`).
    """
    for piece_info in _stats_or_empty(pieces).values():
        for sub in _as_list(_stats_or_empty(piece_info).get("substats")):
            if (isinstance(sub, dict) and sub.get("stat") == "Crit Value"
                    and parse_stat_value(sub.get("value")) > 0.0):
                return True
    return False


def slot_stats_from_pieces(char_name, pieces, standard_mode="Manual",
                           snap_rolls=True):
    """(main_stats_total, subs_total) for one slot.

    Single implementation of "artifact pieces -> stat pools": the UI confirm button
    and the build importer both go through it, so a loaded build is numerically
    identical to one typed in by hand.

    `snap_rolls` (Manual builds, 5-star pieces only) replaces every displayed
    substat with the exact roll value the game shows as that number
    (`substat_rolls.snap_substat`).
    """
    if standard_mode == "100% RV (Crit Value)":
        # 100% RV: auto mains + substats per the carry standard (5★ defaults).
        return build_recommended_subs(char_name)
    if standard_mode == "KQM Standards (40 rolls)":
        # KQM: same locked mains, 40-roll substat standard.
        return build_kqm_build(char_name)

    main_stats_total = {}
    subs_total = {}
    for piece_info in _stats_or_empty(pieces).values():
        piece_info = _stats_or_empty(piece_info)
        main_stat = piece_info.get("main_stat", "")
        piece_rarity = piece_info.get("rarity", "5★")
        active_stats = (STANDARD_4STAR_MAIN_STATS if piece_rarity == "4★"
                        else STANDARD_MAIN_STATS)

        if main_stat:
            stat_key = STAT_KEY_MAP.get(main_stat)
            if stat_key and stat_key in active_stats:
                main_stats_total[stat_key] = main_stats_total.get(stat_key, 0.0) + active_stats[stat_key]

        for sub in _as_list(piece_info.get("substats")):
            if not isinstance(sub, dict):
                continue
            sub_name = sub.get("stat")
            if not stat_name_is_valid(sub_name):
                continue
            sub_key = STAT_KEY_MAP.get(sub_name, str(sub_name).lower().replace(" ", "_"))
            numeric_val = parse_stat_value(sub.get("value"))
            is_percent = "%" in str(sub_name) or sub_key in PERCENT_KEYS
            # The game shows % stats with 1 decimal and EM / flats as whole
            # numbers, but rolls are exact 2-decimal values. Recover the real
            # total behind the displayed number. 4-star pieces use their own
            # roll table (not modelled here), so they are left alone.
            if snap_rolls and piece_rarity != "4★" and sub_key != "crit_value":
                numeric_val, _ = snap_substat(sub_key, numeric_val)
            if is_percent:
                numeric_val = numeric_val / 100.0
            subs_total[sub_key] = subs_total.get(sub_key, 0.0) + numeric_val

    # A "Crit Value" substat is entered in points (CV = 2*CR + CD) and folds
    # into the crit-DMG pool as its decimal share, so the engine's CV formula
    # (2*CR + CD) sees exactly the entered Crit Value.
    crit_value_points = subs_total.pop("crit_value", 0.0)
    if crit_value_points:
        subs_total["crit_dmg"] = subs_total.get("crit_dmg", 0.0) + crit_value_points / 100.0

    return main_stats_total, subs_total


def assemble_party(slots) -> dict:
    """Build the `my_party` mapping (initial_stats + card_stats) from slot specs.

    A slot spec is the plain description of one party member:
        character, level, constellation (int or "C#"), weapon, refinement,
        talents ("10/13/13"), talent_levels ([10, 13, 13]), artifact_set,
        standard_mode, crit_value_mode, crit_rate_locked,
        pieces {Flower: {main_stat, rarity, substats}}

    `standard_mode` is the radio label. The two Manual-mode switches are
    `crit_value_mode` ("Crit Value units": crit is modelled as a single Crit
    Value) and `crit_rate_locked` ("100% Crit Rate": every hit counts as a
    crit).
    """
    my_party = {}
    for slot in _as_list(slots):
        slot = _stats_or_empty(slot)
        char_name = slot.get("character")
        if not char_name or char_name == "Select Character":
            continue

        # `collect_slot()` (widget state) calls it `substat_standard`; the UI's own slot
        # specs and the document format use `standard_mode`. Accept both, so a party can
        # always be rebuilt straight from the current widgets.
        standard_mode = (slot.get("standard_mode")
                         or slot.get("substat_standard")
                         or "Manual")
        if char_name not in CARRIES:
            standard_mode = "Manual"

        pieces = slot.get("pieces")
        crit_value_mode = bool(slot.get("crit_value_mode"))
        # A Crit Value substat only makes sense under the CV crit model, so it
        # switches the slot there on its own.
        rv_mode = (standard_mode != "Manual"
                   or crit_value_mode
                   or pieces_use_crit_value(pieces))
        # The CV model already has no crit variance, so "100% Crit Rate" is
        # meaningless there and is dropped.
        crit_rate_locked = bool(slot.get("crit_rate_locked")) and not rv_mode

        artifact_set = slot.get("artifact_set") or "Select Set"
        refinement = refinement_int(slot.get("refinement", 1))
        talent_text = str(slot.get("talents") or "").strip()

        main_stats_total, subs_total = slot_stats_from_pieces(
            char_name, pieces, standard_mode
        )
        initial_stats = build_initial_stats(
            char_name,
            slot.get("level", 90),
            slot.get("weapon"),
            artifact_set,
            main_stats_total,
            subs_total,
            refinement=refinement,
        )

        my_party[char_name] = {
            "constellation": constellation_int(slot.get("constellation", 0)),
            "level": slot.get("level", 90),
            "weapon": slot.get("weapon"),
            "refinement": refinement,
            "talents": talent_text or "10/13/13",
            "talent_levels": slot.get("talent_levels") or talent_levels_from_text(talent_text),
            "artifact_set": artifact_set if artifact_set != "Select Set" else "None",
            "element": get_character_element(char_name),
            "standard_mode": standard_mode,
            # Boolean mirror of the crit model, so the entry is self-describing
            # for the engine, exported documents and hand-written presets.
            # `is_rv_mode()` still falls back to `standard_mode` for older or
            # foreign entries. True for 100% RV / KQM, for "Crit Value units"
            # and for any build that enters a Crit Value substat.
            "rv_mode": rv_mode,
            "crit_value_mode": crit_value_mode,
            "crit_rate_locked": crit_rate_locked,
            "initial_stats": initial_stats,
            "card_stats": {},
        }

    # Permanent, party-composition-dependent weapon stats (e.g. A Thousand Floating
    # Dreams) depend on the whole party, so this is a second pass. Idempotent.
    apply_weapon_party_stats(
        {name: data["initial_stats"] for name, data in my_party.items()}, my_party
    )
    for data in my_party.values():
        data["card_stats"] = compute_card_stats(
            data["initial_stats"],
            standard_mode=bool(data.get("rv_mode")),
            crit_rate_locked=bool(data.get("crit_rate_locked")),
        )
    return my_party


def crit_model_label(char_data) -> str:
    """Short label of the substat standard a party entry uses (Manual / 100% RV / KQM 40).

    The character cards print it as "Substats: <label>".
    """
    char_data = char_data or {}
    standard = str(char_data.get("standard_mode") or "Manual")
    if standard.startswith("100% RV"):
        return "100% RV"
    if standard.startswith("KQM"):
        return "KQM 40"
    if char_data.get("crit_value_mode"):
        return "CV units"
    if char_data.get("rv_mode"):
        return "CV standard"
    return "Manual"


def party_rv_summary(party) -> str:
    """One-line summary of the crit-value builds in a party, e.g. "Aether 100% RV".

    Empty when nobody uses a standard. The UI prints it in the run header so a manual
    run can never be mistaken for an RV/KQM one.
    """
    return " · ".join(
        f"{name} {crit_model_label(data)}"
        for name, data in (party or {}).items()
        if crit_model_label(data) != "Manual"
    )




# ---------------------------------------------------------------------------
# Field sequences / rotations / trials  <->  payloads
# ---------------------------------------------------------------------------

def _ability_for(ability_name, character=None):
    """Resolve an ability name to the LIVE Ability object (so numbers stay current).

    The owning character is tried first, because shared names exist (e.g. every
    character has an "Elemental Burst").
    """
    if not ability_name:
        return None
    if character and ability_name in ABILITY_REGISTRY.get(character, {}):
        return ABILITY_REGISTRY[character][ability_name]
    for ability_map in ABILITY_REGISTRY.values():
        if ability_name in ability_map:
            return ability_map[ability_name]
    return None


def field_sequence_payload(seq) -> dict:
    """FieldSequence -> plain dict (fully self-contained, no name lookups needed)."""
    return {
        "name": seq.name,
        "character": seq.character,
        "swap_out_time": seq.swap_out_time,
        "calls": [
            {
                "start_time": call.start_time,
                "ability_id": ability_key(getattr(call.ability, "character", seq.character),
                                          call.ability.name),
                "ability_name": call.ability.name,
                "ability_character": getattr(call.ability, "character", seq.character),
            }
            for call in seq.calls
        ],
    }


def sequence_from_payload(payload, warnings=None, ability_timings=None) -> FieldSequence:
    """Plain dict -> FieldSequence. Abilities are re-resolved by name; a vanished
    ability is reported instead of silently dropping the whole sequence.

    ``ability_timings`` is {ability id: [timings]}: a matching entry is applied to a
    COPY of the ability, so the registry's shared objects stay untouched.
    """
    warnings = warnings if warnings is not None else []
    name = payload.get("name") or "Unnamed Sequence"
    character = payload.get("character") or ""
    seq = FieldSequence(name=name, character=character,
                        swap_out_time=float(payload.get("swap_out_time", 1.0) or 1.0))
    for call in _as_list(payload.get("calls")):
        if not isinstance(call, dict):
            continue
        owner = call.get("ability_character") or character
        ability = _ability_for(call.get("ability_name"), owner)
        if ability is None:
            warnings.append(
                f"Field sequence '{name}': ability '{call.get('ability_name')}' no longer "
                f"exists in abilities.py — that call was skipped."
            )
            continue
        aid = call.get("ability_id") or ability_key(owner, call.get("ability_name") or "")
        delays = (ability_timings or {}).get(aid)
        if delays and len(delays) == len(ability.hits):
            ability = ability_with_hit_delays(ability, delays)
        seq.add_ability(float(call.get("start_time", 0.0) or 0.0), ability)
    return seq


def rotation_payload(rot) -> dict:
    """Rotation -> plain dict. Sequences are embedded so the file stands alone."""
    return {
        "name": rot.name,
        "repetitions": rot.repetitions,
        "description": rot.description or "",
        "sequences": [field_sequence_payload(seq) for seq in rot.sequences],
    }


def _lookup_sequence(name, custom_sequences=None):
    """Resolve a sequence NAME against the custom pools and the shipped catalogue."""
    for pool in (custom_sequences or {}, STANDARD_FIELD_SEQUENCES, FIELD_SEQUENCE_REGISTRY):
        if name in pool:
            return pool[name]
    return None


def rotation_from_payload(payload, warnings=None, custom_sequences=None,
                          ability_timings=None) -> Rotation:
    warnings = warnings if warnings is not None else []
    name = payload.get("name") or "Unnamed Rotation"
    sequences = []
    for seq_payload in _iter_payloads(payload.get("sequences")):
        sequences.append(sequence_from_payload(seq_payload, warnings, ability_timings))
    if not sequences:
        # Schema 1.0 files stored `sequence_keys` (names) instead of definitions.
        for seq_name in _as_list(payload.get("sequence_keys")):
            seq = _lookup_sequence(seq_name, custom_sequences)
            if seq is None:
                warnings.append(
                    f"Rotation '{name}': field sequence '{seq_name}' is unknown — skipped."
                )
                continue
            sequences.append(seq)
    return Rotation(
        name=name,
        sequences=sequences,
        repetitions=int(payload.get("repetitions", 1) or 1),
        description=payload.get("description") or "",
    )


def trial_payload(trial) -> dict:
    return {
        "name": trial.name,
        "end_mode": trial.end_mode,
        "end_time": trial.end_time,
        "description": trial.description or "",
        "rotations": [
            {"rotation_name": rot.name, "repetitions": rot.repetitions}
            for rot in trial.rotations
        ],
    }



def restore_custom_pools(doc, state, warnings=None, ability_timings=None) -> dict:
    """Rebuild the editor pools (sequences, rotations, trials) from a document.

    Every rotation used by a custom trial is re-registered in `custom_rotations`,
    which is what makes an imported trial editable instead of read-only.
    """
    warnings = warnings if warnings is not None else []

    custom_sequences = {}
    for payload in _iter_payloads(doc.get("custom_field_sequences")):
        seq = sequence_from_payload(payload, warnings, ability_timings)
        if seq.name:
            custom_sequences[seq.name] = seq

    custom_rotations = {}
    for payload in _iter_payloads(doc.get("custom_rotations")):
        rot = rotation_from_payload(payload, warnings, custom_sequences, ability_timings)
        if rot.name:
            custom_rotations[rot.name] = rot

    trial_pool = dict(STANDARD_TRIALS)
    custom_trial_names = []
    for payload in _iter_payloads(doc.get("custom_trials")):
        trial_name = payload.get("name") or "Imported Trial"
        rotations = []
        for entry in _iter_payloads(payload.get("rotations")):
            rot_name = entry.get("rotation_name") or entry.get("name")
            base_rotation = custom_rotations.get(rot_name)
            if base_rotation is None:
                warnings.append(
                    f"Trial '{trial_name}': rotation '{rot_name}' is missing from the "
                    f"file — that rotation was skipped."
                )
                continue
            rot_copy = copy.deepcopy(base_rotation)
            rot_copy.repetitions = int(entry.get("repetitions", 1) or 1)
            rotations.append(rot_copy)
        if not rotations:
            warnings.append(f"Trial '{trial_name}' has no usable rotations — not loaded.")
            continue
        trial_pool[trial_name] = Trial(
            name=trial_name,
            rotations=rotations,
            end_mode=payload.get("end_mode", "time"),
            end_time=float(payload.get("end_time", 30.0) or 30.0),
            description=payload.get("description") or "",
        )
        custom_trial_names.append(trial_name)

    state["custom_field_sequences"] = custom_sequences
    state["custom_rotations"] = custom_rotations
    state["active_trial_pool"] = trial_pool
    return {
        "custom_trial_names": custom_trial_names,
        "custom_rotations": custom_rotations,
        "custom_field_sequences": custom_sequences,
    }


def load_trial_into_editor(trial, state) -> str:
    """Make an existing (preset or imported) trial editable.

    Every rotation of the trial is copied into `custom_rotations` — so it appears in
    the editor's "Select Rotation" dropdown and can be re-used in a new trial — and
    the trial's rotation queue is pre-filled with it.
    """
    sequences = state.get("custom_field_sequences") or {}
    if not isinstance(sequences, dict):
        sequences = {}
    rotations = state.get("custom_rotations") or {}
    if not isinstance(rotations, dict):
        rotations = {}

    for rotation in trial.rotations:
        for seq in rotation.sequences:
            if seq.name not in STANDARD_FIELD_SEQUENCES and seq.name not in sequences:
                sequences[seq.name] = copy.deepcopy(seq)
        rotations[rotation.name] = copy.deepcopy(rotation)

    state["custom_field_sequences"] = sequences
    state["custom_rotations"] = rotations
    state["temp_trial_rot_entries"] = [
        {"rotation_name": rot.name, "repetitions": rot.repetitions}
        for rot in trial.rotations
    ]
    # Widget keys can only be written before the widget is created, so the name and
    # description are queued and applied at the top of the Rotation tab.
    state["editor_prefill"] = {"name": trial.name,
                               "description": trial.description or ""}
    return trial.name



# ---------------------------------------------------------------------------
# Collect (UI state -> document)
# ---------------------------------------------------------------------------

def collect_enemy(state) -> dict:
    """Enemy block: prefers the live widgets, falls back to the confirmed stats."""
    stored = _stats_or_empty(state.get("enemy_stats"))
    level = state.get("input_enemy_lv")
    if level is None:
        level = stored.get("enemy_lv", 100)
    enemy = {"enemy_lv": int(level or 100)}
    for elem in ELEMENTS:
        raw = state.get(f"input_{elem}_res")
        if raw is None:
            raw = float(stored.get(f"{elem}_res", 0.1) or 0.0) * 100.0
        enemy[f"{elem}_res"] = round(float(raw) / 100.0, 6)
    return enemy


def collect_slot(state, slot_num) -> dict:
    """One party slot (widgets -> plain dict, including every piece's substats)."""
    character = state.get(f"char_{slot_num}") or "Select Character"
    standard_mode = (state.get(f"std_{slot_num}", "Manual")
                     if character in CARRIES else "Manual")

    pieces = {}
    for piece in PIECES:
        rarity = (state.get(f"rarity_locked_{piece}_{slot_num}")
                  or state.get(f"rarity_{piece}_{slot_num}") or "5★")
        if piece == "Flower":
            main_stat = "Flat HP"
        elif piece == "Feather":
            main_stat = "Flat ATK"
        else:
            main_stat = state.get(f"main_{piece}_{slot_num}")

        substats = []
        if standard_mode == "Manual":
            for sub_idx in range(1, 5):
                sub_type = state.get(f"sub_type_{piece}_{slot_num}_{sub_idx}", "None")
                if stat_name_is_valid(sub_type):
                    value = str(state.get(f"sub_val_{piece}_{slot_num}_{sub_idx}", "") or "")
                    key = STAT_KEY_MAP.get(sub_type)
                    if key and rarity != "4★":
                        # Store the game's exact roll value, not the rounded input.
                        snapped = snap_substat(key, value)[0]
                        if isinstance(snapped, float):
                            value = f"{snapped:g}"
                    substats.append({"stat": sub_type, "value": value})
        pieces[piece] = {"main_stat": main_stat, "rarity": rarity, "substats": substats}

    return {
        "slot": slot_num,
        "character": character,
        "level": state.get(f"level_{slot_num}", 90),
        "constellation": constellation_int(state.get(f"const_{slot_num}", 0)),
        "weapon": (state.get(f"weapon_{slot_num}")
                   or state.get(f"weapon_locked_{slot_num}") or "Select Weapon"),
        "refinement": refinement_int(state.get(f"ref_{slot_num}", 1)),
        "talents": str(state.get(f"talents_{slot_num}", "") or ""),
        "substat_standard": standard_mode,
        # Manual-mode crit switches (see `assemble_party`). A locked standard
        # derives its own crit model, so the switches are reported off there
        # even if a stale widget value is still sitting in session state.
        "crit_value_mode": bool(state.get(f"cv_{slot_num}", False)) and standard_mode == "Manual",
        "crit_rate_locked": bool(state.get(f"crlock_{slot_num}", False)) and standard_mode == "Manual",
        "artifact_set": state.get(f"art_set_{slot_num}", "Select Set"),
        "pieces": pieces,
    }


def collect_build_document(state, simulation_name=None, selected_trial=None) -> dict:
    """Snapshot the whole configuration as a JSON-ready document."""
    # *selected_trial* lets the Trial Editor store ITS active trial instead of
    # the runner selection, so a save reopens where the editing was left off.
    pool = state.get("active_trial_pool") or {}
    custom_trials = {name: trial for name, trial in pool.items()
                     if name not in STANDARD_TRIALS}

    # Rotations needed by a custom trial are exported too, so the trial stays
    # editable even if it was assembled from rotations no longer in the pool.
    rotation_payloads = {}
    for name, rot in (state.get("custom_rotations") or {}).items():
        rotation_payloads[rot.name or name] = rotation_payload(rot)
    for trial in custom_trials.values():
        for rot in trial.rotations:
            rotation_payloads.setdefault(rot.name, rotation_payload(rot))

    custom_sequences = [
        field_sequence_payload(seq)
        for seq in (state.get("custom_field_sequences") or {}).values()
    ]
    spec = state.get("trial_editor_spec") or {}
    timings = spec.get("ability_timings")
    if timings is None:
        timings = state.get("ability_timings") or {}

    return {
        "schema_version": SCHEMA_VERSION,
        "app": APP_NAME,
        "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "simulation_name": simulation_name or state.get("imported_sim_name") or "",
        "party": [collect_slot(state, slot_num) for slot_num in range(1, 5)],
        "enemy": collect_enemy(state),
        "selected_trial": (selected_trial if selected_trial is not None
                           else state.get("trial_selector")),
        "ability_timings": copy.deepcopy(timings),
        "custom_field_sequences": custom_sequences,
        "custom_rotations": list(rotation_payloads.values()),
        "custom_trials": [trial_payload(trial) for trial in custom_trials.values()],
    }


def normalise_document(doc) -> dict:
    """Validate a parsed build document."""
    if not isinstance(doc, dict):
        raise ValueError("The file does not contain a JSON object.")
    return doc



# ---------------------------------------------------------------------------
# Apply (document -> UI widget state)
# ---------------------------------------------------------------------------

def _apply_enemy(enemy, state, warnings):
    enemy = _stats_or_empty(enemy)
    try:
        level = int(enemy.get("enemy_lv", 100) or 100)
    except (TypeError, ValueError):
        level = 100
    state["input_enemy_lv"] = level

    fractions = {}
    for elem in ELEMENTS:
        try:
            fraction = float(enemy.get(f"{elem}_res", 0.1))
        except (TypeError, ValueError):
            fraction = 0.1
        percent = round(fraction * 100.0, 2)
        state[f"input_{elem}_res"] = percent
        fractions[elem] = percent / 100.0

    state["enemy_stats"] = {"enemy_lv": level,
                            **{f"{elem}_res": fractions[elem] for elem in ELEMENTS}}
    state["enemy_confirmed"] = True
    # Keeps the Enemy tab from treating the restored values as a change.
    state["last_enemy_signature"] = (level, tuple(fractions[elem] for elem in ELEMENTS))


def _apply_slot(slot, slot_num, state, catalogue, warnings):
    slot = _stats_or_empty(slot)

    character = slot.get("character") or "Select Character"
    characters = catalogue.get("characters") or []
    if characters and character not in characters:
        warnings.append(f"Slot {slot_num}: character '{character}' is not available — "
                        f"the slot was cleared.")
        character = "Select Character"
    state[f"char_{slot_num}"] = character

    levels = catalogue.get("levels") or [90]
    level = slot.get("level", 90)
    if level not in levels:
        fallback = 90 if 90 in levels else levels[0]
        warnings.append(f"Slot {slot_num}: level {level} is not offered — using {fallback}.")
        level = fallback
    state[f"level_{slot_num}"] = level

    const_options = (catalogue.get("constellations") or {}).get(character) or ["C0"]
    const_label = f"C{constellation_int(slot.get('constellation', 0))}"
    if const_label not in const_options:
        warnings.append(f"Slot {slot_num}: {character} has no {const_label} — "
                        f"using {const_options[0]}.")
        const_label = const_options[0]
    state[f"const_{slot_num}"] = const_label

    weapon_table = (catalogue.get("weapons") or {}).get(character)
    if weapon_table:
        weapon_names = [entry[0] for entry in weapon_table]
        weapon = slot.get("weapon")
        if weapon not in weapon_names:
            warnings.append(f"Slot {slot_num}: weapon '{weapon}' is not available for "
                            f"{character} — using {weapon_names[0]}.")
            weapon = weapon_names[0]
        state[f"weapon_{slot_num}"] = weapon

        valid_refines = [entry[1] for entry in weapon_table if entry[0] == weapon][0]
        refinement = refinement_int(slot.get("refinement", 1))
        if refinement not in valid_refines:
            warnings.append(f"Slot {slot_num}: {weapon} has no R{refinement} — "
                            f"using R{valid_refines[0]}.")
            refinement = valid_refines[0]
        state[f"ref_{slot_num}"] = f"R{refinement}"

    state[f"talents_{slot_num}"] = str(slot.get("talents") or "")

    set_options = (catalogue.get("artifact_sets") or {}).get(character) or ["Select Set"]
    artifact_set = slot.get("artifact_set") or "Select Set"
    if artifact_set in ("None", ""):
        artifact_set = "Select Set"
    if artifact_set not in set_options:
        warnings.append(f"Slot {slot_num}: artifact set '{artifact_set}' is not offered for "
                        f"{character} — using {set_options[0]}.")
        artifact_set = set_options[0]
    state[f"art_set_{slot_num}"] = artifact_set

    standards = catalogue.get("standards") or list(SUBSTAT_STANDARDS)
    standard_mode = slot.get("substat_standard") or slot.get("standard_mode") or "Manual"
    if character not in CARRIES or standard_mode not in standards:
        standard_mode = "Manual"
    if character in CARRIES:
        state[f"std_{slot_num}"] = standard_mode
    else:
        # Supports have no RV/KQM standards; the radio only offers "Manual".
        state[f"std_{slot_num}"] = "Manual"

    locked = standard_mode != "Manual"
    # Manual-mode crit switches. A locked standard derives its own crit model,
    # so the switches are off there.
    state[f"cv_{slot_num}"] = bool(slot.get("crit_value_mode")) and not locked
    state[f"crlock_{slot_num}"] = bool(slot.get("crit_rate_locked")) and not locked
    mains = catalogue.get("mains") or {}
    rarities = catalogue.get("rarities") or ["5★", "4★"]
    substat_options = catalogue.get("substat_options") or []


    for piece in PIECES:
        info = _stats_or_empty((slot.get("pieces") or {}).get(piece))
        rarity = info.get("rarity") or "5★"
        if rarity not in rarities:
            rarity = "5★"
        rarity_key = (f"rarity_locked_{piece}_{slot_num}" if locked
                      else f"rarity_{piece}_{slot_num}")
        state[rarity_key] = rarity

        if not locked and piece not in LOCKED_MAIN_PIECES:
            allowed = mains.get(piece) or []
            main_stat = info.get("main_stat")
            if main_stat and main_stat in allowed:
                state[f"main_{piece}_{slot_num}"] = main_stat
            elif main_stat and allowed:
                warnings.append(f"Slot {slot_num} {piece}: main stat '{main_stat}' is not "
                                f"valid for that piece — left empty.")

        if locked:
            # Mains/substats are derived from the substat standard, so nothing to restore.
            continue

        substats = _as_list(info.get("substats"))[:4]
        for sub_idx in range(1, 5):
            sub = _stats_or_empty(substats[sub_idx - 1]) if sub_idx - 1 < len(substats) else {}
            sub_type = sub.get("stat") or "None"
            if substat_options and sub_type not in substat_options:
                warnings.append(f"Slot {slot_num} {piece} sub {sub_idx}: '{sub_type}' is not "
                                f"a valid substat — cleared.")
                sub_type = "None"
            state[f"sub_type_{piece}_{slot_num}_{sub_idx}"] = sub_type
            state[f"sub_val_{piece}_{slot_num}_{sub_idx}"] = str(sub.get("value") or "")


def _clear_slot(slot_num, state, catalogue):
    """Reset a slot the imported document does not use.

    Without this, loading a 2-character build onto a page that currently holds a
    4-character team leaves the old characters in the trailing slots (which also trips
    the "character already picked in another slot" guard).
    """
    levels = catalogue.get("levels") or [90]
    default_level = 90 if 90 in levels else levels[0]
    mains = catalogue.get("mains") or {}
    rarities = catalogue.get("rarities") or ["5★"]
    substat_options = catalogue.get("substat_options") or []
    empty_sub = substat_options[0] if substat_options else "None"

    state[f"char_{slot_num}"] = "Select Character"
    state[f"level_{slot_num}"] = default_level
    state[f"const_{slot_num}"] = "C0"
    state[f"talents_{slot_num}"] = ""
    state[f"art_set_{slot_num}"] = "Select Set"
    state[f"std_{slot_num}"] = "Manual"
    state[f"cv_{slot_num}"] = False
    state[f"crlock_{slot_num}"] = False

    for piece in PIECES:
        state[f"rarity_{piece}_{slot_num}"] = rarities[0]
        allowed_mains = mains.get(piece) or []
        if allowed_mains and piece not in LOCKED_MAIN_PIECES:
            state[f"main_{piece}_{slot_num}"] = allowed_mains[0]
        for sub_idx in range(1, 5):
            state[f"sub_type_{piece}_{slot_num}_{sub_idx}"] = empty_sub
            state[f"sub_val_{piece}_{slot_num}_{sub_idx}"] = ""


def apply_build_document(doc, state, catalogue, warnings=None) -> list:
    """Write a document into the widget state so every input matches the file.

    Restoring the *widget keys* (not just the finished party) is what keeps a loaded
    build editable: the slot selectors, the artifact expanders and the trial editor
    all show the imported configuration instead of starting empty.
    """
    warnings = warnings if warnings is not None else []
    doc = normalise_document(doc)
    catalogue = catalogue or {}

    _apply_enemy(doc.get("enemy"), state, warnings)
    party_slots = (doc.get("party") or [])[:4]
    for index, slot in enumerate(party_slots):
        _apply_slot(slot, index + 1, state, catalogue, warnings)
    # Slots the file does not fill are emptied instead of keeping stale characters.
    for slot_num in range(len(party_slots) + 1, 5):
        _clear_slot(slot_num, state, catalogue)

    timings = doc.get("ability_timings") or {}
    state["ability_timings"] = timings
    state.pop("trial_editor_spec", None)
    state.pop("timing_undo", None)
    for key in [key for key in state
                if isinstance(key, str) and key.startswith("ed_hits_")]:
        state.pop(key, None)
    restore_custom_pools(doc, state, warnings, ability_timings=timings)

    selected = doc.get("selected_trial")
    pool = state.get("active_trial_pool") or {}
    if selected and selected in pool:
        state["trial_selector"] = selected
    elif selected:
        warnings.append(f"Saved trial '{selected}' is not part of this build — "
                        f"select a trial manually.")

    state["imported_sim_name"] = doc.get("simulation_name") or ""
    return warnings


def build_party_from_document(doc) -> dict:
    """Document -> the same `my_party` mapping the confirm button produces."""
    doc = normalise_document(doc)
    slots = []
    for slot in (doc.get("party") or [])[:4]:
        slot = _stats_or_empty(slot)
        character = slot.get("character")
        if not character or character == "Select Character":
            continue
        slots.append({
            "character": character,
            "level": slot.get("level", 90),
            "constellation": slot.get("constellation", 0),
            "weapon": slot.get("weapon"),
            "refinement": slot.get("refinement", 1),
            "talents": slot.get("talents", ""),
            "artifact_set": slot.get("artifact_set", "Select Set"),
            "standard_mode": (slot.get("substat_standard")
                              or slot.get("standard_mode") or "Manual"),
            "crit_value_mode": slot.get("crit_value_mode", False),
            "crit_rate_locked": slot.get("crit_rate_locked", False),
            "pieces": slot.get("pieces") or {},
        })
    return assemble_party(slots)


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def document_to_json(doc) -> str:
    return json.dumps(doc, indent=2)


def parse_document(text) -> dict:
    """JSON text -> build document."""
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    return normalise_document(json.loads(text))


def suggested_file_name(doc) -> str:
    """File name for a download button, based on the build's own name."""
    doc = doc or {}
    name = (doc.get("simulation_name") or "").strip()
    if not name:
        name = "mizuki_build_" + datetime.datetime.now().strftime("%Y%m%d_%H%M")
    safe = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in name).strip()
    return (safe or "mizuki_build").replace(" ", "_") + ".json"

