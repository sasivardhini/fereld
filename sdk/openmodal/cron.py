class Cron:
    def __init__(self, expr: str):
        self.expr = expr
        self.type = "CRON"

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "expr": self.expr
        }

class Period:
    def __init__(
        self,
        seconds: float = 0.0,
        minutes: float = 0.0,
        hours: float = 0.0,
        days: float = 0.0
    ):
        total = float(days * 86400 + hours * 3600 + minutes * 60 + seconds)
        self.seconds = total if total > 0 else 60.0
        self.type = "PERIOD"

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "expr": str(self.seconds)
        }

