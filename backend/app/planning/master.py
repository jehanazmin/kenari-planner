"""Typed access to GET /master. Everything numeric the planner needs comes from here, never from an LLM."""
from dataclasses import dataclass, field


@dataclass
class SupplierOption:
    supplier: str
    lead_days: int
    moq: int
    order_multiple: int
    price_factor: float


@dataclass
class Master:
    raw: dict
    stations: dict = field(default_factory=dict)        # id -> {name, cap, setup}
    station_order: list = field(default_factory=list)
    products: dict = field(default_factory=dict)        # id -> {name, routing: {st: min}, route: [st..], bom: [(mat, qty, st)]}
    materials: dict = field(default_factory=dict)       # id -> {name, unit_cost, options: [SupplierOption]}
    ot_max: int = 120
    ot_cost: float = 3.0
    hold_rate: float = 0.0005
    expedite_lead: int = 2
    expedite_factor: float = 1.5
    calendar: dict = field(default_factory=dict)        # day(int) -> label

    @classmethod
    def from_api(cls, m: dict) -> "Master":
        self = cls(raw=m)
        for k, v in m["stations"].items():
            self.stations[k] = dict(name=v["name"], cap=v["capacity_min_per_day"], setup=v["setup_min"])
        self.station_order = sorted(self.stations)
        for k, v in m["products"].items():
            routing = v["routing_min_per_unit"]
            route = sorted(routing, key=self.station_order.index)
            self.products[k] = dict(name=v["name"], routing=routing, route=route,
                                    bom=[(b["material"], float(b["qty"]), b["station"]) for b in v["bom"]])
        for k, v in m["materials"].items():
            self.materials[k] = dict(name=v["name"], unit_cost=float(v["unit_cost"]),
                                     options=[SupplierOption(**o) for o in v["supplier_options"]])
        self.ot_max = m["overtime"]["max_min_per_station_per_day"]
        self.ot_cost = float(m["overtime"]["cost_per_min"])
        self.hold_rate = float(m["costs"]["holding_rate_per_day"])
        self.expedite_lead = int(m["expedite"]["lead_days"])
        self.expedite_factor = float(m["expedite"]["price_factor"])
        self.calendar = {int(k): v for k, v in (m.get("calendar") or {}).items()}
        return self

    def option(self, material, supplier):
        for o in self.materials.get(material, {}).get("options", []):
            if o.supplier == supplier:
                return o
        return None

    def station_alias_text(self):
        return {s: v["name"] for s, v in self.stations.items()}
