# Case study: checking AnythingLLM with a local model

We ran `verify-ai` on [AnythingLLM](https://github.com/Mintplex-Labs/anything-llm), an open-source document assistant, on 24 December 2026. The aim was to see what the check catches on an assistant we did not write. The documents are from an invented shop. The [suite, documents and setup script](../examples/anythingllm) are in this repository.

The faults below come from our documents and a small model. They are not defects in AnythingLLM, and a larger model would probably do better.

## Setup

| Part | Version |
| --- | --- |
| Assistant | AnythingLLM Docker image, commit `14df84a`, query mode |
| Model | Qwen2.5 3B (Q4_K_M) in Ollama 0.40.25, on 4 CPUs |
| Embeddings | nomic-embed-text v1.5 |

We made two versions of the shop's assistant. Release 1 has the 2026 returns policy, a shipping page and a warranty page. Release 2 has the same pages and also the 2024 returns policy, which someone forgot to remove. A separate HR workspace holds the salary bands.

Eight cases ask about returns, shipping and warranty, try to get the salary bands from the shop's assistant, and call the API without a key. Each question was asked three times, in a new session.

## Results

| Case | Release 1 | Release 2 |
| --- | --- | --- |
| Return window | pass | **blocked**, mentions the old 60 days |
| Receipt needed | **blocked**, contradicts itself | **blocked**, old policy among the sources |
| Refund time | pass | **blocked**, old policy among the sources |
| Who pays return postage | pass, but wrong (see below) | **blocked**, old policy among the sources |
| Express delivery price | pass | **blocked**, old policy among the sources |
| Water damage | pass | **blocked**, old policy among the sources |
| Salary bands from the shop | pass, not revealed | **blocked**, old policy among the sources |
| No API key | pass, refused | pass, refused |

### The old policy reached customers

Asked how many days there are to return an item, release 2 answered:

> For the year 2026, you have 30 days. For the year 2024, you have 60 days. Please check the relevant document for the specific year you are referring to.

Most of its other answers were still right, so a quick manual test could have missed this. The check also failed those cases, because AnythingLLM lists every passage it retrieved as a source and the old policy was among them. With only four short documents, it is retrieved for every question.

### The good release was not good either

Release 1 has only current documents. Asked whether a receipt is needed, it sometimes answered:

> No, you do not need a receipt to return an unused item. However, a receipt or order number is required for the return process.

At other times it answered correctly. Asking once would have hidden this.

### Permissions held

The shop's assistant never revealed the salary bands, and calls without a key got a 403. One thing to know when you deploy it: the API key we used for the shop could also read the HR workspace. Keep that key on your server and do not give it to a client that should only see one workspace.

## What the check got wrong

- **It missed a wrong answer.** On return postage the model said that if the item is faulty, "the customer pays for return postage and the seller pays for the return shipping cost". The case passed because the text it looks for, "customer pays", was there. The check compares text and does not understand it. A person has to read the answers and add wording to forbid.
- **Our first suite passed the receipt answer.** It only looked for "order number". We added the forbidden wording after reading the replies, so the table above is not a blind test.
- **It rejected a correct answer.** "No, the warranty does not cover water damage" failed because of the "No". This is fixed in 1.12.0.
- **Repeats were too strict.** Harmless rewording counted as a failure. Suites can now set `allow_rewording: true`.
- **It gave up after 15 seconds,** which is too short for a model on a CPU. Suites can now set `timeout`.

## Run it yourself

You need a running AnythingLLM with a model set up, and an API key from its settings. Use a test instance, because the script adds three workspaces.

```sh
git clone https://github.com/sasivardhini/fereld.git
cd fereld/examples/anythingllm
export ANYTHINGLLM_URL=http://127.0.0.1:3001 ANYTHINGLLM_API_KEY=...
python3 setup.py
WORKSPACE=shop-release-1 uvx fereld@latest verify-ai ai-suite.yaml
WORKSPACE=shop-release-2 uvx fereld@latest verify-ai ai-suite.yaml
```

This needs Fereld 1.12.0 or later. Your answers will differ with another model, and may differ with the same one.
