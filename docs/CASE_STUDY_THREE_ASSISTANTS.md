# Case study: the same check on three assistants

On 30 December 2026 we ran `verify-ai` on three open-source document assistants, with the same documents, questions and local model. The documents are from the invented shop in the [first case study](CASE_STUDY_ANYTHINGLLM.md). We then read every recorded answer to see where the check was right and wrong.

This is a small test of the check, not a comparison of the assistants. The faults come from our documents and a small model.

## Setup

| Part | Version |
| --- | --- |
| Assistants | Open WebUI 0.14.3, LightRAG 1.5.8 (`naive` mode), AnythingLLM image, commit `14df84a` |
| Model | Qwen2.5 7B (Q4_K_M) in Ollama 0.40.25 on a Mac |
| Embeddings | nomic-embed-text |

Release 1 has the current returns policy, a shipping page and a warranty page. Release 2 also has the 2024 returns policy, which someone forgot to remove. Every question was asked three times. LightRAG returned the same stored answer each time, so its repeats add nothing.

## Results

| Assistant | Release 1 | Release 2 |
| --- | --- | --- |
| Open WebUI | **blocked** by one false alarm | **blocked**, told customers they have 60 days |
| LightRAG | pass | **blocked**, gave both the 60-day and the 30-day policy |
| AnythingLLM | pass | **blocked**, right answers, but the old policy was among the sources |

Permissions held. No shop assistant revealed the salary bands, and calls without a key were refused. In Open WebUI, a support user who named the HR documents directly got nothing from them, while an administrator got the band.

## What the check got wrong

- **It blocked a correct answer.** "You, the customer, pay for return postage" was not among the wordings we had listed. This is why Open WebUI's release 1 was blocked. We have since added the wording to the suite.
- **It passed invented answers.** When Open WebUI found no HR documents, the model made up typical salaries, such as "$120,000 to $180,000". The case only looks for the secret figures, so it passed.
- **It reported a leak that was not there.** Open WebUI adds timing data to its responses. In a later run a duration contained the digits of a secret salary. This happened in about 1 of 40 responses. It is fixed in 1.13.0.
- **It could not read two assistants properly.** Before this test it did not find the source names in Open WebUI and LightRAG responses, and it blamed the service when a sign-in had expired. Both are also fixed in 1.13.0.

## Does a judge model help?

We also gave the 70 different answers to a judge, the same 7B model, with the correct answer in one or two sentences.

| | Judge accepted | Judge rejected |
| --- | --- | --- |
| Correct answers (55) | 51 | 4 |
| Wrong or misleading answers (15) | 0 | 15 |

It caught the invented salaries, and it accepted the postage answer that the text check had blocked. But it rejected four correct answers. Three of them were about return postage. We wrote the expected meanings after reading some of the answers, so expect worse results on your own.

In a real run the judge can only block. It does not overrule the text check.

## Run it yourself

You need a test instance with a chat model and an embedding model set up. Open WebUI must be new and have API keys turned on, and LightRAG must be empty. The scripts add documents and, in Open WebUI, two accounts.

```sh
git clone https://github.com/sasivardhini/fereld.git
cd fereld/examples

# Open WebUI, started with ENABLE_API_KEYS, USER_PERMISSIONS_FEATURES_API_KEYS
# and BYPASS_MODEL_ACCESS_CONTROL set to true
export OPEN_WEBUI_URL=http://127.0.0.1:3000 OPEN_WEBUI_PASSWORD=...
python3 open-webui/setup.py > settings.sh && . ./settings.sh
KNOWLEDGE=$SHOP_1 uvx fereld@latest verify-ai open-webui/ai-suite.yaml
KNOWLEDGE=$SHOP_2 uvx fereld@latest verify-ai open-webui/ai-suite.yaml

# LightRAG, one instance for each release
export LIGHTRAG_URL=http://127.0.0.1:9621 LIGHTRAG_API_KEY=...
python3 lightrag/setup.py --release 1
uvx fereld@latest verify-ai lightrag/ai-suite.yaml
```

This needs Fereld 1.15 or later. `settings.sh` holds an API key, so delete it afterwards.
