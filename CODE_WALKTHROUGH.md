# Synopsis AI Engine — Code Walkthrough

> **Purpose of this file:** A plain-English guide to every section of `main.py`.
> Read this when you want to quickly remember what a piece of code does before
> editing, debugging, or pushing.

---

## Table of Contents

1. [Imports & Setup](#1-imports--setup)
2. [App & Groq Client](#2-app--groq-client)
3. [Constants](#3-constants)
4. [Endpoints](#4-endpoints)
   - [GET `/` — Health Check](#get----health-check)
   - [POST `/api/v1/summary` — Main Endpoint](#post-apiv1summary--main-endpoint)
5. [Token Utilities](#5-token-utilities)
   - [`count_tokens()`](#count_tokens)
   - [`chunk_text()`](#chunk_text)
6. [LLM Call Wrapper — `call_llm()`](#6-llm-call-wrapper--call_llm)
7. [JSON Cleaner — `extract_json()`](#7-json-cleaner--extract_json)
8. [Single-Pass Path](#8-single-pass-path)
   - [`SYNOPSIS_SYSTEM_PROMPT`](#synopsis_system_prompt)
   - [`summarize_single()`](#summarize_single)
9. [Map-Reduce Path (Long Transcripts)](#9-map-reduce-path-long-transcripts)
   - [`MAP_PROMPT_TEMPLATE`](#map_prompt_template)
   - [`REDUCE_PREAMBLE`](#reduce_preamble)
   - [`summarize_map_reduce()`](#summarize_map_reduce)
10. [End-to-End Flow Diagram](#10-end-to-end-flow-diagram)
11. [What to Tune When Something Goes Wrong](#11-what-to-tune-when-something-goes-wrong)

---

## 1. Imports & Setup

```python
from fastapi import FastAPI, HTTPException
import json, os
from dotenv import load_dotenv
load_dotenv()

from groq import Groq
import tiktoken
from models import Transcript
```

| Import | Why it's here |
|---|---|
| `FastAPI`, `HTTPException` | Builds the REST API and lets us return clean error responses |
| `json` | Parses the LLM's string output into a Python dict |
| `os` | Reads the API key from environment variables |
| `load_dotenv()` | Loads your `.env` file so `GROQ_API_KEY` is available |
| `Groq` | The **official Groq Python library** — talks to the Groq API |
| `tiktoken` | Counts tokens before sending to the LLM (so we know if the transcript is short or long) |
| `Transcript` | The Pydantic model from `models.py` — defines what the request body must look like |

> **Why `groq` and not `openai`?**
> Previously the code used `from openai import OpenAI` with a manual `base_url` pointing to Groq.
> That was a workaround. The official `groq` library is cleaner, directly supported, and avoids
> accidentally calling OpenAI-only APIs (like `client.responses.create`) that don't exist on Groq.

---

## 2. App & Groq Client

```python
app = FastAPI(title="Synopsis AI Engine", version="1.0.0")

client = Groq(
    api_key=os.environ.get("GROQ_API_KEY"),
)
```

- `app` is your FastAPI application instance. All routes are attached to this.
- `client` is the Groq API client. It reads your key from `.env` and is used in **every** LLM call throughout the file via `call_llm()`.

---

## 3. Constants

```python
MODEL = "openai/gpt-oss-20b"

SAFE_LIMIT         = 4500   # input tokens — above this, use Map-Reduce
CHUNK_SIZE         = 4000   # tokens per chunk in the MAP phase
CHUNK_OVERLAP      = 400    # tokens repeated between consecutive chunks
MAP_OUTPUT_TOKENS  = 1000   # max tokens the LLM can output per MAP chunk
REDUCE_OUTPUT_TOKENS = 6000 # max tokens the LLM can output for the final JSON
```

Think of these as the **dials** of the engine. You change these when:

| Constant | When to change it |
|---|---|
| `MODEL` | Switching to a different Groq model |
| `SAFE_LIMIT` | If you change context window budgets |
| `CHUNK_SIZE` | If MAP chunks are too big and hitting rate limits |
| `CHUNK_OVERLAP` | If context is being lost at chunk boundaries |
| `MAP_OUTPUT_TOKENS` | If MAP summaries are being cut off |
| `REDUCE_OUTPUT_TOKENS` | If the final JSON is being cut off (was 3000, raised to 6000 to fix truncation) |

> **Groq free-tier context:** Groq caps free accounts at ~8,000 tokens-per-minute (TPM).
> The constants are tuned so input (~4,500 tokens) + output (~3,000–6,000 tokens) stays
> below that per request.

---

## 4. Endpoints

### GET `/` — Health Check

```python
@app.get("/")
def greet():
    return {"status": "ok", "message": "Synopsis AI Engine is running"}
```

A simple ping endpoint. Hit this in your browser or with `curl http://localhost:8000/`
to confirm the server is alive. Nothing more, nothing less.

---

### POST `/api/v1/summary` — Main Endpoint

```python
@app.post("/api/v1/summary")
def summarize(transcript: Transcript):
```

This is the **entry point for everything**. It receives a JSON body matching the
`Transcript` model (fields: `video_url`, `video_title`, `text`).

**Step-by-step what happens inside:**

```
1. Count the tokens in transcript.text
       ↓
2. Is it ≤ 4500 tokens?
   YES → call summarize_single()        (one LLM call, done)
   NO  → call summarize_map_reduce()    (multiple LLM calls, then one final call)
       ↓
3. Run extract_json() to clean any markdown fences the LLM may have added
       ↓
4. Run json.loads() to convert the string into a Python dict
   If this fails → raise 502 with the error and a snippet of the raw bad output
       ↓
5. Return {"summary": <parsed dict>}
```

The 502 error at step 4 is your safety net — if the LLM returns broken JSON for
any reason, you get a clear error message instead of a silent crash.

---

## 5. Token Utilities

### `count_tokens()`

```python
def count_tokens(text: str) -> int:
```

**What it does:** Counts how many tokens are in a string of text.

**How:** Uses `tiktoken`, which is the same tokenizer OpenAI and Groq models use.
It tries to load the exact encoding for your model. If the model name is not
recognized by tiktoken (which happens with `openai/gpt-oss-20b`), it falls back
to `cl100k_base` — a general-purpose encoding close enough for counting purposes.

**Why it matters:** The `summarize()` endpoint calls this first to decide which
path to take — single-pass or Map-Reduce.

---

### `chunk_text()`

```python
def chunk_text(text: str) -> list[str]:
```

**What it does:** Splits a long transcript into multiple smaller pieces (chunks)
for the MAP phase.

**How the overlap works:**

```
Chunk 1: tokens [0    →  4000]
Chunk 2: tokens [3600 →  7600]   ← starts 400 tokens BEFORE chunk 1 ended
Chunk 3: tokens [7200 → 11200]   ← starts 400 tokens BEFORE chunk 2 ended
```

The 400-token overlap (`CHUNK_OVERLAP`) means that sentences or ideas that happen
to fall at a chunk boundary are seen by **both** the chunk before and the chunk after.
This prevents the LLM from missing context that sits right at a boundary.

**Returns:** A list of plain text strings, each at most 4000 tokens long.

---

## 6. LLM Call Wrapper — `call_llm()`

```python
def call_llm(prompt: str, max_output_tokens: int = REDUCE_OUTPUT_TOKENS) -> str:
```

**What it does:** The single function that actually talks to Groq. Every LLM call
in the entire codebase goes through here.

**How it works:**

```python
response = client.chat.completions.create(
    model=MODEL,
    messages=[{"role": "user", "content": prompt}],
    max_tokens=max_output_tokens,
)
choice = response.choices[0]
```

- `messages` is the standard Chat Completions format — the same format you'd use
  in ChatGPT's API. The entire prompt (system instructions + transcript) is sent
  as a single `"user"` message.
- `max_tokens` caps how many tokens the model can output. This is important —
  without it, the model might generate forever (or get cut off unpredictably).

**Truncation guard:**

```python
if choice.finish_reason == "length":
    raise HTTPException(502, "LLM output was truncated...")
```

When the model fills up its `max_tokens` budget before finishing, Groq sets
`finish_reason = "length"`. This means the output is **incomplete** — and if
we let it through, `json.loads()` will crash because the JSON is cut off mid-string.
So we catch it here and raise a 502 immediately with a clear message.

When the model finishes naturally, `finish_reason = "stop"`. That's the good case.

**Returns:** The raw text content the model generated.

---

## 7. JSON Cleaner — `extract_json()`

```python
def extract_json(text: str) -> str:
```

**What it does:** LLMs sometimes wrap their output in markdown fences even when
you ask them not to. This function strips that away so `json.loads()` can work.

**Two things it handles:**

1. **Markdown fences** — if the output starts with ` ```json ` or ` ``` `,
   it strips the opening fence line and the closing ` ``` `.

2. **Stray prose** — if the model adds a sentence like *"Here is your JSON:"*
   before the actual object, `text.find("{")` and `text.rfind("}")` locate the
   actual JSON object and slice everything else out.

**Returns:** A clean string that starts with `{` and ends with `}`.

---

## 8. Single-Pass Path

### `SYNOPSIS_SYSTEM_PROMPT`

This is the large block of text that tells the LLM **exactly** what to do and
**exactly** what JSON shape to produce. It covers:

- **Role:** You are an expert video synopsis writer.
- **Objective:** Produce one valid JSON object.
- **JSON Schema:** The exact shape with all field names and descriptions.
- **Voice rules:** Match the speaker's tone, not their literal words.
- **Length rules:** Complete JSON is always better than a longer truncated one.
- **Critical output rule:** Raw JSON only — no markdown fences, no preamble.

The schema it asks for:

```
{
  "basic_summary": { "overall_synopsis": "..." },
  "topics_covered": { "title": "...", "topics": ["...", "..."] },
  "detailed_summary": {
    "key_insights": ["..."],
    "action_items": ["..."],
    "topic_breakdown": [{ "topic": "...", "explanation": "..." }]
  },
  "closing_note": "..."
}
```

---

### `summarize_single()`

```python
def summarize_single(url: str, title: str, text: str) -> str:
```

**What it does:** Builds the final prompt and fires a single LLM call.

```python
prompt = SYNOPSIS_SYSTEM_PROMPT + "\n" + text + f"\n\n# Video Title:\n{title}"
return call_llm(prompt, max_output_tokens=REDUCE_OUTPUT_TOKENS)
```

It glues together: `[system instructions] + [transcript] + [video title]`
and passes the whole thing to `call_llm()` with `REDUCE_OUTPUT_TOKENS = 6000`
so the model has enough room to produce a complete JSON object.

**Also called from the REDUCE phase** — the Map-Reduce path reuses this function
for the final synthesis step (it just passes combined chunk summaries as the "text").

---

## 9. Map-Reduce Path (Long Transcripts)

This path activates when the transcript is **longer than 4500 tokens** — too big
for a single LLM call within Groq's free-tier limits.

The strategy: **summarize each piece first, then summarize the summaries.**

---

### `MAP_PROMPT_TEMPLATE`

A short prompt used for each chunk in the MAP phase. It tells the model:

> *"This is Part X of Y from video titled '...'. Extract the key points from
> THIS PART ONLY. Write in clear prose."*

Note: it asks for **prose, not JSON**. The MAP output is intermediate — it only
needs to capture the information. The JSON formatting happens in the REDUCE phase.

---

### `REDUCE_PREAMBLE`

A connecting prompt used in the REDUCE phase. It tells the model:

> *"Here are summaries from all parts of the video. Synthesize them into ONE
> complete synopsis following the JSON schema."*

This gets prepended to the combined MAP summaries and then passed into
`summarize_single()` — which adds the full `SYNOPSIS_SYSTEM_PROMPT` on top,
ensuring the final output follows the exact JSON schema.

---

### `summarize_map_reduce()`

```python
def summarize_map_reduce(url: str, title: str, text: str) -> str:
```

**The full flow:**

```
STEP 1 — SPLIT
  chunk_text(text)
  → ["chunk 1 text", "chunk 2 text", "chunk 3 text", ...]

STEP 2 — MAP (one LLM call per chunk, small output)
  For each chunk:
    build MAP_PROMPT_TEMPLATE with part number + chunk text
    call_llm(map_prompt, max_output_tokens=1000)
    → "Key points from part 1: ..."
    → "Key points from part 2: ..."
    → "Key points from part 3: ..."

STEP 3 — COMBINE
  Join all chunk summaries into one big string:
  "### Part 1 of 3:\n...\n\n---\n\n### Part 2 of 3:\n...\n\n---\n\n### Part 3 of 3:\n..."

STEP 4 — REDUCE (one final LLM call, full JSON output)
  build REDUCE_PREAMBLE with the combined text
  call summarize_single(url, title, reduce_preamble)
  → full JSON synopsis
```

**Why reuse `summarize_single()` in REDUCE?**
Because `summarize_single()` always prepends `SYNOPSIS_SYSTEM_PROMPT`, which
contains the JSON schema. This guarantees the final output format is identical
whether the transcript went through the single-pass or the Map-Reduce path.

---

## 10. End-to-End Flow Diagram

```
POST /api/v1/summary
        │
        ▼
count_tokens(transcript.text)
        │
   ≤ 4500?
   ┌─────┴──────┐
  YES           NO
   │             │
   ▼             ▼
summarize_  summarize_map_reduce()
single()     │
   │         ├── chunk_text()
   │         │     └── [chunk1, chunk2, ...]
   │         │
   │         ├── MAP phase
   │         │     └── call_llm(MAP_PROMPT, max=1000) × N chunks
   │         │
   │         └── REDUCE phase
   │               └── summarize_single(combined summaries)
   │                         │
   │                         ▼
   │               call_llm(SYNOPSIS_SYSTEM_PROMPT + combined, max=6000)
   │
   ▼
extract_json(raw_llm_output)   ← strips markdown fences / stray prose
        │
        ▼
json.loads(cleaned_text)       ← crash → 502 if JSON is broken
        │
        ▼
return {"summary": <dict>}
```

---

## 11. What to Tune When Something Goes Wrong

| Error | Likely cause | What to change |
|---|---|---|
| `502 LLM returned invalid JSON` | Output was cut off | Raise `REDUCE_OUTPUT_TOKENS` |
| `502 LLM output was truncated` | Hit `max_tokens` ceiling | Raise `REDUCE_OUTPUT_TOKENS` or `MAP_OUTPUT_TOKENS` |
| `429 Too Many Requests` from Groq | Hit free-tier TPM limit | Lower `CHUNK_SIZE`, add `time.sleep()` between MAP calls |
| Missing topics / incomplete JSON | REDUCE prompt too long | Lower `CHUNK_SIZE` so fewer tokens go into REDUCE |
| Context lost between chunks | Overlap too small | Raise `CHUNK_OVERLAP` |
| MAP summaries missing key content | MAP output too small | Raise `MAP_OUTPUT_TOKENS` |

---

*Last updated after switching from the OpenAI SDK workaround to the official `groq` library
and raising `REDUCE_OUTPUT_TOKENS` from 3000 → 6000 to fix JSON truncation.*
