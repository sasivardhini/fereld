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
    def __init__(self, seconds: float = 60.0):
        self.seconds = float(seconds)
        self.type = "PERIOD"

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "expr": str(self.seconds)
        }

