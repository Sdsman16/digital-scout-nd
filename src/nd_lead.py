"""
nd_lead.py — Dataclass for a North Dakota drilling permit lead.
"""

from datetime import date


class NDLead:
    """North Dakota permit lead ready for dispatch."""
    def __init__(
        self,
        api_number: str,
        fileno: int | None = None,
        operator: str | None = None,
        well_name: str | None = None,
        well_type: str | None = None,
        status: str | None = None,
        field_name: str | None = None,
        county: str | None = None,
        qq: str | None = None,
        sec: str | None = None,
        twp: str | None = None,
        rng: str | None = None,
        feet_ns: int | None = None,
        feet_ew: int | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        total_depth_ft: int | None = None,
        spud_date: str | None = None,
        is_pre_spud: bool = False,
        is_high_pressure: bool = False,
        has_h2s_risk: bool = False,
        is_directional: bool = False,
        analysis_notes: str = "",
        discovered_date: date | None = None,
    ):
        self.api_number = api_number
        self.fileno = fileno
        self.operator = operator
        self.well_name = well_name
        self.well_type = well_type
        self.status = status
        self.field_name = field_name
        self.county = county
        self.qq = qq
        self.sec = sec
        self.twp = twp
        self.rng = rng
        self.feet_ns = feet_ns
        self.feet_ew = feet_ew
        self.latitude = latitude
        self.longitude = longitude
        self.total_depth_ft = total_depth_ft
        self.spud_date = spud_date
        self.is_pre_spud = is_pre_spud
        self.is_high_pressure = is_high_pressure
        self.has_h2s_risk = has_h2s_risk
        self.is_directional = is_directional
        self.analysis_notes = analysis_notes
        self.discovered_date = discovered_date or date.today()
