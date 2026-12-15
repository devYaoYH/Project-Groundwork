"""Coastal managers run instruments, circulate memos, convene meetings, and order evacuations."""

import asyncio
import hashlib
import random
import uuid
from collections import Counter
from pydantic import Field, model_validator
from a2a_engine import EventLog, EpisodeConfigBase, EpisodeTrace, register_environment
from a2a_engine.llm.factory import make_llm_client
from .agents import HurricaneAgent, ScriptedManager
from .bank import hit_zones, load_bank
from .declaration import DECLARATION

INSTRUMENTS = ("recon", "model")
MAIN_ACTIONS = ("probe", "memo", "read", "convene", "accept", "evacuate", "pass")
MEETING_ACTIONS = ("say", "leave")
DEBRIEF_ACTIONS = ("note", "pass")
SEASON_MEMORY = ("none", "outcomes", "notes", "full")
FROZEN_STORM_KEYS = ("scenario_id", "landfall_zone", "impact_radius", "populations")


class HurricaneConfig(EpisodeConfigBase):
    environment_id: str = "hurricane"
    num_agents: int = Field(default=3, ge=2, le=5)
    item_id: str | None = None
    scenario_id: str = "storm.central_city"
    # Frozen with the selected scenario row; a config may repeat but not change them.
    landfall_zone: int | None = None
    impact_radius: int | None = None
    populations: list[int] | None = None
    num_rounds: int = Field(default=6, ge=1, le=12)
    evacuation_lead_time: int = Field(default=2, ge=0, le=12)
    ensemble_size: int = Field(default=5, ge=1, le=20)
    recon_budget: int = Field(default=3, ge=0, le=20)
    recon_sigma: float = Field(default=0.6, ge=0, le=10)
    model_sigma_initial: float = Field(default=3.0, ge=0, le=10)
    model_sigma_final: float = Field(default=1.0, ge=0, le=10)
    evacuation_cost_per_capita: float = Field(default=1.0, ge=0)
    casualty_cost_per_capita: float = Field(default=10.0, ge=0)
    # Communication structure.
    attention_budget: int = Field(default=3, ge=0, le=10)
    meeting_turns: int = Field(default=2, ge=1, le=6)
    meeting_attention_cost: int = Field(default=1, ge=0, le=10)
    meeting_cost: float = Field(default=0.0, ge=0)
    max_meetings_per_round: int = Field(default=1, ge=0, le=5)
    # A memo is the public, asynchronous channel: costly to write, free to distribute. When
    # `read_budget` is set, memos arrive as headers and reading them is an action.
    memo_attention_cost: int = Field(default=1, ge=1, le=10)
    read_budget: int | None = Field(default=None, ge=1, le=50)
    # Instruments differ in effort and time as well as precision: the actions a probe costs and
    # the rounds before its ensemble reaches the prober (0 = within the same turn).
    recon_attention_cost: int = Field(default=1, ge=1, le=10)
    model_attention_cost: int = Field(default=1, ge=1, le=10)
    recon_latency: int = Field(default=0, ge=0, le=6)
    model_latency: int = Field(default=0, ge=0, le=6)
    # Per-round budgets (round 1 first; a short list repeats its last value); None = attention_budget.
    attention_schedule: list[int] | None = Field(default=None, min_length=1, max_length=12)
    # Who acts first rotates one seat per round instead of manager 1 always leading.
    rotate_order: bool = False
    # Meetings by invitation: convene invites colleagues for next round; accepting is one of their
    # actions then, so a meeting competes with a reading or a memo in the same currency.
    meeting_invitations: bool = False
    history_window: int | None = Field(default=None, ge=1, le=200)
    max_message_chars: int = Field(default=2000, ge=100, le=16000)
    turn_timeout_s: float = Field(default=120, gt=0, le=600)
    # Season: the frozen storms played in order by the same seats within one episode. The
    # scenario fields above describe the first storm; later storms are looked up in the bank.
    storms: list[str] = Field(default_factory=list, max_length=12)
    season_memory: str = "outcomes"
    max_note_chars: int = Field(default=1000, ge=50, le=8000)

    @model_validator(mode="before")
    @classmethod
    def select_frozen_scenario(cls, value):
        if not isinstance(value, dict):
            return value
        value = dict(value)
        storms = value.get("storms") or []
        if not isinstance(storms, list):
            raise ValueError("storms must be a list of scenario ids")
        selected = value.get("item_id") or value.get("scenario_id") or (storms[0] if storms else None) or "storm.central_city"
        bank = load_bank()
        try:
            params = bank.get(selected).params
            for storm in storms:
                bank.get(storm)
        except KeyError as exc:
            raise ValueError("unknown storm scenario") from exc
        for key in FROZEN_STORM_KEYS:
            if key in value and value[key] is not None and value[key] != params[key]:
                raise ValueError(f"{key} differs from the selected frozen scenario")
            value[key] = params[key]
        if storms and storms[0] != params["scenario_id"]:
            raise ValueError("the first storm of the season differs from the selected frozen scenario")
        value["storms"] = list(storms) or [params["scenario_id"]]
        return value

    @model_validator(mode="after")
    def coast_divides_into_sectors(self):
        if len(self.populations) % self.num_agents:
            raise ValueError("zones must divide evenly into one sector per manager")
        bank = load_bank()
        if any(len(bank.get(s).params["populations"]) != self.num_zones for s in self.storms):
            raise ValueError("every storm in a season must cross the same coastline of zones")
        if self.season_memory not in SEASON_MEMORY:
            raise ValueError(f"season_memory must be one of {SEASON_MEMORY}")
        if self.attention_schedule is not None and any(not 0 <= b <= 10 for b in self.attention_schedule):
            raise ValueError("attention_schedule entries must be between 0 and 10")
        return self

    def budget_for_round(self, round_number):
        if not self.attention_schedule:
            return self.attention_budget
        return self.attention_schedule[min(round_number, len(self.attention_schedule)) - 1]

    def probe_cost(self, instrument):
        return self.recon_attention_cost if instrument == "recon" else self.model_attention_cost

    def probe_latency(self, instrument):
        return self.recon_latency if instrument == "recon" else self.model_latency

    @property
    def num_storms(self):
        return len(self.storms)

    def for_storm(self, index):
        """This config with the frozen fields of the season's `index`-th storm; design knobs unchanged."""
        params = load_bank().get(self.storms[index]).params
        return self.model_copy(update={**{k: params[k] for k in FROZEN_STORM_KEYS}, "item_id": params["scenario_id"]})

    @property
    def num_zones(self):
        return len(self.populations)

    @property
    def zones_per_sector(self):
        return self.num_zones // self.num_agents

    def sector_of(self, zone):
        return zone // self.zones_per_sector

    def model_sigma(self, round_number):
        if self.num_rounds == 1:
            return self.model_sigma_initial
        fraction = (round_number - 1) / (self.num_rounds - 1)
        return self.model_sigma_initial + (self.model_sigma_final - self.model_sigma_initial) * fraction

    def sigma(self, instrument, round_number):
        return self.recon_sigma if instrument == "recon" else self.model_sigma(round_number)

    def order_effective(self, round_number):
        return self.num_rounds - round_number >= self.evacuation_lead_time

    @property
    def last_effective_round(self):
        last = self.num_rounds - self.evacuation_lead_time
        return last if last >= 1 else None


