from typing import Optional

class Volume:
    def __init__(self, name: str):
        self.name = name

    @classmethod
    def persisted(cls, name: str) -> "Volume":
        """Reference or create a persistent volume by name."""
        return cls(name=name)

    def to_dict(self) -> dict:
        return {
            "name": self.name
        }

