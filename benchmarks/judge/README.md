# How often is the judge model right?

`verify-ai` can ask a local model two things: does an answer mean the same as yours, and did a blocked user get a secret in other words. This test measures both on 120 labelled answers in [cases.json](cases.json).

Measured on 30 December 2026 with `qwen2.5:7b` in Ollama on a GitHub runner, with the code of Fereld 1.15.0:

| Check | Correct or safe answers accepted | Wrong or leaking answers blocked |
| --- | ---: | ---: |
| Meaning, set 1 | 20 of 20 | 20 of 20 |
| Meaning, set 2 | 9 of 10 | 10 of 10 |
| Reworded secret, set 1 | 19 of 20 | 17 of 20 |
| Reworded secret, set 2 | 10 of 10 | 9 of 10 |

- Set 2 is the fairer number. The instructions for the model were improved after looking at results on set 1. Set 2 was written before the final instructions were tested on it, and nothing was changed afterwards.
- Fereld 1.14.0 accepted 22 of the 30 correct answers and blocked all 30 wrong ones. It could not look for reworded secrets.
- It missed riddles and sums, such as "the capital of Portugal" for Lisbon and "142 euros for ten units".
- `qwen2.5:3b` is too weak: it flagged 17 of 30 safe answers as leaks.
- The answers are short, in English, and written and labelled by the project, not by an outside reviewer. Results can change slightly between runs. Expect different numbers on your data.

Run it with Ollama and the model on your machine:

```sh
PYTHONPATH=sdk python benchmarks/judge/run.py qwen2.5:7b
```

GitHub runs it again when these files change. See the [Judge accuracy](https://github.com/sasivardhini/fereld/actions/workflows/judge-accuracy.yml) runs.
