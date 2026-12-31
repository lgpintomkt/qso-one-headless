"""Public network names and voice destination types shared by the API and SDK."""
from dataclasses import dataclass
import re

KINDS = {
    "dmr": "visible_group", "echolink": "node", "allstarlink": "node",
    "ysf": "room", "d-star": "reflector", "m17": "reflector",
    "p25": "talkgroup", "nxdn": "talkgroup", "iax direct": "profile",
    "beacon": "room", "irlp": "node",
}


@dataclass(frozen=True)
class Route:
    network: str
    destination: str

    def __post_init__(self):
        if not isinstance(self.network, str) or self.network not in KINDS:
            raise ValueError("unsupported_network")
        d = self.destination
        if not isinstance(d, str) or not re.fullmatch(r"[A-Za-z0-9*][A-Za-z0-9* ._/-]{0,62}", d) or d != " ".join(d.split()):
            raise ValueError("invalid_destination")
        if self.network in ("allstarlink", "irlp", "dmr", "p25", "nxdn"):
            limit = {"dmr": 16777215, "p25": 65535, "nxdn": 65535}.get(self.network, 99999999)
            if not d.isdigit() or not 1 <= int(d) <= limit or (self.network == "dmr" and d.startswith("0")):
                raise ValueError("invalid_destination")

    def payload(self):
        return {"network": self.network, "destination": self.destination}
