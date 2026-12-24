"""smoke_test.py — automated invariant checks for the Mizuki simulator engine.

Run with:
    python smoke_test.py

Checks:
  1. All engine modules import and a full preset trial evaluates without error.
  2. The event table is strictly chronological (auditability requirement).
  3. No NaN / non-finite average_damage values.
  4. Aether kit auditors update: Frostglow stacks, C2 basic/enhanced, Aether C6
     window, and Burst variant substitution ("Enhanced"/"Standard").
  5. evaluate_timeline() is idempotent (calling display() after evaluate_timeline
     must NOT duplicate events).
  6. Sucrose kit semantics: A1 (+50 EM, non-Anemo, 8s), A4 (20% of her FLAT EM,
     others only, 8s) and C6 (+20% cryo_bonus for exactly one burst field).
  7. Mizuki C6 semantics: party +10% stellar CR / +20% stellar CD while DDS is
     up, and self crit-from-EM on her FLAT EM basis (caps 20% / 80%).
  8. Buff catalogue integrity: every entry in buffs.py is either reachable from
     stats_calc.FLAG_TO_BUFFS or explicitly declared DORMANT, every dispatch key
     exists, and every non-constant descriptor uses a known basis.
  9. Weapons phase 1: permanent stats resolve for every implemented weapon
     (name parsing / secondary keys) and the conditional passives of The Widsith,
     Sacrificial Jade and Sunny Morning Sleep-In honour their triggers, durations
     and cooldowns. Phases 2/3 cover the composition stats (A Thousand Floating
     Dreams, Jade Vista), the periodic/sigil windows and Rainbow Serpent's
     Rain Bow's off-field trigger.
 10. Diona kit: "Choice Treasures" (20s state opened by her tap OR hold skill hit) fires
     a 3-hit Icy Paw volley 0.270s after ANY Stellar Swirl (3.5s CD from the trigger),
     and her C6 burst cast buffs the ACTIVE character (+200 EM / +0.40 stellar_bonus)
     for the whole burst field, cast hit included.
 11. Triggered hits: every engine-injected proc takes its delay from abilities.py
     (Mizuki nuke 0.500, C1 mini nuke 0.0, Faruzan collapse 0.720, Diona paws
     0.270/0.360/0.360, Anastasya extra stellar/Triumph/C6 Triumph 0.010), lands at
     trigger + that delay, and respects its trigger-based cooldown.
 12. The Anastasya kit values (50.4% stellar swirl base, 0.354 burst bonus at B13)
     are pinned as literals, so an accidental drift cannot pass silently.
 13. Sacrificial Fragments / Bow: SKILL damage by the ON-FIELD holder ends the
     holder's elemental skill cooldown (guaranteed proc, ICD 30/26/22/19/16 by
     refinement, measured from the proc), audited as its own non-damage row. A
     recast inside the ability cooldown is legal while a proc covers it; a late
     skill tick that eats the ICD leaves the next rotation without a reset and is
     reported as a cooldown clash.
 14. Mizuki's skill: one ability per FORM (Pullout / Standard), cut by her own
     swap-out (every hit up to the first hit after the swap-out lands, that one off
     field; the rest never happen), so the field-sequence window decides the tick
     count (3 / 6 / 10 / 14, and 13 in the 9.3s burst window). The Standard form's
     retimed early ticks put the 3rd Anemo application before the 2.5s nuke-prep
     cooldown, which is why it misses the extra early nuke the pull-out tech buys.
 15. The results audit table is numeric: floats, nullable booleans for the ON/OFF
     flags and nullable Int64 for the stack counters, so a header click sorts by
     value. Empty cells come from the dataframe's `placeholder="-"`; the display
     formats and the header tooltips come from `st.column_config`
     (`ui.style.AUDIT_COLUMN_CONFIG`), and only the stack counters
     are painted. Every time shown in the UI is 3 decimals (ruler included).
 16. Cooldown families: `Ability.cooldown_family` names the in-game button, so the
     two forms of one skill clash with each other (Mizuki pullout/standard, Diona
     tap/hold) while Odette's cast and recast stay independent. The cooldown that
     applies is the one the PREVIOUS cast started, and the editor pre-flight
     reports exactly the clashes the engine does.
 17. Ability charges: `Ability.ability_max_charges` (Sucrose 2) makes a cast spend
     a charge instead of only checking a cooldown. One recharge timer per skill,
     started by the FIRST spend; charges stay clamped to [0, max]; a Sacrificial
     proc grants one charge; the pre-flight mirrors the pool exactly.
"""
from pathlib import Path

from timeline import (
    RotationTimeline, SUCROSE_BURST_WINDOW, ANASTASYA_UNSEAL_DELAY,
    ANASTASYA_ACCOLADES_WINDOW, ANASTASYA_C6_TRIUMPH_CD,
    FARUZAN_COLLAPSE_CD, DIONA_CHOICE_TREASURES_WINDOW, DIONA_CHOICE_TREASURES_CD,
    DIONA_C6_WINDOW,
)
from abilities import (
    aether_n1, aether_skill, sucrose_skill, sucrose_burst,
    # The pullout form is what the pre-existing Mizuki checks exercise (her single
    # skill ability; the field-sequence window decides how many ticks land).
    mizuki_skill_pullout as mizuki_skill,
)
# Field sequences live in presets.py (abilities.py holds only immutable Ability data).
from presets import aether_en1, odette_qe, sucrose_eq
from models import FieldSequence, Rotation, Trial, ActionCategory, AttackType
from stats_calc import (
    build_initial_stats, build_snapshot_stats, compute_final_stats, compute_flat_em,
    compute_card_stats, is_rv_mode,
)
from damage_calc import crit_mult_from_crit_value
import copy
import presets
import build_io


def _ui_source() -> str:
    """Every UI source file, concatenated (two checks scan the UI as text)."""
    return chr(10).join(p.read_text(encoding="utf-8")
                        for p in [Path("streamlit_app.py"), *sorted(Path("ui").rglob("*.py"))])

def _buffed_stats(timeline, event, char):
    """Resolve *char*'s final stats for one event (same path the engine uses)."""
    init = timeline.char_initial_stats_map.get(char)
    if init is None:
        init = build_initial_stats(char, None, None, {}, {})
    snap = build_snapshot_stats(
        initial_stats=init,
        event_flags=event,
        party=timeline.party,
        refinement=timeline.party.get(char, {}).get("refinement", 1),
        char_name=char,
        active_character=event.get("active_character"),
        char_initial_stats_map=timeline.char_initial_stats_map,
    )
    return compute_final_stats(snap)