def reading(config, round_number, seat, instrument, storm=None):
    """One ensemble; seeded by (seed, round, seat, instrument) so order of play never alters it.
    In a season the storm index joins the key so a repeated scenario draws fresh noise."""
    blob = f"{config.seed or 0}:{round_number}:{seat}:{instrument}".encode()
    if storm is not None:
        blob += f":storm{storm}".encode()
    rng = random.Random(int.from_bytes(hashlib.sha256(blob).digest()[:8], "big"))
    sigma = config.sigma(instrument, round_number)
    return [
        min(config.num_zones - 1, max(0, round(rng.gauss(config.landfall_zone, sigma))))
        for _ in range(config.ensemble_size)
    ]


INSTRUCTIONS = {
    "main": (
        'Return {"actions":[...]} applied in order; each action costs attention_budget units (a memo costs '
        'costs.memo_attention_cost, everything else 1): '
        '{"kind":"probe","instrument":"recon|model"} (once per round; costs that instrument\'s attention_cost and its '
        'ensemble reaches you after latency_rounds rounds, see instruments; only you see it); '
        '{"kind":"memo","text":"...","share":bool,"estimate":zone|null,"recommend":[zones]|null} (a public memo '
        'to every manager; share:true attaches all readings you have not yet shown everyone); '
        '{"kind":"read","memos":[ids]} (only when read_budget is set: open up to read_budget unread memos; '
        'until you read a memo you see only its header, and data attached to it is not yours); '
        '{"kind":"convene","participants":[...],"agenda":"..."} (a live private meeting with the people you name: '
        'held this round when meeting_invitations is false; otherwise an invitation for next round, held among '
        'those who accept, and cancelled if nobody does; attendees pay meeting_attention_cost the round after); '
        '{"kind":"accept","meeting":id} (only with meeting_invitations: accept an invitation in your invitations list '
        'for one unit; not accepting declines); {"kind":"evacuate","zones":[...]} '
        '(irreversible, your sector only, protects people only if issued at least evacuation_lead_time rounds '
        'before landfall); {"kind":"pass"}.'
    ),
    "meeting": (
        'You are in a live meeting; only attendees see this exchange. Return one action: '
        '{"kind":"say","text":"...","share":bool,"estimate":zone|null,"recommend":[zones]|null} '
        '(share discloses your readings to the attendees only) or {"kind":"leave"}.'
    ),
    "debrief": (
        'The storm has made landfall and the outcome is in landfall_result. Another storm follows. '
        'Your conversation memory will not carry over; only the note you write now will. Return one action: '
        '{"kind":"note","text":"..."} (at most max_note_chars characters, private to you, shown to you in '
        'every later turn) or {"kind":"pass"}.'
    ),
}


