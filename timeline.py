import copy
from typing import Dict, List, Optional, Tuple

from models import (
    ActionCategory, FieldSequence, AttackType, Rotation, Trial, ChargePool,
    interrupted_hit_count,
)
from aura import CryoAuraTracker
from mechanics import StellarVortex, stellar_swirl_hit
from abilities import (
    mizuki_nuke_hit,
    mizuki_c1_mini_nuke_hit,
    aether_burst_enhanced,
    aether_burst_standard,
    odette_c1_stellar_hit,
    odette_c4_stellar_hit,
    anastasya_extra_stellar,
    anastasya_triumph,
    anastasya_c6_triumph,
    faruzan_pressurized_collapse,
    diona_choice_treasures,
    sucrose_burst,
    update_ability_talent_level,
    configure_field_sequence_talents,
    get_ability_motion_value,
    QUILL_REGISTRY,
)
from damage_calc import calculate_damage, DEFAULT_ENEMY_STATS
from stats_calc import (
    build_initial_stats, apply_permanent_buffs, apply_weapon_party_stats,
    build_snapshot_stats, compute_final_stats, is_rv_mode, is_crit_rate_locked,
    resolve_enemy_buffs,
)
from weapons import resolve_weapon_key, get_skill_cd_reset
from characters import party_element_counts


# ---------------------------------------------------------------------------
# Buff windows derived from ability hit timelines
# ---------------------------------------------------------------------------
# A buff that lasts "while the ability's field is up" should span exactly one
# cast: from the first hit to the LAST hit of that ability. Deriving the length
# from the ability definition keeps the window in sync if hit timings change.
# Sucrose C6 (party cryo_bonus) is the first user of this pattern:
#   burst hits at +0.000 / +1.889 / +3.869 / +5.729  ->  window = 5.729 s
SUCROSE_BURST_WINDOW = max(hit.relative_delay for hit in sucrose_burst.hits)

# Float tolerance for "is this event still inside the window" checks, so the
# hit that lands exactly on the closing edge is never lost to rounding.
_WINDOW_EPS = 1e-9


# --- Anastasya -------------------------------------------------------------
# Accolades (her A1): 20s window opened by her skill Cast hit (inclusive).
ANASTASYA_ACCOLADES_WINDOW = 20.0
# She SEALS herself by using her burst and then swapping out. The next swap-in that
# happens at least this long after the SEAL unseals her and fires Triumph.
ANASTASYA_UNSEAL_DELAY = 15.0
# The SHARED (sealed, stronger) Accolades state lingers this long after she unseals.
ANASTASYA_SHARED_LINGER = 8.0
# C2 "Love": 30s party stellar_crit_dmg window, cast with the skill.
ANASTASYA_LOVE_WINDOW = 30.0
# C6: while Love is up, EVERY other character's swap-in triggers the stronger
# Triumph, with this per-character internal cooldown (from that trigger).
ANASTASYA_C6_TRIUMPH_CD = 15.0


class CooldownError(ValueError):
    """A field sequence schedules an ability that is still on cooldown.

    A ValueError subclass so any existing caller keeps working; the UI uses the
    attributes to build a readable message instead of showing a traceback.
    """

    def __init__(self, character: str, ability_name: str, until: float):
        self.character = character
        self.ability_name = ability_name
        self.until = until
        super().__init__(
            f"{character}'s '{ability_name}' is on CD until {until:.3f}s")


# ---------------------------------------------------------------------------
# Triggered-hit convention (shared by every conditional proc)
# ---------------------------------------------------------------------------
# A triggered hit is ALWAYS scheduled at `trigger_time + hit.relative_delay`, read
# from the ability/hit definition in abilities.py. The trigger delay is data: the
# engine must never hardcode it, and 0.0 is a real value (so a delay-less proc can
# gain a delay later without touching this module).
#
# Who uses what:
#   Mizuki VBTD nuke ....... mizuki_nuke_hit.relative_delay      (0.500)
#   Mizuki C1 mini nuke .... mizuki_c1_mini_nuke_hit.relative_delay (0.0)
#   Faruzan collapse ....... faruzan_pressurized_collapse.hits[0]  (0.720)
#   Diona Icy Paws ......... diona_choice_treasures.hits[i]        (0.270 / 0.360 / 0.360)
#   Anastasya extra stellar  anastasya_extra_stellar.hits[0]      (0.010)
#   Anastasya Triumph ...... anastasya_triumph.hits[0]             (0.010, fired by the
#                            swap-in that is >= ANASTASYA_UNSEAL_DELAY after her seal)
#   Anastasya C6 Triumph ... anastasya_c6_triumph.hits[0]          (0.010, ally swap-in)

# Aether C2: the +60 EM Basic and the +60 EM Enhanced each last this long ON the
# character that received them. Swapping out does NOT cancel them, so a character
# who comes back inside the window still has the buff (in-game behaviour).
AETHER_C2_DURATION = 5.0

# Faruzan: the C6 device lives 18s and pulses every 2s (the cast is pulse 0, so
# 10 pulses). Each pulse refreshes the party buff AND the enemy shred for 4s and
# stocks ONE A4 quill (the party can only ever hold one).
FARUZAN_DEVICE_DURATION = 18.0
FARUZAN_PULSE_INTERVAL = 2.0
FARUZAN_PULSE_COUNT = int(FARUZAN_DEVICE_DURATION / FARUZAN_PULSE_INTERVAL) + 1   # 10
FARUZAN_EFFECT_WINDOW = 4.0
# Faruzan: Pressurized Collapse internal cooldown, measured FROM THE TRIGGER hit.
FARUZAN_COLLAPSE_CD = 3.0
# A4 quill trigger CD, also measured FROM THE TRIGGER hit. The quill itself comes
# from the pulses, so this only rate-limits how fast one is spent.
FARUZAN_QUILL_CD = 0.8

# Diona: "Choice Treasures" state, opened/refreshed by her tap or hold skill hits.
DIONA_CHOICE_TREASURES_WINDOW = 20.0
DIONA_CHOICE_TREASURES_CD = 3.5          # between two Icy Paw volleys, from the trigger
DIONA_SKILL_ABILITIES = ("Diona Skill [Tap]", "Diona Skill [Hold]")
# Diona C6: the burst cast hit buffs the ACTIVE character for the whole burst field.
DIONA_C6_WINDOW = 11.750

# Odette: the shadow ("Marvelous" source) is spawned by her skill OR burst cast and is
# stipulated to live 20s (the in-game despawn is not observable; the skill's dance ends
# at 19.800s and the burst's at 17.821s, so 20s is the agreed stand-in).
ODETTE_SHADOW_WINDOW = 20.0
# Snow Swan's Dream (SSD) is cast by her BURST only and is independent of the shadow:
# its own 20s window from the burst cast hit.
ODETTE_SSD_WINDOW = 20.0
# C4: while SSD is up, ANY party stellar hit triggers her extra stellar hit; the CD is
# measured FROM THE TRIGGER (3.5s), exactly like Diona's Icy Paw volley.
ODETTE_C4_PROC_CD = 3.5

# Mizuki C2: the RES shred outlives Dreamdrifter by this long. The debuff stays on
# the enemy for a moment after she leaves the field (in-game: still on ~0.4-0.6s
# after her swap-out, gone 2.2s after), so the window is refreshed while DDS is up
# and then allowed to run a bit past her last DDS event.
MIZUKI_C2_LINGER = 0.7

# Starsealed Edict (catalyst): the 20s EM window gains at most this many swirl
# stacks; a new stack is only taken while below the cap, and refreshing or
# expiring the window resets the count.
STARSEALED_MAX_STACKS = 3


# ==========================================
# 5. TIMELINE ENGINE & EVALUATOR
# ==========================================

