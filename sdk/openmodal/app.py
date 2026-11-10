from typing import Callable, Optional
from .function import RemoteFunction

class App:
    def __init__(self, name: str = "default-app"):
        self.name = name

    def function(
        self,
        image: str = "python:3.10-slim",
        gpu: bool = False,
        timeout: int = 300,
        name: Optional[str] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that marks a Python function for remote serverless execution.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            return RemoteFunction(
                app=self,
                fn=fn,
                image=image,
                gpu=gpu,
                timeout=timeout,
                name=name
            )
        return decorator