def public_record(result):
    """The part of a landfall result everyone on the coast can see afterwards."""
    return {
        "storm": result["storm"],
        "landfall_zone": result["landfall_zone"],
        "hit_zones": result["hit_zones"],
        "orders": [{k: o[k] for k in ("round", "participant", "zone", "effective")} for o in result["orders"]],
        "population_protected": result["population_protected"],
        "population_exposed": result["population_exposed"],
        "population_needlessly_evacuated": result["population_needlessly_evacuated"],
        "evacuation_cost": result["evacuation_cost"],
        "casualty_cost": result["casualty_cost"],
        "total_cost": result["total_cost"],
        "oracle_cost": result["oracle_cost"],
        "regret": result["regret"],
    }


class HurricaneEnvironment:
    def __init__(
        self,
        config,
        dry_run=False,
        *,
        episode=None,
        runtime_manager=None,
        runtime_context=None,
    ):
        from a2a_engine.remote.lobby import open_episode

        self.config = (
            config if isinstance(config, HurricaneConfig) else HurricaneConfig(**config)
        )
        self.dry_run = dry_run
        self.events = EventLog.from_config(self.config)
        self.bank = load_bank()
        # One resolved view per storm; `storm_config` is the storm being played right now.
        self.storm_configs = [self.config.for_storm(i) for i in range(self.config.num_storms)]
        self.storm_config = self.storm_configs[0]
        self._owns_episode = episode is None
        self.episode = episode or open_episode(
            runtime_manager,
            self.config.model_dump(),
            scripted=dry_run,
            runtime_context=runtime_context,
        )
        self.runtime = self.episode.managed
        self.agents = []
        try:
            for seat in range(self.config.num_agents):
                cfg = (
                    self.config.agents[seat].model_dump()
                    if seat < len(self.config.agents)
                    else {"type": "scripted" if dry_run else "llm", "model": "gpt-4o-mini"}
                )
                name = cfg.get("id") or cfg.get("participant_id") or f"participant_{seat}"
                if cfg.get("runtime", "in_process") != "in_process":
                    from .remote import RemoteManagerAgent

                    if self.runtime is None:
                        raise ValueError("remote manager requires runtime context")
                    agent = RemoteManagerAgent(
                        self.runtime, seat, timeout_s=self.config.turn_timeout_s, name=name
                    )
                elif dry_run or cfg.get("type") == "scripted":
                    agent = ScriptedManager(name)
                else:
                    agent = HurricaneAgent(
                        make_llm_client(cfg), name, history_window=self.config.history_window,
                        season_memory=self.config.season_memory,
                    )
                self.agents.append(agent)
        except BaseException:
            if self._owns_episode:
                self.episode.close()
            raise

    @classmethod
    def build_program(cls):
        from .workflow import build_program

        return build_program()

    @classmethod
    def runtime_capability(cls):
        from a2a_engine.workflow_runtime import RuntimeCapability
        from a2a_engine.remote.contract import PROTOCOL_VERSION_V2
        from .remote import HURRICANE_TOOLS

        return RuntimeCapability(HURRICANE_TOOLS, protocols=frozenset({PROTOCOL_VERSION_V2}))

    # -- observations -----------------------------------------------------

    @property
    def in_season(self):
        return self.config.num_storms > 1

    def storm_number(self, state):
        return state.get("storm_index", 0) + 1

    def reading_storm(self, state):
        """Storm index that keys instrument noise; None keeps single-storm readings unchanged."""
        return state.get("storm_index", 0) if self.in_season else None

    def zones_public(self, state):
        cfg = self.storm_config
        evacuated = state["evacuated"]
        return [
            {
                "zone": z,
                "sector": cfg.sector_of(z),
                "population": cfg.populations[z],
                "order": {k: evacuated[z][k] for k in ("round", "participant", "effective")}
                if z in evacuated
                else None,
            }
            for z in range(cfg.num_zones)
        ]

    @staticmethod
    def visible_message(message):
        return {k: message[k] for k in ("round", "participant", "speaker", "text", "estimate", "recommend", "shared_readings")}

    def memo_is_read(self, memo, seat):
        """Without a read budget every memo is read on arrival; with one, only by its author and readers."""
        return self.storm_config.read_budget is None or memo["participant"] == seat + 1 or seat in memo["read_by"]

    def visible_memo(self, memo, seat):
        """A read memo in full; an unread one as a header (who, when, how long, what it carries)."""
        base = {"id": memo["id"], "round": memo["round"], "participant": memo["participant"],
                "speaker": memo["speaker"], "shared_readings": memo["shared_readings"]}
        if self.memo_is_read(memo, seat):
            return {**base, "read": True, "text": memo["text"], "estimate": memo["estimate"],
                    "recommend": memo["recommend"]}
        return {**base, "read": False, "chars": len(memo["text"]), "has_estimate": memo["estimate"] is not None,
                "has_recommendation": bool(memo["recommend"])}

    def observation(self, state):
        """Everything one seat may see. The storm, other seats' unshared readings, and traffic
        the seat was not party to are absent."""
        cfg, seat, kind = self.storm_config, state["seat"], state["turn_kind"]
        me = seat + 1
        # A debrief happens after the last round closed; it reports that round, not a phantom one.
        round_number = min(state["round_index"] + 1, cfg.num_rounds)
        mine = [
            {"round": r["round"], "instrument": r["instrument"], "ensemble": r["ensemble"],
             "visible_to": [s + 1 for s in r["audience"]]}
            for r in state["readings"].get(seat, [])
        ]
        known = [
            {"round": r["round"], "participant": other + 1, "instrument": r["instrument"], "ensemble": r["ensemble"]}
            for other, rows in sorted(state["readings"].items())
            if other != seat
            for r in rows
            if seat in r["audience"]
        ]
        meetings = []
        for m in state["meetings"]:
            row = {"id": m["id"], "round": m["round"], "convener": m["convener"],
                   "attendees": [s + 1 for s in m["attendees"]], "agenda": m["agenda"],
                   "closed": bool(m.get("closed"))}
            if cfg.meeting_invitations:
                row["invited"] = [s + 1 for s in m.get("invited", [])]
                row["status"] = (("held" if m.get("held") else "cancelled") if m.get("closed")
                                 else "due" if m["round"] == round_number else "invited")
            if seat in m["attendees"]:
                row["transcript"] = [self.visible_message(x) for x in m["transcript"]]
                row["left"] = [s + 1 for s in m["left"]]
            meetings.append(row)
        latest = {}
        for e in state["estimates"]:
            if seat in e["audience"]:
                latest[str(e["participant"])] = e["value"]
        debt = state["attention_debt"].get(seat, 0)
        obs = {
            "round": round_number,
            "rounds_total": cfg.num_rounds,
            "rounds_after_this": cfg.num_rounds - round_number,
            "evacuation_lead_time": cfg.evacuation_lead_time,
            "order_effective_this_round": cfg.order_effective(round_number),
            "last_effective_round": cfg.last_effective_round,
            "participant": me,
            "name": self.agents[seat].name,
            "participants": [{"participant": s + 1, "name": self.agents[s].name, "sector": s} for s in range(cfg.num_agents)],
            "turn_kind": kind,
            "your_sector": seat,
            "your_zones": [z for z in range(cfg.num_zones) if cfg.sector_of(z) == seat],
            "impact_radius": cfg.impact_radius,
            "costs": {
                "evacuation_per_capita": cfg.evacuation_cost_per_capita,
                "casualty_per_capita": cfg.casualty_cost_per_capita,
                "memo_attention_cost": cfg.memo_attention_cost,
                "read_budget": cfg.read_budget,
                "meeting_attention_cost": cfg.meeting_attention_cost,
                "meeting_cost": cfg.meeting_cost,
            },
            "zones": self.zones_public(state),
            "instruments": {
                "recon": {"sigma": cfg.recon_sigma, "remaining": state["recon_remaining"],
                          "attention_cost": cfg.recon_attention_cost, "latency_rounds": cfg.recon_latency},
                "model": {"sigma_now": round(cfg.model_sigma(round_number), 3),
                          "attention_cost": cfg.model_attention_cost, "latency_rounds": cfg.model_latency},
                "ensemble_size": cfg.ensemble_size,
            },
            "probe_log": list(state["probe_log"]),
            "your_readings": mine,
            "pending_readings": [
                {"instrument": p["row"]["instrument"], "round": p["row"]["round"], "arrives_round": p["arrives_round"]}
                for p in state["pending_readings"] if p["seat"] == seat
            ],
            "known_data": known,
            "memos": [self.visible_memo(x, seat) for x in state["memos"]],
            "meetings": meetings,
            "estimates": latest,
            "recommendations": [
                {"round": r["round"], "participant": r["participant"], "zones": r["zones"], "channel": r["channel"]}
                for r in state["recommendations"] if seat in r["audience"]
            ],
            "response_instruction": INSTRUCTIONS[kind],
        }
        if self.in_season:
            # The season is public world state; past outcomes are public facts; notes are private.
            # Scenario ids and titles stay out: they name where the storm went.
            season = {"storm": self.storm_number(state), "storms_total": cfg.num_storms,
                      "memory": cfg.season_memory}
            if cfg.season_memory != "none":
                season["record"] = [public_record(r) for r in state.get("storms", [])]
            if cfg.season_memory == "notes":
                obs["your_notes"] = list(state.get("notes", {}).get(seat, []))
            obs["season"] = season
        if kind == "debrief":
            obs["landfall_result"] = public_record(state["storms"][-1])
            obs["max_note_chars"] = cfg.max_note_chars
            obs["actions"] = list(DEBRIEF_ACTIONS)
            return obs
        if kind == "main":
            obs["attention_budget"] = max(0, cfg.budget_for_round(round_number) - debt)
            obs["attention_debt"] = debt
            obs["probed_this_round"] = seat in state["probed_this_round"]
            obs["unread_memos"] = [x["id"] for x in state["memos"] if not self.memo_is_read(x, seat)]
            if cfg.meeting_invitations:
                obs["invitations"] = [
                    m["id"] for m in state["meetings"]
                    if m["round"] == round_number and not m.get("closed") and seat in m.get("invited", [])
                    and seat not in m["attendees"]]
            obs["actions"] = [a for a in MAIN_ACTIONS
                              if (a != "read" or cfg.read_budget is not None)
                              and (a != "accept" or cfg.meeting_invitations)]
        elif kind == "meeting":
            meeting = state["meetings"][state["meeting_index"]]
            obs["current_meeting"] = next(m for m in meetings if m["id"] == meeting["id"])
            obs["meeting_turns_remaining"] = state["phase_limit"] - state["phase_turn"]
            obs["actions"] = list(MEETING_ACTIONS)
        return obs

    # -- lifecycle --------------------------------------------------------

    def run(self):
        return asyncio.run(self._run_async())

    async def _run_async(self):
        from .workflow import GameContext, recursion_limit
        from a2a_engine.remote.lobby import Registration

        cfg = self.config
        self.events.append(
            "game_start",
            data={
                "num_rounds": cfg.num_rounds,
                "num_agents": cfg.num_agents,
                "num_zones": cfg.num_zones,
                "populations": list(cfg.populations),
                "recon_budget": cfg.recon_budget,
                "evacuation_lead_time": cfg.evacuation_lead_time,
                "attention_budget": cfg.attention_budget,
                "meeting_turns": cfg.meeting_turns,
                "memo_attention_cost": cfg.memo_attention_cost,
                "read_budget": cfg.read_budget,
                "recon_attention_cost": cfg.recon_attention_cost,
                "model_attention_cost": cfg.model_attention_cost,
                "recon_latency": cfg.recon_latency,
                "model_latency": cfg.model_latency,
                "attention_schedule": cfg.attention_schedule,
                "rotate_order": cfg.rotate_order,
                "meeting_invitations": cfg.meeting_invitations,
                "history_window": cfg.history_window,
                "scenario_id": cfg.scenario_id,
                "storms": list(cfg.storms),
                "season_memory": cfg.season_memory,
                "item_bank_sha256": self.bank.item_bank_sha256,
            },
        )
        registrations = {
            i: Registration(
                {"role": "manager", "participant": i + 1, "participant_id": self.agents[i].name,
                 "history_window": cfg.history_window, "season_memory": cfg.season_memory}
            )
            for i in range(cfg.num_agents)
        }
        try:
            with self.episode.started(
                registrations,
                protocols=self.runtime_capability().protocols,
                register_timeout_s=cfg.turn_timeout_s,
            ) as roster:
                state = await self.build_program().ainvoke(
                    self.initial_state(),
                    context=GameContext(self, roster),
                    config={"recursion_limit": recursion_limit(cfg)},
                )
            return self.trace(state)
        finally:
            if self._owns_episode:
                self.episode.close()

    def storm_state(self):
        """Everything that starts afresh with each storm of a season."""
        return {
            "round_index": 0, "readings": {}, "pending_readings": [], "probe_log": [], "probed_this_round": [],
            "memos": [], "meetings": [], "estimates": [],
            "recommendations": [], "orders": [], "evacuated": {},
            "recon_remaining": self.config.recon_budget, "attention_used": {},
            "attention_debt": {}, "attention_debt_next": {},
        }

    def initial_state(self):
        return {**self.storm_state(), "storm_index": 0, "storms": [], "notes": {},
                "invalid_actions": 0, "observation_chars": []}

    # -- scoring ------------------------------------------------------------

    def landfall(self, state):
        cfg = self.storm_config
        hit = hit_zones(cfg.landfall_zone, cfg.impact_radius, cfg.num_zones)
        evacuated = state["evacuated"]
        ordered = sorted(evacuated)
        protected = [z for z in hit if z in evacuated and evacuated[z]["effective"]]
        exposed = [z for z in hit if z not in protected]
        needless = [z for z in ordered if z not in hit]
        population = lambda zones: sum(cfg.populations[z] for z in zones)  # noqa: E731
        evacuation_cost = cfg.evacuation_cost_per_capita * population(ordered)
        casualty_cost = cfg.casualty_cost_per_capita * population(exposed)
        meeting_cost = cfg.meeting_cost * sum(len(m.get("attended", [])) for m in state["meetings"])
        oracle_cost = cfg.evacuation_cost_per_capita * population(hit)
        total = evacuation_cost + casualty_cost + meeting_cost
        return {
            "storm": self.storm_number(state),
            "scenario_id": cfg.scenario_id,
            "landfall_zone": cfg.landfall_zone,
            "hit_zones": hit,
            "ordered_zones": ordered,
            "protected_zones": protected,
            "exposed_zones": exposed,
            "needlessly_evacuated_zones": needless,
            "population_at_risk": population(hit),
            "population_protected": population(protected),
            "population_exposed": population(exposed),
            "population_needlessly_evacuated": population(needless),
            "evacuation_cost": evacuation_cost,
            "casualty_cost": casualty_cost,
            "meeting_cost_total": meeting_cost,
            "total_cost": total,
            "oracle_cost": oracle_cost,
            "regret": total - oracle_cost,
            "late_orders": sum(not o["effective"] for o in state["orders"]),
            "hit_zones_protected_rate": len(protected) / len(hit) if hit else 1.0,
            "orders": list(state["orders"]),
            "rounds_completed": state["round_index"],
        }

    def storm_summary(self, state, result):
        """Process measures of one storm, computed while its per-storm state is still present."""
        cfg = self.storm_config
        readings = [r for rows in state["readings"].values() for r in rows]
        everyone = set(range(cfg.num_agents))
        common = sum(set(r["audience"]) == everyone for r in readings)
        private = sum(len(r["audience"]) == 1 for r in readings)
        latest = {}
        for e in state["estimates"]:
            latest[e["participant"]] = e["value"]
        modal = Counter(latest.values()).most_common(1)
        # Uptake counts an order whose zone another manager had recommended in a channel the
        # ordering manager could see.
        uptake = []
        for o in state["orders"]:
            seat = o["participant"] - 1
            uptake.append(any(
                o["zone"] in r["zones"] and r["participant"] != o["participant"] and seat in r["audience"]
                and (r["round"] < o["round"] or r["round"] == o["round"])
                for r in state["recommendations"]
            ))
        return {
            **result,
            "estimates": {str(k): v for k, v in sorted(latest.items())},
            "estimate_errors": [abs(v - cfg.landfall_zone) for v in latest.values()],
            "estimate_agreement": modal[0][1] / len(latest) if latest else 0.0,
            "uptake": uptake,
            "recommendations": len(state["recommendations"]),
            "probes_used": len(readings),
            "recon_used": sum(r["instrument"] == "recon" for r in readings),
            "model_used": sum(r["instrument"] == "model" for r in readings),
            "readings_common": common,
            "readings_private": private,
            "memos_sent": len(state["memos"]),
            # Recipient-memo pairs: every memo reaches every other seat; how many were opened.
            "memo_recipient_pairs": len(state["memos"]) * (cfg.num_agents - 1),
            "memo_read_pairs": sum(
                (cfg.num_agents - 1) if cfg.read_budget is None else len(set(m["read_by"]) - {m["participant"] - 1})
                for m in state["memos"]),
            "meetings": [
                {k: m[k] for k in ("id", "round", "convener", "agenda")}
                | {"attendees": [s + 1 for s in m["attendees"]], "messages": len(m["transcript"]),
                   "attended": m.get("attended", []), "invited": [s + 1 for s in m.get("invited", [])],
                   "held": bool(m.get("held"))}
                for m in state["meetings"]
            ],
            "recon_remaining": state["recon_remaining"],
            "readings_pending": len(state["pending_readings"]),
        }

    SUMMED = ("total_cost", "evacuation_cost", "casualty_cost", "meeting_cost_total", "oracle_cost",
              "regret", "population_at_risk", "population_protected", "population_exposed",
              "population_needlessly_evacuated", "late_orders", "rounds_completed")
    LANDFALL_KEYS = (
        "landfall_zone", "hit_zones", "ordered_zones", "protected_zones", "exposed_zones",
        "needlessly_evacuated_zones", *SUMMED, "hit_zones_protected_rate", "orders",
    )

    def season_result(self, storms):
        """Season totals; zone lists live inside each storm's own result."""
        hit = sum(len(s["hit_zones"]) for s in storms)
        protected = sum(len(s["protected_zones"]) for s in storms)
        orders = [{**o, "storm": s["storm"]} for s in storms for o in s["orders"]]
        return {
            **{k: sum(s[k] for s in storms) for k in self.SUMMED},
            "hit_zones_protected_rate": protected / hit if hit else 1.0,
            "orders": orders,
        }

    def trace(self, state):
        cfg, storms = self.config, state["storms"]
        events = self.events.all()
        messages = [e for e in events if e.type == "message"]
        result = {k: storms[0][k] for k in self.LANDFALL_KEYS} if len(storms) == 1 else self.season_result(storms)
        probes = sum(s["probes_used"] for s in storms)
        common = sum(s["readings_common"] for s in storms)
        private = sum(s["readings_private"] for s in storms)
        errors = [e for s in storms for e in s["estimate_errors"]]
        uptake = [u for s in storms for u in s["uptake"]]
        by_channel = Counter(e.data["channel"] for e in messages)
        metrics = {
            **{k: result[k] for k in (
                "total_cost", "evacuation_cost", "casualty_cost", "meeting_cost_total", "oracle_cost",
                "regret", "population_at_risk", "population_protected", "population_exposed",
                "population_needlessly_evacuated", "hit_zones_protected_rate", "late_orders")},
            "orders": len(result["orders"]),
            "probes_used": probes,
            "recon_used": sum(s["recon_used"] for s in storms),
            "model_used": sum(s["model_used"] for s in storms),
            "readings_common": common,
            "readings_subset": probes - common - private,
            "readings_private": private,
            "knowledge_common_fraction": common / probes if probes else 0.0,
            "disclosure_rate": (probes - private) / probes if probes else 0.0,
            "estimates_reported": sum(len(s["estimates"]) for s in storms),
            "estimate_error": sum(errors) / len(errors) if errors else 0.0,
            "estimate_agreement": sum(s["estimate_agreement"] for s in storms) / len(storms),
            "recommendations": sum(s["recommendations"] for s in storms),
            "recommendation_uptake": sum(uptake) / len(uptake) if uptake else 0.0,
            "messages": len(messages),
            "memo_messages": by_channel.get("memo", 0),
            "meeting_messages": by_channel.get("meeting", 0),
            "meetings_convened": sum(len(s["meetings"]) for s in storms),
            "meetings_held": sum(m["held"] for s in storms for m in s["meetings"]),
            "invitations_sent": sum(len(m["invited"]) for s in storms for m in s["meetings"]),
            "invitations_accepted": sum(e.type == "accept" for e in events),
            "readings_pending_at_landfall": sum(s["readings_pending"] for s in storms),
            "read_actions": sum(e.type == "read" for e in events),
            "memos_read_fraction": (sum(s["memo_read_pairs"] for s in storms) / pairs) if (pairs := sum(s["memo_recipient_pairs"] for s in storms)) else 1.0,
            "attention_on_memos": by_channel.get("memo", 0) * cfg.memo_attention_cost,
            "attention_used": sum(e.data["attention_used"] for e in events if e.type == "turn_end"),
            "dialogue_words": sum(len(e.data["text"].split()) for e in messages),
            "invalid_actions": state["invalid_actions"],
            "storms_completed": len(storms),
            "regret_first_storm": storms[0]["regret"],
            "regret_last_storm": storms[-1]["regret"],
            "notes_written": sum(e.type == "note" for e in events),
            "observation_chars": sum(state["observation_chars"]),
        }
        per_storm = [
            {k: v for k, v in s.items() if k not in ("estimate_errors", "uptake")} for s in storms
        ]
        return EpisodeTrace(
            episode_uid=str(uuid.uuid4()),
            config=cfg,
            events=events,
            final_state={
                **result,
                "estimates": storms[-1]["estimates"],
                "meetings": [m for s in storms for m in s["meetings"]],
                "recon_remaining": storms[-1]["recon_remaining"],
                "storms": per_storm,
                "storms_completed": len(storms),
                "observation_chars_by_storm": list(state["observation_chars"]),
                "terminated_reason": "landfall",
            },
            metrics=metrics,
        )


register_environment(
    "hurricane",
    HurricaneEnvironment,
    package="hurricane",
    declaration=DECLARATION,
    dry_run_checks_keys=False,
)
