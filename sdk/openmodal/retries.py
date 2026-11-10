from typing import Optional

class Retries:
    """
    Configuration for automatic task retries on remote execution failure.
    """
    def __init__(
        self,
        max_retries: int = 3,
        backoff_coefficient: float = 2.0,
        initial_delay: float = 1.0
    ):
        self.max_retries = max_retries
        self.backoff_coefficient = backoff_coefficient
        self.initial_delay = initial_delay

    def to_dict(self):
        return {
            "max_retries": self.max_retries,
            "backoff_coefficient": self.backoff_coefficient,
            "initial_delay": self.initial_delay
        }

