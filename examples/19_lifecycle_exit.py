"""
Example 19: Lifecycle Setup & Exit Teardown Hooks (@enter() & @exit())

Demonstrates clean instance lifecycle management:
1. @fereld.enter() runs once when the remote class instance initializes (e.g. load weights).
2. @fereld.method() executes remote calls.
3. @fereld.exit() executes clean teardown (e.g. flushing GPU memory, closing DB connections).
"""

import fereld

app = fereld.App(name="lifecycle-demo")

@app.cls()
class ManagedPipeline:
    def __init__(self, multiplier: float = 2.0):
        self.multiplier = multiplier
        self.weights = None

    @fereld.enter()
    def setup(self):
        print("🚀 [Lifecycle Setup] Allocating tensors & caching model weights...")
        self.weights = [1.0, 2.0, 3.0]

    @fereld.method()
    def score(self, x: float) -> float:
        total_weight = sum(self.weights)
        print(f"🔮 [Score] Computing: {x} * {total_weight} * {self.multiplier}...")
        return x * total_weight * self.multiplier

    @fereld.exit()
    def teardown(self):
        print("🧹 [Lifecycle Teardown] Releasing CUDA cache and persistent handles...")
        self.weights = None

def main():
    print("=" * 60)
    print("🔄 Fereld: Class Lifecycle Hooks (@fereld.enter() & @exit())")
    print("=" * 60)

    print("\nInstantiating ManagedPipeline(multiplier=1.5)...")
    pipeline = ManagedPipeline(multiplier=1.5)

    print("Invoking pipeline.score.remote(10.0)...")
    res = pipeline.score.remote(10.0)

    print(f"\n✔ Result: {res} (Expected: 10.0 * 6.0 * 1.5 = 90.0)")
    assert res == 90.0, f"Expected 90.0, got: {res}"

    print("\n🎉 Lifecycle Hooks (@enter & @exit) verified successfully!")

if __name__ == "__main__":
    main()