class RotationTimeline:
    def __init__(self, party: Optional[Dict[str, dict]] = None, enemy_stats: Optional[Dict[str, float]] = None):
        self.global_events = []
        # (character, cooldown family) -> ChargePool. Stocked skills (Sucrose) hold
        # more than one cast; a 1-charge pool is exactly the old ready-at rule.
        self.charge_pools: Dict[Tuple[str, str], ChargePool] = {}
        self.enemy_stats = enemy_stats if enemy_stats is not None else DEFAULT_ENEMY_STATS.copy()
        self._timeline_evaluated = False
        self._burst_call_seq = 0
        # {character: (ICD, proc label)} for a Sacrificial weapon that can end the
        # holder's elemental skill cooldown. Refreshed by _prepare_character_stats().
        self.skill_cd_resets: Dict[str, Tuple[float, str]] = {}

        # Normalize party structure: ensure every entry has dict metadata and
        # that both "artifact" / "artifact_set" keys resolve to the same name
        # (some call paths / UIs use one or the other).
        self.party: Dict[str, dict] = {}
        if party:
            for char, data in party.items():
                d = dict(data)
                artifact = d.get("artifact") or d.get("artifact_set")
                d["artifact"] = artifact
                d["artifact_set"] = artifact
                self.party[char] = d

        self._prepare_character_stats()

    def _prepare_character_stats(self):
        self.char_initial_stats_map = {}
        # Which party members hold a weapon whose passive can END the elemental
        # skill's cooldown (Sacrificial Fragments / Bow). Their casts are validated
        # during evaluation instead of at scheduling time, because a proc can
        # legally end the CD between two casts.
        self.skill_cd_resets = {}
        for char_name, data in self.party.items():
            data = data or {}
            icd, label = get_skill_cd_reset(data.get("weapon"), data.get("refinement", 1))
            if icd is not None:
                self.skill_cd_resets[char_name] = (icd, label)
        for char_name, data in self.party.items():
            char_level = data.get("level")
            weapon = data.get("weapon")
            artifact = data.get("artifact")
            main_stats = data.get("main_stats_total", {})
            subs = data.get("subs_total", {})
            pre = data.get("initial_stats")
            if isinstance(pre, dict) and pre:
                # Reuse precomputed (UI / saved-config) stats instead of rebuilding,
                # so artifact mains/subs/set passives are not silently dropped.
                init_s = dict(pre)
            else:
                init_s = build_initial_stats(
                    char_name, char_level, weapon, artifact, main_stats, subs,
                    refinement=data.get("refinement", 1),
                )
            init_s = apply_permanent_buffs(init_s, char_name)
            self.char_initial_stats_map[char_name] = init_s

        # Permanent, party-composition-dependent weapon stats (e.g. A Thousand
        # Floating Dreams). Idempotent, so it is safe even when the UI already
        # applied them to its precomputed stats.
        apply_weapon_party_stats(self.char_initial_stats_map, self.party)

    def add_field_sequence(self, field_sequence: FieldSequence, swap_in_time: float) -> float:
        if field_sequence.character not in self.party:
            # Auto-register missing characters with default settings
            self.party[field_sequence.character] = {"constellation": 0, "weapon": None, "artifact": None}
            self._prepare_character_stats()

        # Apply talent levels from party configuration if specified
        char_data = self.party.get(field_sequence.character, {})
        talents = char_data.get("talents")
        if talents:
            field_sequence = configure_field_sequence_talents(field_sequence, talents)

        self.global_events.append({
            "global_time": swap_in_time,
            "character": field_sequence.character,
            "action": "Swap In",
            "category": ActionCategory.SWAP,
            "elem_app": "-",
            "element": None,
            "event_type": "SWAP_IN"
        })

        swap_out_global = swap_in_time + field_sequence.swap_out_time
        self.global_events.append({
            "global_time": swap_out_global,
            "character": field_sequence.character,
            "action": "Swap Out",
            "category": ActionCategory.SWAP,
            "elem_app": "-",
            "element": None,
            "event_type": "SWAP_OUT"
        })

        for call in field_sequence.calls:
            c_ability = call.ability
            ability_start_global = swap_in_time + call.start_time
            # Cooldowns are tracked per FAMILY, not per ability name: Mizuki's two
            # skill forms and Diona's tap/hold are one in-game button, so a cast of
            # either starts the same cooldown (Ability.cooldown_key).
            ability_key = c_ability.cooldown_key

            if c_ability.cooldown > 0:
                # A Sacrificial weapon can hand a charge BACK between two casts, so
                # a holder's pools are driven during evaluation
                # (_skill_cd_reset_plan), where the procs are known. Every other
                # character keeps the immediate, scheduling-time check.
                if field_sequence.character not in self.skill_cd_resets:
                    pool = self.charge_pools.get(ability_key)
                    if pool is None:
                        pool = self.charge_pools[ability_key] = ChargePool(
                            c_ability.ability_max_charges)
                    blocked_until = pool.block_until(c_ability.cooldown,
                                                     ability_start_global)
                    if blocked_until is not None:
                        raise CooldownError(field_sequence.character, c_ability.name,
                                            blocked_until)
                    # The FIRST spend starts the recharge timer; later spends do not
                    # push it back, so a stocked skill refills one charge at a time.
                    pool.consume(c_ability.cooldown, ability_start_global)

            self.global_events = [
                ev for ev in self.global_events
                if not (ev.get("event_type") in ("HIT", "CAST") and
                        ev.get("character") == field_sequence.character and
                        ev.get("ability_name") == c_ability.name and
                        ev["global_time"] >= ability_start_global)
            ]

            # Aether's Burst comes in two variants (enhanced vs standard) chosen at
            # cast time based on Frostglow stacks. Tag the scheduled hits so the
            # evaluator can substitute the correct variant and consume Frostglow.
            is_aether_burst = (field_sequence.character == "Aether" and c_ability.name == "Elemental Burst")
            if is_aether_burst:
                self._burst_call_seq += 1
            burst_call_id = self._burst_call_seq if is_aether_burst else None

            # The ability CALL is its own event, hidden from the results table. It is the
            # trigger for every "on cast" effect, so a delayed first hit still gains the
            # buff (the marker is processed before that hit). Cast bookkeeping lives here;
            # hits keep only the family needed to attribute Sacrificial-weapon procs.
            cast_event = {
                "global_time": ability_start_global,
                "character": field_sequence.character,
                "action": f"Cast: {c_ability.name}",
                "category": ActionCategory.CAST,
                "elem_app": "-",
                "element": None,
                "event_type": "CAST",
                "hit_name": "Cast",
                "ability_name": c_ability.name,
                "attack_type": c_ability.hits[0].attack_type if c_ability.hits else None,
                "hit_offset": 0.0,
                "cast_time": ability_start_global,
                "cast_cooldown": c_ability.cooldown,
                "cast_family": c_ability.cooldown_family or c_ability.name,
                "cast_max_charges": c_ability.ability_max_charges,
                "cast_is_skill": c_ability.talent_type == "skill_talent",
                "cast_start": True,
                "frostglow_on_cast": c_ability.frostglow_on_cast,
            }
            if is_aether_burst:
                cast_event["burst_variant"] = "auto"
                cast_event["burst_call_id"] = burst_call_id
            self.global_events.append(cast_event)

            # A skill FORM can be cut by the swap-out (Mizuki): every hit up to and
            # including the FIRST hit after the swap-out still lands (that tick is in
            # the air, so it resolves off field) and every later hit is never
            # scheduled. Times are SEQUENCE-relative, like swap_out_time itself.
            hit_times = [call.start_time + hit.relative_delay for hit in c_ability.hits]
            keep = len(hit_times)
            if c_ability.interrupt_on_swap_out:
                keep = interrupted_hit_count(hit_times, field_sequence.swap_out_time)

            for hit in c_ability.hits[:keep]:
                hit_global_time = ability_start_global + hit.relative_delay
                ev = {
                    "global_time": hit_global_time,
                    "character": field_sequence.character,
                    "action": f"{c_ability.name} ({hit.name})",
                    "category": hit.category,
                    "elem_app": hit.elemental_app if hit.elemental_app else "-",
                    "element": hit.element,
                    "event_type": "HIT",
                    "hit_name": hit.name,
                    "ability_name": c_ability.name,
                    "stat_ref": hit.stat_ref,
                    "motion_value": hit.motion_value,
                    "attack_type": hit.attack_type,
                    # Offset of this hit inside its own ability cast. Lets the
                    # evaluator back-derive the cast time of any hit (used by
                    # ability-wide buff windows such as Sucrose's C6).
                    "hit_offset": hit.relative_delay,
                    # Cast bookkeeping for the Sacrificial-weapon cooldown plan:
                    # which cast this hit belongs to, which cooldown FAMILY that
                    # cast started, what it must wait for (and how many charges the
                    # family stocks) and whether the ability IS the elemental skill
                    # (a proc hands one of its charges back). Triggered hits never
                    # inherit these (see _TRIGGERED_DROP_KEYS).
                    "cast_time": ability_start_global,
                    "cast_cooldown": c_ability.cooldown,
                    "cast_family": c_ability.cooldown_family or c_ability.name,
                    "cast_max_charges": c_ability.ability_max_charges,
                    "cast_is_skill": c_ability.talent_type == "skill_talent",
                }
                if is_aether_burst:
                    ev["burst_call_id"] = burst_call_id
                self.global_events.append(ev)

        self.global_events.sort(key=lambda x: x["global_time"])
        return swap_out_global

    def add_rotation(self, rotation: Rotation, start_time: float = 0.0) -> float:
        current_time = start_time
        for _ in range(rotation.repetitions):
            for field_sequence in rotation.sequences:
                # Reuse your existing field sequence addition logic
                current_time = self.add_field_sequence(field_sequence, swap_in_time=current_time)
        return current_time

    def add_trial(self, trial: Trial) -> float:
        """Add every rotation and return the trial duration in seconds.

        A "time" trial is capped at its configured window; a "last_swap" trial ends
        where the last scheduled sequence swaps out. The trial's own end_time is
        never modified, so a preset can be run repeatedly with different parties.
        """
        current_time = 0.0
        for rotation in trial.rotations:
            current_time = self.add_rotation(rotation, start_time=current_time)

        if trial.end_mode == "last_swap":
            swap_out_times = [
                ev["global_time"] for ev in self.global_events
                if ev.get("event_type") == "SWAP_OUT"
            ]
            duration = max(swap_out_times) if swap_out_times else current_time
        else:
            duration = trial.end_time

        self.global_events = [
            ev for ev in self.global_events
            if ev["global_time"] <= duration
        ]
        return duration

    # -----------------------------------------------------------------------
    # Triggered hits (engine-injected procs)
    # -----------------------------------------------------------------------
    # Every conditional proc goes through these two helpers, so the "delay lives in
    # the ability definition, never in the engine" rule is enforced in ONE place:
    # a triggered hit is placed at `trigger_time + hit.relative_delay`.
    #
    # Keys that must never be inherited from the triggering event: they accumulate
    # damage (quill_damage / c1_quill), re-route the event (Aether's burst variant
    # substitution) or mark it as a reaction contributor (swirl / vortex metadata).
    _TRIGGERED_DROP_KEYS = (
        "quill_damage", "c1_quill", "burst_variant", "burst_call_id",
        "frostglow_consumed", "aether_c6_consumed_on",
        "swirl_metadata", "vortex_metadata", "reaction",
        # Cast bookkeeping: a triggered hit is not a cast, so it must never look
        # like the start of one to the Sacrificial-weapon cooldown plan.
        "cast_time", "cast_cooldown", "cast_family", "cast_max_charges",
        "cast_is_skill", "cast_start", "frostglow_on_cast",
    )

    def _resolved_triggered_ability(self, ability, character: Optional[str] = None):
        """The triggered ability, deep-copied and scaled at the PARTY's talent level.

        Triggered hits never go through add_field_sequence(), so nobody else sets
        their talent level; resolving it here keeps their motion value data-driven
        (scaling_key -> skill_scalings) instead of frozen at the definition level.
        """
        resolved = copy.deepcopy(ability)
        talent_type = resolved.talent_type
        index = {"normal_talent": 0, "skill_talent": 1, "burst_talent": 2}.get(talent_type, 1)
        level = resolved.talent_level
        talents = self.party.get(character or resolved.character, {}).get("talents")
        if isinstance(talents, str):
            parts = talents.split("/")
            if len(parts) > index:
                level = int(parts[index])
        elif isinstance(talents, (list, tuple)) and len(talents) > index:
            level = int(talents[index])
        update_ability_talent_level(resolved, level)
        return resolved

    def _triggered_hit_event(self, hit, trigger_event: Dict, trigger_time: float,
                             ability_name: str, *, hit_name: Optional[str] = None,
                             owner: Optional[str] = None,
                             extra: Optional[Dict] = None) -> Dict:
        """Build (without inserting) one triggered hit from its Hit template.

        `owner` is the character the triggered hit BELONGS to. Always pass it
        explicitly unless the proc is self-triggered: the default (the triggering
        event's character) would credit the proc to whoever caused it, e.g. a Faruzan
        collapse triggered by Mizuki's hit would be dealt with Mizuki's stats.
        """
        event = {key: value for key, value in trigger_event.items()
                 if key not in self._TRIGGERED_DROP_KEYS}
        event.update({
            "global_time": trigger_time + hit.relative_delay,
            "character": owner or trigger_event.get("character"),
            "active_character": trigger_event.get("active_character"),
            "action": hit.name,
            "hit_name": hit_name or hit.name,
            "ability_name": ability_name,
            "category": hit.category,
            "element": hit.element,
            "elem_app": hit.elemental_app if hit.elemental_app else "-",
            "event_type": "HIT",
            "stat_ref": hit.stat_ref,
            "motion_value": hit.motion_value,
            "attack_type": hit.attack_type,
            # Offset inside its own (triggered) ability: "hit_offset == 0" keeps
            # meaning "first hit of this cast" for the set/burst-once rules.
            "hit_offset": hit.relative_delay,
            "reaction": "-",
            "triggered": ability_name,
        })
        if extra:
            event.update(extra)
        return event

    def _insert_triggered_hit_chrono(self, hit, trigger_event: Dict, trigger_time: float,
                                     ability_name: str, *, start_index: int, **kwargs) -> Dict:
        """Insert a triggered hit at the first slot that keeps chronological order.

        `_insert_triggered_hit(index=...)` lets the caller own the slot; that is fine
        when nothing else can share the trigger's timestamp. Odette's C1 and C4 procs
        can both land at trigger + 0.010s (and a swirl row may already sit there), so
        they scan forward from `start_index` instead of assuming `i + 1`.
        """
        when = trigger_time + hit.relative_delay
        index = start_index
        while (index < len(self.global_events)
               and self.global_events[index]["global_time"] <= when + _WINDOW_EPS):
            index += 1
        return self._insert_triggered_hit(hit, trigger_event, trigger_time,
                                          ability_name, index=index, **kwargs)

    def _insert_triggered_hit(self, hit, trigger_event: Dict, trigger_time: float,
                              ability_name: str, *, index: int, **kwargs) -> Dict:
        """Build and INSERT one triggered hit. The caller owns the slot (`index`):
        an injected hit should be processed right after its trigger so the buff
        windows are read in chronological order."""
        event = self._triggered_hit_event(hit, trigger_event, trigger_time,
                                          ability_name, **kwargs)
        self.global_events.insert(index, event)
        return event


    def _parse_gauge(self, elem_app: str) -> float:
        if elem_app and elem_app != "-" and elem_app.endswith("U"):
            try:
                return float(elem_app[:-1])
            except ValueError:
                return 0.0
        return 0.0

    def _weapon_holder(self, weapon_name: str) -> Optional[str]:
        """Name of the party member equipping *weapon_name* (None if unequipped).

        Weapon names can contain parentheses ("The Widsith (Average)") while UI
        labels may add a refinement suffix, so both sides go through
        resolve_weapon_key() before comparing.
        """
        target = resolve_weapon_key(weapon_name)
        return next((c for c, d in self.party.items()
                     if resolve_weapon_key(d.get("weapon")) == target), None)

    def _artifact_holder(self, set_name: str) -> Optional[str]:
        """Name of the party member wearing *set_name* (None if unequipped)."""
        return next((c for c, d in self.party.items()
                     if (d.get("artifact_set") or d.get("artifact")) == set_name), None)

    # -----------------------------------------------------------------------
    # Sacrificial weapons: guaranteed elemental-skill cooldown reset
    # -----------------------------------------------------------------------
    # Sacrificial Fragments and Sacrificial Bow share one passive: SKILL damage
    # dealt by the ON-FIELD holder hands ONE charge of the holder's elemental skill
    # back (for a plain 1-charge skill that is simply "castable again"), at most
    # once per [30, 26, 22, 19, 16]s (R1..R5), measured FROM THE PROC.
    #
    # The proc is modelled as GUARANTEED: the app runs no random simulation, so a
    # 40% roll that fails would silently invalidate a rotation. A rotation that
    # relies on this weapon is only authored when it procs.
    #
    # This plan runs BEFORE the evaluator mutates the event list, which buys two
    # things in one pass:
    #   * the charge re-check for the holders (their casts skip the eager check in
    #     add_field_sequence because a proc can legally hand a charge back between
    #     two casts), and
    #   * one audit row per proc, placed like the swap rows (no stats, no buff
    #     column: the passive changes cooldowns, not damage).
    #
    # It walks EVERY skill hit, not just the cast hit, so a LATE tick that eats
    # the weapon's ICD is modelled exactly: the rotation then has no reset left
    # for its next cast, and the engine reports the cooldown clash.
    #
    # Only hits the rotation SCHEDULES are proc sources. Engine-injected hits
    # (Faruzan's Pressurized Collapse, Diona's Icy Paws) are not: Paws are
    # off-field anyway, and a self-triggered collapse is not part of a rotation.
    def _skill_cd_reset_plan(self) -> None:
        if not self.skill_cd_resets:
            return

        events = sorted(self.global_events, key=lambda ev: ev["global_time"])
        active: Optional[str] = None
        pools: Dict[Tuple[str, str], ChargePool] = {}   # (char, family) -> charges
        skill_keys: Dict[str, set] = {}                 # char -> every skill-talent key
        icd_ready: Dict[str, float] = {}             # char -> next allowed proc
        procs: List[Tuple[Dict, Dict]] = []          # (triggering hit, audit row)
        minus_inf = float("-inf")

        for event in events:
            e_type = event.get("event_type")
            char = event.get("character")
            if e_type == "SWAP_IN":
                active = char
                continue
            if e_type == "SWAP_OUT":
                active = None
                continue
            if e_type not in ("CAST", "HIT"):
                continue

            reset = self.skill_cd_resets.get(char)
            if reset is None:
                continue
            icd, label = reset
            t = event["global_time"]
            # Cooldown FAMILY, not ability name: a cast of either form of one button
            # clashes with the other (Mizuki's two skill forms, Diona's tap/hold).
            key = (char, event.get("cast_family") or event.get("ability_name"))

            # 1. CAST: charge legality (the eager scheduling check was deferred for a
            #    holder), then a charge is spent. A cast is never a damage source.
            if e_type == "CAST":
                cooldown = float(event.get("cast_cooldown") or 0.0)
                if cooldown > 0:
                    pool = pools.get(key)
                    if pool is None:
                        pool = pools[key] = ChargePool(
                            event.get("cast_max_charges") or 1)
                    available = pool.block_until(cooldown, t)
                    if available is not None:
                        raise CooldownError(char, event.get("ability_name"), available)
                    pool.consume(cooldown, t)
                if event.get("cast_is_skill"):
                    skill_keys.setdefault(char, set()).add(key)
                continue

            # 2. SKILL damage by the on-field holder -> guaranteed proc. Only
            #    STANDARD damage carries an attack type, so the type IS the check;
            #    a cast's LATER ticks can proc too (that is the ICD-stealing tail).
            if event.get("attack_type") != AttackType.SKILL or active != char:
                continue
            if t < icd_ready.get(char, minus_inf) - _WINDOW_EPS:
                continue
            icd_ready[char] = t + icd
            for skill_key in skill_keys.get(char, ()):   # the proc hands one back
                pool = pools.get(skill_key)
                if pool is not None:
                    pool.grant(t)
            procs.append((event, {
                "global_time": t,
                "active_character": char,
                "character": char,
                "action": label,
                "category": ActionCategory.SWAP,   # non-damage row, like a swap
                "elem_app": "-",
                "element": None,
                "event_type": "WEAPON_PROC",
                "hit_name": label,
                "ability_name": label,
                "weapon": resolve_weapon_key(self.party.get(char, {}).get("weapon")),
            }))

        # 3. Place each row right after the hit that produced it; reverse order
        #    keeps the trigger indices valid while inserting.
        for trigger, row in reversed(procs):
            index = next((i for i, ev in enumerate(self.global_events) if ev is trigger),
                         len(self.global_events) - 1)
            self.global_events.insert(index + 1, row)

    def evaluate_timeline(self):
        # Idempotence guard: this pass mutates the event list (inserts swirls,
        # nukes, vortex explosions, burst substitution). Re-running it would
        # duplicate events, so skip if we already evaluated.
        if self._timeline_evaluated:
            return

        # 0. Sacrificial weapons: re-check the holders' cooldowns (a proc can end
        #    the elemental skill's CD) and pre-place one audit row per proc. Must
        #    run before anything below inserts events.
        self._skill_cd_reset_plan()

        active_character = "None"
        aether_c2_active = False
        odette_swap_time: Optional[float] = None
        odette_shadow_expiration: Optional[float] = None     # shadow on field (Marvelous source)
        odette_ssd_expiration: Optional[float] = None        # Snow Swan's Dream, self only (+C4 share)
        odette_c4_cd_ready: float = 0.0                      # next C4 proc, from the trigger
        # Anastasya trackers
        anastasya_burst_expiration: Optional[float] = None   # party stellar_bonus + extra stellar beats (20s)
        anastasya_accolades_expiration: Optional[float] = None  # Accolades window (20s, inclusive cast)
        anastasya_love_expiration: Optional[float] = None       # C2 Love window (30s)
        anastasya_sealed: bool = False                          # burst + swap-out => sealed
        anastasya_seal_time: Optional[float] = None             # when the seal happened
        anastasya_unseal_time: Optional[float] = None           # when she unsealed (8s linger)
        anastasya_burst_this_visit: bool = False                # burst cast since her swap-in?
        anastasya_triumph_ready_at: Optional[float] = None   # earliest swap-in that unseals + fires Triumph
        anastasya_triumph_armed: bool = False                # one Triumph per seal
        anastasya_c6_triumph_ready: Dict[str, float] = {}    # C6: per-character trigger CD
        # Sucrose State Trackers
        sucrose_a1_expiration: Optional[float] = None  # +50 EM (non-anemo) after her swirl (8s)
        sucrose_a4_expiration: Optional[float] = None  # 20% flat-EM share to others (8s)
        sucrose_c6_expiration: Optional[float] = None  # party cryo_bonus for one burst cast
        hotf_expiration_time: Optional[float] = None
        vv_expiration_time: Optional[float] = None
        instructor_expiration_time: Optional[float] = None
        # Weapon-proc trackers (persist across the evaluate loop).
        exaiphanes_atk_expiration: Optional[float] = None
        exaiphanes_atk_proc_cd: float = -1.0
        silver_light_stack_expiries: List[float] = []

        # --- DYNAMIC GEAR RESOLUTION ---
        # Find which character has "Heart of the Furnace" equipped as their weapon or artifact
        hotf_holder = next(
            (char for char, data in self.party.items()
            if (data.get("weapon") or "").lower() == "heart of the furnace"
            or (data.get("artifact") or "").lower() == "heart of the furnace"),
            None
        )

        vv_holder = next(
            (char for char, data in self.party.items()
            if data.get("artifact") in ["Viridescent Venerer", "Viridescent"]),
            None
        )

        instructor_holder = next(
            (char for char, data in self.party.items()
            if data.get("artifact") == "Instructor"),
            None
        )

        # Mizuki State Trackers
        mizuki_data = self.party.get("Mizuki", {})
        mizuki_constellation = mizuki_data.get("constellation", 0)
        mizuki_c1_unlocked = mizuki_constellation >= 1
        mizuki_c6_unlocked = mizuki_constellation >= 6

        mizuki_dreamdrifter_active = False
        mizuki_a4_expiration: float = -1.0
        mizuki_c2_expiration: float = -1.0
        mizuki_nuke_armed = False
        mizuki_nuke_prep_cd_expires: float = -1.0
        mizuki_c1_debuff_expiration: float = -1.0
        mizuki_c1_app_cooldown_expires: float = -1.0
        mizuki_nuke_armed_time: float = -1.0

        # Aether State Trackers (Frostglow / C2 / C6)
        aether_frostglow = 0
        # {character: expiry time}. C2 is a TIMED buff on that character, so a
        # swap-out must not cancel it (a character who comes back within the
        # window still has it, which is what the in-game numbers show).
        aether_c2_basic_until: Dict[str, float] = {}
        aether_c2_enhanced_until: Dict[str, float] = {}
        aether_c6_expiration: Optional[float] = None
        aether_c6_stacks = 0

        # Faruzan State Trackers
        faruzan_buff_expiration: Optional[float] = None
        faruzan_debuff_expiration: Optional[float] = None
        faruzan_collapse_cd_expires: float = -1.0
        # Device pulses still to land (absolute times) and the A4 quill the party
        # is holding (0 or 1). A pulse refreshes both windows and stocks the quill.
        faruzan_pulses: List[float] = []
        faruzan_quills: int = 0
        faruzan_quill_cd_expires: float = -1.0

        # Diona State Trackers
        diona_ct_expiration: Optional[float] = None   # Choice Treasures state (20s, refreshed)
        diona_ct_cd_ready: float = -1.0               # next Icy Paw volley allowed (3.5s)
        diona_c6_expiration: Optional[float] = None   # C6 Active EM / stellar buff (11.75s)

        # Weapon State Trackers (all holder-only; None when not equipped)
        widsith_holder = (self._weapon_holder("The Widsith (Average)")
                          or self._weapon_holder("The Widsith (All EM)"))
        widsith_expiration: Optional[float] = None
        widsith_proc_cd: float = -1.0
        jade_holder = self._weapon_holder("Sacrificial Jade")
        jade_active = True            # the passive starts active on the wielder
        jade_state_since: float = 0.0
        jade_was_active = False
        sunny_holder = self._weapon_holder("Sunny Morning Sleep-In")
        sunny_swirl_expiration: Optional[float] = None
        sunny_skill_expiration: Optional[float] = None
        sunny_burst_expiration: Optional[float] = None
        evenstar_holder = self._weapon_holder("Wandering Evenstar")
        ttds_holder = self._weapon_holder("Thrilling Tales of Dragon Slayers")
        ttds_target: Optional[str] = None
        ttds_expiration: Optional[float] = None
        ttds_pending = False
        ttds_cd_ready: float = -1.0
        starsealed_holder = self._weapon_holder("Starsealed Edict")
        starsealed_expiration: Optional[float] = None
        starsealed_stacks = 0
        whitlake_holder = self._weapon_holder("Whitelake Frostfeather")
        whitlake_stack_expiries: List[float] = []
        whitlake_gain_cd_ready: float = -1.0
        finale_holder = self._weapon_holder("Finale Of The Deep")
        finale_expiration: Optional[float] = None
        finale_cd_ready: float = -1.0
        breezeborne_holder = self._weapon_holder("Breezeborne Refrain")
        breezeborne_sigils = 0
        breezeborne_gain_cd_ready: float = -1.0
        breezeborne_expiration: Optional[float] = None
        elegy_holder = self._weapon_holder("Elegy for the End")
        elegy_sigils = 0
        elegy_gain_cd_ready: float = -1.0
        elegy_expiration: Optional[float] = None
        elegy_lockout_until: float = -1.0
        newbough_holder = self._weapon_holder("New Bough")
        newbough_stacks = 0
        newbough_expiration: Optional[float] = None
        newbough_last_gain: float = -1.0
        silverdawn_holder = self._weapon_holder("Silverdawn")
        silverdawn_expiration: Optional[float] = None
        silverdawn_extensions = 0
        silverdawn_ext_cd_ready: float = -1.0
        rainbow_bow_holder = self._weapon_holder("Rainbow Serpent's Rain Bow")
        rainbow_bow_expiration: Optional[float] = None
        # Artifact set trackers (phase 1)
        gilded_holder = self._artifact_holder("Gilded Dreams")
        gilded_expiration: Optional[float] = None
        gilded_cd_ready: float = -1.0
        noblesse_holder = self._artifact_holder("Noblesse Oblige")
        noblesse_expiration: Optional[float] = None
        tenacity_holder = self._artifact_holder("Tenacity Of The Millelith")
        tenacity_expiration: Optional[float] = None
        tenacity_cd_ready: float = -1.0
        risingwinds_holder = self._artifact_holder("A Day Carved From Rising Winds")
        risingwinds_expiration: Optional[float] = None
        scarlet_holder = self._artifact_holder("Scarlet Proof")
        scarlet_expiration: Optional[float] = None
        tsaritsa_holder = self._artifact_holder("New Tsaritsa set")
        tsaritsa_stacks = 0
        tsaritsa_active_accum = 0.0
        tsaritsa_last_t: Optional[float] = None

        aura_tracker = CryoAuraTracker()
        active_vortex: Optional[StellarVortex] = None

        # Cryo Resonance only exists with 2+ Cryo characters in the party.
        cryo_resonance_enabled = party_element_counts(self.party).get("Cryo", 0) >= 2

        self.global_events.sort(key=lambda x: x["global_time"])

        i = 0
        while i < len(self.global_events):
            event = self.global_events[i]
            t = event["global_time"]
            e_type = event.get("event_type")
            char = event.get("character")
            cat = event.get("category")
            elem_app = event.get("elem_app", "-")
            element = event.get("element")
            ability_name = event.get("ability_name", "")
            hit_name = event.get("hit_name", "")
            is_cast = e_type == "CAST"

            # 0. Aether Burst resolution: at the CAST, pick the variant by Frostglow
            #    stacks (enhanced at 8, standard otherwise), consume the stacks and
            #    replace the pre-scheduled hits with the chosen variant's hits.
            if (is_cast and char == "Aether" and ability_name == "Elemental Burst"
                    and event.get("burst_variant") == "auto"):
                burst_call_id = event.get("burst_call_id")
                consumed = aether_frostglow
                aether_frostglow = 0
                variant = aether_burst_enhanced if consumed >= 8 else aether_burst_standard
                variant_name = "Enhanced" if consumed >= 8 else "Standard"

                # Aether's Burst talent = index 2 of the N/S/B talent config.
                aether_data = self.party.get("Aether", {})
                b_tal = aether_data.get("talents", "1/13/13")
                if isinstance(b_tal, str):
                    parts = b_tal.split("/")
                    b_lvl = int(parts[2]) if len(parts) > 2 else 13
                elif isinstance(b_tal, (list, tuple)) and len(b_tal) > 2:
                    b_lvl = int(b_tal[2])
                else:
                    b_lvl = 13

                mv = get_ability_motion_value("Aether", "Burst (Stellar Swirl)",
                                              "Ice Javelin Single Strike DMG", b_lvl, stacks=consumed)

                # Drop the pre-scheduled hits of THIS burst call from the cast instant
                # onwards and insert the chosen variant's hits at cast + their own
                # delay. The >= matters: the ability's own first tick lands exactly on
                # the cast time, and the old "rewrite that tick in place" step is gone,
                # so keeping it would draw the first tick twice (the stale scheduled
                # one with its unscaled MV, plus the variant's).
                if burst_call_id is not None:
                    self.global_events = [
                        ev for ev in self.global_events
                        if not (ev.get("event_type") == "HIT"
                                and ev.get("burst_call_id") == burst_call_id
                                and ev["global_time"] >= t - _WINDOW_EPS)
                    ]
                    # The filter may remove events that sat before the marker, so
                    # re-anchor it before inserting the variant's ticks after it.
                    i = next(k for k, ev in enumerate(self.global_events) if ev is event)
                offset = 1
                for h in variant.hits:
                    sub = {
                        "global_time": t + h.relative_delay,
                        "character": "Aether",
                        "action": f"Elemental Burst ({h.name})",
                        "category": h.category,
                        "elem_app": h.elemental_app if h.elemental_app else "-",
                        "element": h.element,
                        "event_type": "HIT",
                        "hit_name": h.name,
                        "ability_name": "Elemental Burst",
                        "stat_ref": h.stat_ref,
                        "motion_value": mv,
                        "attack_type": h.attack_type,
                        "hit_offset": h.relative_delay,
                        "cast_time": t,
                        "burst_variant": variant_name,
                        "burst_call_id": burst_call_id,
                        "frostglow_consumed": consumed,
                    }
                    self.global_events.insert(i + offset, sub)
                    offset += 1
                event["burst_variant"] = variant_name
                event["frostglow_consumed"] = consumed

                # Aether C6: Burst consuming Frostglow opens a 15s window where the
                # whole party gains 5% stellar_bonus per consumed stack.
                if aether_data.get("constellation", 0) >= 6:
                    aether_c6_expiration = t + 15.0
                    aether_c6_stacks = consumed
                    event["aether_c6_consumed_on"] = t

            # ---- Frostglow gain: a CAST can grant a flat amount (charged = 2);
            #      every Elemental Skill TICK grants one (max 8). The initial hit
            #      (Skill_Initial) does NOT grant a stack. ----
            if is_cast and char == "Aether" and event.get("frostglow_on_cast"):
                aether_frostglow = min(8, aether_frostglow + int(event["frostglow_on_cast"]))
            if (e_type == "HIT" and char == "Aether" and ability_name == "Elemental Skill"
                    and hit_name != "Skill_Initial"):
                aether_frostglow = min(8, aether_frostglow + 1)

            # 1. Handle Stellar Vortex Timer Expiration
            if active_vortex and active_vortex.is_active and t >= active_vortex.scheduled_explosion_time:
                exp_time = active_vortex.scheduled_explosion_time
                active_vortex.is_active = False

                explosion_event = {
                    "global_time": exp_time,
                    "active_character": active_character,
                    "character": active_vortex.last_trigger,
                    "action": f"Vortex Explosion (Lv{active_vortex.level})",
                    "category": ActionCategory.STELLAR_REACTION,
                    "elem_app": "1U",
                    "element": "Cryo",
                    "event_type": "HIT",
                    "hit_name": f"Vortex_Exp_Lv{active_vortex.level}",
                    "ability_name": "Stellar Vortex",
                    "reaction": f"Vortex Lv{active_vortex.level} Exp",
                    "vortex_metadata": {
                        "primary_credit": active_vortex.last_trigger,
                        "creation_credit": active_vortex.creator,
                        "anemo_contributors": list(active_vortex.anemo_contributors),
                        "cryo_contributors": list(active_vortex.cryo_contributors),
                        "level": active_vortex.level
                    }
                }
                self.global_events.insert(i, explosion_event)
                active_vortex = None
                continue

            # 2. Active Character Tracking
            if e_type == "SWAP_IN":
                active_character = char
                event["active_character"] = active_character
            elif e_type == "SWAP_OUT":
                event["active_character"] = char
                active_character = "None"
                # Aether C2 is deliberately NOT cancelled here: it is a 5s timed
                # buff on the character, not a state of being on field.
            else:
                event["active_character"] = active_character

            fire_vbtd_nuke = False
            if "Mizuki" in self.party:
                mizuki_data = self.party.get("Mizuki", {})
                mizuki_constellation = mizuki_data.get("constellation", 0)
                mizuki_c1_unlocked = mizuki_constellation >= 1
                is_mizuki_skill = "Skill" in ability_name or "Mizuki" in ability_name or char == "Mizuki"

                if char == "Mizuki":
                    # DDS Enters immediately at skill cast
                    if is_cast and char == "Mizuki" and event.get("cast_is_skill"):
                        mizuki_dreamdrifter_active = True

                    # DDS Exits on Swap Out or last tick (Tick13)
                    if e_type == "SWAP_OUT" or hit_name == "Tick13":
                        mizuki_dreamdrifter_active = False
                        mizuki_a4_expiration = -1.0

                # A4 / C1 windows are read BEFORE this event arms them, so the hit that
                # refreshes A4 or applies the C1 shred does not gain their stats.
                mizuki_a4_active = mizuki_dreamdrifter_active and (t <= mizuki_a4_expiration)
                c1_debuff_active = mizuki_c1_unlocked and (t <= mizuki_c1_debuff_expiration)

                # C2's RES shred is refreshed while DDS is up, then allowed to run
                # MIZUKI_C2_LINGER past her last DDS event instead of dying with it.
                if mizuki_dreamdrifter_active:
                    mizuki_c2_expiration = t + MIZUKI_C2_LINGER
                mizuki_c2_active = (mizuki_dreamdrifter_active
                                    or t <= mizuki_c2_expiration)

                if char == "Mizuki":
                    # C1 Debuff Application on every skill hit during DDS
                    if mizuki_c1_unlocked and e_type == "HIT" and is_mizuki_skill and mizuki_dreamdrifter_active:
                        if t >= mizuki_c1_app_cooldown_expires:
                            mizuki_c1_debuff_expiration = t + 3.0
                            mizuki_c1_app_cooldown_expires = t + 3.5

                # A4 Refresh Logic: Triggers on Cryo elemental hit during DDS (no gauge check required)
                if mizuki_dreamdrifter_active and element == "Cryo" and e_type == "HIT":
                    mizuki_a4_expiration = t + 4.0

                # VBTD Quill Assignment & Nuke Firing on Subsequent Skill Ticks
                vbtd_quill_active = False
                if char == "Mizuki" and is_mizuki_skill and hit_name.startswith("Tick"):
                    if mizuki_dreamdrifter_active and mizuki_nuke_armed and t > mizuki_nuke_armed_time:
                        vbtd_quill_active = True
                        fire_vbtd_nuke = True
                        mizuki_nuke_armed = False

                # Inject Auditable States into Event Dict for UI / Console Table
                event["dreamdrifter_state"] = "ON" if mizuki_dreamdrifter_active else "OFF"
                event["mizuki_a4_state"] = "ON" if mizuki_a4_active else "OFF"
                event["mizuki_c2_state"] = "ON" if mizuki_c2_active else "OFF"
                event["vbtd_state"] = "ON" if vbtd_quill_active else "OFF"
                event["c1_debuff_state"] = "ON" if c1_debuff_active else "OFF"
            else:
                event["dreamdrifter_state"] = "OFF"
                event["mizuki_a4_state"] = "OFF"
                event["mizuki_c2_state"] = "OFF"
                event["vbtd_state"] = "OFF"
                event["c1_debuff_state"] = "OFF"

            # 3. Faruzan Buff & Debuff Logic
            if "Faruzan" in self.party:
                # Faruzan's BASE ATK (character + weapon base, ignoring atk% / flat).
                faruzan_base_atk = self.char_initial_stats_map.get("Faruzan", {}).get("base_atk", 0.0)

                # Pressurized Collapse is a TRIGGERED ability: its 0.72s trigger delay
                # and its motion value both come from abilities.py (the MV is resolved
                # at the party's skill talent level), never from this module.
                def _collapse_hit():
                    return self._resolved_triggered_ability(
                        faruzan_pressurized_collapse, "Faruzan").hits[0]

                # The burst CAST starts the device. Its pulse 0 lands on the cast, so
                # the burst's own hit (which resolves after the marker) is already
                # buffed and takes the first quill / collapse through the normal,
                # cooldown-gated triggers below -- no special-casing here.
                if is_cast and char == "Faruzan" and ability_name == "Elemental Burst":
                    faruzan_pulses = [t + FARUZAN_PULSE_INTERVAL * k
                                      for k in range(FARUZAN_PULSE_COUNT)]
                    faruzan_quills = 0

                # Land every pulse whose time has come (a long gap can consume
                # several). Each pulse is a plain refresh: buff and shred to 4s from
                # the pulse, and one quill in hand. Nothing stacks, so no "bigger
                # number wins" bookkeeping is needed any more.
                while faruzan_pulses and faruzan_pulses[0] <= t + _WINDOW_EPS:
                    pulse_time = faruzan_pulses.pop(0)
                    faruzan_buff_expiration = pulse_time + FARUZAN_EFFECT_WINDOW
                    faruzan_debuff_expiration = pulse_time + FARUZAN_EFFECT_WINDOW
                    faruzan_quills = 1

                # Read the windows AFTER the pulses above: the first hit is included.
                faruzan_debuff_active = (faruzan_debuff_expiration is not None) and (t <= faruzan_debuff_expiration)
                faruzan_buff_active = (faruzan_buff_expiration is not None) and (t <= faruzan_buff_expiration)

                # Pressurized Collapse also applies the shred: a plain 4s refresh.
                if e_type == "HIT" and hit_name == "Pressurized_Collapse":
                    faruzan_debuff_expiration = t + FARUZAN_EFFECT_WINDOW

                # 2. Pressurized Collapse proc while the buff is up (3s CD from the
                #    trigger). The CD alone prevents chaining, so a collapse hit may
                #    trigger the next one.
                if faruzan_buff_active and e_type == "HIT":
                    if t >= faruzan_collapse_cd_expires:
                        faruzan_collapse_cd_expires = t + FARUZAN_COLLAPSE_CD
                        self._insert_triggered_hit(
                            _collapse_hit(), event, t, faruzan_pressurized_collapse.name,
                            index=i + 1, hit_name="Pressurized_Collapse", owner="Faruzan")

                # 3. Faruzan Quill: 32% of her BASE_ATK added to any ANEMO + STANDARD
                #    hit by a buffed character (base = character+weapon, ignores atk% /
                #    flat). Anyone counts, on or off field, herself included. A quill
                #    is spent at most once per pulse and 0.8s apart.
                faruzan_quill_active = False
                if (e_type == "HIT" and faruzan_buff_active and element == "Anemo"
                        and cat == ActionCategory.STANDARD_DMG
                        and faruzan_quills > 0
                        and t >= faruzan_quill_cd_expires):
                    faruzan_quills = 0
                    faruzan_quill_cd_expires = t + FARUZAN_QUILL_CD
                    faruzan_quill_active = True

                # Buff stat effects (crit_dmg / anemo_bonus) apply only to ANEMO hits,
                # so the buff state is shown as ON for Anemo-element events only.
                event["faruzan_buff_state"] = "ON" if faruzan_buff_active else "OFF"
                # Window-only flag: gates Faruzan's buff PER-CONTRIBUTOR in swirl reactions
                # (the buff only reaches the ACTIVE character).
                event["faruzan_buff_window"] = "ON" if faruzan_buff_active else "OFF"
                event["faruzan_debuff_state"] = "ON" if faruzan_debuff_active else "OFF"
                event["faruzan_quill_state"] = "ON" if faruzan_quill_active else "OFF"
            else:
                event["faruzan_buff_state"] = "OFF"
                event["faruzan_debuff_state"] = "OFF"
                event["faruzan_quill_state"] = "OFF"

            # 4. Elemental Aura & Reaction Processing
            reaction = None
            is_stellar_swirl = False

            # Windows granted BY this event are read from their PRE-event state, so the
            # triggering hit never benefits from the effect it just procced (the game
            # resolves damage before anything the hit applies). Same rule as HotF.
            vv_active = (vv_expiration_time is not None) and (t <= vv_expiration_time)
            instructor_active = (instructor_expiration_time is not None) and (t <= instructor_expiration_time)
            # Aura the event is RESOLVED AGAINST: the gauge as it stands before this
            # event applies anything (non-damage rows simply keep the current gauge).
            aura_before_u = aura_tracker.current_gauge
            cryo_aura_present = aura_before_u > 0.0

            if e_type == "HIT":
                gauge_u = self._parse_gauge(elem_app)
                # Cryo Resonance requires the enemy to ALREADY be Cryo-affected, so read
                # the gauge after decay is advanced to this timestamp but BEFORE this
                # hit's own elemental application (a hit cannot benefit from the aura
                # it creates).
                aura_tracker.advance_time(t)
                aura_before_u = aura_tracker.current_gauge
                cryo_aura_present = aura_before_u > 0.0
                reaction, is_stellar_swirl, swirl_meta = aura_tracker.apply_element(element, gauge_u, char, t)

                # VV Shred trigger
                # VV only procs when the holder is ON THE FIELD and triggers the swirl.
                if is_stellar_swirl and vv_holder and char == vv_holder and active_character == char:
                    vv_expiration_time = t + 10.0

                # Instructor trigger: the holder must be ON FIELD and trigger the
                # swirl themselves; subsequent triggers refresh the 8s timer.
                if (is_stellar_swirl and instructor_holder and char == instructor_holder
                        and active_character == char):
                    instructor_expiration_time = t + 8.0

                # Stellar Vortex & Stellar Swirl mechanics
                if is_stellar_swirl and swirl_meta:
                    current_c1_active = (event.get("c1_debuff_state") == "ON")
                    if current_c1_active:
                        mizuki_c1_debuff_expiration = -1.0

                    swirl_hit_event = {
                        "global_time": t,
                        "active_character": active_character,
                        "character": char,
                        "action": stellar_swirl_hit.name,
                        "category": stellar_swirl_hit.category,
                        "elem_app": stellar_swirl_hit.elemental_app if stellar_swirl_hit.elemental_app else "-",
                        "element": stellar_swirl_hit.element,
                        "event_type": "HIT",
                        "hit_name": "Stellar_Swirl_Hit",
                        "ability_name": "Stellar Swirl",
                        "stat_ref": stellar_swirl_hit.stat_ref,
                        "motion_value": stellar_swirl_hit.motion_value,
                        "attack_type": stellar_swirl_hit.attack_type,
                        "reaction": "Stellar Swirl",
                        "swirl_metadata": swirl_meta,
                        "c1_empowered": current_c1_active,
                        "dreamdrifter_state": event.get("dreamdrifter_state", "OFF"),
                        "mizuki_a4_state": event.get("mizuki_a4_state", "OFF"),
                        "mizuki_c2_state": event.get("mizuki_c2_state", "OFF"),
                        "vbtd_state": event.get("vbtd_state", "OFF"),
                        "c1_debuff_state": event.get("c1_debuff_state", "OFF"),
                        "mizuki_c1_quill_state": "ON" if current_c1_active else "OFF",
                        "faruzan_buff_state": event.get("faruzan_buff_state", "OFF"),
                        "faruzan_buff_window": event.get("faruzan_buff_window", "OFF"),
                        "faruzan_debuff_state": event.get("faruzan_debuff_state", "OFF"),
                        "aether_c2_state": event.get("aether_c2_state", "OFF"),
                        "marvelous_stacks": event.get("marvelous_stacks", 0),
                        "hotf_state": event.get("hotf_state", "OFF"),                        
                    }
                    self.global_events.insert(i + 1, swirl_hit_event)

                    if current_c1_active:
                        # C1 quill = 550% of Mizuki's EM at the swirl moment; its base is
                        # computed in the reaction calc from Mizuki's event-time stats.
                        swirl_hit_event["c1_quill"] = True

                        # Triggered hit: delay comes from mizuki_c1_mini_nuke_hit.
                        self._insert_triggered_hit(
                            mizuki_c1_mini_nuke_hit, event, t, "Mizuki C1",
                            index=i + 2, hit_name="C1_Mini_Nuke", owner="Mizuki")

                    if active_vortex is None or not active_vortex.is_active:
                        # Anastasya A4: vortices spawn already at level 2 and only
                        # need 3 further stellar swirls to detonate early.
                        if "Anastasya" in self.party:
                            active_vortex = StellarVortex(swirl_meta, t, start_level=2,
                                                          detonation_swirls=4)
                        else:
                            active_vortex = StellarVortex(swirl_meta, t)
                        reaction = "SSW (Vortex Spawn)"
                    else:
                        exploded, reaction = active_vortex.inherit_swirl(swirl_meta)
                        if exploded:
                            explosion_event = {
                                "global_time": t,
                                "active_character": active_character,
                                "character": active_vortex.last_trigger,
                                "action": f"Vortex Explosion (Lv{active_vortex.level} Early)",
                                "category": ActionCategory.STELLAR_REACTION,
                                "elem_app": "1U",
                                "element": "Cryo",
                                "event_type": "HIT",
                                "hit_name": f"Vortex_Exp_Lv{active_vortex.level}",
                                "ability_name": "Stellar Vortex",
                                "reaction": f"Vortex Lv{active_vortex.level} Exp",
                                "vortex_metadata": {
                                    "primary_credit": active_vortex.last_trigger,
                                    "creation_credit": active_vortex.creator,
                                    "anemo_contributors": list(active_vortex.anemo_contributors),
                                    "cryo_contributors": list(active_vortex.cryo_contributors),
                                    "level": active_vortex.level
                                },
                                "faruzan_buff_state": event.get("faruzan_buff_state", "OFF"),
                                "faruzan_buff_window": event.get("faruzan_buff_window", "OFF"),
                                "faruzan_debuff_state": event.get("faruzan_debuff_state", "OFF"),
                                "aether_c2_state": event.get("aether_c2_state", "OFF"),
                                "marvelous_stacks": event.get("marvelous_stacks", 0),
                                "hotf_state": event.get("hotf_state", "OFF"),
                                "dreamdrifter_state": event.get("dreamdrifter_state", "OFF"),
                                "mizuki_c2_state": event.get("mizuki_c2_state", "OFF")
                            }
                            insertion_offset = 3 if c1_debuff_active else 2
                            self.global_events.insert(i + insertion_offset, explosion_event)
                            active_vortex = None

            # 5. Mizuki Nuke Preparation Check
            if is_stellar_swirl and char == "Mizuki" and mizuki_dreamdrifter_active:
                if t >= mizuki_nuke_prep_cd_expires:
                    mizuki_nuke_armed = True
                    mizuki_nuke_armed_time = t
                    mizuki_nuke_prep_cd_expires = t + 2.5

            # VBTD Nuke Hit Insertion (fired on subsequent skill tick)
            if fire_vbtd_nuke:
                # Triggered hit: delay comes from mizuki_nuke_hit (0.500s).
                nuke_offset = 1
                if is_stellar_swirl and swirl_meta:
                    nuke_offset += 1
                    if current_c1_active:
                        nuke_offset += 1
                self._insert_triggered_hit(
                    mizuki_nuke_hit, event, t, "Mizuki Nuke",
                    index=i + nuke_offset, owner="Mizuki", extra={"vbtd_state": "OFF"})

            # The Aura column reports the state this event was resolved against (before
            # its own elemental application), so it only changes on the NEXT row after
            # the hit that applied the element - and it always agrees with
            # cryo_resonance_state. The post-hit gauge is kept for debugging.
            event["cryo_aura"] = f"{aura_before_u:.2f}U"
            event["cryo_aura_after"] = f"{aura_tracker.current_gauge:.2f}U"
            event["reaction"] = reaction if reaction else "-"

            event["vv_state"] = "ON" if vv_active else "OFF"

            event["instructor_state"] = "ON" if instructor_active else "OFF"

            # Cryo Resonance needs BOTH a Cryo-affected enemy AND 2+ Cryo characters.
            # The aura is the PRE-application one (see 4.): the hit that applies Cryo
            # from a clean enemy does not get the 15% CR.
            cryo_resonance_active = cryo_resonance_enabled and cryo_aura_present
            event["cryo_resonance_state"] = "ON" if cryo_resonance_active else "OFF"

            # 6. Aether C2, C6 & Frostglow audit columns.
            aether_data = self.party.get("Aether", {})
            aether_c2_ok = aether_data.get("constellation", 0) >= 2

            # C2 Enhanced state is resolved from the PRE-arm value, so the applying hit does
            # NOT benefit from a C2E it just triggered (the game deals damage first).
            # Expired timers are pruned first: everything left is still live.
            aether_c2_basic_until = {n: u for n, u in aether_c2_basic_until.items() if u > t}
            aether_c2_enhanced_until = {n: u for n, u in aether_c2_enhanced_until.items() if u > t}
            c2_holder = active_character if active_character not in (None, "None") else None
            c2_enh_on = (aether_c2_ok
                         and c2_holder is not None
                         and c2_holder in aether_c2_basic_until
                         and c2_holder in aether_c2_enhanced_until)

            if aether_c2_ok and c2_holder is not None:
                # C2 Basic arms for the ACTIVE character on a skill TICK (not the cast).
                if e_type == "HIT" and char == "Aether" and ability_name == "Elemental Skill" and hit_name != "Skill_Initial":
                    aether_c2_basic_until[c2_holder] = t + AETHER_C2_DURATION

                # C2 Enhanced: Basic is on AND that SAME character deals Stellar DMG
                # or triggers a swirl. A swirl from another party member must not
                # arm it for whoever happens to be on field.
                if c2_holder in aether_c2_basic_until and char == c2_holder:
                    if (e_type == "HIT" and cat == ActionCategory.STELLAR_DMG) or is_stellar_swirl:
                        aether_c2_enhanced_until[c2_holder] = t + AETHER_C2_DURATION

            # Audit columns (always populated so the table stays column-stable).
            c2_basic_on = (aether_c2_ok
                           and c2_holder is not None
                           and c2_holder in aether_c2_basic_until)
            event["aether_c2_state"] = "ON" if c2_basic_on else "OFF"
            event["aether_c2_enhanced_state"] = "ON" if c2_enh_on else "OFF"

            # Frostglow + Aether C6 (15s window) audit columns.
            c6_on = (aether_data.get("constellation", 0) >= 6
                     and aether_c6_expiration is not None and t <= aether_c6_expiration)
            # On burst events show the number of stacks that were consumed (pre-reset);
            # otherwise the current stack count.
            event["frostglow_stacks"] = event.get("frostglow_consumed", aether_frostglow)
            event["aether_c6_state"] = "ON" if c6_on else "OFF"
            event["aether_c6_stacks"] = aether_c6_stacks if c6_on else 0

            # 6b. Sucrose buff windows: A4 (skill/burst hit), C6 (burst), A1 (swirl).
            if "Sucrose" in self.party:
                # Read the windows BEFORE arming them: the hit/cast that triggers one
                # of her passives does not gain that passive (damage resolves first).
                # _WINDOW_EPS keeps the hit that lands exactly on the closing edge
                # inside the window (float addition is not associative).
                a1_on = sucrose_a1_expiration is not None and t <= sucrose_a1_expiration + _WINDOW_EPS
                a4_on = sucrose_a4_expiration is not None and t <= sucrose_a4_expiration + _WINDOW_EPS
                c6_on = sucrose_c6_expiration is not None and t <= sucrose_c6_expiration + _WINDOW_EPS

                if e_type == "HIT" and char == "Sucrose" and ability_name in ("Sucrose Skill", "Sucrose Burst"):
                    sucrose_a4_expiration = t + 8.0

                # C6: the party cryo_bonus field exists for exactly one burst cast.
                # Arm it ONCE at the cast (hit offset 0) and end it with the LAST
                # burst hit (SUCROSE_BURST_WINDOW), so re-hitting never extends it
                # past the field's lifetime. Verified window: [cast, cast + 5.729].
                if (e_type == "HIT" and char == "Sucrose" and ability_name == "Sucrose Burst"
                        and self.party.get("Sucrose", {}).get("constellation", 0) >= 6
                        and event.get("hit_offset", 0.0) == 0.0):
                    sucrose_c6_expiration = t + SUCROSE_BURST_WINDOW

                # A1 only procs when Sucrose HERSELF triggers a swirl (like Mizuki's
                # nuke preparation), refreshing the 8s non-Anemo EM buff.
                if char == "Sucrose" and is_stellar_swirl:
                    sucrose_a1_expiration = t + 8.0

                event["sucrose_a1_state"] = "ON" if a1_on else "OFF"
                event["sucrose_a4_state"] = "ON" if a4_on else "OFF"
                event["sucrose_c6_state"] = "ON" if c6_on else "OFF"
            else:
                event["sucrose_a1_state"] = "OFF"
                event["sucrose_a4_state"] = "OFF"
                event["sucrose_c6_state"] = "OFF"

            # 6c. Weapon passives (holder-only): Exaiphanes Blade ATK proc + Silver Light stacks.
            #      Exaiphanes: the holder's HITS grant +40% ATK for 8s, internal 5s CD.
            exaiphanes_holder = self._weapon_holder("Exaiphanes Blade")
            # "after every hit": the flag reflects a buff already active BEFORE this
            # hit proc, so the triggering hit itself does NOT get the +40% ATK.
            exaiphanes_on = (exaiphanes_atk_expiration is not None
                             and t < exaiphanes_atk_expiration and exaiphanes_holder is not None)
            event["exaiphanes_blade_state"] = "ON" if exaiphanes_on else "OFF"
            if (e_type == "HIT" and exaiphanes_holder == char
                    and t >= exaiphanes_atk_proc_cd):
                exaiphanes_atk_expiration = t + 8.0
                exaiphanes_atk_proc_cd = t + 5.0

            #      Silver Light: the holder gains +1 stack per skill cast (and Odette
            #      recast), each stack expiring after 12s.
            silver_holder = self._weapon_holder("Silver Light")
            # One stack per skill CAST (any skill ability, recast included).
            if is_cast and silver_holder == char and event.get("cast_is_skill"):
                silver_light_stack_expiries.append(t + 12.0)
            if silver_holder is not None:
                silver_light_stack_expiries = [x for x in silver_light_stack_expiries if x > t]
                event["silver_light_stacks"] = len(silver_light_stack_expiries)
            else:
                event["silver_light_stacks"] = 0

            #      The Widsith: taking the field grants the roll buff for 10s, with a
            #      30s cooldown measured from the trigger, so re-entering early does
            #      not refresh it. "Average" applies one third of all three outcomes
            #      at once; "All EM" applies the full EM roll only.
            if widsith_holder is not None:
                # Taking the field arms it, so the SWAP_IN row itself shows the
                # pre-arm state (the buff applies to what comes after).
                widsith_on = (widsith_expiration is not None
                              and t <= widsith_expiration + _WINDOW_EPS)
                if e_type == "SWAP_IN" and char == widsith_holder and t >= widsith_proc_cd:
                    widsith_expiration = t + 10.0
                    widsith_proc_cd = t + 30.0
                event["widsith_state"] = "ON" if widsith_on else "OFF"
            else:
                event["widsith_state"] = "OFF"

            #      Sacrificial Jade: the passive is up while the wielder is off the
            #      field. >10s of CONTINUOUS on-field time removes it, and >=5s of
            #      continuous off-field time brings it back. It starts active.
            if jade_holder is not None:
                holder_active = (active_character == jade_holder)
                if holder_active != jade_was_active:
                    jade_was_active = holder_active
                    jade_state_since = t
                if holder_active and jade_active and (t - jade_state_since) > 10.0 + _WINDOW_EPS:
                    jade_active = False
                elif (not holder_active) and (not jade_active) and \
                        (t - jade_state_since) >= 5.0 - _WINDOW_EPS:
                    jade_active = True
                event["sacrificial_jade_state"] = "ON" if jade_active else "OFF"
            else:
                event["sacrificial_jade_state"] = "OFF"

            #      Sunny Morning Sleep-In: three independent self windows.
            #      swirl <- the holder is the anemo contributor of a stellar swirl
            #      skill <- a STANDARD hit whose attack type is Skill
            #      burst <- a STANDARD hit whose attack type is Burst
            if sunny_holder is not None:
                attack_type = event.get("attack_type")
                is_standard = (cat == ActionCategory.STANDARD_DMG)
                # Read the three windows BEFORE arming them (same rule as everything else).
                sunny_swirl_on = (sunny_swirl_expiration is not None
                                  and t <= sunny_swirl_expiration + _WINDOW_EPS)
                sunny_skill_on = (sunny_skill_expiration is not None
                                  and t <= sunny_skill_expiration + _WINDOW_EPS)
                sunny_burst_on = (sunny_burst_expiration is not None
                                  and t <= sunny_burst_expiration + _WINDOW_EPS)
                if e_type == "HIT" and char == sunny_holder and is_stellar_swirl:
                    sunny_swirl_expiration = t + 6.0
                if (e_type == "HIT" and char == sunny_holder and is_standard
                        and attack_type == AttackType.SKILL):
                    sunny_skill_expiration = t + 9.0
                if (e_type == "HIT" and char == sunny_holder and is_standard
                        and attack_type == AttackType.BURST):
                    sunny_burst_expiration = t + 30.0
                event["sunny_swirl_state"] = "ON" if sunny_swirl_on else "OFF"
                event["sunny_skill_state"] = "ON" if sunny_skill_on else "OFF"
                event["sunny_burst_state"] = "ON" if sunny_burst_on else "OFF"
            else:
                event["sunny_swirl_state"] = "OFF"
                event["sunny_skill_state"] = "OFF"
                event["sunny_burst_state"] = "OFF"

            #      Wandering Evenstar: a 12s buff every 10s from the trial start, so
            #      the holder always has a 2s overlap with two active instances.
            #      The stack count is a closed form of t (no trigger events needed).
            if evenstar_holder is not None:
                last_start = int(t // 10.0)
                first_start = max(0, int((t - 12.0) // 10.0) + 1)
                event["evenstar_stacks"] = max(0, last_start - first_start + 1)
            else:
                event["evenstar_stacks"] = 0

            #      Thrilling Tales: the holder's swap-out arms the buff for the NEXT
            #      character to take the field (10s, 20s cooldown from the trigger).
            if ttds_holder is not None:
                if e_type == "SWAP_OUT" and char == ttds_holder and t >= ttds_cd_ready:
                    ttds_pending = True
                    ttds_cd_ready = t + 20.0
                if ttds_pending and e_type == "SWAP_IN" and char != ttds_holder:
                    ttds_target = char
                    ttds_expiration = t + 10.0
                    ttds_pending = False
                ttds_on = (ttds_target is not None
                           and char == ttds_target
                           and active_character == ttds_target
                           and ttds_expiration is not None
                           and t <= ttds_expiration + _WINDOW_EPS)
                event["ttds_state"] = "ON" if ttds_on else "OFF"
            else:
                event["ttds_state"] = "OFF"

            #      Starsealed Edict: a 20s EM window opened by the holder's skill CAST
            #      (first hit of a skill ability). Every stellar swirl by ANYONE while
            #      it is up adds a stack, capped at STARSEALED_MAX_STACKS; refreshing
            #      or expiring resets them to 0.
            if starsealed_holder is not None:
                if (is_cast and char == starsealed_holder
                        and event.get("attack_type") == AttackType.SKILL):
                    starsealed_expiration = t + 20.0
                    starsealed_stacks = 0
                starsealed_on = (starsealed_expiration is not None
                                 and t <= starsealed_expiration + _WINDOW_EPS)
                if starsealed_on and is_stellar_swirl and starsealed_stacks < STARSEALED_MAX_STACKS:
                    starsealed_stacks += 1
                if not starsealed_on:
                    starsealed_stacks = 0
                event["starsealed_state"] = "ON" if starsealed_on else "OFF"
                event["starsealed_stacks"] = starsealed_stacks if starsealed_on else 0
            else:
                event["starsealed_state"] = "OFF"
                event["starsealed_stacks"] = 0

            #      Whitelake Frostfeather: one stack per skill hit (0.1s gain CD), each
            #      stack lasting 8s on its own; at 3 stacks a new stack refreshes the
            #      OLDEST one. Per stack: ATK%. At exactly 3 stacks: stellar crit DMG.
            if whitlake_holder is not None:
                whitlake_stack_expiries = [x for x in whitlake_stack_expiries if x > t]
                if (e_type == "HIT" and char == whitlake_holder
                        and event.get("attack_type") == AttackType.SKILL
                        and t >= whitlake_gain_cd_ready):
                    if len(whitlake_stack_expiries) >= 3:
                        whitlake_stack_expiries.remove(min(whitlake_stack_expiries))
                    whitlake_stack_expiries.append(t + 8.0)
                    whitlake_gain_cd_ready = t + 0.1
                whitlake_stacks = len(whitlake_stack_expiries)
                event["whitlake_stacks"] = whitlake_stacks
                event["whitlake_max_state"] = "ON" if whitlake_stacks >= 3 else "OFF"
            else:
                event["whitlake_stacks"] = 0
                event["whitlake_max_state"] = "OFF"

            #      Finale Of The Deep: 15s ATK% on a standard skill hit, 10s CD,
            #      refreshed by later triggers.
            if finale_holder is not None:
                if (e_type == "HIT" and char == finale_holder
                        and cat == ActionCategory.STANDARD_DMG
                        and event.get("attack_type") == AttackType.SKILL
                        and t >= finale_cd_ready):
                    finale_expiration = t + 15.0
                    finale_cd_ready = t + 10.0
                finale_on = (finale_expiration is not None
                             and t <= finale_expiration + _WINDOW_EPS)
                event["finale_state"] = "ON" if finale_on else "OFF"
            else:
                event["finale_state"] = "OFF"

            #      Rainbow Serpent's Rain Bow: only a hit the holder deals while
            #      OFF the field counts (owner != active), and it opens an 8s ATK%
            #      window that refreshes on every later off-field hit.
            if rainbow_bow_holder is not None:
                rainbow_bow_on = (rainbow_bow_expiration is not None
                                  and t <= rainbow_bow_expiration + _WINDOW_EPS)
                if (e_type == "HIT" and char == rainbow_bow_holder
                        and active_character != rainbow_bow_holder):
                    rainbow_bow_expiration = t + 8.0
                event["rainbow_bow_state"] = "ON" if rainbow_bow_on else "OFF"
            else:
                event["rainbow_bow_state"] = "OFF"

            #      Breezeborne Refrain: skill/burst damage grants a sigil (0.03s CD,
            #      sigils never expire). At 3 the sigils reset and the whole party
            #      gains stellar_bonus for 12s; no sigils are gained meanwhile.
            if breezeborne_holder is not None:
                breezeborne_on = (breezeborne_expiration is not None
                                  and t <= breezeborne_expiration + _WINDOW_EPS)
                if not breezeborne_on:
                    breezeborne_expiration = None
                    if (e_type == "HIT" and char == breezeborne_holder
                            and event.get("attack_type") in (AttackType.SKILL, AttackType.BURST)
                            and t >= breezeborne_gain_cd_ready):
                        breezeborne_sigils += 1
                        breezeborne_gain_cd_ready = t + 0.03
                        if breezeborne_sigils >= 3:
                            breezeborne_sigils = 0
                            breezeborne_expiration = t + 12.0
                            breezeborne_on = True
                event["breezeborne_sigils"] = breezeborne_sigils
                event["breezeborne_state"] = "ON" if breezeborne_on else "OFF"
            else:
                event["breezeborne_sigils"] = 0
                event["breezeborne_state"] = "OFF"

            #      Elegy for the End: skill/burst damage grants a sigil (0.2s CD).
            #      At 4 the sigils reset, the party gets ATK% + EM for 12s and no
            #      further sigils are gained for 20s.
            if elegy_holder is not None:
                elegy_on = (elegy_expiration is not None
                            and t <= elegy_expiration + _WINDOW_EPS)
                if (e_type == "HIT" and char == elegy_holder
                        and event.get("attack_type") in (AttackType.SKILL, AttackType.BURST)
                        and t >= elegy_gain_cd_ready and t >= elegy_lockout_until):
                    elegy_sigils += 1
                    elegy_gain_cd_ready = t + 0.2
                    if elegy_sigils >= 4:
                        elegy_sigils = 0
                        elegy_expiration = t + 12.0
                        elegy_lockout_until = t + 20.0
                        elegy_on = True
                event["elegy_sigils"] = elegy_sigils
                event["elegy_state"] = "ON" if elegy_on else "OFF"
            else:
                event["elegy_sigils"] = 0
                event["elegy_state"] = "OFF"

            #      New Bough: a skill hit opens/refreshes a 12s window; ANY damage hit
            #      by the holder inside it adds a stack (max 3), at most one per second
            #      (the opening skill hit counts as the first one).
            if newbough_holder is not None:
                newbough_window = (newbough_expiration is not None
                                   and t <= newbough_expiration + _WINDOW_EPS)
                if not newbough_window:
                    newbough_expiration = None
                    newbough_stacks = 0
                if is_cast and char == newbough_holder and event.get("attack_type") == AttackType.SKILL:
                    newbough_expiration = t + 12.0
                    newbough_window = True
                if (e_type == "HIT" and char == newbough_holder and newbough_window
                        and newbough_stacks < 3 and t >= newbough_last_gain + 1.0):
                    newbough_stacks += 1
                    newbough_last_gain = t
                event["newbough_stacks"] = newbough_stacks
            else:
                event["newbough_stacks"] = 0

            #      Silverdawn: skill/burst damage opens a 6s self window. Every stellar
            #      swirl the holder triggers, or stellar hit they deal, extends it by
            #      3s (0.1s CD, at most 8 extensions => 30s cap).
            if silverdawn_holder is not None:
                # Window is read from the pre-event state: the skill/burst hit that
                # opens it does not benefit from it.
                silverdawn_on = (silverdawn_expiration is not None
                                 and t <= silverdawn_expiration + _WINDOW_EPS)
                if (is_cast and char == silverdawn_holder
                        and event.get("attack_type") in (AttackType.SKILL, AttackType.BURST)):
                    silverdawn_expiration = t + 6.0
                    silverdawn_extensions = 0
                if (silverdawn_on and char == silverdawn_holder
                        and (cat == ActionCategory.STELLAR_DMG or is_stellar_swirl)
                        and silverdawn_extensions < 8
                        and t >= silverdawn_ext_cd_ready):
                    silverdawn_expiration += 3.0
                    silverdawn_extensions += 1
                    silverdawn_ext_cd_ready = t + 0.1
                event["silverdawn_state"] = "ON" if silverdawn_on else "OFF"
                event["silverdawn_extensions"] = (silverdawn_extensions
                                                  if silverdawn_on else 0)
            else:
                event["silverdawn_state"] = "OFF"
                event["silverdawn_extensions"] = 0

            # 7. Odette: shadow window (Marvelous/A1, C2 shred, C6 elevation) and
            #    Snow Swan's Dream (SSD, shared at 50% with the party at C4).
            if "Odette" in self.party:
                odette_cons7 = self.party["Odette"].get("constellation", 0)
                # C1+: max stacks 6 and transfer rate doubles to 2/s.
                marvelous_max = 6 if odette_cons7 >= 1 else 4
                marvelous_rate = 2 if odette_cons7 >= 1 else 1

                # The CAST of the skill or burst spawns/refreshes the shadow (the
                # recast does not).
                is_odette_cast = (is_cast and char == "Odette"
                                  and ability_name in ("Skill Cast", "Odette Burst"))

                # The shadow is INCLUSIVE on its own cast hit (that hit already has
                # the shred / elevation), unlike most windows in this engine.
                shadow_on = (odette_shadow_expiration is not None
                             and t <= odette_shadow_expiration + _WINDOW_EPS)
                ssd_on = (odette_ssd_expiration is not None
                          and t <= odette_ssd_expiration + _WINDOW_EPS)
                if is_odette_cast:
                    # Skill cast OR burst cast (NOT recast) spawns/refreshes it.
                    odette_shadow_expiration = t + ODETTE_SHADOW_WINDOW
                    odette_swap_time = None
                    # SSD is cast by the BURST only; its window is independent.
                    if ability_name == "Odette Burst":
                        odette_ssd_expiration = t + ODETTE_SSD_WINDOW
                shadow_active = shadow_on or is_odette_cast
                ssd_active = ssd_on or (is_odette_cast and ability_name == "Odette Burst")

                if (e_type == "SWAP_OUT" and char == "Odette" and shadow_active
                        and odette_swap_time is None):
                    # Anchor the decay clock at her FIRST swap-out after the cast.
                    # Later swap-outs must not re-anchor it (that would refill the
                    # pool on re-entry); only a new cast sets it back to None.
                    odette_swap_time = t

                odette_stacks = 0
                party_stacks = 0
                if shadow_active:
                    if odette_swap_time is None or t < odette_swap_time:
                        odette_stacks = marvelous_max
                    elif odette_cons7 >= 6:
                        # C6: she KEEPS the full pool; the party ramps at the C1 rate.
                        odette_stacks = marvelous_max
                        party_stacks = min(marvelous_max,
                                           int((t - odette_swap_time) * marvelous_rate))
                    else:
                        # Off-field, her stacks decay at `rate`/s and transfer to party.
                        stacks_transferred = min(marvelous_max,
                                                 int((t - odette_swap_time) * marvelous_rate))
                        odette_stacks = marvelous_max - stacks_transferred
                        party_stacks = stacks_transferred

                event["marvelous_stacks"] = (odette_stacks if char == "Odette"
                                             else party_stacks)
                event["odette_shadow_state"] = "ON" if shadow_active else "OFF"
                event["odette_ssd_state"] = "ON" if ssd_active else "OFF"

                # ---- C1: extra stellar hit right after the recast's stellar hit ----
                if (odette_cons7 >= 1 and e_type == "HIT" and char == "Odette"
                        and ability_name == "Skill Recast"
                        and hit_name == "Skill_Stellar"):
                    self._insert_triggered_hit_chrono(
                        odette_c1_stellar_hit, event, t,
                        "C1 Extra Stellar", start_index=i + 1, owner="Odette")

                # ---- C4: while SSD is up, ANY party stellar hit triggers it;
                #          3.5s CD measured from the TRIGGER (like Diona's paws) ----
                if (odette_cons7 >= 4 and ssd_active and e_type == "HIT"
                        and cat == ActionCategory.STELLAR_DMG
                        and t >= odette_c4_cd_ready - _WINDOW_EPS):
                    odette_c4_cd_ready = t + ODETTE_C4_PROC_CD
                    self._insert_triggered_hit_chrono(
                        odette_c4_stellar_hit, event, t,
                        "C4 Extra Stellar", start_index=i + 1, owner="Odette")

            else:
                event["marvelous_stacks"] = 0
                event["odette_shadow_state"] = "OFF"
                event["odette_ssd_state"] = "OFF"

            # 7b. Anastasya: Accolades (unsealed/shared), Love, the conditional extra
            #     stellar beat and both Triumph procs.
            if "Anastasya" in self.party:
                ana_cons = self.party["Anastasya"].get("constellation", 0)
                is_ana_skill_cast = (is_cast and char == "Anastasya"
                                     and ability_name == "Skill Tap")
                is_ana_burst_cast = (is_cast and char == "Anastasya"
                                     and ability_name == "To the New World")

                # Cast windows are armed before the first hit, so the burst's own
                # first hit is included.
                if is_ana_burst_cast:
                    anastasya_burst_expiration = t + 20.0
                    anastasya_burst_this_visit = True
                ana_burst_open = (anastasya_burst_expiration is not None
                                  and t <= anastasya_burst_expiration + _WINDOW_EPS)

                # Accolades and Love are INCLUSIVE on the skill cast.
                if is_ana_skill_cast:
                    anastasya_accolades_expiration = t + ANASTASYA_ACCOLADES_WINDOW
                    if ana_cons >= 2:
                        anastasya_love_expiration = t + ANASTASYA_LOVE_WINDOW
                ana_accolades_open = (anastasya_accolades_expiration is not None
                                      and t <= anastasya_accolades_expiration + _WINDOW_EPS)
                ana_love_open = (anastasya_love_expiration is not None
                                 and t <= anastasya_love_expiration + _WINDOW_EPS)

                # Seal: she used her burst and then swapped out. Unseal: her next
                # swap-in, once ANASTASYA_UNSEAL_DELAY has passed SINCE THE SEAL; that
                # swap-in also fires Triumph. The SHARED state lingers afterwards.
                if e_type == "SWAP_OUT" and char == "Anastasya":
                    if anastasya_burst_this_visit:
                        anastasya_sealed = True
                        anastasya_seal_time = t
                        anastasya_triumph_armed = True
                        anastasya_triumph_ready_at = t + ANASTASYA_UNSEAL_DELAY
                    anastasya_burst_this_visit = False
                if e_type == "SWAP_IN" and char == "Anastasya":
                    anastasya_burst_this_visit = False
                    if (anastasya_triumph_armed
                            and anastasya_triumph_ready_at is not None
                            and t >= anastasya_triumph_ready_at - _WINDOW_EPS):
                        anastasya_triumph_armed = False
                        anastasya_sealed = False
                        anastasya_unseal_time = t
                        self._insert_triggered_hit_chrono(
                            anastasya_triumph.hits[0], event, t,
                            anastasya_triumph.name, start_index=i + 1,
                            owner="Anastasya")

                ana_shared = (anastasya_sealed
                              or (anastasya_unseal_time is not None
                                  and t <= anastasya_unseal_time + ANASTASYA_SHARED_LINGER + _WINDOW_EPS))

                # Conditional hit: while her burst buff is up, every stellar beat of
                # her skill additionally fires an extra Stellar Swirl DMG hit.
                if (e_type == "HIT" and char == "Anastasya"
                        and hit_name.startswith("Palestar Crown Stellar")
                        and ana_burst_open):
                    self._insert_triggered_hit(
                        anastasya_extra_stellar.hits[0], event, t,
                        anastasya_extra_stellar.name, index=i + 1,
                        owner="Anastasya", extra={"burst_call_id": None})

                # C6: while Love is up, EVERY other character's swap-in fires the
                # stronger Triumph (her ability), 15s per-character CD.
                if (ana_cons >= 6 and ana_love_open and e_type == "SWAP_IN"
                        and char not in (None, "Anastasya")
                        and t >= anastasya_c6_triumph_ready.get(char, 0.0) - _WINDOW_EPS):
                    anastasya_c6_triumph_ready[char] = t + ANASTASYA_C6_TRIUMPH_CD
                    self._insert_triggered_hit_chrono(
                        anastasya_c6_triumph.hits[0], event, t,
                        anastasya_c6_triumph.name, start_index=i + 1,
                        owner="Anastasya")

                # Audit flags. The two Accolades variants are mutually exclusive.
                event["anastasya_burst_state"] = "ON" if ana_burst_open else "OFF"
                event["anastasya_accolades_state"] = "ON" if ana_accolades_open else "OFF"
                event["anastasya_accolades_unsealed_state"] = (
                    "ON" if ana_accolades_open and not ana_shared else "OFF")
                event["anastasya_accolades_shared_state"] = (
                    "ON" if ana_accolades_open and ana_shared else "OFF")
                event["anastasya_sealed_state"] = "ON" if ana_shared else "OFF"
                event["anastasya_love_state"] = "ON" if ana_love_open else "OFF"
                # A4 is a permanent passive while she is in the party.
            else:
                event["anastasya_burst_state"] = "OFF"
                event["anastasya_accolades_state"] = "OFF"
                event["anastasya_accolades_unsealed_state"] = "OFF"
                event["anastasya_accolades_shared_state"] = "OFF"
                event["anastasya_sealed_state"] = "OFF"
                event["anastasya_love_state"] = "OFF"

            # 7c. Diona: the "Choice Treasures" state (20s, refreshed by her tap/hold
            #     skill hits), the Icy Paw volley she fires on any Stellar Swirl while
            #     it is up (3.5s CD, from the trigger) and her C6 burst buff.
            if "Diona" in self.party:
                diona_c6_unlocked = self.party.get("Diona", {}).get("constellation", 0) >= 6

                # Either skill CAST (re)opens the 20s state.
                if (is_cast and char == "Diona"
                        and ability_name in DIONA_SKILL_ABILITIES):
                    diona_ct_expiration = t + DIONA_CHOICE_TREASURES_WINDOW

                diona_ct_on = (diona_ct_expiration is not None
                               and t <= diona_ct_expiration + _WINDOW_EPS)

                # Choice Treasures: a Stellar Swirl triggered by ANY character fires
                # the Icy Paw volley. The 3.5s CD is measured from the TRIGGER, and
                # every paw lands at trigger + its own relative_delay (abilities.py).
                if diona_ct_on and is_stellar_swirl and t >= diona_ct_cd_ready:
                    diona_ct_cd_ready = t + DIONA_CHOICE_TREASURES_CD
                    paws = self._resolved_triggered_ability(
                        diona_choice_treasures, "Diona").hits
                    # Insert after everything already scheduled up to the first paw,
                    # so the volley is processed in chronological order (this swirl's
                    # own invented rows included) without disturbing older procs.
                    insert_at = i + 1
                    first_paw_time = t + paws[0].relative_delay
                    while (insert_at < len(self.global_events)
                           and self.global_events[insert_at]["global_time"] <= first_paw_time):
                        insert_at += 1
                    for paw in paws:
                        self._insert_triggered_hit(
                            paw, event, t, diona_choice_treasures.name,
                            index=insert_at, owner="Diona")
                        insert_at += 1

                # C6: her burst cast hit buffs the ACTIVE character (+EM, +stellar
                # bonus) for the whole burst field, and INCLUDING the cast hit itself.
                # That is the one deliberate exception to the "read pre-arm" rule: the
                # window is armed first and the flag resolved after it.
                if (is_cast and char == "Diona" and diona_c6_unlocked
                        and ability_name == "Diona Burst"):
                    diona_c6_expiration = t + DIONA_C6_WINDOW

                diona_c6_on = (diona_c6_expiration is not None
                               and t <= diona_c6_expiration + _WINDOW_EPS)
                event["diona_ct_state"] = "ON" if diona_ct_on else "OFF"
                event["diona_c6_state"] = "ON" if diona_c6_on else "OFF"
            else:
                event["diona_ct_state"] = "OFF"
                event["diona_c6_state"] = "OFF"

            # 8. Heart of the Furnace (HotF) Gear Effect Logic
            # Triggers when whoever holds the piece deals Stellar DMG OR triggers a
            # swirl (Stellar Reaction). Refreshes the 12s window on each new cast.
            # The applying hit must NOT benefit from the buff (the game deals damage
            # before casting/refreshing it), so resolve the state from the PRIOR window.
            hotf_active = (hotf_expiration_time is not None) and (t <= hotf_expiration_time)

            if hotf_holder and char == hotf_holder and e_type == "HIT" and (
                    cat == ActionCategory.STELLAR_DMG or is_stellar_swirl):
                hotf_expiration_time = t + 12.0

            event["hotf_state"] = "ON" if hotf_active else "OFF"

            # 9. Artifact set buffs (phase 1)
            #    Same rule as HotF and Cryo Resonance: every window is READ from the
            #    pre-event state and then armed, so the hit that triggers the set never
            #    benefits from the effect it just procced.
            #    Gilded Dreams: a swirl by the holder (anywhere) grants a party-
            #    composition buff to THEM for 8s, 8s CD measured from the trigger.
            if gilded_holder is not None:
                gilded_on = (gilded_expiration is not None
                             and t <= gilded_expiration + _WINDOW_EPS)
                if is_stellar_swirl and char == gilded_holder and t >= gilded_cd_ready:
                    gilded_expiration = t + 8.0
                    gilded_cd_ready = t + 8.0
                event["gilded_state"] = "ON" if gilded_on else "OFF"
            else:
                event["gilded_state"] = "OFF"

            #    Noblesse Oblige: the CAST of a burst gives the party ATK% for 12s.
            if noblesse_holder is not None:
                noblesse_on = (noblesse_expiration is not None
                               and t <= noblesse_expiration + _WINDOW_EPS)
                if (is_cast and char == noblesse_holder
                        and event.get("attack_type") == AttackType.BURST):
                    noblesse_expiration = t + 12.0
                event["noblesse_state"] = "ON" if noblesse_on else "OFF"
            else:
                event["noblesse_state"] = "OFF"

            #    Tenacity: a standard SKILL hit gives the party ATK% for 3s
            #    (refreshable, 0.5s trigger CD).
            if tenacity_holder is not None:
                tenacity_on = (tenacity_expiration is not None
                               and t <= tenacity_expiration + _WINDOW_EPS)
                if (e_type == "HIT" and char == tenacity_holder
                        and cat == ActionCategory.STANDARD_DMG
                        and event.get("attack_type") == AttackType.SKILL
                        and t >= tenacity_cd_ready):
                    tenacity_expiration = t + 3.0
                    tenacity_cd_ready = t + 0.5
                event["tenacity_state"] = "ON" if tenacity_on else "OFF"
            else:
                event["tenacity_state"] = "OFF"

            #    A Day Carved From Rising Winds: ANY standard hit by the holder
            #    gives THEM ATK% for 6s (refreshable).
            if risingwinds_holder is not None:
                risingwinds_on = (risingwinds_expiration is not None
                                  and t <= risingwinds_expiration + _WINDOW_EPS)
                if (e_type == "HIT" and char == risingwinds_holder
                        and cat == ActionCategory.STANDARD_DMG):
                    risingwinds_expiration = t + 6.0
                event["risingwinds_state"] = "ON" if risingwinds_on else "OFF"
            else:
                event["risingwinds_state"] = "OFF"

            #    Scarlet Proof: an ON-FIELD swirl by the holder gives THEM crit rate
            #    + stellar bonus for 10s (refreshable).
            if scarlet_holder is not None:
                scarlet_on = (scarlet_expiration is not None
                              and t <= scarlet_expiration + _WINDOW_EPS)
                if (is_stellar_swirl and char == scarlet_holder
                        and active_character == scarlet_holder):
                    scarlet_expiration = t + 10.0
                event["scarlet_state"] = "ON" if scarlet_on else "OFF"
            else:
                event["scarlet_state"] = "OFF"

            #    New Tsaritsa set: +1 stack (max 2) on a normal standard hit, a skill
            #    cast or a burst cast; every trigger refreshes the decay timer. The
            #    holder loses one stack per 3s of ON-FIELD time. While stacked they
            #    get crit rate on CRYO hits and stellar crit rate on everything.
            if tsaritsa_holder is not None:
                holder_active = (active_character == tsaritsa_holder)
                if holder_active:
                    if tsaritsa_last_t is not None:
                        tsaritsa_active_accum += max(0.0, t - tsaritsa_last_t)
                    tsaritsa_last_t = t
                    while tsaritsa_active_accum >= 3.0 - _WINDOW_EPS and tsaritsa_stacks > 0:
                        tsaritsa_active_accum -= 3.0
                        tsaritsa_stacks -= 1
                else:
                    tsaritsa_last_t = None

                attack_type = event.get("attack_type")
                stacks_before = tsaritsa_stacks
                if (is_cast and char == tsaritsa_holder
                        and attack_type in (AttackType.NORMAL, AttackType.SKILL,
                                            AttackType.BURST)):
                    tsaritsa_stacks = min(2, tsaritsa_stacks + 1)
                    tsaritsa_active_accum = 0.0
                    # The CAST includes its first hit: report the post-gain count.
                    stacks_before = tsaritsa_stacks

                event["tsaritsa_stacks"] = tsaritsa_stacks
                # Element gating lives in the stat key (cryo_crit_rate), so the
                # column only reports the holder stacked window.
                event["tsaritsa_state"] = (
                    "ON" if (stacks_before > 0 and char == tsaritsa_holder) else "OFF")
                event["tsaritsa_stellar_state"] = (
                    "ON" if (stacks_before > 0 and char == tsaritsa_holder) else "OFF")
            else:
                event["tsaritsa_stacks"] = 0
                event["tsaritsa_state"] = "OFF"
                event["tsaritsa_stellar_state"] = "OFF"

            # 11. Anastasya's audit flags are emitted in 7b (they depend on the
            #     Accolades window and the sealed/shared state computed there).

            i += 1

        # Re-sort so the auditable table and analytics are strictly chronological
        # (evaluated events may have been inserted out of place).
        self.global_events.sort(key=lambda x: x["global_time"])
        self._timeline_evaluated = True
        self._calculate_all_hits_damage()

    @staticmethod
    def _with_engine_flags(stats, char_data):
        """One character's stat block plus the per-entry engine flags.

        Single place for the two crit switches a party entry can carry:
          * ``rv_mode``          - crit is a single Crit Value (100% RV / KQM,
                                   "Crit Value units", or a Crit Value substat),
          * ``crit_rate_locked`` - "100% Crit Rate": every hit counts as a crit.
        A CV build has no crit variance left, so the lock is ignored there.
        """
        block = dict(stats)
        block["level"] = char_data.get("level", 90)
        block["rv_mode"] = is_rv_mode(char_data)
        if is_crit_rate_locked(char_data) and not block["rv_mode"]:
            # compute_final_stats exposes crit under both keys and the damage
            # code reads "CR" first, so keep the pair in sync.
            block["crit_rate"] = 1.0
            block["CR"] = 1.0
        return block

    def _calculate_all_hits_damage(self):
        for event in self.global_events:
            if event.get("event_type") == "HIT":
                char = event.get("character")
                active_char = event.get("active_character", "None")
                char_data = self.party.get(char, {})
                char_refinement = char_data.get("refinement", 1)
                char_level = char_data.get("level", 90)

                init_stats = self.char_initial_stats_map.get(char)
                if init_stats is None:
                    init_stats = build_initial_stats(char, None, None, {}, {})
                    init_stats = apply_permanent_buffs(init_stats, char)
                    self.char_initial_stats_map[char] = init_stats

                snapshot = build_snapshot_stats(
                    initial_stats=init_stats,
                    event_flags=event,
                    party=self.party,
                    refinement=char_refinement,
                    char_name=char,
                    active_character=active_char,
                    char_initial_stats_map=self.char_initial_stats_map,
                )
                # Crit model + "100% Crit Rate" flags for this hit's owner (carries
                # only). The party entry stores the UI label, so resolve it through
                # the shared helper.
                final_stats = self._with_engine_flags(compute_final_stats(snapshot), char_data)

                # Prepare party_stats_dict for reaction contributors
                # Reaction contributors use THEIR OWN final stats (full snapshot), so
                # element crit, stellar crit, elevation and RES are per share.
                party_stats_dict = {
                    p_name: self._with_engine_flags(
                        self.char_initial_stats_map.get(p_name, {}), p_d)
                    for p_name, p_d in self.party.items()
                }
                party_stats_dict[char] = self._with_engine_flags(final_stats, char_data)

                vmeta = event.get("vortex_metadata")
                smeta = event.get("swirl_metadata")
                contributor_names = []
                if vmeta:
                    contributor_names = [c for c in set(
                        (vmeta.get("anemo_contributors") or [])
                        + (vmeta.get("cryo_contributors") or [])) if c]
                elif smeta:
                    ac = smeta.get("anemo_contributor")
                    cl = smeta.get("cryo_contributors", []) or []
                    contributor_names = list(dict.fromkeys(
                        ([ac] if ac else []) + [c for c in cl if c]))

                _STATIC_QUILL_STATS = {"base_atk", "base_hp", "base_def"}
                _QUILL_STAT_KEYS = {
                    "base_atk": ("base_atk",),
                    "base_hp": ("base_hp",),
                    "base_def": ("base_def",),
                    "total_em": ("EM", "em"),
                    "total_hp": ("HP", "hp"),
                    "total_atk": ("ATK", "atk"),
                    "total_def": ("DEF", "def"),
                    "em": ("EM", "em"),
                    "hp": ("HP", "hp"),
                    "atk": ("ATK", "atk"),
                    "def": ("DEF", "def"),
                }

                active_quills = [q for q in QUILL_REGISTRY if event.get(q.flag) == "ON"]
                stats_names = list(contributor_names)
                for q in active_quills:
                    if (q.stat not in _STATIC_QUILL_STATS
                            and q.source_character != char
                            and q.source_character in self.party
                            and q.source_character not in stats_names):
                        stats_names.append(q.source_character)

                for cname in stats_names:
                    if cname not in party_stats_dict:
                        continue
                    c_data = self.party.get(cname, {})
                    c_init = self.char_initial_stats_map.get(cname)
                    if c_init is None:
                        c_init = build_initial_stats(cname, None, None, {}, {})
                        c_init = apply_permanent_buffs(c_init, cname)
                        self.char_initial_stats_map[cname] = c_init
                    c_snap = build_snapshot_stats(
                        initial_stats=c_init,
                        event_flags=event,
                        party=self.party,
                        refinement=c_data.get("refinement", 1),
                        char_name=cname,
                        active_character=active_char,
                        char_initial_stats_map=self.char_initial_stats_map,
                    )
                    party_stats_dict[cname] = self._with_engine_flags(
                        compute_final_stats(c_snap), c_data)

                quill_total = float(event.get("quill_damage", 0.0) or 0.0)
                for q in active_quills:
                    if q.source_character not in self.party:
                        continue
                    if q.stat in _STATIC_QUILL_STATS:
                        src_stats = self.char_initial_stats_map.get(q.source_character, {})
                    else:
                        src_stats = party_stats_dict.get(q.source_character, {})
                    stat_val = 0.0
                    for k in _QUILL_STAT_KEYS.get(q.stat, (q.stat,)):
                        if k in src_stats:
                            stat_val = float(src_stats[k] or 0.0)
                            break
                    q_val = stat_val * q.ratio
                    if q.cap is not None:
                        q_val = min(q_val, q.cap)
                    quill_total += q_val
                event["quill_damage"] = quill_total

                # Enemy RES shred is a DEBUFF on the enemy, resolved once for this
                # hit event. Every damage path and every reaction contributor then
                # reads the same effective enemy stats.
                enemy_mods = resolve_enemy_buffs(
                    event, self.party,
                    char_initial_stats_map=self.char_initial_stats_map,
                    active_character=active_char,
                )
                event_enemy_stats = dict(self.enemy_stats)
                for stat, value in enemy_mods.items():
                    event_enemy_stats[stat] = event_enemy_stats.get(stat, 0.0) + value

                dmg = calculate_damage(
                    hit=event,
                    final_stats=final_stats,
                    enemy_stats=event_enemy_stats,
                    quill_damage=event.get("quill_damage", 0.0),
                    char_level=char_level,
                    party_dict=party_stats_dict,
                )

                event["non_crit"] = dmg.get("non_crit", 0.0)
                event["crit_damage"] = dmg.get("crit_damage", 0.0)
                event["average_damage"] = dmg.get("average_damage", 0.0)
                # Multiplier audit fields (None for Stellar Reaction / non-damage → "—").
                event["base_damage"] = dmg.get("base_damage")
                event["quills_total"] = dmg.get("quill_damage")
                event["bonus_mult"] = dmg.get("bonus_mult")
                event["elevation_mult"] = dmg.get("elevation_mult")
                event["crit_mult_avg"] = dmg.get("crit_mult_average")
                event["def_mult"] = dmg.get("def_mult")
                event["res_mult"] = dmg.get("res_mult")
                # Snapshot stats used for this hit's damage (owner, after buffs).
                event["stat_hp"] = final_stats.get("HP", 0.0)
                event["stat_atk"] = final_stats.get("ATK", 0.0)
                event["stat_def"] = final_stats.get("DEF", 0.0)
                event["stat_em"] = final_stats.get("EM", 0.0)
                event["stat_cr"] = final_stats.get("CR", 0.05)
                event["stat_cd"] = final_stats.get("CD", 0.50)
                # 100% RV / KQM: crit is a single Crit Value, so the table shows CV
                # instead of CR% / CD% (which are only storage in this model).
                event["rv_mode"] = bool(final_stats.get("rv_mode"))
            else:
                event["non_crit"] = None
                event["crit_damage"] = None
                event["average_damage"] = None
                event["base_damage"] = None
                event["quills_total"] = None
                event["bonus_mult"] = None
                event["elevation_mult"] = None
                event["crit_mult_avg"] = None
                event["def_mult"] = None
                event["res_mult"] = None
                event["stat_hp"] = None
                event["stat_atk"] = None
                event["stat_def"] = None
                event["stat_em"] = None
                event["stat_cr"] = None
                event["stat_cd"] = None
                event["rv_mode"] = False

    def get_analytics_summary(self, trial_end_time: float) -> dict:
        """
        Aggregates simulation results into structured analytics for UI visualization:
        - Total Damage & Overall DPS
        - Damage breakdown by Element
        - Damage breakdown by Hit Type / Category
        - Damage share by Owner (excluding stellar reactions)

        The smoothed damage-rate curve is NOT binned here: ui/tabs/results.py rebuilds
        it from the stored hit rows (dps_curve.py), so sigma can be tuned without
        re-running the trial.
        """
        if not self.global_events or trial_end_time <= 0:
            return {}

        total_damage = 0.0
        element_breakdown: Dict[str, float] = {}
        hit_type_breakdown: Dict[str, float] = {}
        owner_damage_share: Dict[str, float] = {}

        for event in self.global_events:
            if event.get("event_type") != "HIT":
                continue
            
            dmg = event.get("average_damage", 0.0) or 0.0
            if dmg <= 0:
                continue

            total_damage += dmg
            
            # 1. Element breakdown
            elem = event.get("element") or "Physical"
            element_breakdown[elem] = element_breakdown.get(elem, 0.0) + dmg

            # 2. Hit type breakdown (category)
            cat = event.get("category")
            cat_str = cat.name if hasattr(cat, "name") else (cat.value if hasattr(cat, "value") else str(cat))
            hit_type_breakdown[cat_str] = hit_type_breakdown.get(cat_str, 0.0) + dmg

            # 3. Owner damage share (explicitly excluding stellar reactions)
            char = event.get("character", "Unknown")
            is_reaction = "REACTION" in cat_str.upper() or cat == ActionCategory.STELLAR_REACTION
            if not is_reaction:
                owner_damage_share[char] = owner_damage_share.get(char, 0.0) + dmg

        overall_dps = total_damage / trial_end_time if trial_end_time > 0 else 0.0

        return {
            "total_damage": total_damage,
            "overall_dps": overall_dps,
            "element_breakdown": element_breakdown,
            "hit_type_breakdown": hit_type_breakdown,
            "owner_damage_share": owner_damage_share,
            "trial_duration": trial_end_time
        }

    def display(self):
        self.evaluate_timeline()

        # Check which optional buffs are actually used/triggered across all events
        has_vv = any(ev.get("vv_state") == "ON" for ev in self.global_events)
        has_instructor = any(ev.get("instructor_state") == "ON" for ev in self.global_events)
        has_hotf = any(ev.get("hotf_state") == "ON" for ev in self.global_events)
        has_faruzan = any(ev.get("faruzan_buff_state") == "ON" for ev in self.global_events)
        has_c2 = any(ev.get("aether_c2_state") == "ON" for ev in self.global_events)
        has_c2_enhanced = any(ev.get("aether_c2_enhanced_state") == "ON" for ev in self.global_events)
        has_aether = "Aether" in self.party
        has_frostglow = has_aether or any(ev.get("frostglow_stacks", 0) > 0 for ev in self.global_events)
        has_odette = "Odette" in self.party
        has_odette_ssd = any(ev.get("odette_ssd_state") == "ON" for ev in self.global_events)
        has_odette_c2 = any(ev.get("odette_c2_state") == "ON" for ev in self.global_events)
        has_sucrose_a1 = any(ev.get("sucrose_a1_state") == "ON" for ev in self.global_events)
        has_sucrose_a4 = any(ev.get("sucrose_a4_state") == "ON" for ev in self.global_events)
        has_sucrose_c6 = any(ev.get("sucrose_c6_state") == "ON" for ev in self.global_events)
        has_exaiphanes = any(ev.get("exaiphanes_blade_state") == "ON" for ev in self.global_events)
        has_silver_light = any((ev.get("silver_light_stacks", 0) or 0) > 0 for ev in self.global_events)
        has_dream = any(ev.get("dreamdrifter_state") == "ON" for ev in self.global_events)
        has_cryo_resonance = any(ev.get("cryo_resonance_state") == "ON" for ev in self.global_events)
        has_mizuki = "Mizuki" in self.party or any(
            ev.get("dreamdrifter_state") == "ON" or
            ev.get("mizuki_a4_state") == "ON" or
            ev.get("vbtd_state") == "ON" or
            ev.get("c1_debuff_state") == "ON"
            for ev in self.global_events
        )

        # 1. Main category columns
        main_headers = ["Time (s)", "Active", "Owner", "Action", "Aura (Cryo)", "Reaction"]
        main_widths = [10, 8, 8, 36, 11, 24]

        # 2. Damage calcs category columns
        dmg_headers = ["average_damage", "non_crit", "crit_damage"]
        dmg_widths = [12, 13, 16]

        # 2b. Mults category columns (multiplier audit; "—" = not applicable)
        mult_headers = ["Base", "Quills", "Bonus", "Elev", "Crit", "DEF", "Res"]
        mult_widths = [10, 10, 9, 8, 9, 9, 9]

        # 3. Buffs category columns -- registry-driven: technical names, grouped
        #    characters -> weapons -> artifacts -> team, and only for effects whose
        #    owner (character/constellation, weapon, artifact set, resonance) is in
        #    the party.
        import buff_registry
        buff_columns = buff_registry.visible_buffs(getattr(self, "party", {}) or {})
        buff_headers = [entry["label"] for entry in buff_columns]
        buff_widths = [min(max(len(header), 6), 14) for header in buff_headers]

        # Spans for the 2-tier Category Header
        main_span = sum(main_widths) + 3 * (len(main_widths) - 1)
        dmg_span = sum(dmg_widths) + 3 * (len(dmg_widths) - 1)
        mult_span = sum(mult_widths) + 3 * (len(mult_widths) - 1)
        buff_span = sum(buff_widths) + 3 * (len(buff_widths) - 1) if buff_widths else 0

        # Construct Category Row
        categories = [
            f"{'Main':^{main_span}}",
            f"{'Damage calcs':^{dmg_span}}",
            f"{'Mults':^{mult_span}}",
        ]
        if buff_widths:
            categories.append(f"{'Buffs':^{buff_span}}")
        category_str = " | ".join(categories)

        # Construct Column Header Row
        all_headers = main_headers + dmg_headers + mult_headers + buff_headers
        all_widths = main_widths + dmg_widths + mult_widths + buff_widths
        header_str = " | ".join(f"{h:<{w}}" for h, w in zip(all_headers, all_widths))

        # Print Headers and Separator
        print(category_str)
        print(header_str)
        print("-" * len(header_str))

        # Print Rows
        for event in self.global_events:
            if event.get("event_type") == "CAST":
                continue
            nc_str = f"{event['non_crit']:.1f}" if event.get("non_crit") is not None else "-"
            cd_str = f"{event['crit_damage']:.1f}" if event.get("crit_damage") is not None else "-"
            avg_str = f"{event['average_damage']:.1f}" if event.get("average_damage") is not None else "-"

            def _f1(v):
                return f"{v:.1f}" if v is not None else "--"
            def _f3(v):
                return f"{v:.3f}" if v is not None else "--"
            base_str = _f1(event.get("base_damage"))
            q_str = _f1(event.get("quills_total"))
            bonus_str = _f3(event.get("bonus_mult"))
            elev_str = _f3(event.get("elevation_mult"))
            crit_str = _f3(event.get("crit_mult_avg"))
            def_str = _f3(event.get("def_mult"))
            res_str = _f3(event.get("res_mult"))

            row_data = [
                f"{event['global_time']:.3f}",
                str(event.get("active_character", "None")),
                str(event.get("character", "")),
                str(event.get("action", "")),
                str(event.get("cryo_aura", "-")),
                str(event.get("reaction", "-")),
                avg_str,
                nc_str,
                cd_str,
                base_str,
                q_str,
                bonus_str,
                elev_str,
                crit_str,
                def_str,
                res_str,
            ]
            for entry in buff_columns:
                value = event.get(entry["key"], "OFF")
                row_data.append("OFF" if value is None else str(value))

            row_str = " | ".join(f"{val:<{w}}" for val, w in zip(row_data, all_widths))
            print(row_str)