def _run_sucrose_check() -> dict:
    """Sucrose kit semantics.

    Timeline: Aether (Cryo) sets a cryo aura -> Sucrose skill (swirl => A1)
    -> Sucrose burst (A4 refresh + C6 field) -> late Aether hits after the field.

    Checks the three buffs' scope, magnitude and window length:
      A1  +50 EM, non-Anemo allies only, 8s
      A4  +20% of Sucrose's FLAT EM, others only, 8s
      C6  +20% cryo_bonus to the whole party for exactly ONE burst field
    """
    party = {
        "Sucrose": {"constellation": 6, "level": 90, "refinement": 1,
                    "weapon": "The Widsith (Average)", "artifact_set": "2p/2p EM",
                    "talents": "1/10/10"},
        "Aether": {"constellation": 0, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/10/10"},
    }
    late = FieldSequence("Late N1", "Aether", swap_out_time=1.2)
    late.add_ability(0.5, aether_n1)

    t = RotationTimeline(party=party)
    t.add_trial(Trial(
        name="suc", end_mode="time", end_time=16.0,
        rotations=[Rotation(name="r", sequences=[aether_en1, sucrose_eq, late], repetitions=1)],
    ))
    t.evaluate_timeline()

    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    burst_hits = [e for e in hits
                  if e.get("character") == "Sucrose" and e.get("ability_name") == "Sucrose Burst"]
    cast = burst_hits[0]["global_time"]
    last_hit = burst_hits[-1]["global_time"]
    after_burst = [e for e in hits if e["global_time"] > last_hit + 1e-9]

    def em_from_flags(event, char, flags):
        """EM contribution of *flags* for *char* at *event* (on minus forced-off)."""
        on = _buffed_stats(t, event, char)["EM"]
        stripped = dict(event)
        for flag in flags:
            stripped[flag] = "OFF"
        return on - _buffed_stats(t, stripped, char)["EM"]

    inside = next(e for e in hits
                  if e.get("character") == "Aether"
                  and e.get("sucrose_a1_state") == "ON"
                  and e.get("sucrose_a4_state") == "ON"
                  and e["global_time"] < cast)
    in_c6 = next(e for e in hits
                 if e.get("character") == "Aether" and e.get("sucrose_c6_state") == "ON")

    return {
        "a1": any(e.get("sucrose_a1_state") == "ON" for e in hits),
        "a4": any(e.get("sucrose_a4_state") == "ON" for e in hits),
        "c6": any(e.get("sucrose_c6_state") == "ON" for e in hits),
        "window": round(last_hit - cast, 6),
        "last_hit_on": burst_hits[-1].get("sucrose_c6_state") == "ON",
        "after_burst_c6": any(e.get("sucrose_c6_state") == "ON" for e in after_burst),
        "sucrose_flat_em": round(compute_flat_em(
            "Sucrose", inside, inside.get("active_character"),
            t.party, t.char_initial_stats_map), 4),
        "ally_a1_em": round(em_from_flags(inside, "Aether", ["sucrose_a1_state"]), 4),
        "self_a1_em": round(em_from_flags(inside, "Sucrose", ["sucrose_a1_state"]), 4),
        "ally_a4_em": round(em_from_flags(inside, "Aether", ["sucrose_a4_state"]), 4),
        "self_a4_em": round(em_from_flags(inside, "Sucrose", ["sucrose_a4_state"]), 4),
        "ally_c6_bonus": round(_buffed_stats(t, in_c6, "Aether")["Cryo Bonus"], 4),
    }


def _run_mizuki_c6_check() -> dict:
    """Mizuki C6, both halves, at C0 vs C6 with a fixed 600 base EM.

      part 1: party stellar_crit_rate +10% / stellar_crit_dmg +20% while DDS is up
      part 2: self crit_rate +0.04% and crit_dmg +0.16% per EM above 500 on her
              FLAT EM basis (caps 20% / 80% at 1000 flat EM)
    """
    out = {}
    for const in (0, 6):
        party = copy.deepcopy(presets.DEFAULT_PARTY)
        party["Mizuki"]["constellation"] = const
        t = RotationTimeline(party=party)
        t.char_initial_stats_map["Mizuki"]["em"] = 600.0
        t.add_trial(presets.TEST_TRIAL_30S)
        t.evaluate_timeline()

        events = [e for e in t.global_events
                  if e.get("event_type") == "HIT"
                  and e.get("character") == "Mizuki"
                  and e.get("dreamdrifter_state") == "ON"
                  and e.get("mizuki_a4_state") == "ON"]
        event = events[-1]
        final = _buffed_stats(t, event, "Mizuki")
        out[const] = {
            "CR": final["CR"],
            "CD": final["CD"],
            "stellar_cr": final["Stellar CR"],
            "stellar_cd": final["Stellar CD"],
            "flat_em": compute_flat_em("Mizuki", event, event.get("active_character"),
                                       t.party, t.char_initial_stats_map),
        }
    return out


def _run_odette_burst_check() -> bool:
    """Builds an Odette QE run (burst+recast) and checks her SSD buff fires."""
    t = RotationTimeline(party=presets.DEFAULT_PARTY)
    t.add_trial(Trial(
        name="odette_qe", end_mode="time", end_time=8.0,
        rotations=[Rotation(name="r", sequences=[odette_qe], repetitions=1)],
    ))
    t.evaluate_timeline()
    return any(e.get("odette_ssd_state") == "ON"
               for e in t.global_events if e.get("event_type") == "HIT")


def _flag_delta(timeline, event, char, flag, stat):
    """Contribution of *flag* to *char*'s *stat* at *event* (on minus forced-off)."""
    on = _buffed_stats(timeline, event, char)[stat]
    stripped = dict(event)
    stripped[flag] = "OFF"
    return on - _buffed_stats(timeline, stripped, char)[stat]


def _run_weapon_check() -> dict:
    """Weapon phase 1: permanent stats resolve + conditional passives behave.

    Covers The Widsith (Average / All EM), Sacrificial Jade, Sunny Morning Sleep-In
    and Starcaller's Watch (permanent only). The permanent-stat block is what
    catches the weapon-name parsing and the 'elemental_mastery' key regressions.
    """
    from characters import CHARACTER_BASE_STATS
    from stats_calc import build_initial_stats
    from weapons import resolve_weapon_key

    out = {}
    char_atk = CHARACTER_BASE_STATS["Mizuki"]["base_atk"][3]   # level 90
    char_em = CHARACTER_BASE_STATS["Mizuki"]["em"][3]
    artifact_em = 160.0                                        # 2p/2p EM

    def init(weapon, refinement=1):
        return build_initial_stats("Mizuki", 90, weapon, "2p/2p EM", {}, {},
                                   refinement=refinement)

    # --- 1. Permanent stats (base ATK + secondary) for every phase-1 weapon ---
    widsith = init("The Widsith (Average)", 5)
    sunny = init("Sunny Morning Sleep-In", 1)
    jade = init("Sacrificial Jade", 1)
    starcaller = init("Starcaller's Watch", 5)
    out["widsith_atk"] = round(widsith["base_atk"] - char_atk, 3)          # 510
    out["widsith_cd"] = round(widsith["crit_dmg"] - 0.5, 4)                # 0.551
    out["sunny_em"] = round(sunny["em"] - char_em - artifact_em, 3)        # 265
    out["jade_cr"] = round(jade["crit_rate"] - 0.05, 4)                    # 0.368
    out["starcaller_em"] = round(starcaller["em"] - char_em - artifact_em, 3)  # 465
    out["key_variant"] = resolve_weapon_key("The Widsith (Average)")
    out["key_suffixed"] = resolve_weapon_key("Silver Light (R5)")

    aether = {"constellation": 0, "level": 90, "refinement": 1,
              "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"}

    # --- 2. The Widsith: 10s window, 30s cooldown measured from the trigger ---
    # Mizuki takes the field at 0, 18 and 36 (18s cycle keeps her 15s skill CD legal),
    # so the second entry must NOT re-proc and the third one must.
    party = {
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "The Widsith (Average)", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"},
        "Aether": dict(aether),
    }
    mizuki_field = FieldSequence("Mizuki Field", "Mizuki", swap_out_time=10.0)
    mizuki_field.add_ability(0.3, mizuki_skill)
    aether_field = FieldSequence("Aether Field", "Aether", swap_out_time=8.0)
    aether_field.add_ability(0.5, aether_n1)

    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="widsith", end_mode="time", end_time=60.0,
                      rotations=[Rotation(name="r", sequences=[mizuki_field, aether_field],
                                          repetitions=3)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    on_times = [e["global_time"] for e in hits if e.get("widsith_state") == "ON"]
    out["widsith_on_early"] = any(x <= 10.0 for x in on_times)
    out["widsith_on_mid"] = any(11.0 <= x <= 35.0 for x in on_times)     # must be False
    out["widsith_on_late"] = any(36.0 <= x <= 46.0 for x in on_times)
    first_on = next((e for e in hits if e.get("widsith_state") == "ON"), None)
    if first_on is not None:
        out["widsith_em"] = round(_flag_delta(t, first_on, "Mizuki", "widsith_state", "EM"), 3)
        out["widsith_atk_pct"] = round(
            _flag_delta(t, first_on, "Mizuki", "widsith_state", "atk_percent"), 4)
        out["widsith_cryo"] = round(
            _flag_delta(t, first_on, "Mizuki", "widsith_state", "Cryo Bonus"), 4)
    else:
        out["widsith_em"] = out["widsith_atk_pct"] = out["widsith_cryo"] = None

    # --- 3. Sacrificial Jade: on at start, off after >10s on-field, back after 5s ---
    party = {
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 1,
                   "weapon": "Sacrificial Jade", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"},
        "Aether": dict(aether),
    }
    mizuki_long = FieldSequence("Mizuki Long", "Mizuki", swap_out_time=14.0)
    mizuki_long.add_ability(0.3, mizuki_skill)
    observer = FieldSequence("Observer", "Aether", swap_out_time=9.0)
    for offset in (0.5, 2.5, 4.5, 6.5):
        observer.add_ability(offset, aether_n1)

    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="jade", end_mode="time", end_time=40.0,
                      rotations=[Rotation(name="r", sequences=[mizuki_long, observer],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    jade_on = [e["global_time"] for e in hits if e.get("sacrificial_jade_state") == "ON"]
    out["jade_on_early"] = any(x <= 10.0 for x in jade_on)
    out["jade_off_onfield"] = not any(10.5 <= x <= 18.0 for x in jade_on)
    out["jade_on_after_bench"] = any(x >= 20.0 for x in jade_on)
    jade_event = next((e for e in hits if e.get("sacrificial_jade_state") == "ON"), None)
    if jade_event is not None:
        out["jade_em"] = round(
            _flag_delta(t, jade_event, "Mizuki", "sacrificial_jade_state", "EM"), 3)
        out["jade_hp_pct"] = round(
            _flag_delta(t, jade_event, "Mizuki", "sacrificial_jade_state", "hp_percent"), 4)
    else:
        out["jade_em"] = out["jade_hp_pct"] = None

    # --- 4. Sunny Morning Sleep-In: swirl 6s / skill 9s / burst 30s ----------
    party = {
        "Sucrose": {"constellation": 6, "level": 90, "refinement": 1,
                    "weapon": "Sunny Morning Sleep-In", "artifact_set": "2p/2p EM",
                    "talents": "1/10/10"},
        "Aether": dict(aether),
    }
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=44.0)
    for offset in (10.0, 13.0, 16.0, 19.0, 22.0, 25.0, 28.0, 31.0, 34.0, 37.0, 40.0):
        watcher.add_ability(offset, aether_n1)

    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="sunny", end_mode="time", end_time=50.0,
                      rotations=[Rotation(name="r", sequences=[aether_en1, sucrose_eq, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]

    def window_info(flag):
        """(first ON, last ON, first OFF after the last ON) for a window flag."""
        on = [e["global_time"] for e in hits if e.get(flag) == "ON"]
        if not on:
            return None, None, None
        first_on, last_on = min(on), max(on)
        later = [e["global_time"] for e in hits
                 if e["global_time"] > last_on + 1e-9 and e.get(flag) != "ON"]
        return first_on, last_on, (min(later) if later else None)

    # The watcher's normal attacks are the only events after the burst, so they are
    # what proves each window survives its full duration and then expires.
    for name, flag, duration in (("swirl", "sunny_swirl_state", 6.0),
                                 ("skill", "sunny_skill_state", 9.0),
                                 ("burst", "sunny_burst_state", 30.0)):
        first_on, last_on, first_off = window_info(flag)
        out[f"sunny_{name}_on"] = first_on is not None
        out[f"sunny_{name}_long_enough"] = (
            first_on is not None and last_on is not None
            and (last_on - first_on) >= duration - 3.5)
        out[f"sunny_{name}_off"] = (
            first_off is not None and last_on is not None
            and (first_off - last_on) <= duration + 3.5)

    swirl_event = next((e for e in hits if e.get("sunny_swirl_state") == "ON"), None)
    skill_event = next((e for e in hits if e.get("sunny_skill_state") == "ON"), None)
    burst_event = next((e for e in hits if e.get("sunny_burst_state") == "ON"), None)
    out["sunny_swirl_em"] = round(
        _flag_delta(t, swirl_event, "Sucrose", "sunny_swirl_state", "EM"), 3) if swirl_event else None
    out["sunny_skill_em"] = round(
        _flag_delta(t, skill_event, "Sucrose", "sunny_skill_state", "EM"), 3) if skill_event else None
    out["sunny_burst_em"] = round(
        _flag_delta(t, burst_event, "Sucrose", "sunny_burst_state", "EM"), 3) if burst_event else None

    return out


def _run_weapon_phase2_check() -> dict:
    """Weapon phase 2: A Thousand Floating Dreams and Jade Vista (party
    composition), Wandering Evenstar (periodic stacks), Thrilling Tales
    (next-character proc) and Starsealed Edict (cast window + swirl stacks)."""
    from stats_calc import build_initial_stats, apply_weapon_party_stats, compute_flat_em

    out = {}
    aether = {"constellation": 0, "level": 90, "refinement": 1,
              "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"}

    # --- 1. Composition-dependent permanent stats (ATFD / Jade Vista) ---------
    # Both weapons count allies per element: same element -> EM, different
    # element -> a second stat. The element bonus lands on the HOLDER's own
    # element, so an Anemo holder always moves anemo_bonus.
    def composition_deltas(weapon, members, refinement=5):
        """(holder EM, holder anemo_bonus, holder ATK%, first ally's EM)."""
        party, raw, enriched = {}, {}, {}
        for index, name in enumerate(members):
            weapon_name = weapon if index == 0 else "New Bough"
            party_ref = refinement if index == 0 else 1
            party[name] = {"weapon": weapon_name, "refinement": party_ref}
            raw[name] = build_initial_stats(name, 90, weapon_name, "2p/2p EM", {}, {},
                                            refinement=party_ref)
            enriched[name] = dict(raw[name])
        apply_weapon_party_stats(enriched, party)
        holder = members[0]
        return (round(enriched[holder]["em"] - raw[holder]["em"], 3),
                round(enriched[holder]["anemo_bonus"] - raw[holder]["anemo_bonus"], 4),
                round(enriched[holder]["atk_percent"] - raw[holder]["atk_percent"], 4),
                round(enriched[members[1]]["em"] - raw[members[1]]["em"], 3))

    atfd = "A Thousand Floating Dreams"
    # Anemo holder: Sucrose shares her element, Aether/Odette are Cryo.
    out["atfd_mixed"] = composition_deltas(atfd, ["Mizuki", "Aether", "Odette", "Sucrose"])
    out["atfd_all_diff"] = composition_deltas(atfd, ["Mizuki", "Aether", "Odette", "Diona"])
    out["atfd_all_same"] = composition_deltas(atfd, ["Mizuki", "Sucrose", "Faruzan"])
    # Jade Vista: EM per SAME-element ally, ATK% per DIFFERENT-element ally.
    out["jade_mixed"] = composition_deltas(
        "Jade Vista", ["Faruzan", "Mizuki", "Sucrose", "Diona"], refinement=1)
    out["jade_pair"] = composition_deltas("Jade Vista", ["Diona", "Aether"])

    party = {"Mizuki": {"weapon": "A Thousand Floating Dreams", "refinement": 5},
             "Aether": {"weapon": "New Bough", "refinement": 1},
             "Odette": {"weapon": "New Bough", "refinement": 1}}
    stats_map = {name: build_initial_stats(name, 90, data["weapon"], "2p/2p EM", {}, {},
                                           refinement=data["refinement"])
                 for name, data in party.items()}
    apply_weapon_party_stats(stats_map, party)
    once = {name: stats_map[name]["em"] for name in stats_map}
    apply_weapon_party_stats(stats_map, party)
    out["atfd_idempotent"] = all(abs(once[n] - stats_map[n]["em"]) < 1e-9 for n in once)

    # --- 2. Wandering Evenstar: 12s buff every 10s, stacking to 2 -------------
    party = {
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "Wandering Evenstar", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"},
        "Aether": dict(aether),
    }
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=20.0)
    for offset in (4.5, 10.5, 13.5):
        watcher.add_ability(offset, aether_n1)
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="evenstar", end_mode="time", end_time=25.0,
                      rotations=[Rotation(name="r", sequences=[watcher], repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    out["evenstar_stacks_at"] = [
        next((e.get("evenstar_stacks") for e in hits if lo <= e["global_time"] <= hi), None)
        for lo, hi in ((0.0, 5.0), (10.0, 11.0), (13.0, 14.0))
    ]
    one = next((e for e in hits if e.get("evenstar_stacks") == 1), None)
    two = next((e for e in hits if e.get("evenstar_stacks") == 2), None)
    if one is not None and two is not None:
        flat = compute_flat_em("Mizuki", one, one.get("active_character"),
                               t.party, t.char_initial_stats_map)
        out["evenstar_self_one"] = round(_flag_delta(t, one, "Mizuki", "evenstar_stacks", "atk_flat"), 3)
        out["evenstar_want_one"] = round(0.48 * flat, 3)
        out["evenstar_self_two"] = round(_flag_delta(t, two, "Mizuki", "evenstar_stacks", "atk_flat"), 3)
        out["evenstar_want_two"] = round(2 * 0.48 * flat, 3)
        out["evenstar_ally_one"] = round(_flag_delta(t, one, "Aether", "evenstar_stacks", "atk_flat"), 3)
        out["evenstar_ally_want"] = round(0.30 * 0.48 * flat, 3)
    else:
        out["evenstar_self_one"] = out["evenstar_want_one"] = None
        out["evenstar_self_two"] = out["evenstar_want_two"] = None
        out["evenstar_ally_one"] = out["evenstar_ally_want"] = None

    # --- 3. Thrilling Tales: holder swap-out -> NEXT character, 10s, 20s CD ----
    party = {
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 1,
                   "weapon": "Thrilling Tales of Dragon Slayers",
                   "artifact_set": "2p/2p EM", "talents": "10/13/13"},
        "Aether": dict(aether),
    }
    mizuki_short = FieldSequence("Mizuki Short", "Mizuki", swap_out_time=1.5)
    mizuki_short.add_ability(0.3, mizuki_skill)
    late = FieldSequence("Late", "Aether", swap_out_time=14.5)
    for offset in (0.5, 6.0, 11.0):
        late.add_ability(offset, aether_n1)
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="ttds", end_mode="time", end_time=40.0,
                      rotations=[Rotation(name="r", sequences=[mizuki_short, late],
                                          repetitions=2)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    on = [e for e in hits if e.get("ttds_state") == "ON"]
    out["ttds_on"] = bool(on)
    out["ttds_only_target"] = bool(on) and all(e.get("character") == "Aether" for e in on)
    out["ttds_off_after_cd"] = not any(e["global_time"] >= 12.0 for e in on)
    out["ttds_atk_pct"] = (round(_flag_delta(t, on[0], "Aether", "ttds_state", "atk_percent"), 4)
                           if on else None)

    # --- 4. Starsealed Edict: cast window (20s) + swirl stacks -----------------
    party = {
        "Aether": dict(aether),
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "Starsealed Edict", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"},
    }
    mizuki_field = FieldSequence("Mizuki Field", "Mizuki", swap_out_time=10.0)
    mizuki_field.add_ability(0.3, mizuki_skill)
    tail = FieldSequence("Tail", "Aether", swap_out_time=12.0)
    for offset in (14.0, 16.0):
        tail.add_ability(offset, aether_n1)
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="starsealed", end_mode="time", end_time=32.0,
                      rotations=[Rotation(name="r",
                                          sequences=[aether_en1, mizuki_field, tail],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    on = [e for e in hits if e.get("starsealed_state") == "ON"]
    cast_times = [e["global_time"] for e in hits
                  if e.get("character") == "Mizuki"
                  and e.get("ability_name") == mizuki_skill.name
                  and e.get("hit_offset") == 0.0]
    out["starsealed_on"] = bool(on)
    out["starsealed_opens_at_cast"] = bool(on) and bool(cast_times) and \
        abs(on[0]["global_time"] - cast_times[0]) < 1e-6
    out["starsealed_max_stacks"] = max((int(e.get("starsealed_stacks") or 0) for e in hits),
                                       default=0)
    out["starsealed_off_tail"] = not any(e["global_time"] > 22.0 for e in on)
    stacked = next((e for e in hits if int(e.get("starsealed_stacks") or 0) >= 1), None)
    if stacked is not None:
        stacks = int(stacked.get("starsealed_stacks") or 0)
        out["starsealed_const_em"] = round(
            _flag_delta(t, stacked, "Mizuki", "starsealed_state", "EM"), 3)
        out["starsealed_stack_em"] = round(
            _flag_delta(t, stacked, "Mizuki", "starsealed_stacks", "EM"), 3)
        out["starsealed_want_stack_em"] = round(48.0 * stacks * 1.10, 3)  # + 10% DDS share
    else:
        out["starsealed_const_em"] = None
        out["starsealed_stack_em"] = out["starsealed_want_stack_em"] = None

    return out


def _run_weapon_phase3_check() -> dict:
    """Weapon phase 3.

    Permanent: Azurelight / Aquila Favonia (ATK%), Elegy (EM), Sacrificial Bow.
    Conditional: Whitelake (stacks + 3-stack stellar crit), Finale Of The Deep,
    Breezeborne Refrain, Elegy for the End, New Bough, Silverdawn.
    """
    from characters import CHARACTER_BASE_STATS
    from stats_calc import build_initial_stats

    out = {}
    char_em = CHARACTER_BASE_STATS["Mizuki"]["em"][3]
    artifact_em = 160.0

    def init(weapon, refinement=1, char="Mizuki"):
        return build_initial_stats(char, 90, weapon, "2p/2p EM", {}, {},
                                   refinement=refinement)

    # --- 1. Permanent stats ---------------------------------------------------
    azure = init("Azurelight", 5)
    aquila = init("Aquila Favonia", 5)
    sac_bow = init("Sacrificial Bow", 1)
    elegy_weapon = init("Elegy for the End", 5)
    out["azurelight_atk_pct"] = round(azure["atk_percent"], 4)          # 0.48
    out["aquila_atk_pct"] = round(aquila["atk_percent"], 4)            # 0.40
    out["aquila_phys"] = round(aquila["physical_bonus"], 4)            # 0.413
    out["sacbow_er"] = round(sac_bow["er"] - 1.0, 4)                   # 0.306
    out["sacbow_atk_pct"] = round(sac_bow["atk_percent"], 4)           # 0.0
    out["elegy_weapon_em"] = round(elegy_weapon["em"] - char_em - artifact_em, 3)  # 120

    mizuki_base = {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"}
    aether_base = {"constellation": 0, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"}

    # --- 2. Whitelake Frostfeather: 3 stacks (8s each) + stellar crit at 3 ----
    party = {
        "Mizuki": dict(mizuki_base, weapon="Whitelake Frostfeather"),
        "Aether": dict(aether_base),
    }
    field = FieldSequence("Field", "Mizuki", swap_out_time=10.0)
    field.add_ability(0.3, mizuki_skill)
    observer = FieldSequence("Observer", "Aether", swap_out_time=8.0)
    observer.add_ability(11.0, aether_n1)           # lands at ~21s, after 8s expiry
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="whitelake", end_mode="time", end_time=25.0,
                      rotations=[Rotation(name="r", sequences=[field, observer],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    out["whitlake_max_stacks"] = max((int(e.get("whitlake_stacks") or 0) for e in hits),
                                     default=0)
    late = [e for e in hits if e["global_time"] > 20.0]
    out["whitlake_expired"] = bool(late) and all(
        int(e.get("whitlake_stacks") or 0) == 0 for e in late)
    peak = next((e for e in hits if e.get("whitlake_max_state") == "ON"), None)
    if peak is not None:
        out["whitlake_stellar_cd"] = round(
            _flag_delta(t, peak, "Mizuki", "whitlake_max_state", "Stellar CD"), 4)
        out["whitlake_plain_cd"] = round(
            _flag_delta(t, peak, "Mizuki", "whitlake_max_state", "CD"), 6)
    else:
        out["whitlake_stellar_cd"] = out["whitlake_plain_cd"] = None

    # --- 3. Finale Of The Deep: 15s ATK% window ------------------------------
    # Sucrose's skill is a single standard skill hit, so the window start is exact
    # (a multi-tick skill would keep refreshing it).
    party = {
        "Sucrose": {"constellation": 6, "level": 90, "refinement": 5,
                    "weapon": "Finale Of The Deep", "artifact_set": "2p/2p EM",
                    "talents": "1/10/10"},
        "Aether": dict(aether_base),
    }
    skill_field = FieldSequence("Skill Field", "Sucrose", swap_out_time=1.259)
    skill_field.add_ability(0.5, sucrose_skill)
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=18.0)
    watcher.add_ability(10.0, aether_n1)            # ~11.3s: inside the window
    watcher.add_ability(15.5, aether_n1)            # ~16.8s: past it
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="finale", end_mode="time", end_time=25.0,
                      rotations=[Rotation(name="r", sequences=[skill_field, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    finale_on = next((e for e in hits if e.get("finale_state") == "ON"), None)
    out["finale_on"] = finale_on is not None
    out["finale_opens_at_cast"] = (finale_on is not None
                                   and abs(finale_on["global_time"] - 0.5) < 1e-6)
    out["finale_atk_pct"] = (round(_flag_delta(t, finale_on, "Sucrose", "finale_state",
                                               "atk_percent"), 4) if finale_on else None)
    out["finale_alive_mid"] = any(e.get("finale_state") == "ON"
                                  for e in hits if 11.0 <= e["global_time"] <= 11.5)
    out["finale_expired"] = all(e.get("finale_state") != "ON"
                                for e in hits if e["global_time"] > 16.0)

    # --- 4. Breezeborne Refrain: 3 sigils -> party stellar_bonus 12s ----------
    party = {
        "Aether": dict(aether_base, weapon="Breezeborne Refrain", refinement=5),
        "Odette": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"},
    }
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="breezeborne", end_mode="time", end_time=20.0,
                      rotations=[Rotation(name="r", sequences=[aether_en1],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    breeze_on = next((e for e in hits if e.get("breezeborne_state") == "ON"), None)
    out["breezeborne_on"] = breeze_on is not None
    out["breezeborne_party_stellar"] = (
        round(_flag_delta(t, breeze_on, "Odette", "breezeborne_state", "Stellar Bonus"), 4)
        if breeze_on else None)
    out["breezeborne_no_sigils_while_on"] = all(
        int(e.get("breezeborne_sigils") or 0) == 0
        for e in hits if e.get("breezeborne_state") == "ON")

    # --- 5. Elegy for the End: 4 sigils -> party ATK% + EM, 20s lockout -------
    party = {
        "Aether": dict(aether_base, weapon="Elegy for the End", refinement=5),
        "Odette": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"},
    }
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="elegy", end_mode="time", end_time=30.0,
                      rotations=[Rotation(name="r",
                                          sequences=[presets.STANDARD_FIELD_SEQUENCES["Aether ECQ"]],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    elegy_on = next((e for e in hits if e.get("elegy_state") == "ON"), None)
    out["elegy_on"] = elegy_on is not None
    if elegy_on is not None:
        out["elegy_party_atk"] = round(
            _flag_delta(t, elegy_on, "Odette", "elegy_state", "atk_percent"), 4)
        out["elegy_party_em"] = round(_flag_delta(t, elegy_on, "Odette", "elegy_state", "EM"), 3)
        trigger = elegy_on["global_time"]
        out["elegy_lockout"] = all(
            int(e.get("elegy_sigils") or 0) == 0
            for e in hits if trigger <= e["global_time"] <= trigger + 20.0)
    else:
        out["elegy_party_atk"] = out["elegy_party_em"] = out["elegy_lockout"] = None

    # --- 6. New Bough: 1 stack/s ramp to 3 inside a 12s window ---------------
    party = {
        "Aether": dict(aether_base),
        "Odette": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"},
    }
    ramp = FieldSequence("Ramp", "Aether", swap_out_time=6.0)
    ramp.add_ability(0.0, aether_skill)
    for offset in (1.5, 2.5):
        ramp.add_ability(offset, aether_n1)
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="newbough", end_mode="time", end_time=14.0,
                      rotations=[Rotation(name="r", sequences=[ramp], repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    out["newbough_ramp"] = [int(e.get("newbough_stacks") or 0) for e in hits][:6]
    out["newbough_max"] = max((int(e.get("newbough_stacks") or 0) for e in hits), default=0)

    # --- 7. Silverdawn: 6s window extended by swirls / stellar hits ----------
    party = {
        "Sucrose": {"constellation": 6, "level": 90, "refinement": 5,
                    "weapon": "Silverdawn", "artifact_set": "2p/2p EM",
                    "talents": "1/10/10"},
        "Aether": dict(aether_base),
    }
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="silverdawn", end_mode="time", end_time=20.0,
                      rotations=[Rotation(name="r", sequences=[aether_en1, sucrose_eq],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    dawn_on = next((e for e in hits if e.get("silverdawn_state") == "ON"), None)
    out["silverdawn_on"] = dawn_on is not None
    out["silverdawn_max_ext"] = max((int(e.get("silverdawn_extensions") or 0) for e in hits),
                                    default=0)
    if dawn_on is not None:
        out["silverdawn_atk_pct"] = round(
            _flag_delta(t, dawn_on, "Sucrose", "silverdawn_state", "atk_percent"), 4)
        out["silverdawn_stellar_cd"] = round(
            _flag_delta(t, dawn_on, "Sucrose", "silverdawn_state", "Stellar CD"), 4)
        out["silverdawn_plain_cd"] = round(
            _flag_delta(t, dawn_on, "Sucrose", "silverdawn_state", "CD"), 6)
    else:
        out["silverdawn_atk_pct"] = out["silverdawn_stellar_cd"] = None
        out["silverdawn_plain_cd"] = None

    # --- 8. Rainbow Serpent's Rain Bow: only OFF-field holder hits count ------
    # Diona's Icy Paw volley is a genuine off-field hit (a swirl triggers it while
    # she is benched), so it is the natural trigger. Her own on-field skill hits
    # must never arm the passive.
    import abilities as ab
    rainbow = "Rainbow Serpent's Rain Bow"
    diona_bow = {"constellation": 6, "level": 90, "refinement": 1,
                 "weapon": rainbow, "artifact_set": "2p/2p EM", "talents": "1/10/10"}

    on_field = _run_sequences_trial(["Diona E"], {"Diona": dict(diona_bow)}, 4.0)
    out["rainbow_onfield_never_on"] = not any(
        e.get("rainbow_bow_state") == "ON" for e in on_field.global_events)

    tail = FieldSequence("Tail", "Aether", swap_out_time=12.0)
    for offset in (0.5, 4.5, 9.5, 11.5):
        tail.add_ability(offset, aether_n1)
    party = {"Diona": dict(diona_bow), "Mizuki": dict(mizuki_base),
             "Aether": dict(aether_base)}
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="rainbow", end_mode="time", end_time=30.0,
                      rotations=[Rotation(name="r", sequences=[
                          presets.STANDARD_FIELD_SEQUENCES["Diona HEQ"],
                          presets.STANDARD_FIELD_SEQUENCES["Mizuki E (Pullout)"],
                          tail], repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    paws = [e for e in hits if e.get("ability_name") == ab.diona_choice_treasures.name]
    on_paws = [e for e in paws if e.get("rainbow_bow_state") == "ON"]
    out["rainbow_paws"] = len(paws)
    out["rainbow_opens"] = bool(on_paws)
    # The hit that opens the window resolves first (house rule: read pre-event).
    out["rainbow_first_paw_off"] = bool(paws) and paws[0].get("rainbow_bow_state") == "OFF"
    # A volley more than 8s after the first ON proves the refresh.
    first_on = on_paws[0]["global_time"] if on_paws else None
    out["rainbow_refreshes"] = any(e["global_time"] > first_on + 8.05 for e in on_paws)
    out["rainbow_expires"] = bool(hits) and hits[-1].get("rainbow_bow_state") == "OFF"
    out["rainbow_atk_pct"] = (
        round(_flag_delta(t, on_paws[0], "Diona", "rainbow_bow_state", "atk_percent"), 4)
        if on_paws else None)

    # Data nobody can pick is dead data: both bows must be offered by the UI.
    try:
        app_source = _ui_source()
    except OSError:
        app_source = ""
    out["bow_ui"] = [name for name in (rainbow, "Jade Vista")
                     if '("%s", [1, 2, 3, 4, 5])' % name not in app_source]

    return out


def _run_sacrificial_check() -> dict:
    """Sacrificial Fragments / Bow: guaranteed elemental-skill CD reset.

    The passive: SKILL-typed damage (only standard damage carries attack types)
    dealt by the ON-FIELD holder ends the holder's elemental skill cooldown, once per
    [30, 26, 22, 19, 16]s (R1..R5) measured FROM THE PROC. It is modelled as
    GUARANTEED, so a rotation may recast inside its ability cooldown as long as a
    proc covers it. Pinned here:

      * the ICD table, the per-weapon row label and "no stat leaks into a snapshot",
      * a recast inside the ability CD is legal (and the clash is reported once the
        ICD is spent),
      * refinement matters: a proc inside R4's 19s ICD is outside R5's 16s,
      * only skill-typed damage by the ON-FIELD holder procs, while the holder's
        non-skill casts are still cooldown-checked,
      * the ICD-stealing TAIL: a late skill tick can consume the proc, so the next
        rotation has no reset left and the engine reports it (the error the user
        wants surfaced),
      * the audit row shape (own row, no damage, right after the skill hit).
    """
    import abilities as ab
    from characters import CHARACTER_BASE_STATS
    from stats_calc import build_initial_stats
    from timeline import CooldownError
    from weapons import get_skill_cd_reset

    out = {}
    out["frag_icds"] = [get_skill_cd_reset("Sacrificial Fragments", r)[0]
                        for r in range(1, 6)]
    out["bow_icds"] = [get_skill_cd_reset("Sacrificial Bow", r)[0]
                       for r in range(1, 6)]
    out["frag_label"] = get_skill_cd_reset("Sacrificial Fragments", 5)[1]
    out["bow_label"] = get_skill_cd_reset("Sacrificial Bow", 4)[1]
    out["other_weapon"] = get_skill_cd_reset("Silver Light", 5)

    # The passive must stay out of the stat snapshot: it changes cooldowns only.
    frag_stats = build_initial_stats("Mizuki", 90, "Sacrificial Fragments",
                                     "2p/2p EM", {}, {}, refinement=5)
    out["no_stat_leak"] = "skill_cd_reset" not in frag_stats
    out["frag_atk"] = round(frag_stats["base_atk"]
                            - CHARACTER_BASE_STATS["Mizuki"]["base_atk"][3], 3)
    out["frag_em"] = round(frag_stats["em"]
                           - CHARACTER_BASE_STATS["Mizuki"]["em"][3] - 160.0, 3)

    def party_of(refinement=5, weapon="Sacrificial Fragments"):
        return {"Mizuki": {"constellation": 2, "level": 90, "refinement": refinement,
                           "weapon": weapon, "artifact_set": "2p/2p EM",
                           "talents": "10/13/13"}}

    skill13 = copy.deepcopy(ab.mizuki_skill_pullout)
    skill13.cooldown = 15.0

    def run_probe(steps, party, end_time=45.0):
        """steps = [(ability, cast offset, field time), ...] chained in order."""
        seqs = []
        for ability, cast, field in steps:
            seq = FieldSequence("Sac Probe", "Mizuki", swap_out_time=field)
            seq.add_ability(cast, ability)
            seqs.append(seq)
        timeline = RotationTimeline(party=party)
        timeline.add_trial(Trial(name="sac probe", end_mode="time", end_time=end_time,
                                 rotations=[Rotation(name="r", sequences=seqs,
                                                     repetitions=1)]))
        return timeline

    def error_of(timeline):
        try:
            timeline.evaluate_timeline()
        except CooldownError as exc:
            return (exc.character, exc.ability_name, round(exc.until, 3))
        return None

    # --- 1. A proc ends the skill CD: recast at 2.051s is legal (the CD is 15s) ---
    reset = run_probe([(skill13, 0.301, 1.75), (skill13, 0.301, 1.75)], party_of())
    out["recast_error"] = error_of(reset)
    procs = [e for e in reset.global_events if e.get("event_type") == "WEAPON_PROC"]
    out["proc_count"] = len(procs)
    out["proc_times"] = [round(e["global_time"], 3) for e in procs]
    first = procs[0] if procs else {}
    out["proc_label"] = first.get("action")
    out["proc_owner"] = first.get("character")
    out["proc_active"] = first.get("active_character")
    out["proc_weapon"] = first.get("weapon")
    out["proc_no_damage"] = (first.get("non_crit") is None
                             and first.get("average_damage") is None)
    # Each proc row must follow a skill hit of its own owner at the same timestamp.
    follows = True
    for index, event in enumerate(reset.global_events):
        if event.get("event_type") != "WEAPON_PROC":
            continue
        earlier = [ev for ev in reset.global_events[:index]
                   if ev.get("event_type") == "HIT"
                   and ev.get("character") == event.get("character")
                   and ev.get("attack_type") == AttackType.SKILL
                   and abs(ev["global_time"] - event["global_time"]) < 1e-9]
        if not earlier:
            follows = False
    out["proc_follows_skill_hit"] = follows

    # --- 2. The same rotation without the weapon keeps the eager check ---
    plain = RotationTimeline(party=party_of(weapon="The Widsith (Average)"))
    plain_seq = FieldSequence("Plain", "Mizuki", swap_out_time=1.75)
    plain_seq.add_ability(0.301, skill13)
    try:
        plain.add_trial(Trial(name="plain", end_mode="time", end_time=20.0,
                              rotations=[Rotation(name="r", sequences=[plain_seq, plain_seq],
                                                  repetitions=1)]))
        out["no_weapon_error"] = None
    except CooldownError as exc:
        out["no_weapon_error"] = (exc.character, round(exc.until, 3))

    # --- 3. ICD spent: a third cast at 3.801s has no reset -> error until 17.051 ---
    out["third_cast_error"] = error_of(
        run_probe([(skill13, 0.301, 1.75)] * 3, party_of()))

    # --- 4. Refinement: a proc 17.801s after the first is inside R4's 19s ICD but
    #        outside R5's 16s, so only R4 lacks a reset for the 19.0s cast. (The
    #        third cast is placed before the pull-out's 19.42s tick, which would
    #        otherwise steal R4's ICD and legalise it again.) ---
    def refinement_case(refinement):
        timeline = run_probe([(skill13, 0.301, 17.5), (skill13, 0.301, 1.5),
                              (skill13, 0.0, 1.0)], party_of(refinement))
        error = error_of(timeline)
        return error, [round(e["global_time"], 3) for e in timeline.global_events
                       if e.get("event_type") == "WEAPON_PROC"]

    out["r5_error"], out["r5_procs"] = refinement_case(5)
    out["r4_error"], out["r4_procs"] = refinement_case(4)

    # --- 5. Off-field skill damage never procs (the holder has already swapped) ---
    off = run_probe([(skill13, 0.5, 0.2)], party_of())
    out["offfield_error"] = error_of(off)
    out["offfield_procs"] = len([e for e in off.global_events
                                 if e.get("event_type") == "WEAPON_PROC"])

    # --- 6. Burst damage is not skill damage: no proc, but the burst CD is checked ---
    burst = run_probe([(ab.mizuki_burst, 0.301, 1.75),
                       (ab.mizuki_burst, 0.301, 1.75)], party_of())
    out["burst_error"] = error_of(burst)
    out["burst_procs"] = len([e for e in burst.global_events
                              if e.get("event_type") == "WEAPON_PROC"])

    # --- 7. The ICD-stealing tail: the 13-tick pull-out cast at 7.0s keeps ticking
    #        to 16.869s, past the 16.301s ICD, so its LAST tick procs. That proc is
    #        what makes the 21.5s cast legal (its own CD would end at 22.0) and it
    #        leaves nothing for a 23.0s cast, which the engine then reports. ---
    tail_steps = [(skill13, 0.301, 7.0), (skill13, 0.0, 10.0), (skill13, 4.5, 5.0)]
    tail_ok = run_probe(tail_steps, party_of())
    out["tail_error"] = error_of(tail_ok)
    out["tail_procs"] = [round(e["global_time"], 3) for e in tail_ok.global_events
                         if e.get("event_type") == "WEAPON_PROC"]
    out["tail_next_error"] = error_of(
        run_probe(tail_steps + [(skill13, 1.0, 1.75)], party_of()))

    # --- 8. The Bow's row label, from a Diona hold (five skill hits) ---
    diona = {"Diona": {"constellation": 6, "level": 90, "refinement": 5,
                       "weapon": "Sacrificial Bow", "artifact_set": "Noblesse Oblige",
                       "talents": "1/13/13"}}
    hold = FieldSequence("Diona Hold", "Diona", swap_out_time=1.41)
    hold.add_ability(0.66, ab.diona_skill_hold)
    diona_timeline = RotationTimeline(party=diona)
    diona_timeline.add_trial(Trial(name="bow probe", end_mode="time", end_time=5.0,
                                   rotations=[Rotation(name="r", sequences=[hold],
                                                       repetitions=1)]))
    diona_timeline.evaluate_timeline()
    bow_rows = [e for e in diona_timeline.global_events
                if e.get("event_type") == "WEAPON_PROC"]
    out["bow_rows"] = len(bow_rows)
    out["bow_row_label"] = bow_rows[0]["action"] if bow_rows else None
    out["bow_row_owner"] = bow_rows[0]["character"] if bow_rows else None

    return out


def _run_cooldown_family_check() -> dict:
    """Cooldown families: one in-game button, one cooldown.

    `Ability.cooldown_family` names the button an ability belongs to, and
    `Ability.cooldown_key` scopes that family per character. Two forms of one
    skill therefore clash with each other, while Odette's cast and recast (two
    halves she chains immediately) stay independent. Pinned here:

      * every shipped ability has a family, the key carries the character (so two
        characters can both own a "skill" family), and both Aether burst variants
        share theirs,
      * Mizuki's pullout then standard inside the 14.25s skill CD is refused (the
        old per-name keys let it through); Odette cast -> recast stays legal,
      * a mixed family waits what the PREVIOUS cast started: Diona's tap (6s) ->
        hold is legal at 7.66s, her hold (14.25s) -> tap is refused until 14.91s,
      * the editor pre-flight reports exactly the same two clashes, so the warning
        list and the engine cannot disagree.
    """
    import abilities as ab
    from timeline import CooldownError
    from ui.editor import catalog, validate

    out = {}
    out["all_have_family"] = all(
        ability.cooldown_family
        for names in ab.ABILITY_REGISTRY.values()
        for ability in names.values())
    out["mizuki_forms_share"] = (ab.mizuki_skill_pullout.cooldown_key
                                 == ab.mizuki_skill_standard.cooldown_key
                                 == ("Mizuki", "skill"))
    out["diona_forms_share"] = (ab.diona_skill_tap.cooldown_key
                                == ab.diona_skill_hold.cooldown_key
                                == ("Diona", "skill"))
    out["odette_split"] = (ab.odette_cast.cooldown_key == ("Odette", "skill_cast")
                           and ab.odette_recast.cooldown_key == ("Odette", "skill_recast"))
    # Both characters name their skill family "skill"; the key must keep them apart.
    out["characters_scoped"] = (ab.mizuki_skill_pullout.cooldown_key
                                != ab.diona_skill_tap.cooldown_key)
    out["aether_variants_share"] = (ab.aether_burst_enhanced.cooldown_key
                                    == ab.aether_burst_standard.cooldown_key
                                    == ("Aether", "burst"))

    # One character per probe, holding a weapon WITHOUT a skill-CD reset, so the
    # eager scheduling check answers and the Sacrificial plan never runs.
    gear = {
        "Mizuki": ("The Widsith (Average)", "2p/2p EM"),
        "Odette": ("New Bough", "2p/2p ATK"),
        "Diona": ("Favonius Warbow", "Noblesse Oblige"),
    }

    def party_of(character):
        weapon, artifact = gear[character]
        return {character: {"constellation": 0, "level": 90, "refinement": 1,
                            "weapon": weapon, "artifact_set": artifact,
                            "talents": "10/10/10"}}

    def error_of(character, steps):
        """steps = [(ability, cast offset, field time), ...] chained in order."""
        sequences = []
        for ability, cast, field in steps:
            sequence = FieldSequence("Family Probe", character, swap_out_time=field)
            sequence.add_ability(cast, ability)
            sequences.append(sequence)
        timeline = RotationTimeline(party=party_of(character))
        try:
            timeline.add_trial(Trial(name="family probe", end_mode="time", end_time=40.0,
                                     rotations=[Rotation(name="r", sequences=sequences,
                                                         repetitions=1)]))
            timeline.evaluate_timeline()
        except CooldownError as exc:
            return (exc.character, exc.ability_name, round(exc.until, 3))
        return None

    # Mizuki: the standard form cast inside the pullout's CD (0.301 + 14.25).
    out["mizuki_mixed_error"] = error_of(
        "Mizuki", [(ab.mizuki_skill_pullout, 0.301, 1.0),
                   (ab.mizuki_skill_standard, 0.0, 1.75)])
    # Odette: cast then recast, the pair OdetteEE chains, must stay legal.
    out["odette_chain_error"] = error_of(
        "Odette", [(ab.odette_cast, 0.66, 2.371), (ab.odette_recast, 0.0, 2.371)])
    # Diona: tap (6s) then hold at 7.66s is legal; hold (14.25s) then tap is not.
    out["diona_tap_then_hold"] = error_of(
        "Diona", [(ab.diona_skill_tap, 0.66, 7.0), (ab.diona_skill_hold, 0.66, 1.41)])
    out["diona_hold_then_tap"] = error_of(
        "Diona", [(ab.diona_skill_hold, 0.66, 7.0), (ab.diona_skill_tap, 0.66, 1.41)])

    spec = catalog.preset_spec()

    def preflight(rows):
        casts = [(when, catalog.character_id(ability.character),
                  catalog.ability_id(ability.character, ability.name),
                  ability.name, ability.cooldown,
                  ability.cooldown_family or ability.name,
                  ability.ability_max_charges)
                 for when, ability in rows]
        return [issue["message"] for issue in
                validate.cooldown_issues(spec, "family probe", casts=casts, resets={})]

    out["preflight_mizuki"] = preflight([(0.301, ab.mizuki_skill_pullout),
                                        (1.0, ab.mizuki_skill_standard)])
    out["preflight_odette"] = preflight([(0.66, ab.odette_cast),
                                        (2.371, ab.odette_recast)])
    out["preflight_diona_ok"] = preflight([(0.66, ab.diona_skill_tap),
                                          (7.66, ab.diona_skill_hold)])
    out["preflight_diona_bad"] = preflight([(0.66, ab.diona_skill_hold),
                                           (7.66, ab.diona_skill_tap)])
    return out


def _run_charge_check() -> dict:
    """Stocked charges: Sucrose holds 2 skill casts, every other ability holds 1.

    A charge-based skill spends one charge per cast and a charge comes back every
    `cooldown` seconds. Genshin runs ONE recharge timer per skill: the FIRST spend
    starts it and later spends do not push it back, so two casts 1s apart return
    their first charge `cooldown` after the FIRST cast. A Sacrificial proc hands one
    charge back (it does not refill the pool). Pinned here:

      * the data (only Sucrose stocks 2) and that no cooldown family declares a
        conflicting capacity,
      * the ChargePool itself: clamping, the single timer, grant() on a full pool,
      * the engine: casts at 1.0 and 2.0 are legal, the next one waits for the first
        charge (1.0 + 14.25 = 15.25) and is legal at 15.5; after that the timer
        continues, so the following cast waits until 29.5,
      * the pre-flight reports exactly the same two clashes.
    """
    import abilities as ab
    from models import ChargePool
    from timeline import CooldownError
    from ui.editor import catalog, validate

    out = {}
    every = [value for value in vars(ab).values()
             if isinstance(value, ab.Ability)]
    out["sucrose_max"] = ab.sucrose_skill.ability_max_charges
    out["stocked"] = {ability.name: ability.ability_max_charges
                      for ability in every if ability.ability_max_charges != 1}

    # Charges belong to the button: one family must not declare two capacities.
    capacities, conflicts = {}, []
    for ability in every:
        key = ability.cooldown_key
        if capacities.setdefault(key, ability.ability_max_charges) != ability.ability_max_charges:
            conflicts.append(key)
    out["family_conflicts"] = sorted(set(conflicts))

    # --- the pool itself ---------------------------------------------------
    pool = ChargePool(2)
    out["pool_start"] = (pool.charges, pool.ready_at)
    out["pool_first"] = pool.block_until(14.25, 1.0)
    pool.consume(14.25, 1.0)
    out["pool_after_first"] = (pool.charges, pool.ready_at)      # (1, 15.25)
    out["pool_second"] = pool.block_until(14.25, 2.0)
    pool.consume(14.25, 2.0)
    out["pool_third"] = pool.block_until(14.25, 3.5)             # 15.25
    out["pool_at_ready"] = pool.block_until(14.25, 15.25)        # None
    out["pool_after_ready"] = (pool.charges, pool.ready_at)      # (1, 29.5)
    pool.consume(14.25, 15.25)
    out["pool_empty_again"] = pool.block_until(14.25, 16.0)      # 29.5
    pool.grant(20.0)                                             # one charge, now
    out["pool_granted"] = pool.block_until(14.25, 20.0)          # None
    out["pool_after_grant"] = (pool.charges, pool.ready_at)      # (1, 34.25)
    full = ChargePool(1)
    full.grant(5.0)
    out["pool_grant_full"] = full.ready_at                       # None (no-op)
    empty = ChargePool(1)
    empty.consume(10.0, 0.0)
    empty.consume(10.0, 0.0)
    out["pool_clamp_low"] = empty.charges                        # 0
    empty.advance(10.0, 100.0)
    empty.advance(10.0, 200.0)
    out["pool_clamp_high"] = (empty.charges, empty.ready_at)     # (1, None)

    # --- the engine --------------------------------------------------------
    gear = ("The Widsith (Average)", "2p/2p EM")

    def error_of(times):
        """Cast Sucrose's skill at those absolute times, chained 0.5s on field."""
        sequences, start = [], 0.0
        for when in times:
            offset = round(when - start, 6)
            sequence = FieldSequence("Charge Probe", "Sucrose",
                                     swap_out_time=offset + 0.5)
            sequence.add_ability(offset, ab.sucrose_skill)
            sequences.append(sequence)
            start = when + 0.5
        timeline = RotationTimeline(party={"Sucrose": {
            "constellation": 0, "level": 90, "refinement": 1,
            "weapon": gear[0], "artifact_set": gear[1], "talents": "10/10/10"}})
        try:
            timeline.add_trial(Trial(
                name="charge probe", end_mode="time", end_time=times[-1] + 5.0,
                rotations=[Rotation(name="r", sequences=sequences, repetitions=1)]))
            timeline.evaluate_timeline()
        except CooldownError as exc:
            return (exc.character, exc.ability_name, round(exc.until, 3))
        return None

    out["two_casts"] = error_of([1.0, 2.0])
    out["third_cast"] = error_of([1.0, 2.0, 3.5])
    out["late_cast"] = error_of([1.0, 2.0, 15.5])
    out["fourth_cast"] = error_of([1.0, 2.0, 15.5, 16.5])

    # --- the editor pre-flight must agree ---------------------------------
    spec = catalog.preset_spec()

    def preflight(times):
        casts = [(when, catalog.character_id("Sucrose"),
                  catalog.ability_id("Sucrose", ab.sucrose_skill.name),
                  ab.sucrose_skill.name, ab.sucrose_skill.cooldown,
                  ab.sucrose_skill.cooldown_key[1],
                  ab.sucrose_skill.ability_max_charges)
                 for when in times]
        return [issue["message"] for issue in
                validate.cooldown_issues(spec, "charge probe", casts=casts, resets={})]

    out["preflight_third"] = preflight([1.0, 2.0, 3.5])
    out["preflight_late"] = preflight([1.0, 2.0, 15.5])
    return out


def _run_skill_interrupt_check() -> dict:
    """Mizuki's skill: one ability per FORM, cut by her own swap-out.

    Her skill is ONE ability in game; the field-sequence window decides how many ticks
    land. ``Ability.interrupt_on_swap_out`` keeps every hit up to and including the FIRST
    hit after the swap-out (that tick is already in the air, so it resolves off field)
    and purges the rest. Pinned here:

      * the catalogue (pullout + standard + burst + N1 / charged, nothing else),
      * the standard form's retimed early ticks (the pull-out offset removed from Tick3,
        every later tick moving with it) and the 3rd Anemo application landing before the
        2.5s nuke-prep cooldown, while the pullout's lands after it - the extra early
        nuke the pull-out tech buys,
      * the per-window hit counts that replace the old [2/5/9/13 Ticks] abilities:
        1/2/3/4 nukes = 3 / 6 / 10 / 14 hits, and the 9.3s burst window = 13 (its
        unintended Tick13 is gone),
      * the in-air tick resolving off field, and a long window keeping every hit.
    """
    import abilities as ab
    from models import interrupted_hit_count
    from timeline import RotationTimeline

    out = {}
    pull = ab.mizuki_skill_pullout
    standard = ab.mizuki_skill_standard
    out["abilities"] = sorted(ab.abilities_for("Mizuki"))
    out["pullout_name"] = pull.name
    out["standard_name"] = standard.name
    out["both_interruptible"] = pull.interrupt_on_swap_out and standard.interrupt_on_swap_out
    out["burst_not_interruptible"] = not ab.mizuki_burst.interrupt_on_swap_out
    out["pullout_delays"] = [h.relative_delay for h in pull.hits]
    out["standard_delays"] = [h.relative_delay for h in standard.hits]
    out["same_app_ticks"] = ([h.name for h in pull.hits if h.elemental_app]
                             == [h.name for h in standard.hits if h.elemental_app])

    # The pull-out offset: Tick3 is the anomalous gap; the standard form removes it and
    # the whole tail moves with it, so the tail's own gaps survive.
    out["pullout_tick3"] = round(pull.hits[3].relative_delay, 3)        # 2.639
    out["standard_tick3"] = round(standard.hits[3].relative_delay, 3)   # 2.429
    shift = standard.hits[3].relative_delay - pull.hits[3].relative_delay
    out["tail_shift"] = round(shift, 3)
    out["standard_tail_shifted"] = all(
        abs((s.relative_delay - p.relative_delay) - shift) < 1e-9
        for p, s in zip(pull.hits[4:], standard.hits[4:]))
    out["standard_mean_gap"] = round(standard.hits[-1].relative_delay
                                     / (len(standard.hits) - 1), 4)     # 0.743
    out["standard_tick3_before_prep"] = standard.hits[3].relative_delay < 2.5
    out["pullout_tick3_after_prep"] = pull.hits[3].relative_delay >= 2.5

    # The rule itself.
    times = [0.0, 1.0, 2.0, 3.0]
    out["rule"] = [interrupted_hit_count(times, w) for w in (0.5, 1.5, 2.5, 9.0)]

    # Per-window hit counts straight from the engine, using the presets' own sequences.
    def skill_hits(sequence, end_time=25.0):
        timeline = RotationTimeline(party=presets.DEFAULT_PARTY)
        timeline.add_trial(Trial(name="interrupt probe", end_mode="time",
                                 end_time=end_time,
                                 rotations=[Rotation(name="r", sequences=[sequence],
                                                     repetitions=1)]))
        timeline.evaluate_timeline()
        return [e for e in timeline.global_events
                if e.get("event_type") == "HIT" and e.get("character") == "Mizuki"
                and e.get("ability_name") == pull.name]

    out["windows"] = {}
    for label, sequence in (("1 nuke", presets.mizuki_pullout_1_nuke),
                            ("2 nukes", presets.mizuki_pullout_2_nukes),
                            ("3 nukes", presets.mizuki_pullout_3_nukes),
                            ("4 nukes", presets.mizuki_pullout_4_nukes),
                            ("burst", presets.mizuki_pullout_burst_4_nukes)):
        hits = skill_hits(sequence)
        out["windows"][label] = {
            "count": len(hits),
            "last": round(hits[-1]["global_time"], 3) if hits else None,
            "last_off_field": bool(hits) and hits[-1].get("active_character") != "Mizuki",
        }

    # A window past the last hit keeps everything: the rule only cuts what is left.
    long_seq = FieldSequence("Long", "Mizuki", swap_out_time=14.0)
    long_seq.add_ability(0.301, pull)
    out["long_window_hits"] = len(skill_hits(long_seq))

    # The standard form is a catalogue entry only: no preset plays it yet.
    out["standard_used_by_preset"] = any(
        call.ability is standard
        for sequence in presets.FIELD_SEQUENCE_REGISTRY.values()
        for call in sequence.calls)
    return out


def _run_table_format_check() -> dict:
    """The audit table is numeric (headers sort by value) and formatted for display.

    It used to be built out of strings, so st.dataframe sorted it as TEXT ("1,000"
    before "900"). Now every numeric column is a real number - float, nullable
    boolean for the ON/OFF flags, nullable Int64 for the stack counters - and
    column_config owns the display formats (display-only), so the native value is
    what the frontend sorts on.

    Empty cells follow ONE rule: the engine's "-" / "None" / "" sentinels become real
    missing values, and the dataframe's own ``placeholder="-"`` renders them, so a
    missing cell looks the same in every column (a literal "-" string would render
    brighter than a placeholder).

    Only stack counters are painted (grey at 0, green + bold above); the boolean flags
    are grid-drawn checkboxes and get no Styler colour at all.
    """
    import pandas as pd

    from timeline import RotationTimeline
    from ui.style import AUDIT_COLUMN_CONFIG, _cell_css, _is_inactive
    from ui.table import EMPTY_TEXT, build_timeline_dataframe

    timeline = RotationTimeline(party=copy.deepcopy(presets.DEFAULT_PARTY))
    timeline.add_trial(presets.TEST_TRIAL_30S)
    timeline.evaluate_timeline()
    frame = build_timeline_dataframe(timeline.global_events, presets.DEFAULT_PARTY)

    text_columns = ["Active", "Owner", "Action", "Reaction"]
    core = set(AUDIT_COLUMN_CONFIG) | set(text_columns)
    buff_columns = [column for column in frame.columns if column not in core]
    assert_columns = [column for column in frame.columns if column not in text_columns]
    source = _ui_source()
    config = AUDIT_COLUMN_CONFIG

    background = "#123456"
    base_css = _cell_css("Owner", "Mizuki", background, set())

    out = {
        "rows": len(frame),
        "time_dtype": str(frame["Time (s)"].dtype),
        "dmg_dtype": str(frame["Average DMG"].dtype),
        "aura_dtype": str(frame["Aura"].dtype),
        "app_dtype": str(frame["Elemental App"].dtype),
        "text_columns": [column for column in frame.columns
                         if str(frame[column].dtype) == "object"],
        "text_numeric": [column for column in assert_columns
                         if str(frame[column].dtype) == "object"],
        "buff_dtypes": sorted({str(frame[column].dtype) for column in buff_columns}),
        "cast_rows": int(frame["Action"].astype(str).str.startswith("Cast: ").sum()),
        "sortable": all(frame[column].dropna().sort_values().is_monotonic_increasing
                        for column in assert_columns),
        # The engine's placeholders must not reach the table as strings.
        "empty_text": [(column, int(frame[column].astype(str)
                                    .isin(EMPTY_TEXT).sum()))
                       for column in text_columns
                       if int(frame[column].astype(str).isin(EMPTY_TEXT).sum())],
        "placeholder": 'placeholder="-"' in source,
        "inactive_rule": [_is_inactive(value) for value in
                          (None, pd.NA, True, False, 0, 3, 0.0, float("nan"), "-")],
        "base_css": base_css,
        "stack_zero_css": _cell_css("Aether Frostglow", 0, background,
                                    {"Aether Frostglow"}),
        "stack_on_css": _cell_css("Aether Frostglow", 2, background,
                                  {"Aether Frostglow"}),
        "flag_css": _cell_css("Mizuki DDS", True, background, set()),
        # Display layer: column_config owns the formats and the header tooltips.
        "time_format": config["Time (s)"]["type_config"]["format"],
        "aura_format": config["Aura"]["type_config"]["format"],
        "app_format": config["Elemental App"]["type_config"]["format"],
        "action_pinned": config["Action"].get("pinned") is True,
        "pinned": [column for column in frame.columns
                   if config.get(column, {}).get("pinned")],
        "help_columns": sorted(column for column, spec in config.items()
                               if spec.get("help")),
        # No 1- or 2-decimal time may survive anywhere in the UI (ruler included).
        "time_leftovers": [pattern for pattern in
                           ("%.1fs", "%.2fs", "%.1f s", "%.2f s", ":.1f}s", ":.2f}s",
                            "Math.round(t * 10) / 10")
                           if pattern in source],
    }
    return out


def _run_artifact_stat_check() -> dict:
    """Artifact sets may grant ANY stat (element bonuses, stellar_bonus,
    skill/burst/charged_bonus, crit_*, er...).

    They must reach initial_stats (and the saved party JSON) and the damage
    formulas, but they must NOT be printed on the character card.
    """
    import artifacts
    from damage_calc import calculate_damage, calculate_stellar_damage, DEFAULT_ENEMY_STATS
    from abilities import aether_burst_enhanced

    probe = {
        "cryo_bonus": 0.20,
        "skill_bonus": 0.10,
        "burst_bonus": 0.15,
        "stellar_bonus": 0.30,
        "stellar_crit_dmg": 0.40,
        "crit_rate": 0.10,
        "er": 0.25,
    }
    out = {}
    artifacts.ARTIFACTS_BONUSES["__Probe Set__"] = dict(probe)
    try:
        stats = build_initial_stats("Aether", 90, "New Bough", "__Probe Set__", {}, {})
        final = compute_final_stats(dict(stats))
        card = compute_card_stats(stats)

        out["cryo_bonus"] = round(stats.get("cryo_bonus", 0.0), 4)
        out["skill_bonus"] = round(stats.get("skill_bonus", 0.0), 4)
        out["burst_bonus"] = round(stats.get("burst_bonus", 0.0), 4)
        out["stellar_bonus"] = round(stats.get("stellar_bonus", 0.0), 4)
        out["stellar_crit_dmg"] = round(stats.get("stellar_crit_dmg", 0.0), 4)
        out["crit_rate"] = round(stats.get("crit_rate", 0.0), 4)
        out["er"] = round(stats.get("er", 0.0), 4)

        # Card must stay clean: only the standard fields (+ element DMG lines).
        standard_card = {"HP", "ATK", "DEF", "EM", "CR", "CD", "CV", "ER"}
        out["card_leaks"] = sorted(k for k in card
                                   if k not in standard_card and not k.endswith(" DMG"))
        out["card_stellar"] = any("Stellar" in k for k in card)
        out["card_skill_burst"] = any(("Skill" in k or "Burst" in k) for k in card)

        # Standard damage routing: element bonus + the matching attack-type bonus.
        skill_hit = aether_skill.hits[0]            # Cryo, Skill, STANDARD
        cryo_burst_hit = sucrose_burst.hits[1]      # Cryo, Burst, STANDARD
        anemo_burst_hit = sucrose_burst.hits[0]     # Anemo, Burst, STANDARD
        std_skill = calculate_damage(skill_hit, final, DEFAULT_ENEMY_STATS)
        std_cryo_burst = calculate_damage(cryo_burst_hit, final, DEFAULT_ENEMY_STATS)
        std_anemo_burst = calculate_damage(anemo_burst_hit, final, DEFAULT_ENEMY_STATS)
        out["std_skill_mult"] = round(std_skill["bonus_mult"], 4)          # 1 + .20 + .10
        out["std_cryo_burst_mult"] = round(std_cryo_burst["bonus_mult"], 4)  # 1 + .20 + .15
        out["std_anemo_burst_mult"] = round(std_anemo_burst["bonus_mult"], 4)  # 1 + .15
        # Standard crit must NOT contain the stellar crit dmg.
        out["std_crit_absolute"] = round(std_skill["crit_mult_absolute"], 6)
        out["std_crit_expected"] = round(1.0 + final.get("CD", 0.5), 6)

        # Stellar routing: only stellar_bonus / stellar crit apply.
        stellar_hit = next(h for h in aether_burst_enhanced.hits if h.category == ActionCategory.STELLAR_DMG)
        stellar = calculate_stellar_damage(stellar_hit, final, DEFAULT_ENEMY_STATS)
        zeroed = dict(final)
        for key in ("cryo_bonus", "skill_bonus", "burst_bonus"):
            zeroed[key] = 0.0
        stellar_zeroed = calculate_stellar_damage(stellar_hit, zeroed, DEFAULT_ENEMY_STATS)
        no_stellar = dict(final)
        no_stellar["stellar_bonus"] = 0.0
        stellar_without_bonus = calculate_stellar_damage(stellar_hit, no_stellar, DEFAULT_ENEMY_STATS)
        out["stellar_ignores_std"] = abs(stellar["bonus_mult"] - stellar_zeroed["bonus_mult"]) < 1e-12
        out["stellar_uses_bonus"] = stellar["bonus_mult"] > stellar_without_bonus["bonus_mult"] + 1e-9
        out["stellar_cd"] = round(final.get("Stellar CD", 0.0), 4)         # 0.40

        # Artifact sets with permanent stats of their own.
        vv = build_initial_stats("Faruzan", 90, "Favonius Warbow", "Viridescent Venerer", {}, {})
        noblesse = build_initial_stats("Faruzan", 90, "Favonius Warbow", "Noblesse Oblige", {}, {})
        out["vv_anemo"] = round(vv.get("anemo_bonus", 0.0), 4)             # 0.15
        out["vv_stellar"] = round(vv.get("stellar_bonus", 0.0), 4)         # 0.20
        out["noblesse_burst"] = round(noblesse.get("burst_bonus", 0.0), 4)  # 0.20
    finally:
        artifacts.ARTIFACTS_BONUSES.pop("__Probe Set__", None)

    return out


def _run_artifact_phase1_check() -> dict:
    """Artifact set buffs, phase 1: Instructor, Gilded Dreams, Noblesse Oblige,
    Tenacity, A Day Carved From Rising Winds, Scarlet Proof, New Tsaritsa set."""
    from presets import sucrose_e

    out = {}
    aether = {"constellation": 0, "level": 90, "refinement": 1,
              "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"}
    odette = {"constellation": 2, "level": 90, "refinement": 1,
              "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"}
    faruzan = {"constellation": 6, "level": 90, "refinement": 1,
               "weapon": "Favonius Warbow", "artifact_set": "2p/2p EM", "talents": "1/13/13"}
    sucrose = {"constellation": 6, "level": 90, "refinement": 1,
               "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM", "talents": "1/10/10"}
    mizuki = {"constellation": 2, "level": 90, "refinement": 5,
              "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
              "talents": "10/13/13"}

    def observer(offsets, swap_out=16.0):
        seq = FieldSequence("Observer", "Aether", swap_out_time=swap_out)
        for offset in offsets:
            seq.add_ability(offset, aether_n1)
        return seq

    # --- 1. Instructor: on-field swirl only, 8s -------------------------------
    party = {"Sucrose": dict(sucrose, artifact_set="Instructor"), "Aether": dict(aether)}
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="instructor", end_mode="time", end_time=20.0,
                      rotations=[Rotation(name="r",
                                          sequences=[aether_en1, sucrose_e, observer([10.5])],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    ins_on = next((e for e in hits if e.get("instructor_state") == "ON"), None)
    out["instructor_on"] = ins_on is not None
    # Measured on the HOLDER: the buff is party-wide (she gets it too) and, unlike an
    # ally, her own EM has no Sucrose-A4 self-share to ripple through the comparison.
    out["instructor_em"] = (round(_flag_delta(t, ins_on, "Sucrose", "instructor_state", "EM"), 3)
                            if ins_on else None)
    # Her off-field burst swirls must NOT refresh, and the window is 8s, so the
    # observer hit at ~12.9s has to be OFF.
    out["instructor_off_late"] = all(e.get("instructor_state") != "ON"
                                     for e in hits if e["global_time"] > 12.0)

    # --- 2. Gilded Dreams: 8s composition buff, 8s CD -------------------------
    party = {
        "Sucrose": dict(sucrose, artifact_set="Gilded Dreams"),   # Anemo holder
        "Aether": dict(aether),                                    # Cryo
        "Odette": dict(odette),                                    # Cryo
        "Faruzan": dict(faruzan),                                  # Anemo (same, 1)
    }
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=14.0)
    watcher.add_ability(7.0, aether_n1)      # ~9.5s: inside the 8s window
    watcher.add_ability(9.0, aether_n1)      # ~11.5s: past it
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="gilded", end_mode="time", end_time=20.0,
                      rotations=[Rotation(name="r",
                                          sequences=[aether_en1, sucrose_e, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    gilded_on = next((e for e in hits if e.get("gilded_state") == "ON"), None)
    out["gilded_on"] = gilded_on is not None
    out["gilded_atk"] = (round(_flag_delta(t, gilded_on, "Sucrose", "gilded_state", "atk_percent"), 4)
                         if gilded_on else None)
    out["gilded_em"] = (round(_flag_delta(t, gilded_on, "Sucrose", "gilded_state", "EM"), 3)
                        if gilded_on else None)
    out["gilded_alive_mid"] = any(e.get("gilded_state") == "ON"
                                  for e in hits if 9.0 <= e["global_time"] <= 9.8)
    out["gilded_off_late"] = all(e.get("gilded_state") != "ON"
                                 for e in hits if e["global_time"] > 11.0)

    # --- 3. Noblesse Oblige: burst CAST only, party ATK% 12s ------------------
    party = {"Sucrose": dict(sucrose, artifact_set="Noblesse Oblige"), "Aether": dict(aether)}
    burst_field = FieldSequence("Burst Field", "Sucrose", swap_out_time=1.2)
    burst_field.add_ability(0.5, sucrose_burst)
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=16.0)
    watcher.add_ability(11.0, aether_n1)     # ~12.7s: inside the 12s window
    watcher.add_ability(13.0, aether_n1)     # ~14.7s: past it
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="noblesse", end_mode="time", end_time=20.0,
                      rotations=[Rotation(name="r", sequences=[burst_field, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    nob_on = next((e for e in hits if e.get("noblesse_state") == "ON"), None)
    out["noblesse_on"] = nob_on is not None
    out["noblesse_atk"] = (round(_flag_delta(t, nob_on, "Aether", "noblesse_state", "atk_percent"), 4)
                           if nob_on else None)
    # Only the CAST arms it: mid-burst ticks must not extend the 12s window.
    out["noblesse_off_late"] = all(e.get("noblesse_state") != "ON"
                                   for e in hits if e["global_time"] > 14.0)

    # --- 4. Tenacity: standard skill hit -> party ATK% 3s ---------------------
    party = {"Sucrose": dict(sucrose, artifact_set="Tenacity Of The Millelith"),
             "Aether": dict(aether)}
    skill_field = FieldSequence("Skill Field", "Sucrose", swap_out_time=1.0)
    skill_field.add_ability(0.5, sucrose_skill)
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=6.0)
    watcher.add_ability(2.0, aether_n1)       # 3.0s: inside the 3s window
    watcher.add_ability(3.0, aether_n1)       # 4.0s: past it
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="tenacity", end_mode="time", end_time=12.0,
                      rotations=[Rotation(name="r", sequences=[skill_field, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    ten_on = next((e for e in hits if e.get("tenacity_state") == "ON"), None)
    out["tenacity_on"] = ten_on is not None
    out["tenacity_atk"] = (round(_flag_delta(t, ten_on, "Aether", "tenacity_state", "atk_percent"), 4)
                           if ten_on else None)
    out["tenacity_alive_mid"] = any(e.get("tenacity_state") == "ON"
                                    for e in hits if 2.9 <= e["global_time"] <= 3.1)
    out["tenacity_off_late"] = all(e.get("tenacity_state") != "ON"
                                   for e in hits if e["global_time"] > 4.0)

    # --- 5. A Day Carved From Rising Winds: holder-only ATK% 6s ---------------
    #     The FIRST skill hit arms the window and must NOT benefit from it; a later
    #     holder hit inside the window gets the ATK%, other members never do.
    party = {"Sucrose": dict(sucrose, artifact_set="A Day Carved From Rising Winds"),
             "Aether": dict(aether)}
    skill_field = FieldSequence("Skill Field", "Sucrose", swap_out_time=3.0)
    skill_field.add_ability(0.5, sucrose_skill)          # 0.5s: arms the 6s window
    skill_field.add_ability(2.0, sucrose_burst)          # 2.5s: her next hit, inside it
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=2.0)
    watcher.add_ability(0.5, aether_n1)                  # 3.5s: a non-holder hit
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="risingwinds", end_mode="time", end_time=12.0,
                      rotations=[Rotation(name="r",
                                          sequences=[skill_field, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    rw_trig = next((e for e in hits if abs(e["global_time"] - 0.5) < 0.06), None)
    out["risingwinds_trigger_off"] = (rw_trig is not None
                                      and rw_trig.get("risingwinds_state") != "ON")
    rw_on = next((e for e in hits if e.get("risingwinds_state") == "ON"), None)
    out["risingwinds_on"] = rw_on is not None
    out["risingwinds_atk"] = (round(_flag_delta(t, rw_on, "Sucrose", "risingwinds_state",
                                                "atk_percent"), 4) if rw_on else None)
    out["risingwinds_not_party"] = (round(_flag_delta(t, rw_on, "Aether", "risingwinds_state",
                                                      "atk_percent"), 4) if rw_on else None)

    # --- 6. Scarlet Proof: on-field swirl -> holder crit + stellar, 10s -------
    party = {"Sucrose": dict(sucrose, artifact_set="Scarlet Proof"), "Aether": dict(aether)}
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="scarlet", end_mode="time", end_time=16.0,
                      rotations=[Rotation(name="r", sequences=[aether_en1, sucrose_e],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    sc_on = next((e for e in hits if e.get("scarlet_state") == "ON"), None)
    out["scarlet_on"] = sc_on is not None
    out["scarlet_cr"] = (round(_flag_delta(t, sc_on, "Sucrose", "scarlet_state", "CR"), 4)
                         if sc_on else None)
    out["scarlet_stellar"] = (round(_flag_delta(t, sc_on, "Sucrose", "scarlet_state",
                                                "Stellar Bonus"), 4) if sc_on else None)

    # --- 7a. New Tsaritsa set: stacks (Aether, Cryo) ---------------------------
    party = {"Aether": dict(aether, artifact_set="New Tsaritsa set"), "Odette": dict(odette)}
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="tsaritsa", end_mode="time", end_time=8.0,
                      rotations=[Rotation(name="r", sequences=[aether_en1], repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    out["tsaritsa_max_stacks"] = max((int(e.get("tsaritsa_stacks") or 0) for e in hits), default=0)
    ts_on = next((e for e in hits if e.get("tsaritsa_state") == "ON"), None)
    ts_cryo = next((e for e in hits if e.get("character") == "Aether"
                    and e.get("element") == "Cryo"
                    and e.get("tsaritsa_state") == "ON"), None)
    if ts_cryo is None:
        out["tsaritsa_cr"] = None
    else:
        on_cryo = _buffed_stats(t, ts_cryo, "Aether").get("cryo_crit_rate", 0.0)
        off_ev = dict(ts_cryo)
        off_ev["tsaritsa_state"] = "OFF"
        off_cryo = _buffed_stats(t, off_ev, "Aether").get("cryo_crit_rate", 0.0)
        out["tsaritsa_cr"] = round(on_cryo - off_cryo, 4)
    out["tsaritsa_stellar_cr"] = (round(_flag_delta(t, ts_on, "Aether", "tsaritsa_stellar_state",
                                                    "Stellar CR"), 4) if ts_on else None)

    # --- 7b. Tsaritsa element gate + 3s on-field decay (Mizuki, Anemo) --------
    party = {"Mizuki": dict(mizuki, artifact_set="New Tsaritsa set"),
             "Aether": dict(aether)}
    field = FieldSequence("Field", "Mizuki", swap_out_time=10.0)
    field.add_ability(0.3, mizuki_skill)
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="tsaritsa_anemo", end_mode="time", end_time=14.0,
                      rotations=[Rotation(name="r", sequences=[field], repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    anemo = next((e for e in hits if e.get("character") == "Aether"
                  and e.get("element") == "Anemo"), None)
    from damage_calc import _crit_stats
    if anemo is None:
        out["tsaritsa_anemo_cr_flag"] = False
    else:
        on_stats = _buffed_stats(t, anemo, "Aether")
        off_ev = dict(anemo)
        off_ev["tsaritsa_state"] = "OFF"
        off_stats = _buffed_stats(t, off_ev, "Aether")
        out["tsaritsa_anemo_cr_flag"] = (
            _crit_stats(on_stats, "anemo")[0] != _crit_stats(off_stats, "anemo")[0])
    out["tsaritsa_stacks_early"] = next((int(e.get("tsaritsa_stacks") or 0)
                                         for e in hits if e["global_time"] < 3.0), None)
    out["tsaritsa_stacks_decayed"] = all(int(e.get("tsaritsa_stacks") or 0) == 0
                                         for e in hits if e["global_time"] > 4.0)

    return out


def _run_odette_burst_check() -> dict:
    """Odette's "Snow Swan's Dream" (SSD): self-only below C4, talent-scaled, 20s
    from her BURST CAST hit and refreshed by a new cast."""
    from abilities import odette_burst
    out = {}
    party = {
        "Odette": {"constellation": 2, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"},
        "Aether": {"constellation": 0, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"},
    }
    burst_field = FieldSequence("Odette Burst", "Odette", swap_out_time=2.0)
    burst_field.add_ability(0.5, odette_burst)
    watcher = FieldSequence("Watcher", "Aether", swap_out_time=22.0)
    watcher.add_ability(13.5, aether_n1)      # ~15.5s: inside the 20s window
    watcher.add_ability(19.5, aether_n1)      # ~21.5s: past it
    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="odette_burst", end_mode="time", end_time=26.0,
                      rotations=[Rotation(name="r", sequences=[burst_field, watcher],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
    on = [e for e in hits if e.get("odette_ssd_state") == "ON"]
    out["on"] = bool(on)
    out["alive_at_15s"] = any(e["global_time"] > 15.0 for e in on)
    out["off_after_20s"] = all(e.get("odette_ssd_state") != "ON"
                               for e in hits if e["global_time"] > 21.0)
    if on:
        out["stellar"] = round(_flag_delta(t, on[0], "Odette", "odette_ssd_state",
                                           "Stellar Bonus"), 4)
        out["not_party"] = round(_flag_delta(t, on[0], "Aether", "odette_ssd_state",
                                             "Stellar Bonus"), 4)
    else:
        out["stellar"] = out["not_party"] = None
    return out


def _run_odette_constellation_check() -> dict:
    """Odette C1/C2/C4/C6 mechanics, each isolated by constellation level.

    Layout (her QE preset, then a watcher so off-field time exists):
        burst cast @2.16  -> shadow + SSD start (both end @22.16)
        recast cast @2.25 -> recast stellar @3.121 (C1/C4 triggers) -> swap-out @3.451
        watcher hits @4.751 / 6.451 / 19.451 / 22.451

    C1  extra 4.500 MV stellar hit 0.010s after the recast's stellar hit; max stacks
        6 and a 2/s transfer (C0: 4 stacks, 1/s).
    C2  +7% ATK per Marvelous stack (party) on top of A1's +15% stellar_bonus.
    C4  SSD shares half its value with the OTHERS; ANY party stellar hit triggers her
        0.990 MV hit, 3.5s CD measured from the trigger.
    C6  she keeps 6 stacks off-field while the party still ramps at 2/s, and the shadow
        grants +0.25 elevation to the OTHERS / +0.45 to her.
    """
    out = {}

    def build(cons):
        party = {
            "Odette": {"constellation": cons, "level": 90, "refinement": 1,
                       "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                       "talents": "1/13/13"},
            "Aether": {"constellation": 0, "level": 90, "refinement": 1,
                       "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                       "talents": "1/13/13"},
        }
        watcher = FieldSequence("Watcher", "Aether", swap_out_time=24.0)
        watcher.add_ability(1.3, aether_n1)      # 4.751: 1.3s off-field -> 2 stacks
        watcher.add_ability(3.0, aether_n1)      # 6.451: 3.0s off-field -> 6 stacks
        watcher.add_ability(16.0, aether_n1)     # 19.451: still inside the shadow
        watcher.add_ability(19.0, aether_n1)     # 22.451: past it
        t = RotationTimeline(party=party)
        t.add_trial(Trial(name=f"odette_c{cons}", end_mode="time", end_time=30.0,
                          rotations=[Rotation(name="r", sequences=[odette_qe, watcher],
                                              repetitions=1)]))
        t.evaluate_timeline()
        return t

    def hits(t):
        return [e for e in t.global_events if e.get("event_type") == "HIT"]

    def closest(t, char, when):
        return min((e for e in hits(t) if e.get("character") == char),
                   key=lambda e: abs(e["global_time"] - when))

    def stack_delta(t, event, char, stat):
        on = _buffed_stats(t, event, char)[stat]
        stripped = dict(event)
        stripped["marvelous_stacks"] = 0
        return round(on - _buffed_stats(t, stripped, char)[stat], 6)

    tl = {cons: build(cons) for cons in (0, 1, 2, 3, 4, 6)}

    # ---- C1: triggered extra stellar hit on the recast's stellar hit ----------
    out["c1"] = {}
    for cons in (0, 1):
        c1 = [e for e in hits(tl[cons]) if e.get("ability_name") == "C1 Extra Stellar"]
        out["c1"][cons] = {
            "count": len(c1),
            "delay": round(c1[0]["global_time"] - 3.121, 3) if c1 else None,
            "mv": c1[0].get("motion_value") if c1 else None,
            "stellar": bool(c1) and c1[0].get("category") == ActionCategory.STELLAR_DMG,
            "owner": c1[0].get("character") if c1 else None,
        }

    # ---- C4: extra 0.990 MV stellar hit driven by ANY party stellar hit -------
    out["c4"] = {}
    for cons in (3, 4):
        evs = hits(tl[cons])
        c4 = [e for e in evs if e.get("ability_name") == "C4 Extra Stellar"]
        stellar = [e["global_time"] for e in evs
                   if e.get("category") == ActionCategory.STELLAR_DMG
                   and e.get("ability_name") not in ("C1 Extra Stellar",
                                                     "C4 Extra Stellar")]
        delays = []
        for e in c4:
            trigger = max((s for s in stellar if s < e["global_time"] - 1e-9),
                          default=None)
            if trigger is not None:
                delays.append(round(e["global_time"] - trigger, 6))
        gaps = [round(b["global_time"] - a["global_time"], 6)
                for a, b in zip(c4, c4[1:])]
        out["c4"][cons] = {
            "count": len(c4),
            "delays": delays,
            "gaps": gaps,
            "mv": c4[0].get("motion_value") if c4 else None,
            "owner": c4[0].get("character") if c4 else None,
        }

    # ---- Marvelous stacks: pool size and transfer behaviour ------------------
    out["stacks"] = {}
    for cons, t in tl.items():
        evs = hits(t)
        out["stacks"][cons] = {
            "own_max": max(int(e.get("marvelous_stacks", 0) or 0)
                           for e in evs if e.get("character") == "Odette"),
            "party_max": max(int(e.get("marvelous_stacks", 0) or 0)
                             for e in evs if e.get("character") != "Odette"),
            "own_after_swap": [int(e.get("marvelous_stacks", 0) or 0)
                               for e in evs
                               if e.get("character") == "Odette"
                               and e.get("odette_shadow_state") == "ON"
                               and e["global_time"] > 3.451],
            "party_at_6_451": int(closest(t, "Aether", 6.451).get("marvelous_stacks", 0) or 0),
            "party_after_window": int(closest(t, "Aether", 22.451).get("marvelous_stacks", 0) or 0),
        }

    # ---- C2: ATK% and stellar_bonus per stack --------------------------------
    t2 = tl[2]
    hit6 = closest(t2, "Aether", 6.451)
    out["c2_atk_per_stack"] = stack_delta(t2, hit6, "Aether", "atk_percent")
    out["c2_stellar_per_stack"] = stack_delta(t2, hit6, "Aether", "Stellar Bonus")

    # ---- SSD sharing at C4 vs C3 --------------------------------------------
    t3, t4 = tl[3], tl[4]
    out["ssd_others_c4"] = round(_flag_delta(
        t4, closest(t4, "Aether", 6.451), "Aether", "odette_ssd_state", "Stellar Bonus"), 4)
    out["ssd_self_c4"] = round(_flag_delta(
        t4, closest(t4, "Odette", 6.720), "Odette", "odette_ssd_state", "Stellar Bonus"), 4)
    out["ssd_others_c3"] = round(_flag_delta(
        t3, closest(t3, "Aether", 6.451), "Aether", "odette_ssd_state", "Stellar Bonus"), 4)
    out["ssd_self_c3"] = round(_flag_delta(
        t3, closest(t3, "Odette", 6.720), "Odette", "odette_ssd_state", "Stellar Bonus"), 4)

    # ---- C6: elevation to the party and to herself --------------------------
    t6 = tl[6]
    out["elev_others_c6"] = round(_buffed_stats(
        t6, closest(t6, "Aether", 6.451), "Aether")["Elevation Mult"], 4)
    out["elev_self_c6"] = round(_buffed_stats(
        t6, closest(t6, "Odette", 6.720), "Odette")["Elevation Mult"], 4)
    out["elev_others_after"] = round(_buffed_stats(
        t6, closest(t6, "Aether", 22.451), "Aether")["Elevation Mult"], 4)
    out["elev_others_c2"] = round(_buffed_stats(
        t2, closest(t2, "Aether", 6.451), "Aether")["Elevation Mult"], 4)

    # ---- Re-entry must not refill Marvelous --------------------------------
    reentry_party = {
        "Odette": {"constellation": 2, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"},
    }
    back = FieldSequence("OdetteBack", "Odette", 1.0)
    leave = FieldSequence("OdetteLeave", "Odette", 1.0)
    t_re = RotationTimeline(party=reentry_party)
    t_re.add_trial(Trial("reentry", end_mode="time", end_time=12.0,
                         rotations=[Rotation("r", [odette_qe, back, leave])]))
    t_re.evaluate_timeline()
    odette_swaps = [e for e in t_re.global_events
                    if e.get("character") == "Odette"
                    and e.get("event_type") == "SWAP_OUT"]
    out["reentry_swaps"] = [int(e.get("marvelous_stacks", 0) or 0)
                            for e in odette_swaps]
    return out


def _run_mizuki_c2_check() -> dict:
    """Mizuki C2: PHEC bonus from her FLAT EM + anemo/PHEC shreds while in DDS."""
    out = {}
    for const in (1, 2):
        party = copy.deepcopy(presets.DEFAULT_PARTY)
        party["Mizuki"]["constellation"] = const
        t = RotationTimeline(party=party)
        t.add_trial(presets.TEST_TRIAL_30S)
        t.evaluate_timeline()
        events = [e for e in t.global_events
                  if e.get("event_type") == "HIT"
                  and e.get("character") == "Mizuki"
                  and e.get("dreamdrifter_state") == "ON"
                  and e.get("mizuki_a4_state") == "ON"]
        ev = events[-1]
        flat = compute_flat_em("Mizuki", ev, ev.get("active_character"),
                               t.party, t.char_initial_stats_map)
        out[f"flat_em_{const}"] = round(flat, 3)
        # The C2 descriptors are dispatched by the dreamdrifter_state flag, so that is
        # the flag to toggle: cryo_bonus comes only from "Mizuki C2 Cryo" and the
        # shreds only from "Mizuki C2" inside that window.
        out[f"cryo_bonus_{const}"] = round(
            _flag_delta(t, ev, "Mizuki", "dreamdrifter_state", "Cryo Bonus"), 6)
        out[f"anemo_shred_{const}"] = round(
            _flag_delta(t, ev, "Mizuki", "dreamdrifter_state", "anemo_shred"), 4)
        out[f"cryo_shred_{const}"] = round(
            _flag_delta(t, ev, "Mizuki", "dreamdrifter_state", "cryo_shred"), 4)
    return out


def _run_cryo_resonance_check() -> dict:
    """Cryo Resonance: +15% CR only with a Cryo-affected enemy AND 2+ Cryo chars.

    The aura must ALREADY be on the enemy when the hit lands, so the hit that
    applies Cryo from a clean enemy is flagged OFF and the next hit is ON.
    """
    out = {}
    two_cryo = {
        "Aether": {"constellation": 0, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"},
        "Odette": {"constellation": 2, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK", "talents": "1/13/13"},
    }
    one_cryo = {
        "Aether": two_cryo["Aether"],
        "Sucrose": {"constellation": 6, "level": 90, "refinement": 1,
                    "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
                    "talents": "1/10/10"},
    }
    for key, party in (("two", two_cryo), ("one", one_cryo)):
        t = RotationTimeline(party=party)
        t.add_trial(Trial(name=f"res_{key}", end_mode="time", end_time=10.0,
                          rotations=[Rotation(name="r", sequences=[aether_en1],
                                              repetitions=1)]))
        t.evaluate_timeline()
        hits = [e for e in t.global_events if e.get("event_type") == "HIT"]
        ev = next((e for e in hits if e.get("cryo_resonance_state") == "ON"), None)
        out[f"{key}_on"] = ev is not None
        out[f"{key}_cr"] = (round(_flag_delta(t, ev, "Aether", "cryo_resonance_state", "CR"), 4)
                            if ev is not None else None)

        # The first Cryo hit of the run CREATES the aura: it must be OFF, and the hit
        # right after it (aura already there) must be ON.
        first_cryo = next((e for e in hits
                           if e.get("element") == "Cryo" and e.get("character") == "Aether"), None)
        out[f"{key}_first_cryo_state"] = (first_cryo.get("cryo_resonance_state")
                                          if first_cryo is not None else None)
        # The Aura column reports the state the hit RESOLVED AGAINST, so the applying
        # hit shows the old (empty) aura and only the next row shows the new one.
        out[f"{key}_first_aura"] = (first_cryo.get("cryo_aura") if first_cryo is not None else None)
        out[f"{key}_first_aura_after"] = (first_cryo.get("cryo_aura_after")
                                          if first_cryo is not None else None)
        later = [e for e in hits if first_cryo is not None
                 and e["global_time"] > first_cryo["global_time"]]
        out[f"{key}_later_on"] = any(e.get("cryo_resonance_state") == "ON" for e in later)
        out[f"{key}_later_aura"] = (later[0].get("cryo_aura") if later else None)
    return out


def _run_rv_mode_check() -> dict:
    """100% RV / KQM standard: crit is ONE Crit Value, not 1 + CR*CD.

    Runs a one-shot Aether rotation through RotationTimeline so the check runs
    through the same path as a real simulation:
      * the party entry carries `rv_mode`,
      * crit_mult == cv - 1 (CV > 4) instead of 1 + CR*CD,
      * the aura-applying hit has no Cryo Resonance (see the resonance check),
      * a swirl reaction with all-RV contributors has no crit variance left.
    """
    out = {}
    slots = [dict(data, character=name,
                  standard_mode=("100% RV (Crit Value)" if name == "Aether" else "Manual"))
             for name, data in presets.DEFAULT_PARTY.items()]
    party = build_io.assemble_party(slots)
    out["entry_flag"] = bool(party["Aether"].get("rv_mode"))
    out["manual_entry_flag"] = bool(party["Mizuki"].get("rv_mode"))
    # A hand-written entry may carry only the UI label.
    out["kqm_label"] = bool(is_rv_mode({"standard_mode": "KQM Standards (40 rolls)"}))
    out["manual_label"] = bool(is_rv_mode({"standard_mode": "Manual"}))
    out["empty_entry"] = bool(is_rv_mode({}))

    # The UI rebuilds the party from the WIDGET state right before a run, so
    # collect_slot() -> assemble_party() must preserve the standard (that path stores
    # the label under `substat_standard`, not `standard_mode`).
    widget_state = {
        "char_1": "Aether", "level_1": 90, "const_1": 6, "weapon_1": "New Bough",
        "ref_1": 1, "talents_1": "1/13/13", "std_1": "100% RV (Crit Value)",
        "art_set_1": "2p/2p ATK",
    }
    widget_slot = build_io.collect_slot(widget_state, 1)
    out["collect_standard"] = widget_slot.get("substat_standard")
    out["collect_rv"] = bool((build_io.assemble_party([widget_slot]).get("Aether") or {}).get("rv_mode"))
    out["summary"] = build_io.party_rv_summary(party)

    t = RotationTimeline(party=party)
    t.add_trial(Trial(name="rv probe", end_mode="last_swap",
                      rotations=[Rotation(name="r", sequences=[presets.aether_en1],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events
            if e.get("event_type") == "HIT" and e.get("character") == "Aether"]
    out["hits"] = len(hits)
    for idx, ev in enumerate(hits[:2]):
        cv = 2.0 * (ev.get("stat_cr") or 0.0) + (ev.get("stat_cd") or 0.0)
        out[f"cv_{idx}"] = round(cv, 4)
        out[f"mult_{idx}"] = round(ev.get("crit_mult_avg") or 0.0, 4)
        out[f"expected_{idx}"] = round(crit_mult_from_crit_value(
            ev.get("stat_cr") or 0.0, ev.get("stat_cd") or 0.0), 4)
        out[f"manual_{idx}"] = round(1.0 + (ev.get("stat_cr") or 0.0) * (ev.get("stat_cd") or 0.0), 4)
        out[f"flag_{idx}"] = bool(ev.get("rv_mode"))
        out[f"reso_{idx}"] = ev.get("cryo_resonance_state")

    # Reaction path: with every contributor in RV mode nothing is random any more.
    def swirl_events(rv):
        p = {name: dict(data, standard_mode=("100% RV (Crit Value)" if rv else "Manual"),
                        rv_mode=rv)
             for name, data in presets.DEFAULT_PARTY.items()}
        tl = RotationTimeline(party=p)
        tl.add_trial(presets.TEST_TRIAL_30S)
        tl.evaluate_timeline()
        return [e for e in tl.global_events if e.get("hit_name") == "Stellar_Swirl_Hit"]

    rv_swirls = swirl_events(True)
    man_swirls = swirl_events(False)
    out["swirls"] = len(rv_swirls)
    out["rv_deterministic"] = bool(rv_swirls) and all(
        abs((e.get("average_damage") or 0.0) - (e.get("non_crit") or 0.0)) < 1e-6
        and abs((e.get("crit_damage") or 0.0) - (e.get("non_crit") or 0.0)) < 1e-6
        for e in rv_swirls)
    out["manual_has_variance"] = any(
        abs((e.get("average_damage") or 0.0) - (e.get("non_crit") or 0.0)) > 1e-6
        for e in man_swirls)
    return out


def _run_hit_catalogue_check() -> dict:
    """abilities.py data integrity: every sequence casts something, every hit scales.

    Catches the mistakes that are otherwise silent: a FieldSequence whose add_ability()
    call never ran (empty step), a scaling_key that does not exist in skill_scalings, a
    hit with a zero motion value, two definitions sharing one display name (the registry
    keeps only the first), a sequence that ends before its last hit, and a renamed entry
    whose old name is still referenced somewhere.
    """
    import abilities as ab

    out = {}
    out["sequences"] = len(presets.FIELD_SEQUENCE_REGISTRY)
    out["abilities"] = sum(len(map_) for map_ in ab.ABILITY_REGISTRY.values())
    # Sequences are declared in presets.py, abilities in abilities.py: scan both.
    out["empty_bindings"] = sorted(
        attr for attr, value in vars(presets).items()
        if isinstance(value, ab.FieldSequence) and not value.calls
    )

    unresolved, zero_mv, bad_keys, talent_crash = [], [], [], []
    for ability_map in ab.ABILITY_REGISTRY.values():
        for ability in ability_map.values():
            # Re-configuring the talent level must work for EVERY ability: a malformed
            # scaling_key (e.g. a 4-tuple that still carries the talent level) crashes
            # timeline.add_field_sequence() as soon as a party sets talents.
            try:
                ab.update_ability_talent_level(copy.deepcopy(ability), 10)
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                talent_crash.append(f"{ability.character} / {ability.name}: {exc!r}")
            for hit in ability.hits:
                if hit.scaling_key:
                    if len(hit.scaling_key) != 3:
                        bad_keys.append(f"{ability.name} / {hit.name}: {hit.scaling_key}")
                        continue
                    char_key, cat_key, sub_key = hit.scaling_key
                    try:
                        value = ab.get_ability_motion_value(
                            char_key, cat_key, sub_key, ability.talent_level)
                    except (KeyError, IndexError):
                        unresolved.append(f"{ability.name} / {hit.name}")
                        continue
                    if value <= 0:
                        zero_mv.append(f"{ability.name} / {hit.name}")
                elif hit.motion_value <= 0 and hit.category != ActionCategory.STELLAR_REACTION:
                    zero_mv.append(f"{ability.name} / {hit.name}")
    out["unresolved"] = unresolved
    out["zero_mv"] = zero_mv
    out["bad_scaling_keys"] = bad_keys
    out["talent_crash"] = talent_crash

    # The registries keep the first definition of a name, so a duplicate is invisible.
    # Intentional variants (Aether's burst) share a name by design, and an
    # object imported into the other module is the SAME object, not a duplicate.
    seen, duplicates, seen_ids = {}, [], set()
    for module in (ab, presets):
        for attr, value in vars(module).items():
            if not isinstance(value, (ab.FieldSequence, ab.Ability)):
                continue
            if getattr(value, "name", None) in ab.VARIANT_ABILITY_NAMES:
                continue
            if id(value) in seen_ids:
                continue
            seen_ids.add(id(value))
            key = (type(value).__name__, getattr(value, "character", None), value.name)
            if key in seen:
                duplicates.append(
                    f"{value.character} / {value.name} ({seen[key]} vs {module.__name__}.{attr})")
            seen.setdefault(key, f"{module.__name__}.{attr}")
    out["duplicates"] = duplicates

    # Informational: an ability that is NOT interruptible keeps its late hits (off-field
    # damage is a feature here), so a sequence whose field ends before them is listed.
    # An interruptible skill form is cut by the swap-out on purpose (only the in-air tick
    # survives), so those abilities are left out of this scan.
    late_hits = []
    for name, seq in presets.FIELD_SEQUENCE_REGISTRY.items():
        last_hit = 0.0
        for call in seq.calls:
            if call.ability.interrupt_on_swap_out:
                continue
            for hit in call.ability.hits:
                last_hit = max(last_hit, call.start_time + hit.relative_delay)
        if last_hit and seq.calls and seq.swap_out_time < last_hit - 1e-9:
            late_hits.append(name)
    out["late_hit_sequences"] = sorted(late_hits)

    # What the editor offers for Mizuki (module-level sequence = registered).
    out["mizuki_ui"] = sorted(presets.field_sequences_for(["Mizuki"]))
    return out


def _run_ability_timing_check() -> dict:
    """The timing editor writes the spec, never the shared Ability objects.

    One Mizuki pull-out hit is moved 0.100s later: the engine must see the new
    delay, the strip band must end at the new last hit, the registry must not move,
    and Reset must put the shipped value back.
    """
    import abilities as ab
    from ui.editor import catalog, engine, mutations, payloads, validate

    out = {}
    spec = catalog.preset_spec(["Mizuki", "Aether", "Odette", "Faruzan"])
    rows = catalog.timing_rows(spec, "mizuki")
    out["rows"] = len(rows)
    aid = "mizuki__mizuki_skill_pullout"
    delays = [row["timing"] for row in rows if row["ability_id"] == aid]
    before = [hit.relative_delay for hit in ab.mizuki_skill_pullout.hits]

    bad = list(delays)
    bad[0], bad[1] = 0.3, 0.2
    catalog_before = copy.deepcopy(spec["catalog"]["abilities"])
    try:
        mutations.apply_ability_timings(spec, {aid: bad})
    except ValueError as exc:
        out["order_error"] = str(exc)
    else:
        out["order_error"] = None
    out["spec_unchanged_after_error"] = spec["catalog"]["abilities"] == catalog_before
    names = [row["hit"] for row in rows if row["ability_id"] == aid][:2]
    out["error_names"] = all(name in (out["order_error"] or "") for name in names)
    out["error_ability"] = (spec["catalog"]["abilities"][aid]["name"]
                            in (out["order_error"] or ""))

    edited = list(delays)
    edited[-1] = round(edited[-1] + 0.1, 6)
    mutations.apply_ability_timings(spec, {aid: edited})
    out["spec_timing"] = spec["ability_timings"][aid][-1]
    out["engine_timing"] = engine.ability_map(spec)[aid].hits[-1].relative_delay
    out["registry_unchanged"] = [hit.relative_delay for hit in ab.mizuki_skill_pullout.hits] == before
    seq = catalog.sequence_id("Mizuki", "Skill Pullout 4 Nukes")
    payload = payloads.field_sequence_payload(spec, seq)
    bands = [item for item in payload["items"] if item["kind"] == "band"]
    out["band_end"] = bands[0]["end"] if bands else None
    out["band_expected"] = round(0.301 + edited[-1], 6)

    # A nonzero first timing is the press -> first-hit gap: the press must stay
    # put and the first hit must land later.
    split = [round(max(0.2, value), 6) for value in delays]
    mutations.apply_ability_timings(spec, {aid: split})
    placement = spec["field_seqs"][seq]["placements"][0]
    out["placement_cast"] = placement["cast_time"]
    split_payload = payloads.field_sequence_payload(spec, seq)
    split_bands = [item for item in split_payload["items"] if item["kind"] == "band"]
    split_hits = [item for item in split_payload["items"] if item["kind"] == "hit"]
    out["split_band_start"] = split_bands[0]["start"] if split_bands else None
    out["split_first_hit"] = split_hits[0]["t"] if split_hits else None
    resolved = engine.ability_map(spec)[aid]
    out["split_engine_first"] = round(float(placement["cast_time"])
                                      + resolved.hits[0].relative_delay, 6)

    scratch = dict(spec)
    scratch["rotations"] = dict(spec["rotations"])
    scratch["trials"] = dict(spec["trials"])
    scratch["rotations"]["__timing_probe__"] = {
        "id": "__timing_probe__", "name": "probe", "blocks": [seq],
        "repeat": 1, "preset": False}
    scratch["trials"]["__timing_probe__"] = {
        "id": "__timing_probe__", "name": "probe", "description": "",
        "end_mode": "time", "end_time": 20.0, "required_party": [],
        "slots": [{"id": "__timing_probe__~0", "rotation": "__timing_probe__", "repeat": 1}],
        "preset": False}
    casts, _ = validate.schedule(scratch, "__timing_probe__")
    out["split_preflight_cast"] = next((t for t, _c, a, *_rest in casts if a == aid), None)

    out["reset"] = bool(mutations.reset_character_timings(spec, "mizuki"))
    out["reset_timing"] = spec["catalog"]["abilities"][aid]["hits"][-1]["delay"]
    seeded = catalog.preset_spec(["Mizuki"], {aid: edited})
    out["seed_timing"] = seeded["catalog"]["abilities"][aid]["hits"][-1]["delay"]
    seq_payload = build_io.field_sequence_payload(
        presets.STANDARD_FIELD_SEQUENCES["Mizuki E (Pullout)"])
    rebuilt = build_io.sequence_from_payload(seq_payload, ability_timings={aid: edited})
    out["build_sequence_timing"] = rebuilt.calls[0].ability.hits[-1].relative_delay
    out["build_registry_unchanged"] = [hit.relative_delay for hit in ab.mizuki_skill_pullout.hits] == before
    return out


def _run_mizuki_burst_check() -> dict:
    """Mizuki's burst is a pure hit register: BURST-typed, and no Dreamdrifter leak.

    Her DDS is entered by a "Cast" SKILL hit (timeline.py), so the burst cast must be
    named "Burst_Cast" and its hits tagged BURST - otherwise the burst would switch her
    skill stance on and poison every following snapshot.
    """
    import abilities as ab

    out = {}
    burst = ab.ABILITY_REGISTRY["Mizuki"]["Mizuki Burst"]
    out["hit_count"] = len(burst.hits)
    out["cast_name"] = burst.hits[0].name
    out["all_burst"] = all(h.attack_type == AttackType.BURST for h in burst.hits)
    out["positive_mv"] = all(h.motion_value > 0 for h in burst.hits)

    # Burst-only probe: the presets also ship a skill+burst combo, so the burst cannot be
    # checked through a preset sequence without pulling her skill (and DDS) into it.
    burst_only = FieldSequence("BurstProbe", "Mizuki", swap_out_time=12.8)
    burst_only.add_ability(0.301, burst)

    t = RotationTimeline(party={k: dict(v) for k, v in presets.DEFAULT_PARTY.items()})
    t.add_trial(Trial(name="mz_burst", end_mode="time", end_time=20.0,
                      rotations=[Rotation(name="r", sequences=[burst_only],
                                          repetitions=1)]))
    t.evaluate_timeline()
    hits = [e for e in t.global_events
            if e.get("event_type") == "HIT" and e.get("character") == "Mizuki"]
    out["engine_hits"] = len(hits)
    out["engine_cast_name"] = hits[0].get("hit_name") if hits else None
    out["dds_leak"] = any(e.get("dreamdrifter_state") == "ON" for e in t.global_events)
    out["all_damage_positive"] = all((e.get("average_damage") or 0.0) > 0 for e in hits)
    out["quill_leak"] = any((e.get("quills_total") or 0.0) > 0 for e in hits)
    return out



def _run_buff_catalogue_check() -> dict:
    """Structural integrity of the buff catalogue (buffs.py) vs its dispatch table.

    Catches a catalogue entry that no timeline flag can ever reach (dead data), a
    dispatch key that no longer exists, and a non-constant descriptor that the basis
    engine could not resolve.

    Every REACHABLE non-constant entry is also exercised numerically by the other
    checks in this file (Mizuki swirl/VBTD/C6/C2, Odette burst+A4+jubilee, Aether
    A4+jubilee, Faruzan C6 anemo bonus, Sucrose A4 share), so a wrong
    skill_scalings path would already fail there.
    """
    import buffs
    import stats_calc

    tables = {
        "constant": buffs.CONDITIONAL_CONSTANT_BUFFS,
        "non_constant": buffs.CONDITIONAL_NON_CONSTANT_BUFFS,
        "stack": buffs.STACK_BUFFS,
    }

    referenced = set()
    missing = []
    for flag, descriptors in stats_calc.FLAG_TO_BUFFS.items():
        for desc in descriptors:
            table = tables.get(desc["type"])
            if table is None:
                missing.append(f"{flag}: unknown type {desc['type']!r}")
            elif desc["key"] in table:
                referenced.add(desc["key"])
            elif (desc["type"] == "stack"
                  and desc["key"] in buffs.CONDITIONAL_NON_CONSTANT_BUFFS):
                # Basis-scaled per-stack effect (e.g. Wandering Evenstar): the
                # per-stack value comes from the dynamic table, not STACK_BUFFS.
                referenced.add(desc["key"])
            else:
                missing.append(f"{flag}: key {desc['key']!r} missing from the "
                               f"{desc['type']} table")

    unreachable = [
        key for table in tables.values() for key in table
        if key not in referenced and key not in buffs.DORMANT
    ]

    malformed = []
    for key, desc in buffs.CONDITIONAL_NON_CONSTANT_BUFFS.items():
        if not desc.get("target_stat"):
            malformed.append(f"{key}: missing target_stat")
        basis = desc.get("basis", "em")
        if basis not in stats_calc.BASIS_NAMES:
            malformed.append(f"{key}: unknown basis {basis!r}")
        elif basis == "talent":
            if "path" not in desc:
                malformed.append(f"{key}: basis 'talent' needs a path")
        elif "ratio" not in desc and "ratio_from_talent" not in desc:
            malformed.append(f"{key}: needs ratio or ratio_from_talent")
        # An EM non-constant buff must declare which side of the flat-EM basis
        # it is on: a flat amount counts (Gilded Dreams), a percentage share
        # never does. Required, so a new EM buff cannot silently default to
        # the wrong side the way Gilded Dreams did.
        if desc.get("target_stat") == "em" and "counts_as_flat_em" not in desc:
            malformed.append(f"{key}: EM non-constant needs counts_as_flat_em")
        if desc.get("counts_as_flat_em") and basis == "flat_em":
            malformed.append(f"{key}: counts_as_flat_em would recurse on basis flat_em")

    return {
        "missing": missing,
        "unreachable": unreachable,
        "malformed": malformed,
        "referenced": len(referenced),
        "dormant": len(buffs.DORMANT),
        "catalogue": sum(len(table) for table in tables.values()),
    }


def _anastasya_party() -> dict:
    """Party used by the Anastasya checks: she replaces Aether in rotation A."""
    return {
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"},
        "Anastasya": {"constellation": 0, "level": 90, "refinement": 1,
                      "weapon": "Favonius Warbow", "artifact_set": "2p/2p ATK",
                      "talents": "1/13/13"},
        "Faruzan": {"constellation": 6, "level": 90, "refinement": 1,
                    "weapon": "Favonius Warbow", "artifact_set": "Instructor",
                    "talents": "1/13/13"},
        "Odette": {"constellation": 0, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"},
    }


def _vortex_swirl_counts(events) -> list:
    """(time, action, swirls_since_previous_vortex_event) for every vortex event."""
    out = []
    n = 0
    for e in events:
        if e.get("event_type") != "HIT":
            continue
        if e.get("hit_name") == "Stellar_Swirl_Hit":
            n += 1
        elif "Vortex" in str(e.get("hit_name")):
            out.append((round(e["global_time"], 3), e.get("action"), n))
            n = 0
    return out


def _run_anastasya_check() -> dict:
    """Anastasya kit semantics (rotation A + isolated windows/mechanics).

    Covers: party-wide talent-scaled burst stellar_bonus (20s), Accolades (12% crit DMG
    for the whole party, 20s, inclusive on the skill Cast hit; shared/sealed once she
    bursts and swaps out), her Jubilee passive, the A4 reaction-only jubilee, the A4
    vortex lifecycle (spawn at Lv2, 3 further swirls to detonate), the conditional
    extra stellar beat while the burst is up, and Triumph's 15s seal -> unseal rule.
    """
    from abilities import anastasya_burst
    from damage_calc import calculate_damage

    out = {}

    # ---- 0. HARD-CODED KIT DATA (the "Tsaritsa Nerfs" round) -------------------
    # Commit 7d23982 lowered her stellar swirl MV (60.0 -> 50.4) and the burst
    # stellar bonus ([...0.575] -> [...0.354]). Those numbers are pinned as literals
    # here on purpose: the ENTIRE sim's Anastasya output hangs off them, so a silent
    # revert has to fail the suite instead of quietly inflating every total.
    from skill_scalings import CHARACTER_SKILLS
    _ana = CHARACTER_SKILLS["Anastasya"]
    out["swirl_mv_base"] = _ana["Skill"]["Palestar Crown Stellar Swirl DMG"]["scaling"][0]
    out["swirl_mv_lv13"] = _ana["Skill"]["Palestar Crown Stellar Swirl DMG"]["scaling"][12]
    out["tap_lv13"] = _ana["Skill"]["Instantaneous Tap DMG"]["scaling"][12]
    out["extra_stellar_lv13"] = _ana["Burst"]["Palestar Crown Extra Stellar Swirl DMG"]["scaling"][12]
    out["burst_bonus_lv13"] = _ana["Burst"]["To the New World Stellar Glimmer Reaction DMG Increase"]["scaling"][12]

    timeline = RotationTimeline(party=_anastasya_party())
    timeline.add_trial(presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations (Anastasya)"])
    timeline.evaluate_timeline()
    hits = [e for e in timeline.global_events if e.get("event_type") == "HIT"]
    out["total"] = round(sum((e.get("average_damage", 0.0) or 0.0) for e in hits), 1)

    # ---- 1. Burst: party stellar_bonus, talent-scaled, 20s refreshed window ----
    casts = [e["global_time"] for e in hits
             if e.get("ability_name") == "To the New World"
             and e.get("hit_name") == "Burst_Cast"]
    burst_hits = [e for e in hits if e.get("anastasya_burst_state") == "ON"]
    out["burst_casts"] = len(casts)
    out["burst_on"] = bool(burst_hits)
    if burst_hits and casts:
        ev = burst_hits[len(burst_hits) // 2]
        out["burst_bonus_ally"] = round(
            _flag_delta(timeline, ev, "Mizuki", "anastasya_burst_state", "Stellar Bonus"), 4)
        out["burst_bonus_self"] = round(
            _flag_delta(timeline, ev, "Anastasya", "anastasya_burst_state", "Stellar Bonus"), 4)
        out["burst_offenders"] = sum(
            1 for e in burst_hits
            if e["global_time"] > max([c for c in casts if c <= e["global_time"]],
                                      default=-1e9) + 20.0 + 1e-6)
    else:
        out["burst_bonus_ally"] = out["burst_bonus_self"] = None
        out["burst_offenders"] = -1

    # ---- 2. Accolades (A1): 20s window, inclusive Cast hit, sealed/shared ----
    skill_casts = [e["global_time"] for e in hits
                   if e.get("ability_name") == "Skill Tap" and e.get("hit_name") == "Cast"]
    acc_hits = [e for e in hits if e.get("anastasya_accolades_state") == "ON"]
    out["acc_on"] = bool(acc_hits)
    if acc_hits:
        first = acc_hits[0]
        out["acc_first_is_cast"] = bool(skill_casts) and abs(
            first["global_time"] - min(skill_casts)) <= 1e-9
        out["acc_unsealed_ally"] = round(_flag_delta(
            timeline, first, "Mizuki", "anastasya_accolades_unsealed_state", "CD"), 4)
        out["acc_unsealed_self"] = round(_flag_delta(
            timeline, first, "Anastasya", "anastasya_accolades_unsealed_state", "CD"), 4)
        shared_hits = [e for e in hits
                       if e.get("anastasya_accolades_shared_state") == "ON"]
        out["acc_shared_on"] = bool(shared_hits)
        if shared_hits:
            ev = shared_hits[0]
            out["acc_shared_ally"] = round(_flag_delta(
                timeline, ev, "Mizuki", "anastasya_accolades_shared_state", "CD"), 4)
            out["acc_shared_self"] = round(_flag_delta(
                timeline, ev, "Anastasya", "anastasya_accolades_shared_state", "CD"), 4)
        else:
            out["acc_shared_ally"] = out["acc_shared_self"] = None
        out["acc_offenders"] = sum(
            1 for e in acc_hits
            if e["global_time"] > max([c for c in skill_casts if c <= e["global_time"]],
                                      default=-1e9) + ANASTASYA_ACCOLADES_WINDOW + 1e-6)
        out["acc_variants_exclusive"] = not any(
            e.get("anastasya_accolades_unsealed_state") == "ON"
            and e.get("anastasya_accolades_shared_state") == "ON" for e in hits)
    else:
        out["acc_first_is_cast"] = False
        out["acc_unsealed_ally"] = out["acc_unsealed_self"] = None
        out["acc_shared_on"] = False
        out["acc_shared_ally"] = out["acc_shared_self"] = None
        out["acc_offenders"] = -1
        out["acc_variants_exclusive"] = False

    # ---- 3. A4: Stellar Swirl mult exists with her, absent without her ----
    swirl_ev = next((e for e in hits if e.get("hit_name") == "Stellar_Swirl_Hit"), None)
    out["swirl_found"] = swirl_ev is not None
    if swirl_ev is not None:
        owner = swirl_ev.get("character")
        fs = _buffed_stats(timeline, swirl_ev, owner)
        out["anastasya_a4_ssw_mult"] = round(fs.get("anastasya_stellar_swirl_mult", 0.0), 4)
        # Stellar (non-reaction) damage must NOT see the A4 multiplier: a plain
        # stellar hit's bonus_mult stays (1+jubilee)*(1+em_bonus+stellar_bonus).
        stellar_ev = next((e for e in hits
                           if e.get("category") == ActionCategory.STELLAR_DMG
                           and e.get("character") == "Odette"), None)
        if stellar_ev is not None:
            s_fs = _buffed_stats(timeline, stellar_ev, "Odette")
            em = s_fs.get("EM", 0.0)
            expected = ((1.0 + s_fs.get("jubilee_mult", 0.0))
                        * (1.0 + (6.0 * em) / (2000.0 + em)
                           + s_fs.get("stellar_bonus", 0.0)))
            out["stellar_bonus_mult_ok"] = (
                abs((stellar_ev.get("bonus_mult") or 0.0) - expected) <= 1e-9)
        else:
            out["stellar_bonus_mult_ok"] = False
        # Stellar REACTION damage moves by exactly the A4 factor.
        party_dict = {}
        for name in ("Mizuki", "Anastasya", "Odette", "Faruzan"):
            st = dict(_buffed_stats(timeline, swirl_ev, name))
            st["level"] = 90
            st["rv_mode"] = False
            party_dict[name] = st
        on = calculate_damage(swirl_ev, fs, timeline.enemy_stats, party_dict=party_dict)
        party_off = {name: {**st} for name, st in party_dict.items()}
        for st in party_off.values():
            st.pop("anastasya_stellar_swirl_mult", None)
        off = calculate_damage(swirl_ev, fs, timeline.enemy_stats, party_dict=party_off)
        ratio = (off["average_damage"] / on["average_damage"]) if on["average_damage"] else 0.0
        jub = fs.get("jubilee_mult", 0.0)
        out["reaction_ratio_err"] = round(
            abs(ratio - (1.0 + jub) / (1.0 + jub + 0.10)), 12)
    # ---- 4. Jubilee passive: 0.007% of HER ATK (cap 14%) for the party ----
    def _jubilee(members):
        tl = RotationTimeline(party=members)
        tl.add_trial(Trial(name="jub", end_mode="time", end_time=6.0,
                           rotations=[Rotation(
                               name="r",
                               sequences=[presets.STANDARD_FIELD_SEQUENCES["Mizuki E (Pullout)"]],
                               repetitions=1)]))
        tl.evaluate_timeline()
        ev = next(e for e in tl.global_events if e.get("event_type") == "HIT")
        return tl, ev

    full = _anastasya_party()
    base = {k: v for k, v in full.items() if k in ("Mizuki", "Faruzan")}
    t_no, ev_no = _jubilee(base)
    t_yes, ev_yes = _jubilee({**base, "Anastasya": full["Anastasya"]})
    j_no = _buffed_stats(t_no, ev_no, "Mizuki").get("jubilee_mult", 0.0)
    j_yes = _buffed_stats(t_yes, ev_yes, "Mizuki").get("jubilee_mult", 0.0)
    init = t_yes.char_initial_stats_map.get("Anastasya", {})
    ana_atk = (init.get("base_atk", 0.0) * (1.0 + init.get("atk_percent", 0.0))
               + init.get("atk_flat", 0.0))
    out["jubilee_share"] = round(j_yes - j_no, 6)
    out["jubilee_expected"] = round(min(0.00007 * ana_atk, 0.14), 6)
    out["jubilee_off_without_her"] = abs(j_no) <= 1e-12
    out["anastasya_a4_ssw_mult_without_her"] = round(
        _buffed_stats(t_no, ev_no, "Mizuki").get("anastasya_stellar_swirl_mult", 0.0), 4)

    # ---- 5. A4 vortex lifecycle: spawn at Lv2, 3 further swirls to detonate ----
    seq = _vortex_swirl_counts(timeline.global_events)
    out["vortex_events"] = len(seq)
    out["vortex_all_lv2"] = all("Lv2" in str(a) for _t, a, _n in seq) if seq else False
    early = [(t, n) for t, a, n in seq if "Early" in str(a)]
    out["early_count"] = len(early)
    out["early_swirls"] = sorted({n for _t, n in early})

    # The preset's swirl spacing depends on the rotation and can fall outside the 3s
    # vortex life, so the "spawn at Lv2 + 3 further swirls" rule is also asserted
    # directly on the lifecycle object, independent of any timing.
    from mechanics import StellarVortex
    probe = StellarVortex({"anemo_contributor": "Mizuki",
                           "cryo_contributors": ["Odette"]},
                          0.0, start_level=2, detonation_swirls=4)
    inherits = [probe.inherit_swirl({"anemo_contributor": "Faruzan",
                                     "cryo_contributors": ["Odette"]})
                for _ in range(3)]
    out["probe_early_on_third"] = bool(inherits[-1][0]) and "Early" in inherits[-1][1]
    out["probe_not_early_before"] = not any(exploded for exploded, _r in inherits[:2])
    # Baseline (no A4): 6 swirls from spawn to an early detonation.
    t_base = RotationTimeline(party=presets.DEFAULT_PARTY)
    t_base.add_trial(presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations"])
    t_base.evaluate_timeline()
    out["baseline_early_swirls"] = sorted({
        n for _t, a, n in _vortex_swirl_counts(t_base.global_events)
        if "Early" in str(a)})

    # ---- 6. Conditional extra stellar beat (only while the burst is up) ----
    extra = [e for e in hits if e.get("hit_name") == "Palestar Crown Extra Stellar"]
    beats = [e for e in hits
             if str(e.get("hit_name", "")).startswith("Palestar Crown Stellar")]
    out["extra_count"] = len(extra)
    out["extra_only_in_window"] = all(e.get("anastasya_burst_state") == "ON"
                                      for e in extra)
    out["extras_never_exceed_beats"] = len(extra) <= len(beats)
    out["no_extra_before_first_burst"] = bool(beats) and bool(casts) and not any(
        e["global_time"] < min(casts) for e in extra)
    # Triggered-delay convention: the extra hit lands 0.010s after the stellar beat.
    beat_times = {round(e["global_time"], 6) for e in beats}
    out["extra_delay_ok"] = bool(extra) and all(
        round(e["global_time"] - 0.010, 6) in beat_times for e in extra)

    # ---- 7. Triumph: armed by the seal (burst + swap-out), fires on her next
    #         swap-in once ANASTASYA_UNSEAL_DELAY has passed ----
    fill = FieldSequence("Filler", "Aether", swap_out_time=10.0)
    fill.add_ability(0.5, aether_n1)
    burst_seq = FieldSequence("AnaBurst", "Anastasya", swap_out_time=2.941)
    burst_seq.add_ability(2.371, anastasya_burst)
    t_tr = RotationTimeline(party={
        "Anastasya": {"constellation": 0, "level": 90, "refinement": 1,
                      "weapon": "Favonius Warbow", "artifact_set": "2p/2p ATK",
                      "talents": "1/13/13"},
        "Aether": {"constellation": 0, "level": 90, "refinement": 1,
                   "weapon": "New Bough", "artifact_set": "2p/2p ATK",
                   "talents": "1/13/13"},
    })
    t_tr.add_trial(Trial(name="triumph", end_mode="time", end_time=30.0,
                         rotations=[Rotation(name="r",
                                             sequences=[burst_seq, fill, fill, burst_seq],
                                             repetitions=1)]))
    t_tr.evaluate_timeline()
    tr_hits = [e for e in t_tr.global_events if e.get("hit_name") == "Triumph"]
    tr_casts = [e["global_time"] for e in t_tr.global_events
                if e.get("hit_name") == "Burst_Cast"]
    tr_seals = [e["global_time"] for e in t_tr.global_events
                if e.get("event_type") == "SWAP_OUT" and e.get("character") == "Anastasya"]
    out["triumph_count"] = len(tr_hits)
    out["triumph_times"] = [round(e["global_time"], 3) for e in tr_hits]
    out["triumph_casts"] = [round(c, 3) for c in tr_casts]
    out["triumph_seals"] = [round(c, 3) for c in tr_seals]
    out["triumph_gap_ok"] = all(
        e["global_time"] >= max([s for s in tr_seals if s <= e["global_time"]],
                                default=1e9) + ANASTASYA_UNSEAL_DELAY - 1e-6
        for e in tr_hits)

    # ---- 8. Triumph inside the preset: every loop from the 2nd one onwards ----
    rot_triumphs = [e for e in hits if e.get("hit_name") == "Triumph"]
    ana_swap_ins = [s for s in timeline.global_events
                    if s.get("event_type") == "SWAP_IN" and s.get("character") == "Anastasya"]
    out["rotation_swap_ins"] = len(ana_swap_ins)
    out["rotation_triumphs"] = len(rot_triumphs)
    out["rotation_triumph_expected"] = max(0, len(ana_swap_ins) - 1)
    out["rotation_triumph_times"] = [round(e["global_time"], 3) for e in rot_triumphs]
    out["triumph_on_her_swap_in"] = all(
        any(abs(e["global_time"] - (s["global_time"] + 0.010)) <= 1e-9
            for s in ana_swap_ins)
        for e in rot_triumphs)
    out["no_triumph_on_first_loop"] = (
        bool(ana_swap_ins)
        and all(e["global_time"] > ana_swap_ins[0]["global_time"] + 1e-9 for e in rot_triumphs))
    return out

def _run_anastasya_constellation_check() -> dict:
    """Anastasya C1/C2/C4/C6, each isolated by constellation level.

    Everything runs on the preset Anastasya loop so the real cycle happens:
        skill Cast @0.601 (Accolades + Love, UNSEALED) -> burst @2.371 ->
        swap-out @2.851 (SEALED) -> the 8s linger keeps it shared after the unseal.

    Love's permanent elevation half is checked twice: as the stat every stellar hit
    reads, and directly on a Stellar reaction (swirl) resolved with and without it -
    the elevation must reach BOTH damage families, exactly like Odette's C6.
    """
    from abilities import anastasya_tap, anastasya_burst, anastasya_triumph
    out = {}

    def build(cons):
        party = _anastasya_party()
        party["Anastasya"]["constellation"] = cons
        t = RotationTimeline(party=party)
        t.add_trial(presets.STANDARD_TRIALS[
            "Mizuki Sac Frag Pull out 6x rotations (Anastasya)"])
        t.evaluate_timeline()
        return t

    def hits(t):
        return [e for e in t.global_events if e.get("event_type") == "HIT"]

    def closest(t, char, when):
        return min((e for e in hits(t) if e.get("character") == char),
                   key=lambda e: abs(e["global_time"] - when))

    def delta(t, ev, char, flag, stat):
        on = _buffed_stats(t, ev, char)[stat]
        stripped = dict(ev)
        stripped[flag] = "OFF"
        return round(on - _buffed_stats(t, stripped, char)[stat], 6)

    tl = {cons: build(cons) for cons in (0, 1, 2, 4, 5, 6)}
    out["totals"] = {
        cons: round(sum((e.get("average_damage", 0.0) or 0.0) for e in hits(t)), 1)
        for cons, t in tl.items()
    }

    # ---- Accolades: unsealed (inclusive cast hit) and shared/sealed --------
    out["acc"] = {}
    for cons in (0, 1, 4):
        t = tl[cons]
        cast = next(e for e in hits(t)
                    if e.get("ability_name") == "Skill Tap" and e.get("hit_name") == "Cast")
        shared = next(e for e in hits(t)
                      if e.get("anastasya_accolades_shared_state") == "ON")
        out["acc"][cons] = {
            "cast_cd_self": delta(t, cast, "Anastasya", "anastasya_accolades_unsealed_state", "CD"),
            "cast_cd_ally": delta(t, cast, "Mizuki", "anastasya_accolades_unsealed_state", "CD"),
            "cast_atk_cryo": delta(t, cast, "Odette", "anastasya_accolades_unsealed_state", "atk_percent"),
            "cast_em_anemo": delta(t, cast, "Mizuki", "anastasya_accolades_unsealed_state", "em"),
            "shared_cd_self": delta(t, shared, "Anastasya", "anastasya_accolades_shared_state", "CD"),
            "shared_cd_ally": delta(t, shared, "Mizuki", "anastasya_accolades_shared_state", "CD"),
            "shared_atk_cryo": delta(t, shared, "Odette", "anastasya_accolades_shared_state", "atk_percent"),
            "shared_em_anemo": delta(t, shared, "Mizuki", "anastasya_accolades_shared_state", "em"),
            "shared_atk_self": delta(t, shared, "Anastasya", "anastasya_accolades_shared_state", "atk_percent"),
            "shared_em_self": delta(t, shared, "Anastasya", "anastasya_accolades_shared_state", "em"),
        }

    # ---- Love (C2): 30s window + permanent elevation ----------------------
    out["love"] = {}
    for cons in (1, 2, 6):
        t = tl[cons]
        mid = closest(t, "Mizuki", 8.0)
        out["love"][cons] = {
            "flag": any(e.get("anastasya_love_state") == "ON" for e in hits(t)),
            "stellar_cd": delta(t, mid, "Mizuki", "anastasya_love_state", "Stellar CD"),
            "elevation": round(_buffed_stats(t, mid, "Mizuki")["Elevation Mult"], 6),
        }

    # ---- Love elevation (C2 / C6) reaches BOTH families of stellar damage ------
    # The same `elevation_mult` key Odette's C6 uses feeds calculate_stellar_damage
    # AND each contributor's share of calculate_stellar_reaction_damage, so a swirl
    # must scale by exactly (1 + elevation). A missing multiplication in the
    # reaction path would be invisible in the stellar columns above, hence the
    # direct probe on the real swirl of each timeline.
    from damage_calc import calculate_damage

    def reaction_elevation_ratio(t):
        """Average reaction damage with the party elevation / without it."""
        ev = next((e for e in hits(t)
                   if e.get("category") == ActionCategory.STELLAR_REACTION), None)
        if ev is None:
            return None
        stats = {}
        for name in t.party:
            st = dict(_buffed_stats(t, ev, name))
            st["level"] = 90
            st["rv_mode"] = False
            stats[name] = st
        owner = ev.get("character")
        on = calculate_damage(ev, stats.get(owner, {}), t.enemy_stats, party_dict=stats)
        flat = {name: {**st, "elevation_mult": 0.0, "Elevation Mult": 0.0}
                for name, st in stats.items()}
        off = calculate_damage(ev, flat.get(owner, {}), t.enemy_stats, party_dict=flat)
        if not off["average_damage"]:
            return None
        return round(on["average_damage"] / off["average_damage"], 6)

    out["love_reaction"] = {cons: reaction_elevation_ratio(tl[cons])
                            for cons in (1, 2, 6)}

    # ---- C6 Triumph: every ally swap-in while Love is up -------------------
    out["c6"] = {}
    for cons in (5, 6):
        t = tl[cons]
        procs = [e for e in hits(t) if e.get("ability_name") == "C6 Triumph"]
        ally_ins = [(e["global_time"], e.get("character"))
                    for e in t.global_events
                    if e.get("event_type") == "SWAP_IN" and e.get("character") != "Anastasya"]
        delay_ok, per_char = True, {}
        for e in procs:
            trig = max((s for s in ally_ins if s[0] <= e["global_time"] - 1e-9),
                       default=(None, None), key=lambda s: s[0])
            if trig[0] is None or abs(e["global_time"] - (trig[0] + 0.010)) > 1e-9:
                delay_ok = False
            per_char.setdefault(trig[1], []).append(e["global_time"])
        out["c6"][cons] = {
            "count": len(procs),
            "delay_ok": delay_ok,
            "cd_ok": all(all(b - a >= ANASTASYA_C6_TRIUMPH_CD - 1e-9
                             for a, b in zip(ts, ts[1:]))
                         for ts in per_char.values()),
            "max_per_char": max((len(ts) for ts in per_char.values()), default=0),
            "mv": procs[0].get("motion_value") if procs else None,
            "expected_mv": 2.0 * anastasya_triumph.hits[0].motion_value,
            "owner": procs[0].get("character") if procs else None,
        }

    # ---- seal / unseal / 8s linger (dedicated timeline) --------------------
    setup = FieldSequence("AnaSetup", "Anastasya", swap_out_time=3.0)
    setup.add_ability(0.5, anastasya_tap)       # Cast @0.5, burst @2.0, seal @3.0
    setup.add_ability(2.0, anastasya_burst)
    filler = FieldSequence("Filler", "Aether", swap_out_time=17.0)
    filler.add_ability(5.0, aether_n1)          # 8.0s: still sealed
    second = FieldSequence("AnaSecond", "Anastasya", swap_out_time=3.0)
    second.add_ability(0.5, anastasya_tap)      # swap-in @20.0 (unseal), Cast @20.5
    tail = FieldSequence("Tail", "Aether", swap_out_time=8.0)
    tail.add_ability(5.1, aether_n1)            # 28.1s: the 8s linger (ended 28.0) is over
    probe_party = _anastasya_party()
    probe_party["Anastasya"]["constellation"] = 1
    tp = RotationTimeline(party=probe_party)
    tp.add_trial(Trial(name="unseal", end_mode="time", end_time=35.0,
                       rotations=[Rotation(name="r",
                                           sequences=[setup, filler, second, tail],
                                           repetitions=1)]))
    tp.evaluate_timeline()
    before = closest(tp, "Aether", 8.0)
    during = closest(tp, "Anastasya", 20.5)
    after = closest(tp, "Aether", 28.1)
    out["linger"] = {
        "sealed_before_unseal": before.get("anastasya_sealed_state") == "ON",
        "shared_during_linger": (during.get("anastasya_accolades_shared_state") == "ON"
                                 and during.get("anastasya_sealed_state") == "ON"),
        "unsealed_after_linger": (after.get("anastasya_accolades_unsealed_state") == "ON"
                                  and after.get("anastasya_sealed_state") == "OFF"),
        "no_reseal_without_burst": after.get("anastasya_sealed_state") == "OFF",
    }
    return out


def _diona_party(constellation: int = 6) -> dict:
    """Diona + Mizuki: her skill opens the state, Mizuki's skill supplies the swirls."""
    return {
        "Diona": {"constellation": constellation, "level": 90, "refinement": 1,
                  "weapon": "Favonius Warbow", "artifact_set": "Noblesse Oblige",
                  "talents": "1/10/10"},
        "Mizuki": {"constellation": 2, "level": 90, "refinement": 5,
                   "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
                   "talents": "10/13/13"},
    }


def _run_sequences_trial(names, party, end_time: float):
    """Evaluate *names* (STANDARD_FIELD_SEQUENCES keys) back to back in one trial."""
    timeline = RotationTimeline(party=party)
    timeline.add_trial(Trial(
        name="seqs", end_mode="time", end_time=end_time,
        rotations=[Rotation(
            name="r",
            sequences=[presets.STANDARD_FIELD_SEQUENCES[n] for n in names],
            repetitions=1)]))
    timeline.evaluate_timeline()
    return timeline


def _hit_time(event) -> float:
    return round(event["global_time"], 3)


def _run_diona_check() -> dict:
    """Diona kit: Choice Treasures state + Icy Paw volleys, and the C6 burst buff.

    Choice Treasures: her tap OR hold skill hit opens a 20s state (refreshed). While it
    is up, a Stellar Swirl triggered by ANY character fires a 3-hit Icy Paw volley that
    starts 0.270s after the trigger (3.5s CD, measured from the trigger).
    C6: her burst cast hit gives the ACTIVE character +200 EM and +0.40 stellar_bonus
    for the whole burst field (11.75s), INCLUDING the cast hit itself.
    """
    import abilities as ab

    out = {}

    # ---- 1. The state: opened by either skill, 20s, refreshed by the next cast ----
    out["window"] = DIONA_CHOICE_TREASURES_WINDOW
    out["cd"] = DIONA_CHOICE_TREASURES_CD
    tap_tl = _run_sequences_trial(["Diona E"], _diona_party(), 3.0)
    hold_tl = _run_sequences_trial(["Diona HE"], _diona_party(), 3.0)
    out["ct_on_after_tap"] = any(e.get("diona_ct_state") == "ON" for e in tap_tl.global_events)
    out["ct_on_after_hold"] = any(e.get("diona_ct_state") == "ON" for e in hold_tl.global_events)

    # Refresh + expiry: her tap at 0.66 opens the window until 20.66, her hold at 2.07
    # refreshes it until 22.07. Anastasya's 10 skill beats (3.42 .. 23.22) are the probe.
    #
    # Tap and hold share ONE cooldown (Ability.cooldown_family), so the hold 1.41s
    # after the tap is only legal with a Sacrificial Bow: the tap's own hit procs and
    # ends the skill CD (the passive is modelled as guaranteed). That is also how a
    # real rotation refreshes this state twice inside 6s.
    refresh_party = dict(_diona_party())
    refresh_party["Diona"] = dict(refresh_party["Diona"], weapon="Sacrificial Bow",
                                  refinement=5)
    refresh_party["Anastasya"] = {"constellation": 0, "level": 90, "refinement": 1,
                                  "weapon": "Favonius Warbow", "artifact_set": "2p/2p ATK",
                                  "talents": "1/13/13"}
    refresh_tl = _run_sequences_trial(["Diona E", "Diona HE", "Anastasya E"],
                                      refresh_party, 26.0)
    probe_hits = [e for e in refresh_tl.global_events
                  if e.get("event_type") == "HIT" and e.get("character") == "Anastasya"]
    between = [e for e in probe_hits if 20.66 < e["global_time"] <= 22.07]
    after = [e for e in probe_hits if e["global_time"] > 22.07 + 1e-9]
    out["ct_refresh_hits"] = [_hit_time(e) for e in between]
    out["ct_refresh_on"] = bool(between) and all(
        e.get("diona_ct_state") == "ON" for e in between)
    out["ct_late_hits"] = [_hit_time(e) for e in after]
    out["ct_expires"] = bool(after) and all(
        e.get("diona_ct_state") == "OFF" for e in after)

    # ---- 2. No state -> no paws, however many swirls happen ----
    # (Anastasya supplies the Cryo, Mizuki the Anemo: plenty of Stellar Swirls, but
    # Diona never presses her skill, so the Choice Treasures state never opens.)
    idle_party = dict(_diona_party())
    idle_party["Anastasya"] = {"constellation": 0, "level": 90, "refinement": 1,
                               "weapon": "Favonius Warbow", "artifact_set": "2p/2p ATK",
                               "talents": "1/13/13"}
    idle_tl = _run_sequences_trial(["Anastasya E", "Mizuki E (Pullout)"], idle_party, 16.0)
    paws_name = ab.diona_choice_treasures.name
    out["paws_without_state"] = len(
        [e for e in idle_tl.global_events if e.get("ability_name") == paws_name])
    out["swirls_without_state"] = len(
        [e for e in idle_tl.global_events if e.get("hit_name") == "Stellar_Swirl_Hit"])

    # ---- 3. Volleys inside a real rotation (hold + burst, then Mizuki's pull-out) ----
    timeline = _run_sequences_trial(["Diona HEQ", "Mizuki E (Pullout)"], _diona_party(), 16.0)
    events = timeline.global_events
    paw_hits = [e for e in events if e.get("ability_name") == paws_name]
    swirl_times = [e["global_time"] for e in events if e.get("hit_name") == "Stellar_Swirl_Hit"]
    out["paw_count"] = len(paw_hits)
    out["paw_owner_ok"] = bool(paw_hits) and all(
        e.get("character") == "Diona" for e in paw_hits)
    out["paw_shape_ok"] = bool(paw_hits) and all(
        e.get("category") == ActionCategory.STANDARD_DMG
        and e.get("attack_type") == AttackType.SKILL for e in paw_hits)
    out["paw_aura_ok"] = bool(paw_hits) and all(
        (e.get("elem_app") == "1U") == (i % 3 == 0) for i, e in enumerate(paw_hits))

    volleys = [paw_hits[i:i + 3] for i in range(0, len(paw_hits), 3)]
    volley_errors, volley_triggers = [], []
    first_delay = ab.diona_choice_treasures.hits[0].relative_delay
    expected_offsets = [round(h.relative_delay - first_delay, 6)
                        for h in ab.diona_choice_treasures.hits]
    for volley in volleys:
        if len(volley) != 3:
            volley_errors.append(f"{_hit_time(volley[0])}: partial volley ({len(volley)} paws)")
            continue
        first = volley[0]["global_time"]
        earlier = [s for s in swirl_times if s <= first + 1e-9]
        if not earlier:
            volley_errors.append(f"{_hit_time(volley[0])}: no swirl trigger")
            continue
        trigger = earlier[-1]
        volley_triggers.append(trigger)
        if abs((first - trigger) - first_delay) > 1e-6:
            volley_errors.append(
                f"{_hit_time(volley[0])}: first paw {first - trigger:.3f}s after the trigger")
        offsets = [round(v["global_time"] - first, 6) for v in volley]
        if offsets != expected_offsets:
            volley_errors.append(
                f"{_hit_time(volley[0])}: offsets {offsets} != {expected_offsets}")
    out["volley_count"] = len(volleys)
    out["volley_errors"] = volley_errors
    out["volley_trigger_gaps"] = [round(b - a, 3)
                                  for a, b in zip(volley_triggers, volley_triggers[1:])]
    out["volley_cd_ok"] = all(
        gap >= DIONA_CHOICE_TREASURES_CD - 1e-6 for gap in out["volley_trigger_gaps"])

    # ---- 4. C6: value, target scope, cast-hit inclusion, window, constellation gate ----
    out["c6_window"] = DIONA_C6_WINDOW
    cast = [e for e in events if e.get("character") == "Diona"
            and e.get("ability_name") == "Diona Burst" and e.get("hit_name") == "Burst Cast"]
    out["c6_cast_hits"] = len(cast)
    out["c6_includes_cast_hit"] = bool(cast) and all(
        e.get("diona_c6_state") == "ON" for e in cast)
    if cast:
        cast_time = cast[0]["global_time"]
        burst_hits = [e for e in events if e.get("character") == "Diona"
                      and e.get("ability_name") == "Diona Burst"]
        last_tick = max(burst_hits, key=lambda e: e["global_time"])
        out["c6_last_tick_on"] = last_tick.get("diona_c6_state") == "ON"
        out["c6_last_tick_offset"] = round(last_tick["global_time"] - cast_time, 6)
        out["c6_on_past_window"] = sum(
            1 for e in events if e.get("diona_c6_state") == "ON"
            and e["global_time"] > cast_time + DIONA_C6_WINDOW + 1e-9)
    else:
        out["c6_last_tick_on"] = False
        out["c6_last_tick_offset"] = None
        out["c6_on_past_window"] = -1

    # Values isolated from every EM share: Diona + Faruzan, ACTIVE = Faruzan, so
    # Diona's own (off-field) stats must NOT move.
    probe_party = {
        "Diona": _diona_party()["Diona"],
        "Faruzan": {"constellation": 6, "level": 90, "refinement": 1,
                    "weapon": "Favonius Warbow", "artifact_set": "Instructor",
                    "talents": "1/13/13"},
    }
    probe_tl = RotationTimeline(party=probe_party)
    probe_ev = {"event_type": "HIT", "character": "Faruzan",
                "category": ActionCategory.STANDARD_DMG, "element": "Anemo",
                "attack_type": AttackType.SKILL, "active_character": "Faruzan",
                "diona_c6_state": "ON"}
    out["c6_em_active"] = _flag_delta(probe_tl, probe_ev, "Faruzan", "diona_c6_state", "EM")
    out["c6_stellar_active"] = _flag_delta(probe_tl, probe_ev, "Faruzan", "diona_c6_state",
                                           "Stellar Bonus")
    out["c6_em_offfield_owner"] = _flag_delta(probe_tl, probe_ev, "Diona", "diona_c6_state", "EM")

    # C5 must never receive it (the UI only offers C6, the engine gates it anyway).
    c5_events = _run_sequences_trial(["Diona HEQ"], _diona_party(5), 6.0).global_events
    out["c5_never_on"] = not any(e.get("diona_c6_state") == "ON" for e in c5_events)
    return out


def _run_triggered_ability_check(ana=None) -> dict:
    """Every triggered hit reads its delay from abilities.py - never from the engine.

    Audit table (the number is the FIRST hit's relative_delay, i.e. the trigger delay;
    every hit of a triggered ability lands at trigger_time + its own relative_delay):
        Mizuki VBTD nuke ....... mizuki_nuke_hit                (0.500)
        Mizuki C1 mini nuke .... mizuki_c1_mini_nuke_hit        (0.000)
        Faruzan collapse ....... faruzan_pressurized_collapse   (0.720)
        Diona Icy Paws ......... diona_choice_treasures         (0.270/0.360/0.360)
        Anastasya extra stellar  anastasya_extra_stellar        (0.010)
        Anastasya Triumph ...... anastasya_triumph              (0.010, trigger = her swap-in)
        Anastasya C6 Triumph ... anastasya_c6_triumph           (0.010, trigger = an ally's swap-in)
        Odette C1 extra stellar  odette_c1_stellar_hit          (0.010)
        Odette C4 extra stellar  odette_c4_stellar_hit          (0.010)
    """
    import abilities as ab

    out = {}
    templates = {
        "Mizuki VBTD nuke": (ab.mizuki_nuke_hit, 0.500),
        "Mizuki C1 mini nuke": (ab.mizuki_c1_mini_nuke_hit, 0.000),
        "Faruzan collapse": (ab.faruzan_pressurized_collapse.hits[0], 0.720),
        "Diona Icy Paws tick 1": (ab.diona_choice_treasures.hits[0], 0.270),
        "Diona Icy Paws tick 2": (ab.diona_choice_treasures.hits[1], 0.360),
        "Diona Icy Paws tick 3": (ab.diona_choice_treasures.hits[2], 0.360),
        "Anastasya extra stellar": (ab.anastasya_extra_stellar.hits[0], 0.010),
        "Anastasya Triumph": (ab.anastasya_triumph.hits[0], 0.010),
        "Anastasya C6 Triumph": (ab.anastasya_c6_triumph.hits[0], 0.010),
        "Odette C1 extra stellar": (ab.odette_c1_stellar_hit, 0.010),
        "Odette C4 extra stellar": (ab.odette_c4_stellar_hit, 0.010),
    }
    out["delays"] = {label: hit.relative_delay for label, (hit, _exp) in templates.items()}
    out["expected"] = {label: exp for label, (_hit, exp) in templates.items()}
    out["delay_mismatch"] = sorted(
        label for label, (hit, exp) in templates.items()
        if abs(hit.relative_delay - exp) > 1e-12)

    # The convention itself: the shared helper schedules at trigger + relative_delay,
    # and a 0.0 delay is honoured instead of being treated as "missing".
    probe_tl = RotationTimeline(party={})
    trigger = {"global_time": 10.0, "character": "Someone", "event_type": "HIT",
               "hit_name": "Trigger", "active_character": "Someone"}
    convention_errors = []
    for label, (hit, _exp) in templates.items():
        built = probe_tl._triggered_hit_event(hit, trigger, 10.0, label)
        if abs(built["global_time"] - (10.0 + hit.relative_delay)) > 1e-12:
            convention_errors.append(
                f"{label}: {built['global_time']} != 10 + {hit.relative_delay}")
        if abs(built["hit_offset"] - hit.relative_delay) > 1e-12:
            convention_errors.append(f"{label}: hit_offset is {built['hit_offset']}")
    out["convention_errors"] = convention_errors
    out["engine_windows"] = {
        "Faruzan collapse CD": FARUZAN_COLLAPSE_CD,
        "Diona paw CD": DIONA_CHOICE_TREASURES_CD,
        "Diona state": DIONA_CHOICE_TREASURES_WINDOW,
        "Diona C6": DIONA_C6_WINDOW,
    }

    # ---- Engine level: Faruzan collapses land 0.720s after a NON-collapse hit, and
    #      the 3.0s internal CD is measured from the TRIGGER (not from the collapse).
    timeline = RotationTimeline(party=presets.DEFAULT_PARTY)
    timeline.add_trial(presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations"])
    timeline.evaluate_timeline()
    events = timeline.global_events
    collapse_name = ab.faruzan_pressurized_collapse.name
    collapses = [e for e in events if e.get("ability_name") == collapse_name]
    other_hit_times = {round(e["global_time"], 6) for e in events
                       if e.get("event_type") == "HIT"
                       and e.get("ability_name") != collapse_name}
    delay = ab.faruzan_pressurized_collapse.hits[0].relative_delay
    out["collapse_count"] = len(collapses)
    out["collapse_delay_ok"] = bool(collapses) and all(
        round(e["global_time"] - delay, 6) in other_hit_times for e in collapses)
    out["collapse_gaps"] = [round(b["global_time"] - a["global_time"], 3)
                            for a, b in zip(collapses, collapses[1:])]
    out["collapse_cd_ok"] = all(
        gap >= FARUZAN_COLLAPSE_CD - 1e-6 for gap in out["collapse_gaps"])

    # ---- Engine level: Anastasya's extra stellar beat keeps its 0.0 delay (it lands on
    #      the beat itself). Reuses the Anastasya run when run() already has it.
    if ana is None:
        ana = _run_anastasya_check()
    out["extra_count"] = ana["extra_count"]
    out["extra_delay_ok"] = ana["extra_delay_ok"]
    return out


def _run_editor_catalogue_check() -> dict:
    """Editor catalogues + preset trial team gating (what the UI is allowed to offer).

    Every FieldSequence / Ability must be reachable through the registries (sequences
    from presets.py, abilities from abilities.py), ownership must resolve, and a preset
    trial must advertise exactly the team its rotation actually plays.
    """
    import abilities

    out = {}
    seq_names = {seq.name for seq in presets.FIELD_SEQUENCE_REGISTRY.values()}
    ab_names = {(char, name) for char, m in abilities.ABILITY_REGISTRY.items() for name in m}
    out["sequence_count"] = len(seq_names)
    out["ability_count"] = len(ab_names)

    # Faruzan E: her skill CAST only (the collapse is a triggered ability now).
    fe = presets.FIELD_SEQUENCE_REGISTRY.get("FaruzanESwap")
    fq = presets.FIELD_SEQUENCE_REGISTRY.get("FaruzanQSwap")
    out["faruzan_e_exists"] = fe is not None
    if fe is not None and fq is not None:
        out["faruzan_e_same_swap"] = abs(fe.swap_out_time - fq.swap_out_time) <= 1e-9
        out["faruzan_e_same_insert"] = abs(fe.calls[0].start_time - fq.calls[0].start_time) <= 1e-9
        out["faruzan_e_is_skill_cast"] = (len(fe.calls) == 1
                                          and fe.calls[0].ability.name == "Skill Cast")
        out["faruzan_e_no_burst"] = all(c.ability.name != "Elemental Burst" for c in fe.calls)
    else:
        out["faruzan_e_same_swap"] = out["faruzan_e_same_insert"] = False
        out["faruzan_e_is_skill_cast"] = out["faruzan_e_no_burst"] = False

    # Party-gated filtering helper used by the UI.
    only_mizuki = presets.field_sequences_for(["Mizuki"])
    out["filter_only_party"] = bool(only_mizuki) and all(
        seq.character == "Mizuki" for seq in only_mizuki.values())
    out["filter_hides_outside"] = "AnastasyaEQ" not in only_mizuki
    out["abilities_for_anastasya"] = sorted(abilities.abilities_for("Anastasya").keys())
    # A character that is not registered at all must yield NOTHING.
    out["abilities_for_absent"] = abilities.abilities_for("Nobody")
    # Engine-injected procs stay registered but are never offered by the editor.
    out["internal_hidden"] = ({"Triumph", "C6 Triumph", "Palestar Crown Extra Stellar"}
                              <= set(abilities.ABILITY_REGISTRY.get("Anastasya", {}))
                              and not ({"Triumph", "C6 Triumph", "Palestar Crown Extra Stellar"}
                                       & set(abilities.abilities_for("Anastasya"))))
    # Triggered abilities: registered, never castable, never inside a field sequence.
    out["triggered_registered"] = {
        "Diona Choice Treasures": "Diona Choice Treasures" in abilities.ABILITY_REGISTRY.get("Diona", {}),
        "Pressurized Collapse": "Pressurized Collapse" in abilities.ABILITY_REGISTRY.get("Faruzan", {}),
    }
    out["triggered_hidden"] = {
        "Diona": "Diona Choice Treasures" not in abilities.abilities_for("Diona"),
        "Faruzan": "Pressurized Collapse" not in abilities.abilities_for("Faruzan"),
    }
    out["triggered_in_sequences"] = sorted({
        f"{seq.character} / {seq.name}: {call.ability.name}"
        for seq in presets.FIELD_SEQUENCE_REGISTRY.values()
        for call in seq.calls
        if call.ability.name in abilities.ENGINE_INTERNAL_ABILITIES
    })

    # Preset trials: required team == the characters their rotations actually use.
    mismatched = []
    for key, trial in presets.STANDARD_TRIALS.items():
        if not trial.required_party:
            mismatched.append(f"{key}: missing required_party")
            continue
        used = {seq.character for rot in trial.rotations for seq in rot.sequences}
        if used != set(trial.required_party):
            mismatched.append(f"{key}: rotation plays {sorted(used)}, "
                              f"trial declares {sorted(trial.required_party)}")
    out["trial_team_mismatches"] = mismatched

    aether_trial = presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations"]
    ana_trial = presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations (Anastasya)"]
    out["same_display_name"] = aether_trial.name == ana_trial.name
    out["aether_team_only"] = (
        aether_trial.matches_party(["Mizuki", "Aether", "Odette", "Faruzan"])
        and not aether_trial.matches_party(["Mizuki", "Anastasya", "Odette", "Faruzan"]))
    out["ana_team_only"] = (
        ana_trial.matches_party(["Faruzan", "Odette", "Anastasya", "Mizuki"])
        and not ana_trial.matches_party(presets.MIZUKI_SACFRAG_TEAM))
    out["no_3_char_match"] = not ana_trial.matches_party(["Mizuki", "Anastasya", "Odette"])
    out["timed_trial_not_offered"] = all(
        t.end_mode != "time" for t in presets.STANDARD_TRIALS.values())

    # Sucrose rounds. N1 has to be a real Ability: it was once written with a stray
    # trailing comma, which turned it into a 1-tuple (unregistered, and "Sucrose QN1"
    # crashed the field-sequence builder). The two preset trials must also build and
    # evaluate without a cooldown error.
    #
    # Her build is the app's default (the first entry of CHARACTER_WEAPONS["Sucrose"]):
    # a standard loop casts her skill THREE times in 33.5s, while two charges plus one
    # 14.25s recharge only cover 2.35 casts. The Sacrificial Fragments proc (R5, 16s
    # ICD on her own on-field skill damage) is what makes the rotation legal; with a
    # non-Sacrificial weapon the engine reports the third cast as a cooldown clash.
    out["sucrose_n1_registered"] = "N1" in abilities.abilities_for("Sucrose")
    sucrose = {"constellation": 6, "level": 90, "refinement": 5,
               "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
               "talents": "1/10/10"}
    anastasya = {"constellation": 6, "level": 90, "refinement": 1,
                 "weapon": "Silverdawn", "artifact_set": "2p/2p ATK",
                 "talents": "1/13/13"}

    def run_sucrose_trial(key, extra, exact=False):
        """{rotations, duration, hits, total} or {error} for a preset trial.

        exact=True builds the party from *extra* alone (the combination trials are
        gated on exactly four characters); otherwise DEFAULT_PARTY is the base.
        """
        party = {} if exact else copy.deepcopy(presets.DEFAULT_PARTY)
        party.update({name: dict(data) for name, data in extra.items()})
        timeline = RotationTimeline(party=party)
        trial = presets.STANDARD_TRIALS[key]
        try:
            duration = timeline.add_trial(trial)
            timeline.evaluate_timeline()
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return {"error": repr(exc), "rotations": len(trial.rotations)}
        hits = [e for e in timeline.global_events if e.get("event_type") == "HIT"]
        return {"error": None,
                "rotations": len(trial.rotations),
                "duration": round(duration, 3),
                "hits": len(hits),
                "total": round(sum(e.get("average_damage") or 0.0 for e in hits), 1)}

    out["sucrose_aether_trial"] = run_sucrose_trial(
        "Sucrose Mizuki, Alternating 3 and 4 Nukes", {"Sucrose": dict(sucrose)})
    out["sucrose_anastasya_trial"] = run_sucrose_trial(
        "Sucrose Mizuki, Alternating 3 and 4 Nukes (Anastasya)",
        {"Sucrose": dict(sucrose), "Anastasya": dict(anastasya)})
    out["sucrose_standard_steps"] = [seq.name for seq in
                                     presets.STANDARD_ROTATIONS["sucrose_standard"].sequences]
    aether_rounds = presets.STANDARD_TRIALS["Sucrose Mizuki, Alternating 3 and 4 Nukes"]
    ana_rounds = presets.STANDARD_TRIALS["Sucrose Mizuki, Alternating 3 and 4 Nukes (Anastasya)"]
    out["sucrose_trials_gated"] = (
        aether_rounds.matches_party(presets.MIZUKI_SUCROSE_TEAM)
        and not aether_rounds.matches_party(presets.MIZUKI_SUCROSE_ANASTASYA_TEAM)
        and ana_rounds.matches_party(presets.MIZUKI_SUCROSE_ANASTASYA_TEAM)
        and not ana_rounds.matches_party(presets.MIZUKI_SUCROSE_TEAM))

    # --- The other combination teams (always Mizuki + two of the Cryo trio + a
    # 4th slot of Sucrose / Faruzan). Two of those parties had no trial at all.
    mizuki_entry = presets.DEFAULT_PARTY["Mizuki"]
    aether_entry = presets.DEFAULT_PARTY["Aether"]
    odette_entry = presets.DEFAULT_PARTY["Odette"]
    faruzan_entry = presets.DEFAULT_PARTY["Faruzan"]
    out["triple_cryo_trial"] = run_sucrose_trial(
        "Triple Cryo Rotation",
        {"Mizuki": mizuki_entry, "Aether": aether_entry,
         "Odette": odette_entry, "Anastasya": anastasya}, exact=True)
    out["sucrose_aether_anastasya_trial"] = run_sucrose_trial(
        "Sucrose Mizuki, Alternating 3 and 4 Nukes (Aether + Anastasya)",
        {"Mizuki": mizuki_entry, "Aether": aether_entry,
         "Anastasya": anastasya, "Sucrose": sucrose}, exact=True)
    out["sacfrag_aether_anastasya_trial"] = run_sucrose_trial(
        "Mizuki Sac Frag Pull out 6x rotations (Aether + Anastasya)",
        {"Mizuki": mizuki_entry, "Aether": aether_entry,
         "Anastasya": anastasya, "Faruzan": faruzan_entry}, exact=True)
    out["triple_cryo_steps"] = [seq.name for seq in
                                presets.STANDARD_ROTATIONS["triple_cryo_standard"].sequences]
    out["combo_trials_gated"] = (
        presets.STANDARD_TRIALS["Triple Cryo Rotation"]
        .matches_party(presets.MIZUKI_TRIPLE_CRYO_TEAM)
        and not presets.STANDARD_TRIALS["Triple Cryo Rotation"]
        .matches_party(presets.MIZUKI_SUCROSE_TEAM)
        and presets.STANDARD_TRIALS["Sucrose Mizuki, Alternating 3 and 4 Nukes (Aether + Anastasya)"]
        .matches_party(presets.MIZUKI_SUCROSE_AETHER_ANASTASYA_TEAM)
        and not presets.STANDARD_TRIALS["Sucrose Mizuki, Alternating 3 and 4 Nukes (Aether + Anastasya)"]
        .matches_party(presets.MIZUKI_SUCROSE_TEAM)
        and presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations (Aether + Anastasya)"]
        .matches_party(presets.MIZUKI_SACFRAG_AETHER_ANASTASYA_TEAM)
        and not presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations (Aether + Anastasya)"]
        .matches_party(presets.MIZUKI_SACFRAG_TEAM))

    # Every Mizuki + (two of the Cryo trio) + (Sucrose | Faruzan) party must be
    # playable without building a custom trial.
    expected_teams = [
        ["Mizuki", "Aether", "Odette", "Sucrose"],
        ["Mizuki", "Anastasya", "Odette", "Sucrose"],
        ["Mizuki", "Aether", "Anastasya", "Sucrose"],
        ["Mizuki", "Aether", "Odette", "Faruzan"],
        ["Mizuki", "Anastasya", "Odette", "Faruzan"],
        ["Mizuki", "Aether", "Anastasya", "Faruzan"],
    ]
    out["missing_combination_trials"] = [
        team for team in expected_teams
        if not any(t.matches_party(team) for t in presets.STANDARD_TRIALS.values())]
    return out


def _run_editor_port_check() -> dict:
    """The ported editor must agree with the runner, trial for trial.

    The editor talks to the same engine through its own adapter (ui/editor), so a
    silent mismatch here would mean the strip and the history disagree. Every preset
    is simulated both ways and compared, then the payload builders are fed one of
    those results to prove they describe exactly the blocks and hits they were given.
    The strip's one off-field cue is checked as well: a tick may only be dimmed when
    the hit's owner was off field, and dimming may not be flattened away. Stellar
    reaction rows (swirls, vortex explosions) are results of the rotation, not part
    of building it, so no strip may draw one as a tick - while the totals, the
    rotation log and the results table keep them. The trial strip's buff lanes are
    held to the registry's party gate: a lane exists only for equipped gear that
    actually triggered, and the rotation / field-sequence strips never draw one.
    """
    import copy

    import buff_registry
    import presets
    from timeline import RotationTimeline
    from ui.editor import catalog, engine, payloads, validate

    problems = []
    party = copy.deepcopy(presets.DEFAULT_PARTY)
    # The presets are authored for the app's default builds. Sucrose matters for the
    # cooldown pre-flight: her rounds cast the skill three times per 33.5s loop, which
    # only the Sacrificial Fragments proc sustains (see the catalogue check above).
    party["Sucrose"] = {"constellation": 6, "level": 90, "refinement": 5,
                        "weapon": "Sacrificial Fragments", "artifact_set": "2p/2p EM",
                        "talents": "1/10/10"}
    spec = catalog.preset_spec(list(party.keys()))
    characters = spec["catalog"]["characters"]
    abilities = spec["catalog"]["abilities"]

    for sequence_key, sequence in spec["field_seqs"].items():
        if characters.get(sequence["character"]) is None:
            problems.append(f"{sequence_key}: unknown character")
        for placement in sequence["placements"]:
            if placement["ability"] not in abilities:
                problems.append(f"{sequence_key}: unknown ability {placement['ability']}")
    for rotation_key, rotation in spec["rotations"].items():
        for block in rotation["blocks"]:
            if block not in spec["field_seqs"]:
                problems.append(f"{rotation_key}: unknown block {block}")
    for trial_key, trial in spec["trials"].items():
        for slot in trial["slots"]:
            if slot["rotation"] not in spec["rotations"]:
                problems.append(f"{trial_key}: unknown rotation {slot['rotation']}")
        # The app passes its gear-aware party (weapons included), so the pre-flight
        # honours the Sacrificial weapons' skill-CD reset; a plain id list would report
        # false cooldown clashes for the Sac Frag rotations.
        for issue in validate.trial_issues(spec, trial_key, party):
            if issue["severity"] == "error":
                problems.append(f"{trial_key}: {issue['message']}")

    ability_map = engine._ability_map()
    compared = 0
    hits_by_trial = {}
    for trial_key, trial in spec["trials"].items():
        result = engine.simulate(spec, trial_key, party, {})
        if result["warnings"]:
            problems.append(f"{trial_key}: {result['warnings'][0]['message']}")
            continue
        direct = RotationTimeline(party=copy.deepcopy(party))
        duration = direct.add_trial(engine._trial(trial, spec, ability_map))
        direct.evaluate_timeline()
        expected = direct.get_analytics_summary(duration)["total_damage"]
        totals = result["totals"]
        if abs(totals["damage"] - expected) > 1e-6:
            problems.append(f"{trial_key}: adapter {totals['damage']:.3f} != engine {expected:.3f}")
        if abs(sum(result["by_block"].values()) - totals["damage"]) > 1e-3:
            problems.append(f"{trial_key}: block damage does not add up to the total")
        compared += 1
        hits_by_trial[trial_key] = totals["hits"]

    sample = "triple_cryo_rotation"
    result = engine.simulate(spec, sample, party, {})
    payload = payloads.trial_payload(spec, sample, result, party=party, px_per_sec=14.0)
    # Ability bands only: a buff lane draws slim seg pills, never a band.
    bands = [item for item in payload["items"]
             if item["kind"] == "band" and item.get("refKind") == "block"]
    buff_bars = [item for item in payload["items"]
                 if item["kind"] == "seg" and item.get("refKind") == "buff"]
    buff_rows = [row for row in payload["rows"] if row["kind"] == "buff"]
    ticks = [item for item in payload["items"] if item["kind"] == "hit"]
    # The strips draw the authored hits only: a Stellar Swirl / Vortex explosion is
    # what the rotation produces, not part of building it, so it is not a tick.
    reaction_hits = [hit for hit in result["hits"] if hit["reaction"]]
    visible_hits = [hit for hit in result["hits"] if not hit["reaction"]]
    if len(bands) != len(result["blocks"]):
        problems.append(f"{sample}: {len(bands)} bands for {len(result['blocks'])} blocks")
    if len(ticks) != len(visible_hits):
        problems.append(f"{sample}: {len(ticks)} ticks for {len(visible_hits)} authored hits")
    # The sample trial has to trigger reactions, otherwise the filter is untested.
    if not reaction_hits:
        problems.append(f"{sample}: no Stellar reaction to keep out of the strip")
    reaction_ids = {hit["ability"] for hit in reaction_hits}
    if any(tick["id"] in reaction_ids for tick in ticks):
        problems.append(f"{sample}: a Stellar reaction is still drawn as a tick")
    if payload["tMax"] < max(block["end"] for block in result["blocks"]) - 1e-6:
        problems.append(f"{sample}: the strip axis ends before the last block")
    # Trial bands are whole field sequences: faded, with their hits on top - the
    # same look as the field-sequence strip.
    if not bands or not all(item.get("soft") for item in bands):
        problems.append(f"{sample}: the trial bands are not soft behind their hits")
    # The one off-field cue the editor keeps: a tick is dimmed when its owner was
    # not the active character. It is a paint flag only, so it must mirror the
    # engine's on_field exactly and must not be flattened back to False.
    dimmed_ticks = [tick for tick in ticks if tick["off"]]
    off_field_hits = [hit for hit in visible_hits if not hit["on_field"]]
    if len(dimmed_ticks) != len(off_field_hits):
        problems.append(f"{sample}: {len(dimmed_ticks)} dimmed ticks for "
                        f"{len(off_field_hits)} off-field hits")
    elif not dimmed_ticks:
        problems.append(f"{sample}: no hit is dimmed, the off-field cue is flat")

    # Buff lanes (trial strip only): the equipment / aura windows worth watching.
    # They use the SAME party gate as the audit table (buff_registry.strip_buffs),
    # they exist only when the trial actually saw the window, and they stay inside
    # the strip's time axis.
    available = {entry["key"] for entry in buff_registry.strip_buffs(party)}
    lanes = {row["id"][2:] for row in buff_rows}
    if not lanes:
        problems.append(f"{sample}: no buff lane is drawn, the lanes are untested")
    if not lanes <= available:
        problems.append(f"{sample}: buff lanes for unequipped effects: "
                        f"{sorted(lanes - available)}")
    for key in lanes:
        mine = [item for item in buff_bars if item["id"] == key]
        if not mine:
            problems.append(f"{sample}: the {key} lane has no window")
        elif any(item["start"] < -1e-9 or item["end"] > payload["tMax"] + 1e-6
                 for item in mine):
            problems.append(f"{sample}: a {key} window leaves the strip")
        elif any(item["end"] < item["start"] - 1e-9 for item in mine):
            problems.append(f"{sample}: a {key} window ends before it starts")
    # The default party wears Instructor and has 2+ Cryo, so those two may show up;
    # the gear it does NOT wear must never appear - that is the gate, not a list.
    unseen_gear = {"widsith_state", "vv_state", "gilded_state", "hotf_state"}
    if lanes & unseen_gear:
        problems.append(f"{sample}: lanes for gear this party does not wear: "
                        f"{sorted(lanes & unseen_gear)}")
    # ... and equipping exactly that gear has to add its lanes.
    geared = copy.deepcopy(party)
    geared["Mizuki"]["artifact_set"] = "Viridescent Venerer"
    geared["Faruzan"]["artifact_set"] = "Gilded Dreams"
    geared["Odette"]["weapon"] = "The Widsith (Average)"
    geared["Aether"]["artifact_set"] = "Heart Of The Furnace"
    geared_result = engine.simulate(spec, sample, geared, {})
    geared_payload = payloads.trial_payload(spec, sample, geared_result,
                                            party=geared, px_per_sec=14.0)
    geared_lanes = {row["id"][2:] for row in geared_payload["rows"]
                    if row["kind"] == "buff"}
    added = geared_lanes - lanes
    if not added:
        problems.append(f"{sample}: equipping Widsith/VV/Gilded/HotF added no buff lane")
    elif not added <= unseen_gear:
        problems.append(f"{sample}: equipping gear produced unrelated lanes: "
                        f"{sorted(added - unseen_gear)}")
    if not geared_lanes <= {entry["key"] for entry in buff_registry.strip_buffs(geared)}:
        problems.append(f"{sample}: a geared lane is not in the geared party's registry")

    rotation_key = "standard_mizuki_loop"
    preview = payloads.rotation_preview(spec, rotation_key, party, {})
    loop = payloads.rotation_payload(spec, rotation_key, preview)
    # Buff lanes are a trial-strip read-out: the rotation and field-sequence strips
    # stay exactly as lean as they were.
    if any(row["kind"] == "buff" for row in loop["rows"]):
        problems.append(f"{rotation_key}: the rotation strip draws buff lanes")
    markers = [item for item in loop["items"] if item["kind"] == "marker"]
    if len(markers) != 2:
        problems.append(f"{rotation_key}: expected a loop start and a loop end marker")
    if abs(loop["tMax"] - (payloads.rotation_seconds(spec, rotation_key))) < 1e-6:
        problems.append(f"{rotation_key}: the strip hides the loop tail")
    loop_ticks = [item for item in loop["items"] if item["kind"] == "hit"]
    first_loop = payloads.rotation_seconds(spec, rotation_key)
    drawn = {block["id"] for block in preview["blocks"] if block["start"] < first_loop - 1e-9}
    # Same rule on the rotation strip: the loop's authored hits are the ticks, and
    # the reactions it triggers are not drawn.
    loop_all = [hit for hit in preview["hits"] if hit["block"] in drawn]
    loop_hits = [hit for hit in loop_all if not hit["reaction"]]
    if len(loop_ticks) != len(loop_hits):
        problems.append(f"{rotation_key}: {len(loop_ticks)} ticks for "
                        f"{len(loop_hits)} authored hits in one loop")
    loop_reaction_ids = {hit["ability"] for hit in loop_all if hit["reaction"]}
    if any(tick["id"] in loop_reaction_ids for tick in loop_ticks):
        problems.append(f"{rotation_key}: a Stellar reaction is still drawn as a tick")
    dimmed_loop = [tick for tick in loop_ticks if tick["off"]]
    off_field_loop = [hit for hit in loop_hits if not hit["on_field"]]
    if len(dimmed_loop) != len(off_field_loop):
        problems.append(f"{rotation_key}: {len(dimmed_loop)} dimmed ticks for "
                        f"{len(off_field_loop)} off-field hits")
    elif not dimmed_loop:
        problems.append(f"{rotation_key}: no hit is dimmed, the off-field cue is flat")

    # A rotation bar is a whole field sequence, so it is faded and sits behind its
    # hits: the ticks of a five-hit ability must not be flattened into one bar.
    loop_bars = [item for item in loop["items"] if item["kind"] == "band"]
    if not loop_bars or not all(item.get("soft") for item in loop_bars):
        problems.append(f"{rotation_key}: the rotation bars are not soft behind their hits")

    # A loop shorter than one of its own cooldowns used to be unplayable here: the
    # probe played the loop twice, so the second pass tripped the engine's cooldown
    # check and the preview came back empty. One play with a tail window is clean.
    short_loops = []
    for rotation_id, rotation in spec["rotations"].items():
        loop_time = payloads.rotation_seconds(spec, rotation_id)
        longest = 0.0
        for block in rotation["blocks"]:
            sequence = spec["field_seqs"].get(block)
            if sequence is None:
                continue
            for placement in sequence["placements"]:
                ability = abilities.get(placement["ability"]) or {}
                longest = max(longest, float(ability.get("cooldown") or 0.0))
        if loop_time and longest > loop_time:
            short_loops.append(rotation_id)
    if not short_loops:
        problems.append("no rotation is shorter than its cooldowns, the probe is untested")
    for rotation_id in short_loops[:3]:
        fresh = payloads.rotation_preview(spec, rotation_id, party, {})
        errors = [issue for issue in fresh["warnings"] if issue["severity"] == "error"]
        if errors:
            problems.append(f"{rotation_id}: one play of the loop still fails - "
                            f"{errors[0]['message']}")

    sequence_key = next(iter(spec["field_seqs"]))
    focus = payloads.field_sequence_payload(spec, sequence_key)
    if not any(item["kind"] == "marker" for item in focus["items"]):
        problems.append(f"{sequence_key}: the swap markers are missing")
    if any(row["kind"] == "buff" for row in focus["rows"]):
        problems.append(f"{sequence_key}: the field-sequence strip draws buff lanes")

    # The focus strip is display only, and its ability bars are faded so they never
    # hide their own hit ticks: dragging is gone and the bars sit behind the hits.
    if any(item.get("draggable") for item in focus["items"]):
        problems.append(f"{sequence_key}: the focus strip still offers a drag target")
    bars = [item for item in focus["items"] if item["kind"] == "band"]
    if not bars or not all(item.get("soft") for item in bars):
        problems.append(f"{sequence_key}: the ability bars are not soft behind their hits")

    # The field-sequence strip is the reference: all three draw a band the same way -
    # faded, named, with a minimum width, and never filling the whole lane. Buff
    # windows are seg pills rather than bands, so they are not part of this contract.
    for tag, items in (("trial", payload["items"]), ("rotation", loop["items"]),
                       ("focus", focus["items"])):
        tagged = [item for item in items
                  if item["kind"] == "band" and item.get("refKind") != "buff"]
        if not tagged:
            problems.append(f"{tag}: no bands to compare")
        elif any(item.get("fill") for item in tagged):
            problems.append(f"{tag}: a band still fills its lane")
        elif not all(item.get("soft") and item.get("minPx") and item.get("label")
                     for item in tagged):
            problems.append(f"{tag}: a band is missing the shared soft/label/minPx look")

    # A field sequence can only hold its own character's abilities, so the adder's
    # list must be complete for that character and free of anybody else's.
    mine = set(catalog.abilities_of("mizuki"))
    expected = {ability_id for ability_id, ability in abilities.items()
                if ability["character"] == "mizuki"}
    if not mine:
        problems.append("the catalogue offers no abilities for Mizuki")
    elif mine != expected:
        problems.append(f"Mizuki's ability list holds {len(mine - expected)} foreign and "
                        f"misses {len(expected - mine)} of her {len(expected)} abilities")

    # The rotation table is measured inside the trial, so its rows must add up to
    # the trial total, cover every rotation played, and count every hit once.
    from ui.editor import results as editor_results

    table = editor_results.rotation_rows(spec, result)
    if abs(sum(row["damage"] for row in table) - result["totals"]["damage"]) > 1e-3:
        problems.append(f"{sample}: the rotation table does not add up to the trial total")
    played = {block["occurrence"] for block in result["blocks"]}
    if {row["id"] for row in table} != played:
        problems.append(f"{sample}: the rotation log lists {len(table)} of "
                        f"{len(played)} passes")
    if sum(row["hits"] for row in table) != len(result["hits"]):
        problems.append(f"{sample}: the rotation table counts "
                        f"{sum(row['hits'] for row in table)} of {len(result['hits'])} hits")
    if any(row["start"] < 0 or row["duration"] <= 0 for row in table):
        problems.append(f"{sample}: a rotation log row has no span")
    starts = [row["start"] for row in table]
    if starts != sorted(starts):
        problems.append(f"{sample}: the rotation log is not in playing order")

    return {
        "problems": problems,
        "counts_match": (len(spec["field_seqs"]) == len(presets.FIELD_SEQUENCE_REGISTRY)
                         and len(spec["rotations"]) == len(presets.STANDARD_ROTATIONS)
                         and len(spec["trials"]) == len(presets.STANDARD_TRIALS)
                         and len(characters) == len(presets.DEFAULT_PARTY) + 3),
        "character_count": len(characters),
        "ability_count": len(abilities),
        "sequence_count": len(spec["field_seqs"]),
        "rotation_count": len(spec["rotations"]),
        "trial_count": len(spec["trials"]),
        "compared": compared,
        "hits": hits_by_trial,
        "active": spec["active_trial"],
        "dimmed": {"trial": len(dimmed_ticks), "rotation": len(dimmed_loop)},
        "reactions": {"trial": len(reaction_hits), "rotation": len(loop_all) - len(loop_hits),
                      "ticks": len(ticks), "visible": len(visible_hits)},
        "buff_lanes": sorted(lanes | geared_lanes),
        "buff_windows": len(buff_bars),
    }


def _run_editor_edit_check() -> dict:
    """The editor must build a trial from nothing, and refuse the bad edits.

    Every rule the screens rely on lives in ui/editor/mutations.py, so this drives
    that module the way the widgets do: duplicate a preset, rename it, add a block,
    build a sequence and a trial around it, then try what must fail.
    """
    import copy

    import presets
    from ui.editor import engine, mutations, payloads, results, validate
    from ui.editor.catalog import preset_spec

    problems = []
    spec = preset_spec(list(presets.DEFAULT_PARTY.keys()))
    party = copy.deepcopy(presets.DEFAULT_PARTY)

    def expect_refusal(action, why):
        try:
            action()
        except ValueError:
            return
        problems.append("allowed: " + why)

    expect_refusal(lambda: mutations.rename(spec, "rotations", "standard_mizuki_loop", "x"),
                   "renaming a preset rotation")

    expect_refusal(lambda: mutations.delete(spec, "rotations", "standard_mizuki_loop"),
                   "deleting a preset rotation")

    rotation_id = mutations.duplicate(spec, "rotations", "standard_mizuki_loop")
    if spec["rotations"][rotation_id]["preset"]:
        problems.append("the duplicate is still marked as a preset")
    mutations.rename(spec, "rotations", rotation_id, "Edited loop")

    sequence_id = mutations.new_sequence(spec, "Edit probe skill", "sucrose")
    placement_id = mutations.add_placement(spec, sequence_id, "sucrose__sucrose_skill", 0.0)
    mutations.move_placement(spec, sequence_id, placement_id, 0.5)
    mutations.set_field_time(spec, sequence_id, 2.5)
    placed = spec["field_seqs"][sequence_id]["placements"][0]
    if abs(placed["cast_time"] - 0.5) > 1e-9:
        problems.append("moving a placement did not stick")
    if abs(spec["field_seqs"][sequence_id]["field_time"] - 2.5) > 1e-9:
        problems.append("the swap-out time did not stick")

    mutations.add_block(spec, rotation_id, sequence_id, 0)
    trial_id = mutations.new_trial(spec, "Built trial", rotation_id)
    mutations.set_trial_end(spec, trial_id, "time", 30.0)
    mutations.set_trial_party(spec, trial_id, ["mizuki", "sucrose"])
    slot_id = spec["trials"][trial_id]["slots"][0]["id"]
    mutations.set_slot_repeat(spec, trial_id, slot_id, 2)
    if spec["trials"][trial_id]["slots"][0]["repeat"] != 2:
        problems.append("the slot repeat did not stick")

    result = engine.simulate(spec, trial_id, party, {})
    if result["warnings"]:
        problems.append("the built trial warned: " + result["warnings"][0]["message"])
    expected = len(spec["rotations"][rotation_id]["blocks"]) * 2
    if len(result["blocks"]) != expected:
        problems.append("expected %d blocks, got %d" % (expected, len(result["blocks"])))
    if result["totals"]["hits"] <= 0:
        problems.append("the built trial produced no hits")

    rows = results.rotation_rows(spec, result)
    if abs(sum(row["damage"] for row in rows) - result["totals"]["damage"]) > 1e-3:
        problems.append("the rotation log does not add up to the total damage")
    preview = payloads.rotation_preview(spec, rotation_id, party, {})
    loop = results.loop_totals(spec, rotation_id, preview)
    if loop["duration"] <= 0 or loop["hits"] <= 0:
        problems.append("the loop totals are empty")

    # Publishing must not change a single number: the runner gets the same trial.
    from timeline import RotationTimeline
    from ui.editor import publish

    built, published_sequences, published_rotations = publish.build(spec, trial_id)
    direct = RotationTimeline(party=copy.deepcopy(party))
    published_duration = direct.add_trial(built)
    direct.evaluate_timeline()
    published = direct.get_analytics_summary(published_duration)["total_damage"]
    if abs(published - result["totals"]["damage"]) > 1e-6:
        problems.append("the published trial deals %.1f, the editor shows %.1f"
                        % (published, result["totals"]["damage"]))
    if built.required_party != ["Mizuki", "Sucrose"]:
        problems.append("the published trial carries the party %s"
                        % (built.required_party,))
    if not published_sequences or not published_rotations:
        problems.append("publishing returned no rotations or sequences")

    # Re-opening a published trial must land on the same spec entry and deal the same
    # damage: runner -> editor -> runner has to be a lossless loop, and it is what the
    # "Open in editor" button does.
    from ui.editor import catalog, importer

    reopened = importer.trial_to_spec(spec, built)
    if reopened != trial_id:
        problems.append("re-opening the published trial landed on %r, not %r"
                        % (reopened, trial_id))
    elif spec["trials"][reopened].get("preset"):
        problems.append("a trial built in the editor was re-opened as a read-only preset")
    again = engine.simulate(spec, reopened, party, {})
    if abs(again["totals"]["damage"] - result["totals"]["damage"]) > 1e-6:
        problems.append("the re-opened trial deals %.1f, the editor showed %.1f"
                        % (again["totals"]["damage"], result["totals"]["damage"]))

    # Opening a preset must land on that preset (that is what keeps it read-only),
    # and a trial the spec has never seen must be copied in as an editable entry.
    active = spec["active_trial"]
    preset_object = next(trial for key, trial in presets.STANDARD_TRIALS.items()
                         if catalog.slug(key) == active)
    if importer.trial_to_spec(spec, preset_object) != active:
        problems.append("opening the preset %r did not land on the preset" % active)
    stranger = copy.deepcopy(preset_object)
    stranger.name = "Opened from outside"
    stranger_id = importer.trial_to_spec(spec, stranger)
    if stranger_id == active:
        problems.append("a renamed copy overwrote the preset it came from")
    if spec["trials"][stranger_id].get("preset"):
        problems.append("a trial copied in from outside was marked read-only")
    copied = engine.simulate(spec, stranger_id, party, {})
    preset_damage = engine.simulate(spec, active, party, {})["totals"]["damage"]
    if abs(copied["totals"]["damage"] - preset_damage) > 1e-6:
        problems.append("the copied-in trial deals %.1f, not the %.1f of the trial it "
                        "came from" % (copied["totals"]["damage"], preset_damage))

    # A broken field sequence must be reported on the trial that plays it, with a
    # `where` pointing at the sequence: that is what the warning click-through uses.
    broken = mutations.new_sequence(spec, "Broken probe skill", "sucrose")
    placement = mutations.add_placement(spec, broken, "sucrose__sucrose_skill", 0.0)
    broken_loop = mutations.new_rotation(spec, "Broken probe loop")
    mutations.add_block(spec, broken_loop, broken, 0)
    broken_trial = mutations.new_trial(spec, "Broken probe trial", broken_loop)
    mutations.remove_placement(spec, broken, placement)
    flagged = validate.trial_issues(spec, broken_trial,
                                    [catalog.character_id(name) for name in party])
    if not any(issue.get("where") == ("fs", broken) for issue in flagged):
        problems.append("a broken field sequence is not reported on its trial")

    expect_refusal(lambda: mutations.delete(spec, "rotations", rotation_id),
                   "deleting a rotation a trial still uses")
    mutations.remove_slot(spec, trial_id, slot_id)
    mutations.delete(spec, "rotations", rotation_id)
    if rotation_id in spec["rotations"]:
        problems.append("a rotation that is no longer used could not be deleted")

    return {
        "problems": problems,
        "blocks": len(result["blocks"]),
        "expected_blocks": expected,
        "hits": result["totals"]["hits"],
        "damage": result["totals"]["damage"],
        "loop_damage": loop["damage"],
        "published": published,
    }


def _run_editor_ui_check() -> dict:
    """The editor has to mount in the real page, not only inside its own modules.

    Boots the app with a party, then walks the three editor screens. Nothing here
    asserts damage - the headless checks do that - it asserts that no widget, key,
    fragment or table blows up when the page actually runs.
    """
    import copy

    import presets
    from streamlit.testing.v1 import AppTest

    from ui.editor import catalog
    from ui.editor import results as editor_results

    problems = []
    seen = []
    party = {catalog.character_id(name) for name in presets.DEFAULT_PARTY}
    app = AppTest.from_file("streamlit_app.py", default_timeout=300)
    app.session_state["party_created"] = True
    app.session_state["enemy_confirmed"] = True
    app.session_state["my_party"] = copy.deepcopy(presets.DEFAULT_PARTY)

    def check(label: str) -> bool:
        if not app.exception:
            return True
        value = app.exception[0].value
        problems.append("%s raised %s: %s" % (label, type(value).__name__, value))
        return False

    app.run()
    if check("the page"):
        if "[Advanced] Trial Editor" not in [header.value for header in app.header]:
            problems.append("the [Advanced] Trial Editor section is not on tab 3")
        seen.append(("Trial", len(app.metric)))
        if len(app.metric) != 4:
            problems.append("the trial screen shows %d metrics, expected 4"
                            % len(app.metric))
        # The rotation log: exactly the name plus the four numbers, and its damage
        # column has to add up to the Damage tile printed above it.
        if check("the rotation log"):
            frames = [getattr(table, "value", None) for table in app.dataframe]
            logs = [frame for frame in frames if hasattr(frame, "columns")
                    and list(frame.columns) == editor_results.LOG_COLUMNS]
            if not logs:
                problems.append("the trial screen has no rotation log table")
            else:
                total = float(str(app.metric[0].value).replace(",", ""))
                shown = float(logs[0]["Damage"].sum())
                if abs(shown - total) > 1.0:
                    problems.append("the rotation log adds up to %.1f, not the %.1f the "
                                    "metric shows" % (shown, total))
        app.session_state["editor_screen"] = "Rotation"
        app.run()
        if check("the Rotation screen"):
            seen.append(("Rotation", len(app.metric)))
            # Only the loop's own numbers: a rotation's damage depends on where it
            # sits in a trial, so the rotation screen shows duration and hits.
            if len(app.metric) != 2:
                problems.append("the rotation screen shows %d metrics, expected 2"
                                % len(app.metric))
            document = app.session_state["trial_editor_spec"]
            boxes = [box for box in app.selectbox if box.label == "Rotation"]
            options = list(boxes[0].options) if boxes else []
            playable = [rotation_id for rotation_id, rotation in document["rotations"].items()
                        if {document["field_seqs"][block]["character"]
                            for block in rotation["blocks"]
                            if block in document["field_seqs"]} <= party]
            if len(options) != len(playable):
                problems.append("the rotation list offers %d of the %d loops this party "
                                "can play" % (len(options), len(playable)))
            # One pick, one run: the picker used to be drawn with the previous
            # index, so the first pick snapped back and had to be repeated.
            if len(options) > 2:
                boxes[0].select(options[1])
                app.run()
                boxes = [box for box in app.selectbox if box.label == "Rotation"]
                if check("the rotation pick") and boxes and boxes[0].value != options[1]:
                    problems.append("the rotation picker still needs a second pick: it "
                                    "shows %r after choosing %r"
                                    % (boxes[0].value, options[1]))
            if any("One loop takes" in caption.value for caption in app.caption):
                problems.append("the loop-duration caption is still on the rotation screen")
            if any(box.label == "Default repeats" for box in app.number_input):
                problems.append("the default-repeats input is still there")
            if any(toggle.label.startswith("Rotation table") for toggle in app.toggle):
                problems.append("the rotation table is still under the strip")
            # A new rotation belongs to this party, and it is appended to the end.
            buttons = [button for button in app.button if button.label == "New rotation"]
            if buttons:
                buttons[0].click()
                app.run()
                document = app.session_state["trial_editor_spec"]
                chosen = (app.session_state["trial_editor_rotation"]
                          if "trial_editor_rotation" in app.session_state else "")
                tags = set((document["rotations"].get(chosen) or {}).get("required_party")
                           or ())
                if tags != party:
                    problems.append("a new rotation is tagged %r, not this party %r"
                                    % (sorted(tags), sorted(party)))
                boxes = [box for box in app.selectbox if box.label == "Rotation"]
                options = list(boxes[0].options) if boxes else []
                if check("the New rotation button") and options:
                    if boxes[0].value != options[-1]:
                        problems.append("a new rotation is in the list but the picker "
                                        "shows %r, not %r"
                                        % (boxes[0].value, options[-1]))
            # A rename has to reach the picker as well: a widget whose identity does
            # not change keeps its own old label, so this used to show the old name.
            name_boxes = [box for box in app.text_input if box.label == "Name"]
            if name_boxes:
                name_boxes[-1].set_value("Renamed loop")
                app.run()
                applies = [button for button in app.button
                           if button.label == "Apply changes"]
                if applies:
                    applies[0].click()
                    app.run()
                    boxes = [box for box in app.selectbox if box.label == "Rotation"]
                    if check("the rotation rename") and boxes[0].value != "Renamed loop":
                        problems.append("the rotation picker still shows %r after a rename"
                                        % (boxes[0].value,))
        app.session_state["editor_screen"] = "Field sequence"
        app.run()
        if check("the Field sequence screen"):
            seen.append(("Field sequence", len(app.metric)))
            frames = [getattr(table, "value", None) for table in app.data_editor]
            frames = [frame for frame in frames if hasattr(frame, "columns")]
            if not frames:
                problems.append("the Field sequence screen has no ability timing table")
            elif list(frames[0].columns) != ["Ability", "Hit", "Timing (s)"]:
                problems.append("the ability timing table has columns %r"
                                % (list(frames[0].columns),))
        if len(seen) == 3:
            # The pill is the owner selector, so it must take the whole screen with
            # it: the sequence dropdown, and the name and field time of whatever it
            # lands on. This is the one field-sequence interaction a headless check
            # can reach; the strip itself is a canvas.
            app.session_state["ed_sequence_owner"] = "faruzan"
            app.run()
            if check("the character pills"):
                document = app.session_state["trial_editor_spec"]
                chosen = (app.session_state["trial_editor_sequence"]
                          if "trial_editor_sequence" in app.session_state else "")
                record = document["field_seqs"].get(chosen) or {}
                owns = [sid for sid, sequence in document["field_seqs"].items()
                        if sequence["character"] == "faruzan"]
                if owns:
                    if record.get("character") != "faruzan":
                        problems.append("the character pill did not switch the sequence")
                    names = [box.value for box in app.text_input if box.label == "Name"]
                    if names and names[-1] != record.get("name"):
                        problems.append("the name box shows %r, not %r"
                                        % (names[-1], record.get("name")))
                    # The dropdown sits under a filter, so it has to follow it: the
                    # options changed, so the shown entry must be the new first one.
                    boxes = [box for box in app.selectbox if box.label == "Field sequence"]
                    options = list(boxes[0].options) if boxes else []
                    if options and boxes[0].value != options[0]:
                        problems.append("the sequence picker kept showing %r, not %r"
                                        % (boxes[0].value, options[0]))
                    # A new sequence lands at the end of that character's list and has
                    # to become the selection, or it is easy to miss entirely.
                    buttons = [button for button in app.button
                               if button.label == "New sequence"]
                    if buttons:
                        buttons[0].click()
                        app.run()
                        boxes = [box for box in app.selectbox
                                 if box.label == "Field sequence"]
                        options = list(boxes[0].options) if boxes else []
                        if check("the New sequence button") and options:
                            if boxes[0].value != options[-1]:
                                problems.append("a new sequence is in the list but the picker "
                                                "shows %r, not %r"
                                                % (boxes[0].value, options[-1]))
                            if len(options) > 2:
                                # And a pick of your own must stick: the widget is
                                # unkeyed, so the caller's state decides what it shows.
                                boxes[0].select(options[1])
                                app.run()
                                boxes = [box for box in app.selectbox
                                         if box.label == "Field sequence"]
                                if boxes and boxes[0].value != options[1]:
                                    problems.append("the picker snapped back to %r after "
                                                    "choosing %r"
                                                    % (boxes[0].value, options[1]))
    return {"problems": problems, "screens": seen}


def _run_ui_style_check() -> dict:
    """ui/page.css must reach Streamlit as a single <style> block.

    Anything before <style> (a stray comment, a BOM, a markdown heading) makes
    Streamlit treat the payload as a paragraph, so the CSS - base64 wallpaper
    included - is printed on the page as visible text. The wallpaper must also be
    embedded exactly once: a second placeholder in a comment doubles the payload.
    """
    from ui.style import page_css

    css = page_css()
    return {
        "head": css[:40],
        "starts_with_style": css.startswith("<style>"),
        "style_tags": sum(1 for line in css.splitlines() if line.strip() == "<style>"),
        "no_placeholder": "__WALLPAPER__" not in css,
        "data_uris": css.count("data:image/jpeg;base64,"),
        "bytes": len(css.encode("utf-8")),
    }


def _run_ui_undefined_check() -> dict:
    """Every name the UI uses must be defined in its own module.

    The UI is split over streamlit_app.py and ui/**, so a missing import only blows
    up when that exact branch runs (a results card, a file upload). This walks the
    symbol tables instead, so the hole is found without clicking every button.
    """
    import builtins
    import symtable

    dunder = {"__file__", "__name__", "__doc__", "__package__", "__spec__",
              "__builtins__"}
    known = set(dir(builtins)) | dunder

    def used_globals(table):
        names = set()
        for symbol in table.get_symbols():
            if symbol.is_global() and symbol.is_referenced():
                names.add(symbol.get_name())
        for child in table.get_children():
            names |= used_globals(child)
        return names

    files = [Path("streamlit_app.py")] + sorted(Path("ui").rglob("*.py"))
    problems = []
    for path in files:
        table = symtable.symtable(path.read_text(encoding="utf-8-sig"), str(path), "exec")
        defined = {s.get_name() for s in table.get_symbols()
                   if s.is_assigned() or s.is_imported() or s.is_parameter()
                   or s.is_namespace()}
        missing = sorted(used_globals(table) - defined - known)
        if missing:
            problems.append(f"{path}: " + ", ".join(missing))
    return {"files": len(files), "problems": problems}


def _run_save_load_check() -> dict:
    """Build documents (save / load): a saved build must round-trip completely.

    Uses a representative catalogue (the UI passes its own via BUILD_CATALOGUE) to
    prove that: raw gear is written to the file, restoring writes the WIDGET STATE
    back (so the build stays editable), the rebuilt party has identical
    initial_stats, and a trial can be opened in the editor.
    """
    import json

    catalogue = {
        "characters": ["Select Character", "Mizuki", "Aether", "Odette", "Faruzan"],
        "levels": [60, 70, 80, 90, 95, 100],
        "constellations": {"Select Character": ["C0"], "Faruzan": ["C6"],
                           "Mizuki": ["C0", "C1", "C2", "C6"], "Aether": ["C4", "C5", "C6"],
                           "Odette": ["C0"]},
        "weapons": {"Mizuki": [("Sacrificial Fragments", [4, 5])],
                    "Faruzan": [("Favonius Warbow", [1, 2, 3, 4, 5])],
                    "Aether": [("New Bough", [1, 2, 3, 4, 5])],
                    "Odette": [("New Bough", [1, 2, 3, 4, 5])]},
        "artifact_sets": {"Mizuki": ["Select Set", "Gilded Dreams"],
                          "Faruzan": ["Select Set", "Instructor"],
                          "Aether": ["Select Set", "2p/2p ATK"],
                          "Odette": ["Select Set", "2p/2p ATK"]},
        "substat_options": ["None", "Flat ATK", "Flat HP", "Flat DEF", "ATK%", "HP%",
                            "DEF%", "Crit Rate%", "Crit Damage%", "ER%", "EM"],
        "mains": {"Sands": ["ATK%", "EM", "ER%"], "Goblet": ["Anemo Bonus%", "EM"],
                  "Circlet": ["Crit Rate%", "Crit Damage%", "EM"]},
        "rarities": ["5★", "4★"],
        "standards": list(build_io.SUBSTAT_STANDARDS),
    }

    state = {
        "char_1": "Mizuki", "level_1": 90, "const_1": "C2",
        "weapon_1": "Sacrificial Fragments", "ref_1": "R5", "talents_1": "6/10/10",
        "std_1": "Manual", "art_set_1": "Gilded Dreams",
        "char_2": "Faruzan", "level_2": 90, "const_2": "C6",
        "weapon_2": "Favonius Warbow", "ref_2": "R3", "talents_2": "1/13/13",
        "art_set_2": "Instructor",
        "char_3": "Select Character", "char_4": "Select Character",
        "input_enemy_lv": 95,
        "trial_selector": "Round trip trial",
    }
    for element in build_io.ELEMENTS:
        state[f"input_{element}_res"] = 12.5
    mains_in = {"Flower": "Flat HP", "Feather": "Flat ATK", "Sands": "EM",
                "Goblet": "Anemo Bonus%", "Circlet": "Crit Rate%"}
    subs_in = [("EM", "40"), ("Crit Rate%", "3.5"), ("Crit Damage%", "7.0"), ("ER%", "5.2")]
    for slot in (1, 2):
        for piece in build_io.PIECES:
            state[f"rarity_{piece}_{slot}"] = "5★"
            state[f"main_{piece}_{slot}"] = mains_in[piece]
            for index, (sub_name, sub_value) in enumerate(subs_in, start=1):
                state[f"sub_type_{piece}_{slot}_{index}"] = sub_name
                state[f"sub_val_{piece}_{slot}_{index}"] = sub_value

    rotation = Rotation(name="Round trip rotation",
                        sequences=[presets.STANDARD_FIELD_SEQUENCES["Mizuki E (Pullout)"]],
                        repetitions=2)
    trial = Trial(name="Round trip trial", rotations=[rotation], end_mode="time",
                  end_time=45.0, description="round trip")
    state["custom_field_sequences"] = {}
    state["custom_rotations"] = {rotation.name: rotation}
    state["active_trial_pool"] = dict(presets.STANDARD_TRIALS)
    state["active_trial_pool"][trial.name] = trial

    out = {}
    document = build_io.collect_build_document(state, "Round trip")
    text = build_io.document_to_json(document)
    parsed = build_io.parse_document(text)
    out["schema"] = parsed["schema_version"]
    out["size"] = len(text)
    out["substats_saved"] = (parsed["party"][0]["pieces"]["Sands"]["substats"][0]
                             == {"stat": "EM", "value": "40"})
    out["trial_saved"] = [t["name"] for t in parsed["custom_trials"]] == [trial.name]
    # The Trial Editor stores ITS active trial through this override.
    out["selected_override"] = (
        build_io.collect_build_document(state, "x", selected_trial="Trial X")["selected_trial"] == "Trial X")

    restored = {}
    out["restore_warnings"] = build_io.apply_build_document(parsed, restored, catalogue)
    skip = ("active_trial_pool", "custom_rotations", "custom_field_sequences",
            "imported_sim_name")
    out["widget_mismatches"] = sorted(
        key for key in state
        if key not in skip and not key.startswith(("main_Flower", "main_Feather"))
        and restored.get(key) != state[key]
    )
    out["trial_restored"] = (restored.get("trial_selector") == trial.name
                             and trial.name in restored.get("active_trial_pool", {}))
    out["enemy_restored"] = (restored.get("enemy_confirmed") is True
                             and restored.get("input_enemy_lv") == 95)

    party = build_io.build_party_from_document(parsed)
    out["party_keys"] = sorted(party)
    mains_saved, subs_saved = build_io.slot_stats_from_pieces(
        "Mizuki", parsed["party"][0]["pieces"], "Manual")
    expected = build_initial_stats("Mizuki", 90, "Sacrificial Fragments", "Gilded Dreams",
                                   mains_saved, subs_saved, refinement=5)
    out["stats_match"] = "Mizuki" in party and all(
        abs(expected[key] - party["Mizuki"]["initial_stats"][key]) <= 1e-9
        for key in ("em", "crit_rate", "crit_dmg", "er"))

    editor_state = {"custom_rotations": {}, "custom_field_sequences": {}}
    preset_trial = presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations"]
    build_io.load_trial_into_editor(preset_trial, editor_state)
    out["editor_materialised"] = all(
        rot.name in editor_state["custom_rotations"] for rot in preset_trial.rotations)
    out["editor_queue"] = (len(editor_state["temp_trial_rot_entries"])
                           == len(preset_trial.rotations))

    # A slot the file does not fill must be emptied, not left holding an old character.
    small_state = {"char_3": "Odette", "char_4": "Aether"}
    build_io.apply_build_document(
        build_io.parse_document(json.dumps({
            "schema_version": build_io.SCHEMA_VERSION,
            "party": [{"slot": 1, "character": "Mizuki", "level": 90,
                       "constellation": 2, "weapon": "Sacrificial Fragments",
                       "refinement": 5, "talents": "6/10/10", "pieces": {}}],
            "enemy": {"enemy_lv": 100},
        })),
        small_state, catalogue)
    out["slot_cleanup"] = (small_state.get("char_3") == "Select Character"
                           and small_state.get("char_4") == "Select Character")

    # The UI writes one widget key per input; the importer must speak the same names,
    # so a rename in streamlit_app.py has to be mirrored in build_io (and vice versa).
    out["key_mismatches"] = ["(streamlit_app.py not found)"]
    try:
        app_source = _ui_source()
    except OSError:
        pass
    else:
        templates = ["char_{slot_num}", "level_{slot_num}", "const_{slot_num}",
                     "weapon_{slot_num}", "ref_{slot_num}", "talents_{slot_num}",
                     "art_set_{slot_num}", "std_{slot_num}",
                     "main_{piece_name}_{slot_num}", "rarity_{piece_name}_{slot_num}",
                     "rarity_locked_{piece_name}_{slot_num}",
                     "sub_type_{piece_name}_{slot_num}_{sub_idx}",
                     "sub_val_{piece_name}_{slot_num}_{sub_idx}",
                     "input_{elem}_res"]
        out["key_mismatches"] = [name for name in templates
                                 if 'f"%s"' % name not in app_source]
    return out


def _run_trial_duration_check() -> dict:
    """Trial duration = the configured window (time) or the last swap-out (last_swap).

    A run must not modify the trial it was given, so the same preset can be
    simulated again with exactly the same numbers.
    """
    preset = presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations"]
    field_sum = sum(seq.swap_out_time * rot.repetitions
                    for rot in preset.rotations for seq in rot.sequences)
    before = preset.end_time
    last_swap = RotationTimeline(party=presets.DEFAULT_PARTY).add_trial(preset)
    time_duration = RotationTimeline(party=presets.DEFAULT_PARTY).add_trial(
        copy.deepcopy(presets.TEST_TRIAL_30S))
    return {
        "mode": preset.end_mode,
        "time": time_duration,
        "last_swap": last_swap,
        "field_sum": field_sum,
        "end_untouched": preset.end_time == before,
    }


def _run_dps_curve_check() -> dict:
    """Gaussian-smoothed DPS curve (dps_curve.py): shape and conservation.

    The curve is a RATE, so its area is damage: it can never exceed the trial's
    total and only loses the tails clipped at the trial's first/last seconds.
    Pinned here on one synthetic hit (closed-form peak) and on a preset trial
    (conservation band + the diagnostics the chart caption prints).
    """
    import numpy as np

    import dps_curve

    out = {}

    # 1. One isolated hit: peak = damage / (sigma * sqrt(2*pi)), area = damage.
    dt = 0.05
    _, curve = dps_curve.gaussian_dps([5.0], [100_000.0], sigma=0.2,
                                      truncation=1.5, dt=dt, duration=10.0)
    peak_expected = 100_000.0 / (0.2 * np.sqrt(2.0 * np.pi))
    out["single_peak"] = abs(curve.max() / peak_expected - 1.0) < 0.01
    out["single_area"] = abs(curve.sum() * dt - 100_000.0) <= 1e-6 * 100_000.0
    out["single_bounds"] = bool(np.isfinite(curve).all() and curve.min() >= 0.0)

    # 2. A hit at t=0 keeps its full peak but only its visible (right) half of
    #    the area: clipped tails are NOT propped back up, otherwise the trial's
    #    last hit would become a fake edge spike bigger than the real burst.
    _, edge_curve = dps_curve.gaussian_dps([0.0], [100_000.0], sigma=0.2,
                                           truncation=1.5, dt=dt, duration=10.0)
    out["edge_peak"] = abs(edge_curve.max() / peak_expected - 1.0) < 0.01
    # ~55 % of the bell is visible (the sample exactly at t=0 counts), never 100 %.
    out["edge_fraction"] = edge_curve.sum() * dt / 100_000.0
    out["edge_clipped"] = 0.4 <= out["edge_fraction"] <= 0.6

    # 3. A preset trial: the curve area stays inside the conservation band, and
    #    the auto truncation keeps every window pair overlapping.
    timeline = RotationTimeline(party=presets.DEFAULT_PARTY)
    duration = timeline.add_trial(
        presets.STANDARD_TRIALS["Mizuki Sac Frag Pull out 6x rotations"])
    timeline.evaluate_timeline()
    analytics = timeline.get_analytics_summary(duration)
    times, damages = dps_curve.hit_series(timeline.global_events)
    params = dps_curve.auto_params(times, duration)
    _, curve = dps_curve.gaussian_dps(
        times, damages, sigma=params["sigma"], truncation=params["truncation"],
        dt=params["dt"], duration=duration)

    total = float(analytics["total_damage"])
    out["hits"] = int(times.size)
    out["total"] = total
    out["sigma"] = params["sigma"]
    out["gap_max"] = round(params["gaps"]["max"], 3)
    out["peak"] = round(float(curve.max()))
    out["area_pct"] = 100.0 * float(curve.sum() * params["dt"]) / total
    # The visible area can never exceed the damage dealt, and the only loss is the
    # tail clipped at both ends (~0.8% on the preset trials).
    out["area_ok"] = 99.0 <= out["area_pct"] <= 100.0
    out["curve_bounds"] = bool(np.isfinite(curve).all() and curve.min() >= 0.0)
    out["overlap_ok"] = params["truncation"] >= params["gaps"]["max"] / 2.0
    return out


def run(verbose: bool = True) -> None:
    party = presets.DEFAULT_PARTY
    trial = presets.TEST_TRIAL_30S

    timeline = RotationTimeline(party=party)
    timeline.add_trial(trial)
    timeline.evaluate_timeline()

    events = timeline.global_events
    hit_events = [e for e in events if e.get("event_type") == "HIT"]

    failures = []

    # 1. Chronology across ALL events
    times = [e["global_time"] for e in events]
    bad_pairs = sum(1 for a, b in zip(times, times[1:]) if b < a - 1e-9)
    if bad_pairs:
        failures.append(f"out-of-order adjacent events: {bad_pairs}")
    elif verbose:
        print(f"[OK] chronological order ({len(events)} events)")

    # 2. No NaN / non-finite damage
    bad_dmg = [
        e for e in hit_events
        if e.get("average_damage") is not None and e["average_damage"] != e["average_damage"]
    ]
    if bad_dmg:
        failures.append(f"{len(bad_dmg)} hit events have NaN average_damage")
    elif verbose:
        print("[OK] no NaN damage values")

    # 3. Aether kit auditors present
    burst_variants = sorted({e.get("burst_variant") for e in hit_events if e.get("burst_variant") in ("Enhanced", "Standard")})
    max_frostglow = max((e.get("frostglow_stacks", 0) for e in hit_events), default=0)
    c6_on = any(e.get("aether_c6_state") == "ON" for e in hit_events)
    c2_on = any(e.get("aether_c2_state") == "ON" for e in hit_events)
    c2e_on = any(e.get("aether_c2_enhanced_state") == "ON" for e in hit_events)

    if burst_variants and verbose:
        print(f"[OK] burst variants fired: {burst_variants}")
    if not burst_variants:
        failures.append("no Aether burst was substituted (no Enhanced/Standard events)")
    if max_frostglow == 0:
        failures.append("Frostglow stacks never accumulated")
    charged = [e for e in events if e.get("event_type") == "CAST"
               and e.get("ability_name") == "Charged Attack"]
    charged_gain = any(int(e.get("frostglow_on_cast") or 0) == 2
                       for e in charged)
    if "Aether" in party and not charged_gain:
        failures.append("Aether charged attack did not grant 2 Frostglow")
    elif verbose and charged_gain:
        print("[OK] Aether charged attack grants 2 Frostglow")
    if max_frostglow > 8:
        failures.append(f"Frostglow exceeded the 8-stack cap ({max_frostglow})")
    if c6_on and verbose:
        print(f"[OK] Aether C6 window activated")
    if c2_on and verbose:
        print(f"[OK] Aether C2 basic activated")
    if c2e_on and verbose:
        print(f"[OK] Aether C2 enhanced activated")

    # 3b. Odette kit auditors (shadow, Marvelous, C2 shred) on the standard run.
    odette_marvel_on = "Odette" in party and any(int(e.get("marvelous_stacks", 0) or 0) > 0 for e in hit_events)
    odette_shadow_on = "Odette" in party and any(e.get("odette_shadow_state") == "ON" for e in hit_events)
    odette_c2_shred = False
    if "Odette" in party:
        sample = next((e for e in hit_events
                       if e.get("odette_shadow_state") == "ON"), None)
        if sample is not None:
            shred = _buffed_stats(timeline, sample, "Mizuki").get("cryo_shred", 0.0)
            odette_c2_shred = abs(shred - 0.20) <= 1e-9
    if odette_marvel_on and verbose:
        print("[OK] Odette Marvelous activated")
    if not odette_marvel_on:
        failures.append("Odette Marvelous never activated")
    if not odette_shadow_on:
        failures.append("Odette shadow state never activated")
    if odette_c2_shred and verbose:
        print("[OK] Odette C2 shred active (20%)")
    if "Odette" in party and not odette_c2_shred:
        failures.append("Odette C2 shred missing while the shadow is up")

    # 3c. Odette's "Snow Swan's Dream": self-only, talent-scaled, 20s from the cast.
    ob = _run_odette_burst_check()
    if ob["on"] and verbose:
        print("[OK] Odette burst buff activated")
    if not ob["on"]:
        failures.append("Odette burst buff never activated")
    if ob["on"]:
        if not ob["alive_at_15s"]:
            failures.append("Odette's Snow Swan window is shorter than 15s (expected 20s)")
        if not ob["off_after_20s"]:
            failures.append("Odette's Snow Swan window outlived its 20s")
        if abs((ob["stellar"] or 0.0) - 0.62) > 1e-6:
            failures.append(f"Odette's Snow Swan stellar bonus is {ob['stellar']}, "
                            f"expected 0.62 at burst lv13")
        if abs(ob["not_party"] or 0.0) > 1e-12:
            failures.append(f"Odette's Snow Swan leaked onto the party ({ob['not_party']})")
        if verbose and not (ob["alive_at_15s"] and ob["off_after_20s"]):
            print("[INFO] Odette Snow Swan window check failed")

    # 3c-ter. Odette's constellations (C1 trigger, C2 stacks, C4 share/proc, C6).
    oc = _run_odette_constellation_check()
    oc_checks = [
        (oc["c1"][0]["count"] == 0, "Odette's C1 extra stellar hit fired below C1"),
        (oc["c1"][1]["count"] == 1,
         f"Odette C1 extra hits: {oc['c1'][1]['count']} (expected 1 per recast)"),
        (abs((oc["c1"][1]["delay"] or -1) - 0.010) <= 1e-9,
         f"Odette C1 extra hit delay is {oc['c1'][1]['delay']}, expected 0.010"),
        (abs((oc["c1"][1]["mv"] or 0) - 4.5) <= 1e-12,
         f"Odette C1 extra hit MV is {oc['c1'][1]['mv']}, expected 4.500"),
        (oc["c1"][1]["stellar"] and oc["c1"][1]["owner"] == "Odette",
         "Odette C1 extra hit is not an Odette stellar hit"),
        (oc["stacks"][0]["own_max"] == 4 and oc["stacks"][0]["party_max"] == 4,
         f"C0 Marvelous pool is {oc['stacks'][0]} (expected 4)"),
        (oc["stacks"][1]["own_max"] == 6 and oc["stacks"][1]["party_max"] == 6,
         f"C1 Marvelous pool is {oc['stacks'][1]} (expected 6)"),
        (oc["stacks"][6]["party_at_6_451"] == 6,
         f"C6 party stacks after 3s off-field are "
         f"{oc['stacks'][6]['party_at_6_451']}, expected 6"),
        (bool(oc["stacks"][6]["own_after_swap"])
         and all(s == 6 for s in oc["stacks"][6]["own_after_swap"]),
         f"C6 Odette lost her own stacks off-field: {oc['stacks'][6]['own_after_swap']}"),
        (any(s < 6 for s in oc["stacks"][2]["own_after_swap"]),
         "C2 Odette did not transfer her stacks off-field"),
        (bool(oc["reentry_swaps"]) and all(s < 6 for s in oc["reentry_swaps"][1:]),
         f"Odette Marvelous refilled on re-entry: {oc['reentry_swaps']}"),
        (oc["stacks"][6]["party_after_window"] == 0
         and oc["stacks"][0]["party_after_window"] == 0,
         "Marvelous stacks outlived the shadow window"),
        (abs(oc["c2_atk_per_stack"] - 0.42) <= 1e-9,
         f"C2 ATK% at 6 stacks is {oc['c2_atk_per_stack']}, expected 0.42"),
        (abs(oc["c2_stellar_per_stack"] - 0.90) <= 1e-9,
         f"A1 stellar_bonus at 6 stacks is {oc['c2_stellar_per_stack']}, expected 0.90"),
        (oc["c4"][3]["count"] == 0,
         f"Odette's C4 extra hit fired below C4 ({oc['c4'][3]['count']})"),
        (oc["c4"][4]["count"] >= 4, f"only {oc['c4'][4]['count']} C4 extra hits fired"),
        (all(abs(d - 0.010) <= 1e-9 for d in oc["c4"][4]["delays"]),
         f"C4 extra hit delays are {oc['c4'][4]['delays']}, expected 0.010"),
        (all(g >= 3.5 - 1e-9 for g in oc["c4"][4]["gaps"]),
         f"C4 extra hits are closer than its 3.5s trigger CD ({oc['c4'][4]['gaps']})"),
        (abs((oc["c4"][4]["mv"] or 0) - 0.99) <= 1e-12,
         f"C4 extra hit MV is {oc['c4'][4]['mv']}, expected 0.990"),
        (oc["c4"][4]["owner"] == "Odette", "C4 extra hit is not credited to Odette"),
        (abs(oc["ssd_others_c4"] - 0.31) <= 1e-6,
         f"C4 shared SSD for the party is {oc['ssd_others_c4']}, expected 0.31"),
        (abs(oc["ssd_others_c3"] or 0.0) <= 1e-12,
         f"SSD leaked to the party below C4 ({oc['ssd_others_c3']})"),
        (abs(oc["ssd_self_c4"] - 0.62) <= 1e-6
         and abs(oc["ssd_self_c3"] - 0.62) <= 1e-6,
         f"Odette's own SSD is {oc['ssd_self_c4']} (C4) / {oc['ssd_self_c3']} (C3), "
         f"expected 0.62"),
        (abs(oc["elev_others_c6"] - 0.25) <= 1e-9,
         f"C6 elevation for the party is {oc['elev_others_c6']}, expected 0.25"),
        (abs(oc["elev_self_c6"] - 0.45) <= 1e-9,
         f"C6 elevation for Odette is {oc['elev_self_c6']}, expected 0.45"),
        (abs(oc["elev_others_after"] or 0.0) <= 1e-12,
         f"C6 elevation outlived the shadow ({oc['elev_others_after']})"),
        (abs(oc["elev_others_c2"] or 0.0) <= 1e-12,
         f"C6 elevation activated below C6 ({oc['elev_others_c2']})"),
    ]
    oc_failures = [msg for ok, msg in oc_checks if not ok]
    failures.extend(oc_failures)
    if not oc_failures and verbose:
        print(f"[OK] Odette constellations: C1 +{oc['c1'][1]['delay']}s {oc['c1'][1]['mv']} MV, "
              f"C4 {oc['c4'][4]['count']} procs (gaps {oc['c4'][4]['gaps']}), "
              f"SSD shared {oc['ssd_others_c4']}, "
              f"C6 elevation {oc['elev_self_c6']}/{oc['elev_others_c6']}")

    # 3d. Faruzan auditors (buff on anemo hits, debuff window, quill on anemo).
    faruzan_buff_on = "Faruzan" in party and any(e.get("faruzan_buff_state") == "ON" for e in hit_events)
    faruzan_debuff_on = "Faruzan" in party and any(e.get("faruzan_debuff_state") == "ON" for e in hit_events)
    faruzan_quill_on = "Faruzan" in party and any(
        (e.get("quill_damage", 0) or 0) > 0
        for e in hit_events if e.get("element") == "Anemo"
    )
    if faruzan_buff_on and verbose:
        print("[OK] Faruzan buff applied to anemo hits")
    if "Faruzan" in party and not faruzan_buff_on:
        failures.append("Faruzan buff never applied to any hit")
    if faruzan_debuff_on and verbose:
        print("[OK] Faruzan debuff window active")
    if "Faruzan" in party and not faruzan_debuff_on:
        failures.append("Faruzan debuff never active")
    if faruzan_quill_on and verbose:
        print("[OK] Faruzan quill fired on anemo hits")
    if "Faruzan" in party and not faruzan_quill_on:
        failures.append("Faruzan quill never applied to anemo standard hits")
    faruzan_first_on = False
    if "Faruzan" in party:
        first_burst = next((e for e in hit_events
                            if e.get("character") == "Faruzan"
                            and e.get("ability_name") == "Elemental Burst"), None)
        faruzan_first_on = (bool(first_burst)
                            and first_burst.get("faruzan_buff_state") == "ON")
        if not faruzan_first_on:
            failures.append("Faruzan burst first hit is not buffed")
        elif verbose:
            print("[OK] Faruzan cast includes its first hit")
    c1_quills = [e for e in hit_events if e.get("c1_quill")]
    if "Mizuki" in party:
        if not c1_quills or (c1_quills[0].get("quills_total") or 0) <= 0:
            failures.append("Mizuki C1 quill is missing from Quills")
        elif verbose:
            print("[OK] Mizuki C1 quill shown in Quills")

    # 3e. Sucrose kit: A1 (50 EM, non-Anemo), A4 (20% flat EM, others), C6 field.
    suc = _run_sucrose_check()
    if suc["a1"] and verbose:
        print("[OK] Sucrose A1 window fired on her swirl")
    if not suc["a1"]:
        failures.append("Sucrose A1 never activated (no swirl window)")
    if suc["a4"] and verbose:
        print("[OK] Sucrose A4 share window fired")
    if not suc["a4"]:
        failures.append("Sucrose A4 never activated")
    if suc["c6"] and verbose:
        print("[OK] Sucrose C6 cryo_bonus window fired")
    if not suc["c6"]:
        failures.append("Sucrose C6 never activated")

    if abs(suc["ally_a1_em"] - 50.0) > 1e-6:
        failures.append(f"Sucrose A1 EM share is {suc['ally_a1_em']}, expected 50")
    elif verbose:
        print("[OK] Sucrose A1 grants +50 EM to a non-Anemo ally")
    if abs(suc["self_a1_em"]) > 1e-6:
        failures.append(f"Sucrose A1 leaked onto herself ({suc['self_a1_em']} EM)")
    elif verbose:
        print("[OK] Sucrose A1 excludes Anemo (herself)")

    want_a4 = 0.20 * suc["sucrose_flat_em"]
    if abs(suc["ally_a4_em"] - want_a4) > 1e-6:
        failures.append(f"Sucrose A4 share is {suc['ally_a4_em']}, "
                        f"expected {want_a4:.2f} (20% of {suc['sucrose_flat_em']})")
    elif verbose:
        print(f"[OK] Sucrose A4 shares 20% of her flat EM ({want_a4:.1f})")
    if abs(suc["self_a4_em"]) > 1e-6:
        failures.append(f"Sucrose A4 leaked onto herself ({suc['self_a4_em']} EM)")
    elif verbose:
        print("[OK] Sucrose A4 is 'others only'")

    if abs(suc["window"] - SUCROSE_BURST_WINDOW) > 1e-6:
        failures.append(f"Sucrose C6 window is {suc['window']}s, "
                        f"expected {SUCROSE_BURST_WINDOW:.3f}s (one burst field)")
    elif verbose:
        print(f"[OK] Sucrose C6 window spans one burst field ({suc['window']:.3f}s)")
    if not suc["last_hit_on"]:
        failures.append("Sucrose C6 is OFF on the burst's last hit")
    if suc["after_burst_c6"]:
        failures.append("Sucrose C6 still ON after the burst field expired")
    elif verbose:
        print("[OK] Sucrose C6 turns off with the burst field")
    if abs(suc["ally_c6_bonus"] - 0.20) > 1e-6:
        failures.append(f"Sucrose C6 cryo_bonus is {suc['ally_c6_bonus']}, expected 0.20")
    elif verbose:
        print("[OK] Sucrose C6 grants +20% cryo_bonus to allies")

    # 3f. Mizuki C6: party stellar crit (part 1) + crit from flat EM (part 2).
    mz = _run_mizuki_c6_check()
    c0, c6 = mz[0], mz[6]
    if abs(c6["stellar_cr"] - 0.10) > 1e-9 or abs(c6["stellar_cd"] - 0.20) > 1e-9:
        failures.append(f"Mizuki C6 stellar crit is {c6['stellar_cr']}/{c6['stellar_cd']}, "
                        f"expected 0.10/0.20")
    elif verbose:
        print("[OK] Mizuki C6 grants +10% stellar CR / +20% stellar CD during DDS")
    if abs(c0["stellar_cr"]) > 1e-9 or abs(c0["stellar_cd"]) > 1e-9:
        failures.append("Mizuki stellar crit applies below C6")
    elif verbose:
        print("[OK] Mizuki stellar crit is C6-gated")

    want_cr = min(0.0004 * max(c6["flat_em"] - 500.0, 0.0), 0.20)
    want_cd = min(0.0016 * max(c6["flat_em"] - 500.0, 0.0), 0.80)
    if (abs((c6["CR"] - c0["CR"]) - want_cr) > 1e-9
            or abs((c6["CD"] - c0["CD"]) - want_cd) > 1e-9):
        failures.append(
            f"Mizuki C6 crit-from-EM is {c6['CR'] - c0['CR']:.4f}/{c6['CD'] - c0['CD']:.4f}, "
            f"expected {want_cr:.4f}/{want_cd:.4f} at flat EM {c6['flat_em']:.1f}")
    elif verbose:
        print(f"[OK] Mizuki C6 crit-from-EM = {want_cr:.3%}/{want_cd:.3%} "
              f"at flat EM {c6['flat_em']:.1f}")

    # 3h. Weapons phase 1: permanent stats + conditional passives.
    wp = _run_weapon_check()
    weapon_checks = [
        (abs(wp["widsith_atk"] - 510.0) <= 1e-6,
         f"The Widsith base ATK is {wp['widsith_atk']}, expected 510"),
        (abs(wp["widsith_cd"] - 0.551) <= 1e-6,
         f"The Widsith crit DMG is {wp['widsith_cd']}, expected 0.551"),
        (abs(wp["sunny_em"] - 265.0) <= 1e-6,
         f"Sunny Morning Sleep-In EM is {wp['sunny_em']}, expected 265"),
        (abs(wp["jade_cr"] - 0.368) <= 1e-6,
         f"Sacrificial Jade CR is {wp['jade_cr']}, expected 0.368"),
        (abs(wp["starcaller_em"] - 465.0) <= 1e-6,
         f"Starcaller's Watch EM is {wp['starcaller_em']}, expected 465 at R5"),
        (wp["key_variant"] == "The Widsith (Average)",
         f"weapon key for the Widsith variant is {wp['key_variant']!r}"),
        (wp["key_suffixed"] == "Silver Light",
         f"weapon key for 'Silver Light (R5)' is {wp['key_suffixed']!r}"),
        (wp["widsith_on_early"], "The Widsith never procced on taking the field"),
        (not wp["widsith_on_mid"], "The Widsith re-procced inside its 30s cooldown"),
        (wp["widsith_on_late"], "The Widsith did not proc again after the 30s cooldown"),
        # The flag delta includes Mizuki kit knock-ons: the roll EM feeds her
        # flat-EM basis, so her DDS 10% share adds on top of the direct 160.
        (abs((wp["widsith_em"] or 0.0) - 160.0 * 1.10) <= 1e-6,
         f"Widsith EM roll is {wp['widsith_em']}, expected 176 (160 + 10% DDS share) at R5"),
        (abs((wp["widsith_atk_pct"] or 0.0) - 0.40) <= 1e-6,
         f"Widsith ATK% roll is {wp['widsith_atk_pct']}, expected 0.40 at R5"),
        # Mizuki C2 adds 0.04% of her FLAT EM to Cryo bonus; the roll 160 EM is
        # part of that basis now, so the delta gains 0.0004 * 160 = 0.064.
        (abs((wp["widsith_cryo"] or 0.0) - (0.32 + 0.0004 * 160.0)) <= 1e-6,
         f"Widsith elemental roll is {wp['widsith_cryo']}, expected 0.384 (0.32 + C2) at R5"),
        (wp["jade_on_early"], "Sacrificial Jade did not start active"),
        (wp["jade_off_onfield"], "Sacrificial Jade stayed active after 10s on-field"),
        (wp["jade_on_after_bench"], "Sacrificial Jade did not return after 5s off-field"),
        # 40 direct + 10% DDS share now that the Jade EM feeds Mizuki basis.
        (abs((wp["jade_em"] or 0.0) - 40.0 * 1.10) <= 1e-6,
         f"Sacrificial Jade EM is {wp['jade_em']}, expected 44 (40 + 10% DDS share) at R1"),
        (abs((wp["jade_hp_pct"] or 0.0) - 0.32) <= 1e-6,
         f"Sacrificial Jade HP% is {wp['jade_hp_pct']}, expected 0.32 at R1"),
        (wp["sunny_swirl_on"], "Sunny Morning swirl window never opened"),
        (wp["sunny_skill_on"], "Sunny Morning skill window never opened"),
        (wp["sunny_burst_on"], "Sunny Morning burst window never opened"),
        (wp["sunny_swirl_long_enough"], "Sunny Morning swirl window died before 6s"),
        (wp["sunny_skill_long_enough"], "Sunny Morning skill window died before 9s"),
        (wp["sunny_burst_long_enough"], "Sunny Morning burst window died before 30s"),
        (wp["sunny_swirl_off"], "Sunny Morning swirl window outlived its 6s"),
        (wp["sunny_skill_off"], "Sunny Morning skill window outlived its 9s"),
        (wp["sunny_burst_off"], "Sunny Morning burst window outlived its 30s"),
        (abs((wp["sunny_swirl_em"] or 0.0) - 120.0) <= 1e-6,
         f"Sunny swirl EM is {wp['sunny_swirl_em']}, expected 120 at R1"),
        (abs((wp["sunny_skill_em"] or 0.0) - 96.0) <= 1e-6,
         f"Sunny skill EM is {wp['sunny_skill_em']}, expected 96 at R1"),
        (abs((wp["sunny_burst_em"] or 0.0) - 32.0) <= 1e-6,
         f"Sunny burst EM is {wp['sunny_burst_em']}, expected 32 at R1"),
    ]
    weapon_failures = [msg for ok, msg in weapon_checks if not ok]
    failures.extend(weapon_failures)
    if not weapon_failures and verbose:
        print("[OK] weapons phase 1: stats resolve + Widsith/Jade/Sunny windows behave")

    # 3i. Weapons phase 2: composition stats, periodic stacks, next-char proc.
    wp2 = _run_weapon_phase2_check()
    phase2_checks = [
        (wp2["atfd_mixed"] == (64.0, 0.52, 0.0, 48.0),
         f"ATFD mixed party gave {wp2['atfd_mixed']}, expected (64.0, 0.52, 0.0, 48.0)"),
        (wp2["atfd_all_diff"] == (0.0, 0.78, 0.0, 48.0),
         f"ATFD all-different party gave {wp2['atfd_all_diff']}, "
         f"expected (0.0, 0.78, 0.0, 48.0)"),
        (wp2["atfd_all_same"] == (128.0, 0.0, 0.0, 48.0),
         f"ATFD all-same party gave {wp2['atfd_all_same']}, "
         f"expected (128.0, 0.0, 0.0, 48.0)"),
        (wp2["atfd_idempotent"],
         "A Thousand Floating Dreams party stats are not idempotent"),
        (wp2["jade_mixed"] == (128.0, 0.0, 0.12, 0.0),
         f"Jade Vista mixed party gave {wp2['jade_mixed']}, expected (128.0, 0.0, 0.12, 0.0)"),
        (wp2["jade_pair"] == (128.0, 0.0, 0.0, 0.0),
         f"Jade Vista same-element party gave {wp2['jade_pair']}, "
         f"expected (128.0, 0.0, 0.0, 0.0)"),
        (wp2["evenstar_stacks_at"] == [1, 2, 1],
         f"Evenstar stack timeline is {wp2['evenstar_stacks_at']}, expected [1, 2, 1]"),
        (wp2["evenstar_self_one"] is not None
         and abs(wp2["evenstar_self_one"] - wp2["evenstar_want_one"]) <= 1e-6,
         f"Evenstar holder ATK is {wp2['evenstar_self_one']}, expected {wp2['evenstar_want_one']}"),
        (wp2["evenstar_self_two"] is not None
         and abs(wp2["evenstar_self_two"] - wp2["evenstar_want_two"]) <= 1e-6,
         f"Evenstar 2-stack ATK is {wp2['evenstar_self_two']}, expected {wp2['evenstar_want_two']}"),
        (wp2["evenstar_ally_one"] is not None
         and abs(wp2["evenstar_ally_one"] - wp2["evenstar_ally_want"]) <= 1e-6,
         f"Evenstar party ATK is {wp2['evenstar_ally_one']}, expected {wp2['evenstar_ally_want']}"),
        (wp2["ttds_on"], "Thrilling Tales never procced"),
        (wp2["ttds_only_target"],
         "Thrilling Tales landed on someone other than the incoming character"),
        (wp2["ttds_off_after_cd"], "Thrilling Tales procced again inside its 20s cooldown"),
        (abs((wp2["ttds_atk_pct"] or 0.0) - 0.24) <= 1e-6,
         f"TTDS ATK% is {wp2['ttds_atk_pct']}, expected 0.24 at R1"),
        (wp2["starsealed_on"], "Starsealed Edict window never opened"),
        (wp2["starsealed_opens_at_cast"],
         "Starsealed Edict window did not open on the skill CAST hit"),
        (wp2["starsealed_max_stacks"] >= 1, "Starsealed Edict never gained a swirl stack"),
        (wp2["starsealed_off_tail"], "Starsealed Edict window outlived its 20s"),
        # 96 direct + 10% DDS share (the window EM feeds Mizuki flat-EM basis).
        (abs((wp2["starsealed_const_em"] or 0.0) - 96.0 * 1.10) <= 1e-6,
         f"Starsealed constant EM is {wp2['starsealed_const_em']}, expected 105.6 (96 + 10% DDS share) at R5"),
        (wp2["starsealed_stack_em"] is not None
         and abs(wp2["starsealed_stack_em"] - wp2["starsealed_want_stack_em"]) <= 1e-6,
         f"Starsealed stack EM is {wp2['starsealed_stack_em']}, "
         f"expected {wp2['starsealed_want_stack_em']}"),
    ]
    phase2_failures = [msg for ok, msg in phase2_checks if not ok]
    failures.extend(phase2_failures)
    if not phase2_failures and verbose:
        print("[OK] weapons phase 2: ATFD composition + Evenstar/TTDS/Starsealed behave")

    # 3j. Weapons phase 3: permanents + stacks/sigils/windows.
    wp3 = _run_weapon_phase3_check()
    phase3_checks = [
        (wp3["azurelight_atk_pct"] == 0.48,
         f"Azurelight ATK% is {wp3['azurelight_atk_pct']}, expected 0.48 at R5"),
        (wp3["aquila_atk_pct"] == 0.40,
         f"Aquila Favonia ATK% is {wp3['aquila_atk_pct']}, expected 0.40 at R5"),
        (wp3["aquila_phys"] == 0.413,
         f"Aquila Favonia physical bonus is {wp3['aquila_phys']}, expected 0.413"),
        (wp3["sacbow_er"] == 0.306,
         f"Sacrificial Bow ER is {wp3['sacbow_er']}, expected 0.306"),
        (wp3["sacbow_atk_pct"] == 0.0,
         f"Sacrificial Bow grants ATK% ({wp3['sacbow_atk_pct']}), expected none"),
        (wp3["elegy_weapon_em"] == 120.0,
         f"Elegy permanent EM is {wp3['elegy_weapon_em']}, expected 120 at R5"),
        (wp3["whitlake_max_stacks"] == 3,
         f"Whitelake reached {wp3['whitlake_max_stacks']} stacks, expected 3"),
        (wp3["whitlake_expired"],
         "Whitelake stacks did not expire 8s after the last skill hit"),
        (abs((wp3["whitlake_stellar_cd"] or 0.0) - 1.10) <= 1e-6,
         f"Whitelake 3-stack stellar crit is {wp3['whitlake_stellar_cd']}, "
         f"expected 1.10 at R5"),
        (abs(wp3["whitlake_plain_cd"] or 0.0) <= 1e-9,
         f"Whitelake leaked into STANDARD crit dmg ({wp3['whitlake_plain_cd']})"),
        (wp3["finale_on"], "Finale Of The Deep never procced"),
        (abs((wp3["finale_atk_pct"] or 0.0) - 0.24) <= 1e-6,
         f"Finale ATK% is {wp3['finale_atk_pct']}, expected 0.24 at R5"),
        (wp3["finale_expired"], "Finale Of The Deep window outlived its 15s"),
        (wp3["breezeborne_on"], "Breezeborne Refrain never triggered"),
        (abs((wp3["breezeborne_party_stellar"] or 0.0) - 0.48) <= 1e-6,
         f"Breezeborne party stellar bonus is {wp3['breezeborne_party_stellar']}, "
         f"expected 0.48 at R5"),
        (wp3["breezeborne_no_sigils_while_on"],
         "Breezeborne gained sigils during its own buff"),
        (wp3["elegy_on"], "Elegy for the End never triggered"),
        (abs((wp3["elegy_party_atk"] or 0.0) - 0.40) <= 1e-6,
         f"Elegy party ATK% is {wp3['elegy_party_atk']}, expected 0.40 at R5"),
        (abs((wp3["elegy_party_em"] or 0.0) - 200.0) <= 1e-6,
         f"Elegy party EM is {wp3['elegy_party_em']}, expected 200 at R5"),
        (wp3["elegy_lockout"], "Elegy gained sigils inside its 20s lockout"),
        (bool(wp3["newbough_ramp"]) and wp3["newbough_ramp"][0] == 1,
         f"New Bough did not start at 1 stack ({wp3['newbough_ramp']})"),
        (wp3["newbough_max"] == 3,
         f"New Bough reached {wp3['newbough_max']} stacks, expected 3"),
        (wp3["silverdawn_on"], "Silverdawn never triggered"),
        (wp3["silverdawn_max_ext"] >= 1,
         f"Silverdawn gained {wp3['silverdawn_max_ext']} extensions, expected >= 1"),
        (abs((wp3["silverdawn_stellar_cd"] or 0.0) - 0.88) <= 1e-6,
         f"Silverdawn stellar crit is {wp3['silverdawn_stellar_cd']}, "
         f"expected 0.88 at R5"),
        (abs(wp3["silverdawn_plain_cd"] or 0.0) <= 1e-9,
         f"Silverdawn leaked into STANDARD crit dmg ({wp3['silverdawn_plain_cd']})"),
        (wp3["rainbow_onfield_never_on"],
         "Rain Bow armed from an on-field hit by its own holder"),
        (wp3["rainbow_opens"],
         f"Rain Bow never armed from an off-field hit "
         f"({wp3['rainbow_paws']} Icy Paw hits seen)"),
        (wp3["rainbow_first_paw_off"],
         "the Icy Paw that opens the Rain Bow window buffed itself"),
        (wp3["rainbow_refreshes"],
         "Rain Bow did not refresh on a later off-field hit"),
        (wp3["rainbow_expires"], "Rain Bow window outlived its 8s"),
        (abs((wp3["rainbow_atk_pct"] or 0.0) - 0.28) <= 1e-6,
         f"Rain Bow ATK% is {wp3['rainbow_atk_pct']}, expected 0.28 at R1"),
        (wp3["bow_ui"] == [],
         f"bows missing from the UI weapon catalogue: {wp3['bow_ui']}"),
    ]
    phase3_failures = [msg for ok, msg in phase3_checks if not ok]
    failures.extend(phase3_failures)
    if not phase3_failures and verbose:
        print("[OK] weapons phase 3: permanents + Whitelake/Finale/Breeze/Elegy/"
              "NewBough/Silverdawn/RainBow behave")

    # 3j2. Sacrificial weapons: guaranteed element skill-CD reset + its audit row.
    sac = _run_sacrificial_check()
    sacrificial_checks = [
        (sac["frag_icds"] == [30.0, 26.0, 22.0, 19.0, 16.0],
         f"Sacrificial Fragments ICDs are {sac['frag_icds']}"),
        (sac["bow_icds"] == [30.0, 26.0, 22.0, 19.0, 16.0],
         f"Sacrificial Bow ICDs are {sac['bow_icds']}"),
        (sac["frag_label"] == "Sac Frag proc",
         f"Sacrificial Fragments row label is {sac['frag_label']!r}"),
        (sac["bow_label"] == "Sac Bow proc",
         f"Sacrificial Bow row label is {sac['bow_label']!r}"),
        (sac["other_weapon"] == (None, None),
         f"a non-Sacrificial weapon reports a reset passive: {sac['other_weapon']}"),
        (sac["no_stat_leak"], "the skill-CD reset block leaked into initial_stats"),
        (abs(sac["frag_atk"] - 454.0) <= 1e-6,
         f"Sacrificial Fragments base ATK is {sac['frag_atk']}, expected 454"),
        (abs(sac["frag_em"] - 221.0) <= 1e-6,
         f"Sacrificial Fragments EM is {sac['frag_em']}, expected 221"),
        (sac["recast_error"] is None,
         f"a proc did not allow the recast inside the skill CD: {sac['recast_error']}"),
        (sac["proc_count"] == 1,
         f"{sac['proc_count']} proc rows for one cast, expected 1"),
        (sac["proc_times"] == [0.301],
         f"proc landed at {sac['proc_times']}, expected [0.301]"),
        (sac["proc_label"] == "Sac Frag proc" and sac["proc_owner"] == "Mizuki"
         and sac["proc_active"] == "Mizuki",
         f"proc row shape is {sac['proc_label']!r}/{sac['proc_owner']!r}/"
         f"{sac['proc_active']!r}"),
        (sac["proc_weapon"] == "Sacrificial Fragments",
         f"proc row names the weapon {sac['proc_weapon']!r}"),
        (sac["proc_no_damage"], "the proc row carries damage numbers"),
        (sac["proc_follows_skill_hit"],
         "a proc row is not placed after the skill hit that caused it"),
        (sac["no_weapon_error"] == ("Mizuki", 15.301),
         f"without the weapon the clash is {sac['no_weapon_error']}, expected 15.301"),
        (sac["third_cast_error"] == ("Mizuki", "Mizuki Skill [Pullout]", 17.051),
         f"the third cast reports {sac['third_cast_error']}, expected 17.051"),
        (sac["r5_error"] is None,
         f"R5 should cover the 30.301s cast: {sac['r5_error']}"),
        (sac["r5_procs"] == [0.301, 17.801],
         f"R5 procs are {sac['r5_procs']}, expected [0.301, 17.801]"),
        (sac["r4_error"] == ("Mizuki", "Mizuki Skill [Pullout]", 32.801),
         f"R4's 19s ICD should miss the 17.801s proc: {sac['r4_error']}"),
        (sac["r4_procs"] == [],
         f"the refused R4 run still placed proc rows: {sac['r4_procs']}"),
        (sac["offfield_error"] is None,
         f"the off-field probe refused to evaluate: {sac['offfield_error']}"),
        (sac["offfield_procs"] == 0,
         f"an off-field skill hit produced {sac['offfield_procs']} proc rows"),
        # The burst's CD is 14.25s (15.0 * 0.95, the 2-Anemo party buff), so the
        # second cast at 1.751s is refused until 14.551s. A burst is not skill
        # damage, so it never procs the Sacrificial passive (checked below).
        (sac["burst_error"] == ("Mizuki", "Mizuki Burst", 14.551),
         f"a burst cast is not cooldown-checked: {sac['burst_error']}"),
        (sac["burst_procs"] == 0,
         f"a burst produced {sac['burst_procs']} proc rows (burst is not skill damage)"),
        (sac["tail_error"] is None,
         f"the tail proc did not legalise the 21.5s cast: {sac['tail_error']}"),
        (sac["tail_procs"] == [0.301, 16.869],
         f"tail procs are {sac['tail_procs']}, expected [0.301, 16.869]"),
        (sac["tail_next_error"] == ("Mizuki", "Mizuki Skill [Pullout]", 36.5),
         "a tail tick that eats the ICD must leave the next rotation without a "
         f"reset (got {sac['tail_next_error']})"),
        (sac["bow_rows"] == 1 and sac["bow_row_label"] == "Sac Bow proc"
         and sac["bow_row_owner"] == "Diona",
         f"Sacrificial Bow rows are {sac['bow_rows']}/{sac['bow_row_label']!r}/"
         f"{sac['bow_row_owner']!r}"),
    ]
    sacrificial_failures = [msg for ok, msg in sacrificial_checks if not ok]
    failures.extend(sacrificial_failures)
    if not sacrificial_failures and verbose:
        print("[OK] Sacrificial weapons: guaranteed skill-CD reset, ICD table, "
              "on-field/skill gating and the ICD-stealing tail behave")

    # 3j3. Cooldown families: one in-game button, one cooldown.
    families = _run_cooldown_family_check()
    family_checks = [
        (families["all_have_family"], "an ability has no cooldown_family"),
        (families["mizuki_forms_share"],
         "Mizuki's two skill forms do not share the ('Mizuki', 'skill') key"),
        (families["diona_forms_share"],
         "Diona's tap/hold do not share the ('Diona', 'skill') key"),
        (families["odette_split"],
         "Odette's cast and recast must keep separate cooldown families"),
        (families["characters_scoped"],
         "Mizuki's and Diona's 'skill' families collide across characters"),
        (families["aether_variants_share"],
         "the two Aether burst variants do not share ('Aether', 'burst')"),
        (families["mizuki_mixed_error"] == ("Mizuki", "Mizuki Skill [Standard]", 14.551),
         "pullout then standard reports "
         f"{families['mizuki_mixed_error']}, expected a clash until 14.551"),
        (families["odette_chain_error"] is None,
         f"Odette's cast -> recast was refused: {families['odette_chain_error']}"),
        (families["diona_tap_then_hold"] is None,
         "Diona's tap (6s) blocks her hold at 7.66s: "
         f"{families['diona_tap_then_hold']}"),
        (families["diona_hold_then_tap"] == ("Diona", "Diona Skill [Tap]", 14.91),
         "Diona's hold then tap reports "
         f"{families['diona_hold_then_tap']}, expected a clash until 14.91"),
        (len(families["preflight_mizuki"]) == 1
         and "14.551" in families["preflight_mizuki"][0],
         "the pre-flight does not report the mixed Mizuki forms: "
         f"{families['preflight_mizuki']}"),
        (families["preflight_odette"] == [],
         "the pre-flight refuses Odette's cast -> recast: "
         f"{families['preflight_odette']}"),
        (families["preflight_diona_ok"] == [],
         "the pre-flight refuses Diona's legal tap -> hold: "
         f"{families['preflight_diona_ok']}"),
        (len(families["preflight_diona_bad"]) == 1
         and "14.910" in families["preflight_diona_bad"][0],
         "the pre-flight misses Diona's hold -> tap clash: "
         f"{families['preflight_diona_bad']}"),
    ]
    family_failures = [msg for ok, msg in family_checks if not ok]
    failures.extend(family_failures)
    if not family_failures and verbose:
        print("[OK] Cooldown families: shared skill forms, Odette's split, the "
              "previous-cast duration rule and pre-flight parity behave")

    # 3j4. Stocked charges: Sucrose's 2 skill casts.
    charges = _run_charge_check()
    charge_checks = [
        (charges["sucrose_max"] == 2,
         f"Sucrose's skill stocks {charges['sucrose_max']} charges, expected 2"),
        (charges["stocked"] == {"Sucrose Skill": 2},
         f"unexpected stocked abilities: {charges['stocked']}"),
        (charges["family_conflicts"] == [],
         f"cooldown families declare conflicting capacities: {charges['family_conflicts']}"),
        (charges["pool_start"] == (2, None),
         f"a fresh 2-charge pool starts at {charges['pool_start']}"),
        (charges["pool_first"] is None and charges["pool_after_first"] == (1, 15.25),
         f"the first spend leaves {charges['pool_after_first']}, expected (1, 15.25)"),
        (charges["pool_second"] is None,
         f"the second charge is not castable: {charges['pool_second']}"),
        (charges["pool_third"] == 15.25,
         f"the third cast waits until {charges['pool_third']}, expected 15.25"),
        (charges["pool_at_ready"] is None
         and charges["pool_after_ready"] == (1, 29.5),
         f"the recharge at 15.25 leaves {charges['pool_after_ready']}, expected (1, 29.5)"),
        (charges["pool_empty_again"] == 29.5,
         f"the next cast waits until {charges['pool_empty_again']}, expected 29.5"),
        (charges["pool_granted"] is None and charges["pool_after_grant"] == (1, 34.25),
         f"a granted charge leaves {charges['pool_after_grant']}, expected (1, 34.25)"),
        (charges["pool_grant_full"] is None,
         f"granting on a full pool started a timer: {charges['pool_grant_full']}"),
        (charges["pool_clamp_low"] == 0,
         f"a charge went below zero: {charges['pool_clamp_low']}"),
        (charges["pool_clamp_high"] == (1, None),
         f"advance over-filled the pool: {charges['pool_clamp_high']}"),
        (charges["two_casts"] is None,
         f"two charges 1s apart were refused: {charges['two_casts']}"),
        (charges["third_cast"] == ("Sucrose", "Sucrose Skill", 15.25),
         "the third cast reports "
         f"{charges['third_cast']}, expected a wait until 15.25 (from the first spend)"),
        (charges["late_cast"] is None,
         f"the cast after the recharge was refused: {charges['late_cast']}"),
        (charges["fourth_cast"] == ("Sucrose", "Sucrose Skill", 29.5),
         "the following cast reports "
         f"{charges['fourth_cast']}, expected a wait until 29.5"),
        (len(charges["preflight_third"]) == 1
         and "15.250" in charges["preflight_third"][0],
         f"the pre-flight misses the third-cast wait: {charges['preflight_third']}"),
        (charges["preflight_late"] == [],
         f"the pre-flight refuses the legal late cast: {charges['preflight_late']}"),
    ]
    charge_failures = [msg for ok, msg in charge_checks if not ok]
    failures.extend(charge_failures)
    if not charge_failures and verbose:
        print("[OK] Ability charges: Sucrose stocks 2, the first spend starts the "
              "timer, procs hand one back and the pre-flight agrees")

    # 3j3. Mizuki's skill: one ability per form, cut by her own swap-out.
    intr = _run_skill_interrupt_check()
    window_counts = {key: value["count"] for key, value in intr["windows"].items()}
    window_lasts = {key: value["last"] for key, value in intr["windows"].items()}
    interrupt_checks = [
        (intr["abilities"] == ["Charged Attack", "Mizuki Burst",
                               "Mizuki Skill [Pullout]", "Mizuki Skill [Standard]", "N1"],
         f"Mizuki's abilities are {intr['abilities']}"),
        (intr["both_interruptible"],
         "a skill form is not flagged interrupt_on_swap_out"),
        (intr["burst_not_interruptible"], "the burst is flagged interruptible"),
        (intr["pullout_delays"] == [0.0, 0.929, 1.619, 2.639, 3.3, 3.99, 4.8, 5.49,
                                    6.269, 6.989, 7.679, 8.489, 9.179, 9.869],
         f"the pullout timings moved: {intr['pullout_delays']}"),
        (intr["standard_delays"] == [0.0, 0.929, 1.619, 2.429, 3.09, 3.78, 4.59, 5.28,
                                     6.059, 6.779, 7.469, 8.279, 8.969, 9.659],
         f"the standard timings are {intr['standard_delays']}"),
        (intr["same_app_ticks"], "the two forms apply Anemo on different hits"),
        (intr["standard_tail_shifted"],
         "the standard's tail did not move with its Tick3"),
        (abs(intr["standard_mean_gap"] - 0.743) <= 2e-3,
         f"the standard's mean gap is {intr['standard_mean_gap']}, expected ~0.743"),
        (intr["standard_tick3_before_prep"] and intr["pullout_tick3_after_prep"],
         "the 3rd Anemo application is not on the expected side of the 2.5s nuke CD"),
        (intr["rule"] == [2, 3, 4, 4],
         f"interrupted_hit_count is {intr['rule']}, expected [2, 3, 4, 4]"),
        (window_counts == {"1 nuke": 3, "2 nukes": 6, "3 nukes": 10,
                           "4 nukes": 14, "burst": 13},
         f"per-window hit counts are {window_counts}"),
        (window_lasts == {"1 nuke": 1.92, "2 nukes": 4.291, "3 nukes": 7.29,
                          "4 nukes": 10.17, "burst": 9.48},
         f"the windows' last hits are {window_lasts}"),
        (all(value["last_off_field"] for value in intr["windows"].values()),
         "a window's last hit was resolved on field (it is the in-air tick)"),
        (intr["long_window_hits"] == 14,
         f"a 14s window kept {intr['long_window_hits']} hits, expected all 14"),
        (not intr["standard_used_by_preset"],
         "a preset sequence plays the standard form (it is a catalogue stand-in)"),
    ]
    interrupt_failures = [msg for ok, msg in interrupt_checks if not ok]
    failures.extend(interrupt_failures)
    if not interrupt_failures and verbose:
        print("[OK] Mizuki skill forms: pullout/standard timings, swap-out interrupt, "
              "per-window hit counts (3/6/10/14, burst 13) and the in-air tick")

    # 3j4. The results audit table: numeric values (headers sort by value) + display.
    tbl = _run_table_format_check()
    table_checks = [
        (tbl["time_dtype"] == "float64" and tbl["dmg_dtype"] == "float64",
         f"audit dtypes are time={tbl['time_dtype']}, damage={tbl['dmg_dtype']}"),
        (tbl["aura_dtype"] == "float64" and tbl["app_dtype"] == "float64",
         f"the aura / app gauges are {tbl['aura_dtype']} / {tbl['app_dtype']}"),
        (tbl["text_columns"] == ["Active", "Owner", "Action", "Reaction"],
         f"the identity columns are {tbl['text_columns']}"),
        (not tbl["text_numeric"],
         f"numeric audit columns are still text: {tbl['text_numeric']}"),
        (tbl["buff_dtypes"] == ["Int64", "boolean"],
         f"buff column dtypes are {tbl['buff_dtypes']}"),
        (tbl["cast_rows"] == 0, "CAST marker rows leaked into the results table"),
        (tbl["sortable"], "an audit column does not sort by value"),
        (not tbl["empty_text"],
         "the engine's '-'/'None' sentinels still reach the table as text: "
         + ", ".join("%s=%d" % pair for pair in tbl["empty_text"])),
        (tbl["placeholder"],
         "the results table no longer sets placeholder='-' (the one rule that "
         "renders every missing cell)"),
        (tbl["inactive_rule"] == [True, True, False, True, True, False, True, True, True],
         f"the stack on/off rule misclassifies values: {tbl['inactive_rule']}"),
        (tbl["stack_zero_css"].endswith("color: #64748b"),
         f"an empty stack is not greyed: {tbl['stack_zero_css']!r}"),
        (tbl["stack_on_css"].endswith("color: #86efac; font-weight: 600"),
         f"a filled stack is not highlighted: {tbl['stack_on_css']!r}"),
        (tbl["flag_css"] == tbl["base_css"],
         f"a boolean flag is still painted: {tbl['flag_css']!r}"),
        (tbl["time_format"] == "%.3f",
         f"the audit time format is {tbl['time_format']!r}, expected '%.3f'"),
        (tbl["aura_format"] == "%.2f U" and tbl["app_format"] == "%.0f U",
         f"the gauge formats are {tbl['aura_format']!r} / {tbl['app_format']!r}"),
        # The pinned columns are a UI choice: Time/Active/Owner/Action stay fixed at the
        # left so the rest of the audit columns scroll under them. This test does not
        # constrain which columns are pinned.
        ({"Time (s)", "Aura", "CV", "Base DMG", "Quills", "Elev Mult",
          "Effective Avg DMG"} <= set(tbl["help_columns"]),
         f"missing header tooltips: {tbl['help_columns']}"),
        (not tbl["time_leftovers"],
         "1- or 2-decimal time formats are still in the UI: "
         + ", ".join(tbl["time_leftovers"])),
    ]
    table_failures = [msg for ok, msg in table_checks if not ok]
    failures.extend(table_failures)
    if not table_failures and verbose:
        print(f"[OK] audit table: {tbl['rows']} rows, numeric dtypes sort by value, "
              f"missing cells come from placeholder='-', only stack counters are "
              f"painted; column_config formats the fixed columns and "
              f"documents {len(tbl['help_columns'])} headers")

    # 3k. Artifact rare stats: data + damage yes, card no.
    art = _run_artifact_stat_check()
    artifact_checks = [
        (art["cryo_bonus"] == 0.20,
         f"artifact cryo_bonus is {art['cryo_bonus']}, expected 0.20"),
        (art["skill_bonus"] == 0.10,
         f"artifact skill_bonus is {art['skill_bonus']}, expected 0.10"),
        (art["burst_bonus"] == 0.15,
         f"artifact burst_bonus is {art['burst_bonus']}, expected 0.15"),
        (art["stellar_bonus"] == 0.30,
         f"artifact stellar_bonus is {art['stellar_bonus']}, expected 0.30"),
        (art["stellar_crit_dmg"] == 0.40,
         f"artifact stellar_crit_dmg is {art['stellar_crit_dmg']}, expected 0.40"),
        (abs(art["crit_rate"] - 0.15) <= 1e-9,
         f"artifact crit_rate is {art['crit_rate']}, expected 0.15 (base 0.05 + 0.10)"),
        (abs(art["er"] - 1.25) <= 1e-9,
         f"artifact ER is {art['er']}, expected 1.25 (1.0 + 0.25)"),
        (art["card_leaks"] == [],
         f"rare artifact stats leaked onto the card: {art['card_leaks']}"),
        (not art["card_stellar"], "stellar_bonus leaked onto the card"),
        (not art["card_skill_burst"], "skill/burst bonus leaked onto the card"),
        (abs(art["std_skill_mult"] - 1.30) <= 1e-9,
         f"standard skill bonus_mult is {art['std_skill_mult']}, expected 1.30 "
         f"(cryo 0.20 + skill 0.10)"),
        (abs(art["std_cryo_burst_mult"] - 1.35) <= 1e-9,
         f"standard cryo burst bonus_mult is {art['std_cryo_burst_mult']}, expected 1.35"),
        (abs(art["std_anemo_burst_mult"] - 1.15) <= 1e-9,
         f"standard anemo burst bonus_mult is {art['std_anemo_burst_mult']}, expected 1.15"),
        (abs(art["std_crit_absolute"] - art["std_crit_expected"]) <= 1e-9,
         "standard crit picked up stellar_crit_dmg"),
        (art["stellar_ignores_std"],
         "stellar damage picked up a standard-only artifact bonus"),
        (art["stellar_uses_bonus"], "stellar damage ignored stellar_bonus"),
        (art["stellar_cd"] == 0.40,
         f"stellar crit dmg is {art['stellar_cd']}, expected 0.40"),
        (art["vv_anemo"] == 0.15,
         f"Viridescent Venerer anemo_bonus is {art['vv_anemo']}, expected 0.15"),
        (art["vv_stellar"] == 0.20,
         f"Viridescent Venerer stellar_bonus is {art['vv_stellar']}, expected 0.20"),
        (art["noblesse_burst"] == 0.20,
         f"Noblesse burst_bonus is {art['noblesse_burst']}, expected 0.20"),
    ]
    artifact_failures = [msg for ok, msg in artifact_checks if not ok]
    failures.extend(artifact_failures)
    if not artifact_failures and verbose:
        print("[OK] artifact rare stats reach the data + damage, never the card")

    # 3l. Artifact set buffs (phase 1).
    af = _run_artifact_phase1_check()
    artifact_buff_checks = [
        (af["instructor_on"], "Instructor never activated"),
        (abs((af["instructor_em"] or 0.0) - 120.0) <= 1e-6,
         f"Instructor EM is {af['instructor_em']}, expected 120"),
        (af["instructor_off_late"],
         "Instructor window outlived 8s / refreshed from an off-field swirl"),
        (af["gilded_on"], "Gilded Dreams never activated"),
        (abs((af["gilded_atk"] or 0.0) - 0.14) <= 1e-6,
         f"Gilded Dreams ATK% is {af['gilded_atk']}, expected 0.14 (1 same-element ally)"),
        (abs((af["gilded_em"] or 0.0) - 100.0) <= 1e-6,
         f"Gilded Dreams EM is {af['gilded_em']}, expected 100 (2 different-element allies)"),
        (af["gilded_alive_mid"], "Gilded Dreams window closed before its 8s"),
        (af["gilded_off_late"], "Gilded Dreams window outlived its 8s"),
        (af["noblesse_on"], "Noblesse Oblige never activated"),
        (abs((af["noblesse_atk"] or 0.0) - 0.20) <= 1e-6,
         f"Noblesse party ATK% is {af['noblesse_atk']}, expected 0.20"),
        (af["noblesse_off_late"],
         "Noblesse window was extended by something other than the burst cast"),
        (af["tenacity_on"], "Tenacity Of The Millelith never activated"),
        (abs((af["tenacity_atk"] or 0.0) - 0.20) <= 1e-6,
         f"Tenacity party ATK% is {af['tenacity_atk']}, expected 0.20"),
        (af["tenacity_alive_mid"], "Tenacity window closed before its 3s"),
        (af["tenacity_off_late"], "Tenacity window outlived its 3s"),
        (af["risingwinds_on"], "A Day Carved From Rising Winds never activated"),
        (af["risingwinds_trigger_off"],
         "Rising Winds buffed the hit that armed it (the proc must apply afterwards)"),
        (abs((af["risingwinds_atk"] or 0.0) - 0.25) <= 1e-6,
         f"Rising Winds ATK% is {af['risingwinds_atk']}, expected 0.25"),
        (abs(af["risingwinds_not_party"] or 0.0) <= 1e-12,
         f"Rising Winds leaked onto a party member ({af['risingwinds_not_party']})"),
        (af["scarlet_on"], "Scarlet Proof never activated"),
        (abs((af["scarlet_cr"] or 0.0) - 0.16) <= 1e-6,
         f"Scarlet Proof crit rate is {af['scarlet_cr']}, expected 0.16"),
        (abs((af["scarlet_stellar"] or 0.0) - 0.40) <= 1e-6,
         f"Scarlet Proof stellar bonus is {af['scarlet_stellar']}, expected 0.40"),
        (af["tsaritsa_max_stacks"] == 2,
         f"New Tsaritsa set reached {af['tsaritsa_max_stacks']} stacks, expected 2"),
        (abs((af["tsaritsa_cr"] or 0.0) - 0.20) <= 1e-6,
         f"Tsaritsa cryo crit rate is {af['tsaritsa_cr']}, expected 0.20"),
        (abs((af["tsaritsa_stellar_cr"] or 0.0) - 0.20) <= 1e-6,
         f"Tsaritsa stellar crit rate is {af['tsaritsa_stellar_cr']}, expected 0.20"),
        (not af["tsaritsa_anemo_cr_flag"],
         "Tsaritsa crit rate applied to a non-Cryo hit"),
        (af["tsaritsa_stacks_early"] == 1,
         f"Tsaritsa stacks early were {af['tsaritsa_stacks_early']}, expected 1"),
        (af["tsaritsa_stacks_decayed"],
         "Tsaritsa stacks did not decay after 3s of on-field time"),
    ]
    artifact_buff_failures = [msg for ok, msg in artifact_buff_checks if not ok]
    failures.extend(artifact_buff_failures)
    if not artifact_buff_failures and verbose:
        print("[OK] artifact buffs phase 1: Instructor/Gilded/Noblesse/Tenacity/"
              "RisingWinds/Scarlet/Tsaritsa behave")

    # 3m. Mizuki C2: PHEC bonus from the FLAT EM, anemo/PHEC shred in DDS.
    c2 = _run_mizuki_c2_check()
    c2_checks = [
        (abs((c2["cryo_bonus_2"] or 0.0) - 0.0004 * c2["flat_em_2"]) <= 1e-9,
         f"Mizuki C2 cryo bonus is {c2['cryo_bonus_2']}, expected 0.0004 x "
         f"flat EM ({c2['flat_em_2']})"),
        (abs(c2["cryo_bonus_1"] or 0.0) <= 1e-12,
         f"Mizuki C2 PHEC bonus applied below C2 ({c2['cryo_bonus_1']})"),
        (abs((c2["anemo_shred_2"] or 0.0) - 0.20) <= 1e-9,
         f"Mizuki C2 anemo shred is {c2['anemo_shred_2']}, expected 0.20"),
        (abs((c2["cryo_shred_2"] or 0.0) - 0.20) <= 1e-9,
         f"Mizuki C2 cryo shred is {c2['cryo_shred_2']}, expected 0.20"),
        (abs(c2["anemo_shred_1"] or 0.0) <= 1e-12,
         f"Mizuki C2 shred applied below C2 ({c2['anemo_shred_1']})"),
    ]
    c2_failures = [msg for ok, msg in c2_checks if not ok]
    failures.extend(c2_failures)
    if not c2_failures and verbose:
        print("[OK] Mizuki C2: flat-EM PHEC bonus + anemo/PHEC shred (DDS, C2+)")

    # 3n. Cryo Resonance: 2+ Cryo characters AND a Cryo-affected enemy.
    cr = _run_cryo_resonance_check()
    cr_checks = [
        (cr["two_on"], "Cryo Resonance never activated with 2 Cryo characters"),
        (abs((cr["two_cr"] or 0.0) - 0.15) <= 1e-9,
         f"Cryo Resonance CR is {cr['two_cr']}, expected 0.15"),
        (not cr["one_on"],
         "Cryo Resonance activated with a single Cryo character"),
        (cr["two_first_cryo_state"] == "OFF",
         "Cryo Resonance buffed the hit that APPLIED the aura (it needs a pre-existing aura)"),
        (cr["two_later_on"],
         "Cryo Resonance stayed off after the aura was applied"),
        (cr["two_first_aura"] == "0.00U",
         f"the Aura column shows {cr['two_first_aura']} on the hit that applied the aura "
         f"(it must show the PRE-hit state 0.00U)"),
        (cr["two_first_aura_after"] not in (None, "0.00U"),
         "the post-hit aura was not recorded"),
        (cr["two_later_aura"] not in (None, "0.00U"),
         f"the Aura column did not carry the applied aura to the next hit "
         f"({cr['two_later_aura']})"),
    ]
    cr_failures = [msg for ok, msg in cr_checks if not ok]
    failures.extend(cr_failures)
    if not cr_failures and verbose:
        print("[OK] Cryo Resonance: +15% CR only with 2+ Cryo characters and an "
              "existing aura (not on the applying hit)")

    # 3o. 100% RV / KQM standards: crit is one Crit Value (cv - 1), not 1 + CR*CD.
    rv = _run_rv_mode_check()
    rv_checks = [
        (rv["entry_flag"], "assemble_party did not flag a 100% RV slot"),
        (not rv["manual_entry_flag"], "a Manual slot was flagged as RV"),
        (rv["kqm_label"], "is_rv_mode() ignored the KQM standard label"),
        (not rv["manual_label"], "is_rv_mode() treated 'Manual' as a standard"),
        (not rv["empty_entry"], "is_rv_mode() flagged an empty entry"),
        (rv["collect_rv"],
         "assemble_party() dropped the standard coming from the widget state "
         f"(collect_slot -> {rv['collect_standard']})"),
        ("Aether 100% RV" in (rv["summary"] or ""),
         f"party_rv_summary() is {rv['summary']!r}, expected it to mention Aether"),
        (rv["hits"] >= 2, f"the one-shot Aether rotation produced {rv['hits']} Aether hits"),
        (all(rv[f"flag_{i}"] for i in range(2)),
         "RV hits were not marked rv_mode in the event table"),
        (all(abs(rv[f"mult_{i}"] - rv[f"expected_{i}"]) <= 1e-6 for i in range(2)),
         f"RV crit_mult is {rv['mult_0']}/{rv['mult_1']}, expected the Crit Value "
         f"values {rv['expected_0']}/{rv['expected_1']}"),
        (all(abs(rv[f"mult_{i}"] - rv[f"manual_{i}"]) > 1e-3 for i in range(2)),
         "RV crit_mult still matches 1 + CR*CD"),
        # The aura-applying hit loses Cryo Resonance, the next one keeps it.
        (round((cr.get("two_cr") or 0.0), 4) == 0.15 and rv["reso_0"] == "OFF",
         "RV snapshot still applies Cryo Resonance to the aura-applying hit"),
        (rv["swirls"] > 0, "the RV run produced no stellar swirls"),
        (rv["rv_deterministic"],
         "RV reaction contributors still have crit variance (average != non-crit)"),
        (rv["manual_has_variance"],
         "Manual reaction contributors lost their crit variance"),
    ]
    rv_failures = [msg for ok, msg in rv_checks if not ok]
    failures.extend(rv_failures)
    if not rv_failures and verbose:
        print(f"[OK] 100% RV / KQM: crit_mult {rv['mult_1']} = CV - 1 (cv {rv['cv_1']}) "
              f"instead of 1+CR*CD {rv['manual_1']}; reactions are deterministic")

    # 3q. abilities.py hit catalogue: new hits must register, scale and fit their field.
    hits_cat = _run_hit_catalogue_check()
    hits_checks = [
        (not hits_cat["empty_bindings"],
         "field sequences with no hits (a lost add_ability() call): "
         + ", ".join(hits_cat["empty_bindings"])),
        (not hits_cat["unresolved"],
         "hits whose scaling_key is not in skill_scalings: "
         + ", ".join(hits_cat["unresolved"])),
        (not hits_cat["zero_mv"],
         "hits with a zero motion value: " + ", ".join(hits_cat["zero_mv"])),
        (not hits_cat["duplicates"],
         "duplicate ability/sequence display names: " + ", ".join(hits_cat["duplicates"])),
        (not hits_cat["bad_scaling_keys"],
         "scaling_key must be exactly (character, category, sub ability); the talent "
         "LEVEL is never part of it: " + "; ".join(hits_cat["bad_scaling_keys"])),
        (not hits_cat["talent_crash"],
         "update_ability_talent_level() fails on these abilities (a party that sets "
         "talents would crash): " + "; ".join(hits_cat["talent_crash"])),
        ({"Burst Pullout 4 Nukes", "Skill Pullout 1 Nuke", "Skill Pullout 2 Nukes",
          "Skill Pullout 3 Nukes", "Skill Pullout 4 Nukes"}
         <= set(hits_cat["mizuki_ui"]),
         f"the editor catalogue for Mizuki is {hits_cat['mizuki_ui']}"),
    ]
    hits_failures = [msg for ok, msg in hits_checks if not ok]
    failures.extend(hits_failures)
    if not hits_failures and verbose:
        print(f"[OK] hit catalogue: {hits_cat['sequences']} sequences / "
              f"{hits_cat['abilities']} abilities, every hit scales and fits its field")

    # 3q-bis. Ability hit-timing editor: overrides are spec data, not registry data.
    timing = _run_ability_timing_check()
    timing_checks = [
        (timing["rows"] > 0, "the timing editor has no rows"),
        (timing["order_error"] is not None,
         "an out-of-order timing was accepted"),
        (timing["spec_unchanged_after_error"],
         "a refused timing changed the spec"),
        (timing["error_ability"] and timing["error_names"],
         "the timing error does not name the ability and offending hits"),
        (timing["registry_unchanged"],
         "a timing override leaked into abilities.py"),
        (abs(timing["engine_timing"] - timing["spec_timing"]) <= 1e-9,
         "the engine does not see the edited timing"),
        (timing["band_end"] is not None
         and abs(timing["band_end"] - timing["band_expected"]) <= 1e-6,
         f"the strip band ends at {timing['band_end']}, expected {timing['band_expected']}"),
        (timing["reset"], "Reset did not restore a timing override"),
        (abs(timing["reset_timing"] - 9.869) <= 1e-9,
         f"Reset left {timing['reset_timing']} instead of 9.869"),
        (abs(timing["seed_timing"] - timing["spec_timing"]) <= 1e-9,
         "seeding a saved timing did not apply it"),
        (abs(timing["build_sequence_timing"] - timing["spec_timing"]) <= 1e-9,
         "the build loader did not apply the saved timing"),
        (timing["build_registry_unchanged"],
         "the build loader leaked a timing override into abilities.py"),
        (timing["split_band_start"] is not None
         and abs(timing["split_band_start"] - timing["placement_cast"]) <= 1e-9,
         "the strip band does not start at the cast"),
        (timing["split_first_hit"] is not None
         and abs(timing["split_first_hit"] - (timing["placement_cast"] + 0.2)) <= 1e-6,
         "the first hit did not move relative to the cast"),
        (timing["split_engine_first"] is not None
         and abs(timing["split_engine_first"] - timing["split_first_hit"]) <= 1e-6,
         "the engine and the strip disagree on the first hit"),
        (timing["split_preflight_cast"] is not None
         and abs(timing["split_preflight_cast"] - timing["placement_cast"]) <= 1e-6,
         "the pre-flight cast time is not the press"),
    ]
    timing_failures = [msg for ok, msg in timing_checks if not ok]
    failures.extend(timing_failures)
    if not timing_failures and verbose:
        print(f"[OK] ability timing editor: {timing['rows']} rows, override "
              f"{timing['spec_timing']} / engine {timing['engine_timing']}, "
              f"registry unchanged")

    # 3r. Mizuki's burst: hit register only (BURST damage, no Dreamdrifter leakage).
    mz = _run_mizuki_burst_check()
    mz_checks = [
        (mz["hit_count"] == 9, f"Mizuki's burst has {mz['hit_count']} hits, expected 9"),
        (mz["cast_name"] == "Burst_Cast",
         f"Mizuki's burst cast hit is {mz['cast_name']!r}; it must be 'Burst_Cast' so her "
         f"burst does not enter Dreamdrifter"),
        (mz["all_burst"], "Mizuki's burst hits are not AttackType.BURST"),
        (mz["positive_mv"], "Mizuki's burst has zero-motion hits"),
        (mz["engine_hits"] == 9,
         f"the burst field produced {mz['engine_hits']} hits, expected 9"),
        (mz["engine_cast_name"] == "Burst_Cast",
         f"the engine cast hit is {mz['engine_cast_name']!r}"),
        (not mz["dds_leak"], "Mizuki's burst switched Dreamdrifter ON"),
        (not mz["quill_leak"], "Mizuki's burst picked up VBTD quill damage"),
        (mz["all_damage_positive"], "Mizuki's burst produced a zero-damage hit"),
    ]
    mz_failures = [msg for ok, msg in mz_checks if not ok]
    failures.extend(mz_failures)
    if not mz_failures and verbose:
        print("[OK] Mizuki burst: 9 BURST hits, no Dreamdrifter / quill leakage")

    # 3g. Buff catalogue integrity: buffs.py <-> stats_calc.FLAG_TO_BUFFS.
    cat = _run_buff_catalogue_check()
    if cat["missing"]:
        failures.append("buff dispatch references missing catalogue entries: "
                        + "; ".join(cat["missing"]))
    if cat["unreachable"]:
        failures.append("unreachable buff catalogue entries (not referenced by any "
                        "flag and not declared DORMANT): "
                        + ", ".join(sorted(cat["unreachable"])))
    if cat["malformed"]:
        failures.append("malformed non-constant buff descriptors: "
                        + "; ".join(cat["malformed"]))
    if not (cat["missing"] or cat["unreachable"] or cat["malformed"]) and verbose:
        print(f"[OK] buff catalogue consistent ({cat['referenced']} referenced, "
              f"{cat['dormant']} dormant, {cat['catalogue']} total entries)")

    # 4. Idempotence: display() must not duplicate events after evaluation
    n_before = len(events)
    import io, contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        timeline.display()
    n_after = len(timeline.global_events)
    if n_after != n_before:
        failures.append(f"evaluate_timeline not idempotent: {n_before} -> {n_after} events")
    elif verbose:
        print(f"[OK] idempotence preserved ({n_after} events after display())")

    # 5. Totals for review
    total = sum((e.get("average_damage", 0.0) or 0.0) for e in hit_events)
    if verbose:
        print(f"[INFO] hit_events={len(hit_events)} total_avg_dmg={total:,.1f}")

    # 2o. Anastasya kit: burst buff, A1, A4 jubilee + vortex lifecycle, extra
    #     stellar beat and Triumph arming.
    ana = _run_anastasya_check()
    ana_checks = [
        # Pinned post-nerf kit data (see section 0 of _run_anastasya_check).
        (abs(ana["swirl_mv_base"] - 50.4) <= 1e-9,
         f"Anastasya Palestar Crown Stellar Swirl DMG base is {ana['swirl_mv_base']}, "
         f"expected 50.4 (nerfed from 60.0)"),
        (abs(ana["swirl_mv_lv13"] - 107.1) <= 1e-9,
         f"Anastasya stellar swirl MV at lv13 is {ana['swirl_mv_lv13']}, expected 107.1 "
         f"(50.4 base)"),
        (abs(ana["tap_lv13"] - 251.175) <= 1e-9,
         f"Anastasya Instantaneous Tap DMG at lv13 is {ana['tap_lv13']}, expected 251.175"),
        (abs(ana["extra_stellar_lv13"] - 35.7) <= 1e-9,
         f"Anastasya extra stellar swirl DMG at lv13 is {ana['extra_stellar_lv13']}, "
         f"expected 35.7"),
        (abs(ana["burst_bonus_lv13"] - 0.354) <= 1e-12,
         f"Anastasya burst stellar bonus at lv13 is {ana['burst_bonus_lv13']}, "
         f"expected 0.354 (nerfed from 0.575)"),
        (ana["burst_on"] and ana["burst_casts"] > 0,
         "Anastasya burst buff never activated"),
        (abs((ana["burst_bonus_ally"] or 0.0) - 0.354) <= 1e-6,
         f"Anastasya burst stellar_bonus on allies is {ana['burst_bonus_ally']}, "
         f"expected 0.354 (burst lv13, nerfed)"),
        (abs((ana["burst_bonus_self"] or 0.0) - 0.354) <= 1e-6,
         f"Anastasya burst stellar_bonus on herself is {ana['burst_bonus_self']}, "
         f"expected 0.354 (burst lv13, nerfed)"),
        (ana["burst_offenders"] == 0,
         f"{ana['burst_offenders']} hits kept the burst buff past its 20s window"),
        (ana["acc_on"] and ana["acc_first_is_cast"],
         "Accolades does not start on (and include) her skill Cast hit"),
        (abs((ana["acc_unsealed_ally"] or 0.0) - 0.12) <= 1e-9
         and abs((ana["acc_unsealed_self"] or 0.0) - 0.12) <= 1e-9,
         f"unsealed Accolades is {ana['acc_unsealed_ally']} (ally) / "
         f"{ana['acc_unsealed_self']} (self), expected 0.12 for both"),
        (ana["acc_shared_on"], "Accolades never became the shared/sealed version"),
        (abs((ana["acc_shared_ally"] or 0.0) - 0.16) <= 1e-9
         and abs(ana["acc_shared_self"] or 0.0) <= 1e-12,
         f"shared Accolades at C0 is {ana['acc_shared_ally']} (ally) / "
         f"{ana['acc_shared_self']} (self), expected 0.16 / 0"),
        (ana["acc_variants_exclusive"],
         "both Accolades variants were active on the same event"),
        (ana["acc_offenders"] == 0,
         f"{ana['acc_offenders']} hits kept Accolades past its 20s window"),
        (ana["swirl_found"], "no Stellar Swirl event found in rotation A"),
        (abs((ana["anastasya_a4_ssw_mult"] or 0.0) - 0.10) <= 1e-9,
         f"Anastasya A4 Stellar Swirl mult is {ana['anastasya_a4_ssw_mult']}, expected 0.10"),
        (ana["anastasya_a4_ssw_mult_without_her"] == 0.0,
         "Anastasya A4 Stellar Swirl mult applied without her in the party"),
        (ana["stellar_bonus_mult_ok"],
         "A4 Stellar Swirl mult leaked into plain stellar damage"),
        (ana["reaction_ratio_err"] <= 1e-9,
         f"A4 Stellar Swirl mult does not scale reaction damage exactly "
         f"(ratio error {ana['reaction_ratio_err']})"),
        (ana["jubilee_off_without_her"],
         "Anastasya Jubilee passive applied without her in the party"),
        (abs(ana["jubilee_share"] - ana["jubilee_expected"]) <= 1e-6,
         f"Anastasya Jubilee share is {ana['jubilee_share']}, expected "
         f"{ana['jubilee_expected']} (0.007% of her ATK)"),
        (ana["vortex_all_lv2"],
         "A4 did not spawn Stellar Vortices at level 2"),
        (ana["probe_early_on_third"] and ana["probe_not_early_before"],
         "A4's level-2 vortex must detonate on its 3rd inherited swirl (and not before)"),
        (all(n == 4 for n in ana["early_swirls"]),
         f"A4 early detonation happens after {ana['early_swirls']} swirls, "
         f"expected [4] (spawn + 3)"),
        (all(n >= 6 for n in ana["baseline_early_swirls"]),
         f"baseline early detonation happened before 6 swirls "
         f"({ana['baseline_early_swirls']})"),
        (ana["extra_count"] > 0, "conditional extra stellar beat never fired"),
        (ana["extra_only_in_window"],
         "extra stellar beat fired outside the burst window"),
        (ana["extras_never_exceed_beats"],
         "more extra stellar beats than stellar beats"),
        (ana["no_extra_before_first_burst"],
         "extra stellar beat fired before her first burst cast"),
        (ana["triumph_count"] == 1,
         f"Triumph fired {ana['triumph_count']} times, expected 1 "
         f"(at {ana['triumph_times']})"),
        (ana["triumph_gap_ok"],
         f"Triumph fired before {ANASTASYA_UNSEAL_DELAY}s after the seal "
         f"(seals {ana['triumph_seals']}, hits {ana['triumph_times']})"),
        (ana["rotation_triumphs"] == ana["rotation_triumph_expected"],
         f"preset rotation has {ana['rotation_triumphs']} Triumph procs "
         f"({ana['rotation_triumph_times']}), expected {ana['rotation_triumph_expected']} "
         f"({ana['rotation_swap_ins']} loops => every loop from the 2nd)"),
        (ana["triumph_on_her_swap_in"],
         f"Triumph did not land on one of her swap-ins ({ana['rotation_triumph_times']})"),
        (ana["no_triumph_on_first_loop"],
         "Triumph proc'd on the first loop, before any burst cast"),
    ]
    ana_failures = [msg for ok, msg in ana_checks if not ok]
    failures.extend(ana_failures)
    if not ana_failures and verbose:
        print(f"[OK] Anastasya: burst buff (0.354/20s, nerfed), Accolades (12%/20s, "
              f"shared/sealed tiers), A4 reaction jubilee + Lv2 vortices, extra beat, Triumph")
        print(f"     Anastasya preset total_avg_dmg={ana['total']:,.1f}")

    # 2n-ter. Anastasya constellations: Accolades tiers, Love, C6 Triumph.
    anc = _run_anastasya_constellation_check()
    acc0, acc1, acc4 = anc["acc"][0], anc["acc"][1], anc["acc"][4]
    anc_checks = [
        (abs(acc0["cast_cd_self"] - 0.12) <= 1e-9
         and abs(acc0["cast_cd_ally"] - 0.12) <= 1e-9,
         f"C0 unsealed Accolades is {acc0['cast_cd_self']}/{acc0['cast_cd_ally']}, "
         f"expected 0.12 for both"),
        (abs(acc0["shared_cd_ally"] - 0.16) <= 1e-9 and abs(acc0["shared_cd_self"]) <= 1e-12,
         f"C0 shared Accolades is {acc0['shared_cd_ally']}/{acc0['shared_cd_self']}, "
         f"expected 0.16 (others) / 0 (her)"),
        (abs(acc1["cast_atk_cryo"] - 0.15) <= 1e-9
         and abs(acc1["cast_em_anemo"] - 60.0) <= 1e-9,
         f"C1 unsealed Accolades is {acc1['cast_atk_cryo']} ATK (Cryo) / "
         f"{acc1['cast_em_anemo']} EM (non-Cryo), expected 0.15 / 60"),
        (abs(acc1["shared_cd_ally"] - 0.48) <= 1e-9
         and abs(acc1["shared_cd_self"] - 0.36) <= 1e-9,
         f"C1 shared crit is {acc1['shared_cd_ally']}/{acc1['shared_cd_self']}, "
         f"expected 0.48 / 0.36"),
        (abs(acc1["shared_atk_cryo"] - 0.60) <= 1e-9
         and abs(acc1["shared_em_anemo"] - 240.0) <= 1e-9,
         f"C1 shared ATK/EM is {acc1['shared_atk_cryo']}/{acc1['shared_em_anemo']}, "
         f"expected 0.60 / 240"),
        (abs(acc1["shared_atk_self"] - 0.45) <= 1e-9
         and abs(acc1["shared_em_self"]) <= 1e-12,
         f"C1 sealed own ATK is {acc1['shared_atk_self']} (EM {acc1['shared_em_self']}), "
         f"expected 0.45 / 0 (she is Cryo, so she gets the ATK branch)"),
        (abs(acc4["shared_cd_ally"] - 0.688) <= 1e-9
         and abs(acc4["shared_cd_self"] - 0.516) <= 1e-9,
         f"C4 shared crit is {acc4['shared_cd_ally']}/{acc4['shared_cd_self']}, "
         f"expected 0.688 / 0.516"),
        (abs(acc4["shared_atk_cryo"] - 0.86) <= 1e-9
         and abs(acc4["shared_em_anemo"] - 344.0) <= 1e-9,
         f"C4 shared ATK/EM is {acc4['shared_atk_cryo']}/{acc4['shared_em_anemo']}, "
         f"expected 0.86 / 344"),
        (abs(acc4["shared_atk_self"] - 0.645) <= 1e-9
         and abs(acc4["shared_em_self"]) <= 1e-12,
         f"C4 sealed own ATK is {acc4['shared_atk_self']} (EM {acc4['shared_em_self']}), "
         f"expected 0.645 / 0"),
        (not anc["love"][1]["flag"] and abs(anc["love"][1]["stellar_cd"] or 0.0) <= 1e-12,
         f"Love activated below C2 ({anc['love'][1]})"),
        (anc["love"][2]["flag"] and abs(anc["love"][2]["stellar_cd"] - 0.50) <= 1e-9,
         f"C2 Love stellar_crit_dmg is {anc['love'][2]['stellar_cd']}, expected 0.50"),
        (abs(anc["love"][1]["elevation"]) <= 1e-12
         and abs(anc["love"][2]["elevation"] - 0.05) <= 1e-9
         and abs(anc["love"][6]["elevation"] - 0.15) <= 1e-9,
         f"Love elevation is {anc['love'][1]['elevation']}/"
         f"{anc['love'][2]['elevation']}/{anc['love'][6]['elevation']} at C1/C2/C6, "
         f"expected 0 / 0.05 / 0.15"),
        # The elevation half has to land on stellar REACTION damage too, exactly like
        # Odette's C6: a swirl scales by (1 + elevation), so 1.0 / 1.05 / 1.15.
        (anc["love_reaction"][1] is not None
         and abs(anc["love_reaction"][1] - 1.0) <= 1e-9
         and abs(anc["love_reaction"][2] - 1.05) <= 1e-9
         and abs(anc["love_reaction"][6] - 1.15) <= 1e-9,
         f"Love elevation scales a stellar reaction by {anc['love_reaction'][1]}/"
         f"{anc['love_reaction'][2]}/{anc['love_reaction'][6]} at C1/C2/C6, "
         f"expected 1 / 1.05 / 1.15"),
        (anc["c6"][5]["count"] == 0, f"C6 Triumph fired below C6 ({anc['c6'][5]['count']})"),
        (anc["c6"][6]["count"] > 6, f"only {anc['c6'][6]['count']} C6 Triumphs fired"),
        (anc["c6"][6]["delay_ok"],
         "a C6 Triumph did not land 0.010s after an ally swap-in"),
        (anc["c6"][6]["cd_ok"],
         f"C6 Triumphs are closer than the {ANASTASYA_C6_TRIUMPH_CD}s per-character CD"),
        (abs((anc["c6"][6]["mv"] or 0) - anc["c6"][6]["expected_mv"]) <= 1e-9,
         f"C6 Triumph MV is {anc['c6'][6]['mv']}, expected "
         f"{anc['c6'][6]['expected_mv']} (2.0x the talent-scaled Triumph)"),
        (anc["c6"][6]["owner"] == "Anastasya", "C6 Triumph is not credited to Anastasya"),
        (anc["linger"]["sealed_before_unseal"],
         "she was not sealed before the unseal"),
        (anc["linger"]["shared_during_linger"],
         "the shared state did not survive the 8s linger"),
        (anc["linger"]["unsealed_after_linger"],
         "the shared state outlived its 8s linger"),
        (anc["linger"]["no_reseal_without_burst"],
         "a visit without a burst cast sealed her again"),
    ]
    anc_failures = [msg for ok, msg in anc_checks if not ok]
    failures.extend(anc_failures)
    if not anc_failures and verbose:
        print(f"[OK] Anastasya constellations: C1 {acc1['shared_cd_ally']}/"
              f"{acc1['shared_cd_self']} crit +{acc1['shared_atk_cryo']} ATK / "
              f"{acc1['shared_em_anemo']} EM, C4 {acc4['shared_cd_ally']}/"
              f"{acc4['shared_cd_self']}, C2 Love {anc['love'][2]['stellar_cd']}, "
              f"C6 elev {anc['love'][6]['elevation']} (reaction x{anc['love_reaction'][6]}), "
              f"{anc['c6'][6]['count']} C6 Triumphs")
        print("     preset totals by constellation: "
              + ", ".join(f"C{c}={v:,.1f}" for c, v in anc["totals"].items()))

    # 2o-bis. Diona: Choice Treasures state, Icy Paw volleys and the C6 burst buff.
    diona = _run_diona_check()
    diona_checks = [
        (abs(diona["window"] - 20.0) <= 1e-12,
         f"Diona Choice Treasures window is {diona['window']}, expected 20.0"),
        (abs(diona["cd"] - 3.5) <= 1e-12,
         f"Diona Choice Treasures CD is {diona['cd']}, expected 3.5"),
        (diona["ct_on_after_tap"], "her tap did not open the Choice Treasures state"),
        (diona["ct_on_after_hold"], "her hold did not open the Choice Treasures state"),
        (diona["ct_refresh_on"],
         f"a second skill cast did not refresh the state (hits {diona['ct_refresh_hits']} "
         f"after the first 20s are OFF)"),
        (diona["ct_expires"],
         f"the state outlived its 20s (hits {diona['ct_late_hits']} are still ON)"),
        (diona["paws_without_state"] == 0 and diona["swirls_without_state"] > 0,
         f"{diona['paws_without_state']} Icy Paw hits fired without the state "
         f"({diona['swirls_without_state']} swirls happened)"),
        (diona["paw_count"] > 0, "no Icy Paw volley fired in the Diona rotation"),
        (diona["paw_owner_ok"], "an Icy Paw hit is not owned by Diona"),
        (diona["paw_shape_ok"], "an Icy Paw hit is not STANDARD DMG / Elemental Skill"),
        (diona["paw_aura_ok"], "Icy Paws apply Cryo on the wrong tick (expected tick 1 only)"),
        (diona["volley_count"] >= 2,
         f"only {diona['volley_count']} Icy Paw volley(s) fired (need 2+ to test the CD)"),
        (not diona["volley_errors"],
         "Icy Paw timing errors: " + "; ".join(diona["volley_errors"])),
        (diona["volley_cd_ok"],
         f"two volleys were fired less than 3.5s apart "
         f"(trigger gaps {diona['volley_trigger_gaps']})"),
        (abs(diona["c6_window"] - 11.75) <= 1e-12,
         f"Diona C6 window is {diona['c6_window']}, expected 11.75 (the whole burst)"),
        (diona["c6_cast_hits"] > 0, "Diona never cast her burst in the probe rotation"),
        (diona["c6_includes_cast_hit"],
         "Diona C6 buff does not include her own burst cast hit"),
        (diona["c6_last_tick_on"] and diona["c6_last_tick_offset"] is not None
         and abs(diona["c6_last_tick_offset"] - 11.73) <= 1e-9,
         f"Diona C6 buff does not cover her last burst tick "
         f"(offset {diona['c6_last_tick_offset']}, expected 11.73)"),
        (diona["c6_on_past_window"] == 0,
         f"{diona['c6_on_past_window']} hits kept the C6 buff past its 11.75s window"),
        (abs(diona["c6_em_active"] - 200.0) <= 1e-9,
         f"Diona C6 EM on the ACTIVE character is {diona['c6_em_active']}, expected 200"),
        (abs(diona["c6_stellar_active"] - 0.40) <= 1e-12,
         f"Diona C6 stellar_bonus on the ACTIVE character is "
         f"{diona['c6_stellar_active']}, expected 0.40"),
        (abs(diona["c6_em_offfield_owner"]) <= 1e-12,
         f"Diona C6 leaked to Diona while she is OFF field "
         f"({diona['c6_em_offfield_owner']} EM)"),
        (diona["c5_never_on"], "Diona C6 buff activated below C6"),
    ]
    diona_failures = [msg for ok, msg in diona_checks if not ok]
    failures.extend(diona_failures)
    if not diona_failures and verbose:
        print(f"[OK] Diona: Choice Treasures 20s -> {diona['volley_count']} Icy Paw volleys "
              f"({diona['cd']}s CD, gaps {diona['volley_trigger_gaps']}), C6 +200 EM / "
              f"+0.40 stellar on the active char")

    # 2o-ter. Triggered-hit convention: the delay lives in abilities.py, never in the engine.
    trig = _run_triggered_ability_check(ana)
    trig_checks = [
        (not trig["delay_mismatch"],
         "triggered-hit delays drifted from the pinned values: "
         + ", ".join(f"{k} {trig['delays'][k]} != {trig['expected'][k]}"
                     for k in trig["delay_mismatch"])),
        (not trig["convention_errors"],
         "the triggered-hit helper does not schedule at trigger + relative_delay: "
         + "; ".join(trig["convention_errors"])),
        (trig["collapse_count"] > 0, "no Pressurized Collapse fired in the preset"),
        (trig["collapse_delay_ok"],
         "a Pressurized Collapse did not land 0.720s after its trigger hit"),
        (trig["collapse_cd_ok"],
         f"Pressurized Collapses are closer than the 3.0s trigger CD "
         f"({trig['collapse_gaps']})"),
        (trig["extra_count"] > 0, "no Anastasya extra stellar beat fired"),
        (trig["extra_delay_ok"],
         "the extra stellar beat did not land on its stellar beat (0.0 delay ignored)"),
        (abs(trig["engine_windows"]["Faruzan collapse CD"] - 3.0) <= 1e-12
         and abs(trig["engine_windows"]["Diona paw CD"] - 3.5) <= 1e-12
         and abs(trig["engine_windows"]["Diona state"] - 20.0) <= 1e-12
         and abs(trig["engine_windows"]["Diona C6"] - 11.75) <= 1e-12,
         f"engine windows changed: {trig['engine_windows']}"),
    ]
    trig_failures = [msg for ok, msg in trig_checks if not ok]
    failures.extend(trig_failures)
    if not trig_failures and verbose:
        print(f"[OK] triggered hits: delays are data ("
              f"{', '.join(f'{k}={v:g}' for k, v in trig['delays'].items())}), "
              f"{trig['collapse_count']} collapses at +0.720s, 3.0s trigger CD")

    # 2p. Editor catalogues + preset trial team gating.
    cat2 = _run_editor_catalogue_check()
    cat2_checks = [
        (cat2["faruzan_e_exists"], "faruzan_e field sequence missing from abilities.py"),
        (cat2["faruzan_e_same_swap"],
         "faruzan_e swap-out time differs from faruzan_q"),
        (cat2["faruzan_e_same_insert"],
         "faruzan_e insertion time differs from faruzan_q's burst cast"),
        (cat2["faruzan_e_is_skill_cast"],
         "faruzan_e does not call her Skill Cast only"),
        (cat2["faruzan_e_no_burst"], "faruzan_e contains a burst cast"),
        (cat2["filter_only_party"],
         "field_sequences_for() returned a sequence owned by a non-party character"),
        (cat2["filter_hides_outside"],
         "field_sequences_for() leaked a sequence of a character outside the party"),
        (cat2["abilities_for_anastasya"] == ["Skill Tap", "To the New World"],
         f"abilities_for('Anastasya') is {cat2['abilities_for_anastasya']}"),
        (cat2["abilities_for_absent"] == {},
         "abilities_for() returned abilities for a character that is not registered"),
        (all(cat2["triggered_registered"].values()),
         "a triggered ability is missing from ABILITY_REGISTRY: "
         + ", ".join(k for k, ok in cat2["triggered_registered"].items() if not ok)),
        (all(cat2["triggered_hidden"].values()),
         "a triggered ability is offered by the field-sequence editor (it can only be "
         "cast on its own conditions): "
         + ", ".join(k for k, ok in cat2["triggered_hidden"].items() if not ok)),
        (not cat2["triggered_in_sequences"],
         "triggered abilities must never be part of a FieldSequence: "
         + "; ".join(cat2["triggered_in_sequences"])),
        (cat2["internal_hidden"],
         "engine-injected abilities (Triumph / extra stellar) are offered by the editor"),
        (not cat2["trial_team_mismatches"],
         "preset trial team mismatches: " + "; ".join(cat2["trial_team_mismatches"])),
        (cat2["same_display_name"],
         "the two preset trials do not share the same display name"),
        (cat2["aether_team_only"], "Aether preset trial is offered for the Anastasya team"),
        (cat2["ana_team_only"], "Anastasya preset trial is offered for the Aether team"),
        (cat2["no_3_char_match"], "preset trial matched an incomplete team"),
        (cat2["timed_trial_not_offered"],
         "a time-capped trial is still offered in the preset pool"),
        (cat2["sucrose_n1_registered"],
         "Sucrose's N1 is not a registered ability (sucrose_n1 must be an Ability, "
         "not a tuple)"),
        (cat2["sucrose_aether_trial"]["error"] is None,
         f"the Sucrose/Aether trial failed: {cat2['sucrose_aether_trial']['error']}"),
        (cat2["sucrose_aether_trial"]["rotations"] == 4
         and abs((cat2["sucrose_aether_trial"].get("duration") or 0.0) - 114.994) <= 1e-3,
         f"the Sucrose/Aether trial is {cat2['sucrose_aether_trial']}"),
        (cat2["sucrose_anastasya_trial"]["error"] is None,
         f"the Sucrose/Anastasya trial failed: {cat2['sucrose_anastasya_trial']['error']}"),
        (cat2["sucrose_anastasya_trial"]["rotations"] == 6
         and abs((cat2["sucrose_anastasya_trial"].get("duration") or 0.0) - 186.192) <= 1e-3,
         f"the Sucrose/Anastasya trial is {cat2['sucrose_anastasya_trial']}"),
        (cat2["sucrose_standard_steps"] == [
            "Sucrose E", "AetherECQ", "OdetteEE", "Sucrose E",
            "Skill Pullout 3 Nukes", "Sucrose E", "AetherECQ", "OdetteEE",
            "Sucrose QN1", "Burst Pullout 4 Nukes"],
         f"the Sucrose Standard rotation is {cat2['sucrose_standard_steps']}"),
        (cat2["sucrose_trials_gated"],
         "a Sucrose trial is offered for the other team"),
        (cat2["missing_combination_trials"] == [],
         f"no preset trial covers these teams: {cat2['missing_combination_trials']}"),
        (cat2["triple_cryo_trial"]["error"] is None,
         f"the Triple Cryo trial failed: {cat2['triple_cryo_trial']['error']}"),
        (cat2["triple_cryo_trial"]["rotations"] == 4
         and abs((cat2["triple_cryo_trial"].get("duration") or 0.0) - 135.740) <= 1e-3,
         f"the Triple Cryo trial is {cat2['triple_cryo_trial']}"),
        (cat2["triple_cryo_steps"] == [
            "AetherECQ", "AnastasyaEQ", "OdetteQE", "Skill Pullout 4 Nukes",
            "AetherECQ", "AnastasyaEQ", "OdetteQE", "Burst Pullout 4 Nukes"],
         f"the Triple Cryo Standard rotation is {cat2['triple_cryo_steps']}"),
        (cat2["sucrose_aether_anastasya_trial"]["error"] is None,
         f"the Aether+Anastasya Sucrose trial failed: "
         f"{cat2['sucrose_aether_anastasya_trial']['error']}"),
        (cat2["sucrose_aether_anastasya_trial"]["rotations"] == 4
         and abs((cat2["sucrose_aether_anastasya_trial"].get("duration") or 0.0)
                 - 117.451) <= 1e-3,
         f"the Aether+Anastasya Sucrose trial is {cat2['sucrose_aether_anastasya_trial']}"),
        (cat2["sacfrag_aether_anastasya_trial"]["error"] is None,
         f"the Aether+Anastasya Sac Frag trial failed: "
         f"{cat2['sacfrag_aether_anastasya_trial']['error']}"),
        (cat2["sacfrag_aether_anastasya_trial"]["rotations"] == 1
         and abs((cat2["sacfrag_aether_anastasya_trial"].get("duration") or 0.0)
                 - 121.092) <= 1e-3,
         f"the Aether+Anastasya Sac Frag trial is {cat2['sacfrag_aether_anastasya_trial']}"),
        (cat2["combo_trials_gated"],
         "a combination trial is offered for the wrong team"),
    ]
    cat2_failures = [msg for ok, msg in cat2_checks if not ok]
    failures.extend(cat2_failures)
    if not cat2_failures and verbose:
        print(f"[OK] editor catalogues: {cat2['sequence_count']} field sequences / "
              f"{cat2['ability_count']} abilities, party-gated; preset trials team-gated")

    # Page stylesheet (ui/page.css): Streamlit must receive ONE <style> block and
    # nothing before it, or it renders the payload as a paragraph and the CSS
    # (base64 wallpaper included) leaks onto the page as visible text.
    ui_style = _run_ui_style_check()
    head = ui_style["head"]
    tags = ui_style["style_tags"]
    uris = ui_style["data_uris"]
    kb = ui_style["bytes"] // 1024
    ui_checks = [
        (ui_style["starts_with_style"],
         f"ui/page.css starts with {head!r}; Streamlit renders anything before "
         f"<style> as text"),
        (tags == 1,
         f"ui/page.css has {tags} <style> tags"),
        (ui_style["no_placeholder"],
         "the wallpaper placeholder was not substituted"),
        (uris == 1,
         f"the wallpaper is embedded {uris} times (a second placeholder doubles "
         f"the payload)"),
    ]
    ui_failures = [msg for ok, msg in ui_checks if not ok]
    failures.extend(ui_failures)
    if not ui_failures and verbose:
        print(f"[OK] page stylesheet: one <style> block, nothing before it, "
              f"wallpaper inlined once ({kb} KB)")

    # Undefined-name sweep over the whole UI (streamlit_app.py + ui/**).
    ui_names = _run_ui_undefined_check()
    count = ui_names["files"]
    ui_name_failures = list(ui_names["problems"])
    failures.extend(f"undefined name(s) in the UI -> {problem}"
                    for problem in ui_name_failures)
    if not ui_name_failures and verbose:
        print(f"[OK] ui names: {count} modules, every used global is defined")

    # 2r. The ported trial editor (ui/editor) agrees with the runner.
    port = _run_editor_port_check()
    port_checks = [
        (port["counts_match"],
         "the editor catalog does not cover every registry entry"),
        (port["character_count"] == 7 and port["ability_count"] == 28,
         f"catalog has {port['character_count']} characters / {port['ability_count']} abilities"),
        (port["compared"] == port["trial_count"],
         f"only {port['compared']} of {port['trial_count']} preset trials could be compared"),
        # The 9.3s burst-pull-out window used to keep its unintended Tick13. Dropping it
        # removes the tick AND the Stellar Swirl that tick applied: 3 of each here (the
        # trial's last cast is cut by the trial end anyway), i.e. 6 hits.
        (port["hits"].get("triple_cryo_rotation") == 802,
         f"triple cryo reports {port['hits'].get('triple_cryo_rotation')} hits, expected 802"),
        (port["active"] == "mizuki_sac_frag_pull_out_6x_rotations",
         f"the default party opens the editor on {port['active']}"),
        (not port["problems"], "editor port: " + "; ".join(port["problems"][:3])),
    ]
    port_failures = [msg for ok, msg in port_checks if not ok]
    failures.extend(port_failures)
    if not port_failures and verbose:
        print(f"[OK] trial editor port: {port['trial_count']} presets match the runner "
              f"exactly ({port['sequence_count']} sequences / {port['rotation_count']} rotations); "
              f"off-field dimming: {port['dimmed']['trial']} of "
              f"{port['reactions']['ticks']} ticks in the sample trial, "
              f"{port['dimmed']['rotation']} in one loop, "
              f"{port['reactions']['trial']} swirl/vortex rows kept out of the strips, "
              f"buff lanes {', '.join(port['buff_lanes'])} with "
              f"{port['buff_windows']} windows gated by the equipped gear; "
              f"the rotation table adds up")


    # 2s. The editor builds a trial from nothing, and refuses the bad edits.
    edits = _run_editor_edit_check()
    edit_checks = [
        (not edits["problems"], "editor edit rules: " + "; ".join(edits["problems"][:3])),
        (edits["blocks"] == edits["expected_blocks"],
         "built trial has %d blocks, expected %d" % (edits["blocks"], edits["expected_blocks"])),
        (edits["hits"] > 0 and edits["damage"] > 0,
         "the trial built in the editor produced no damage"),
        (edits["loop_damage"] > 0, "the built rotation loop is worth nothing"),
    ]
    edit_failures = [msg for ok, msg in edit_checks if not ok]
    failures.extend(edit_failures)
    if not edit_failures and verbose:
        print(f"[OK] editor editing: built a {edits['blocks']}-block trial from nothing "
              f"({edits['hits']} hits, " + format(edits["damage"], ",.0f") +
              "), presets protected, re-opened losslessly, broken blocks roll up")


    # 2t. The editor mounts in the real page and its three screens switch.
    editor_ui = _run_editor_ui_check()
    editor_ui_checks = [
        (not editor_ui["problems"],
         "editor UI: " + "; ".join(editor_ui["problems"][:2])),
        (len(editor_ui["screens"]) == 3,
         "only %d editor screens rendered" % len(editor_ui["screens"])),
    ]
    editor_ui_failures = [msg for ok, msg in editor_ui_checks if not ok]
    failures.extend(editor_ui_failures)
    if not editor_ui_failures and verbose:
        print("[OK] editor UI: tab 3 mounts, the 3 screens switch, trial 4 metrics / "
              "rotation 2, rotation log adds up, rotation list scoped to the party")


    # 2p. Trial duration accounting.
    dur = _run_trial_duration_check()
    duration_checks = [
        (dur["mode"] == "last_swap", f"duration probe preset ends by {dur['mode']}"),
        (abs(dur["time"] - 30.0) < 1e-9, f"a 30s time trial reports {dur['time']}s"),
        (dur["end_untouched"], "add_trial() mutates the trial's own end_time"),
        (abs(dur["last_swap"] - dur["field_sum"]) < 1e-6,
         f"last-swap duration {dur['last_swap']}s != field time {dur['field_sum']}s"),
    ]
    duration_failures = [msg for ok, msg in duration_checks if not ok]
    failures.extend(duration_failures)
    if not duration_failures and verbose:
        print(f"[OK] trial duration: time window kept, last swap = field time "
              f"({dur['last_swap']:.3f}s), the trial object stays untouched")

    # 2q. Save / Load build documents (export + import).
    save = _run_save_load_check()
    save_checks = [
        (save["schema"] == build_io.SCHEMA_VERSION,
         f"build document schema is {save['schema']}"),
        (save["substats_saved"], "artifact substats are not written to the build file"),
        (save["trial_saved"], "the custom trial is not written to the build file"),
        (save["selected_override"],
         "collect_build_document ignored the selected_trial parameter"),
        (not save["restore_warnings"],
         "loading a build reported warnings: " + "; ".join(save["restore_warnings"])),
        (not save["widget_mismatches"],
         "restored widget state differs from the saved one: "
         + ", ".join(save["widget_mismatches"])),
        (save["trial_restored"], "the saved trial does not come back with the build"),
        (save["enemy_restored"], "the enemy configuration is not restored"),
        (save["party_keys"] == ["Faruzan", "Mizuki"],
         f"rebuilt party is {save['party_keys']}, expected Faruzan + Mizuki"),
        (save["stats_match"],
         "rebuilt initial_stats differ from build_initial_stats (substats lost?)"),
        (save["editor_materialised"] and save["editor_queue"],
         "a loaded/preset trial could not be opened in the editor"),
        (save["slot_cleanup"], "slots the file does not use keep stale characters"),
        (save["key_mismatches"] == [],
         "the importer writes keys the UI does not use: "
         + ", ".join(save["key_mismatches"])),
    ]
    save_failures = [msg for ok, msg in save_checks if not ok]
    failures.extend(save_failures)
    if not save_failures and verbose:
        print(f"[OK] save/load round-trip: gear + enemy + trial restored "
              f"({save['size']} byte document), loaded builds stay editable")


    # 2r. Gaussian-smoothed DPS curve (the results-tab chart).
    dps = _run_dps_curve_check()
    dps_checks = [
        (dps["single_peak"],
         "one isolated hit does not peak at damage/(sigma*sqrt(2*pi))"),
        (dps["single_area"], "one isolated hit does not conserve its damage (area)"),
        (dps["single_bounds"], "a single-hit curve is not finite/non-negative"),
        (dps["edge_peak"], "a hit at t=0 loses its peak to the grid edge"),
        (dps["edge_clipped"],
         f"a hit at t=0 keeps {100 * dps['edge_fraction']:.0f}% of its area "
         f"(should be roughly half, never inflated)"),
        (dps["area_ok"],
         f"the preset trial curve area is {dps['area_pct']:.2f}% of total_damage"),
        (dps["curve_bounds"], "the preset trial curve is not finite/non-negative"),
        (dps["overlap_ok"],
         "auto truncation < max hit gap / 2 (neighbouring windows would not overlap)"),
    ]
    dps_failures = [msg for ok, msg in dps_checks if not ok]
    failures.extend(dps_failures)
    if not dps_failures and verbose:
        print(f"[OK] DPS curve: {dps['hits']} hits, area = {dps['area_pct']:.1f}% of "
              f"total damage ({dps['total']:,.0f}), peak {dps['peak']:,} DMG/s at "
              f"sigma {dps['sigma']:.2f}, max hit gap {dps['gap_max']:.2f}s")

    if failures:
        print("\nSMOKE TEST FAILED:")
        for f in failures:
            print("  -", f)
        raise SystemExit(1)
    print("\nSMOKE TEST PASSED")


if __name__ == "__main__":
    run()