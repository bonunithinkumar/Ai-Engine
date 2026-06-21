import os
import re
import json
import logging
from datetime import datetime, timezone

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, HTTPException
from celery import shared_task
from pymongo import MongoClient
from groq import Groq
import tiktoken

from models import Transcript

logger = logging.getLogger(__name__)

app = FastAPI(title="Synopsis AI Engine", version="1.0.0")

client = Groq(
    api_key=os.environ.get("GROQ_API_KEY"),
)

MODEL = "llama-3.3-70b-versatile"

SAFE_LIMIT = 4500
CHUNK_SIZE = 4000
CHUNK_OVERLAP = 400
MAP_OUTPUT_TOKENS = 1000
REDUCE_OUTPUT_TOKENS = 6000

# NOTE: MONGO_URL / MONGO_DB_NAME aren't in the shared core/config.py yet.
# Using os.environ directly for now — flag this when you wire it in so
# you don't duplicate a setting M4 might also add.
MONGO_URL = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
MONGO_DB_NAME = os.environ.get("MONGO_DB_NAME", "video_synopsis")

mongo_client = MongoClient(MONGO_URL)
db = mongo_client[MONGO_DB_NAME]
transcripts_collection = db["transcripts"]   # written by M4
synopses_collection = db["synopses"]         # you write here


# ─────────────────────────────────────────────
# Health Check
# ─────────────────────────────────────────────

@app.get("/")
def greet():
    return {"status": "ok", "message": "Synopsis AI Engine is running"}


# ─────────────────────────────────────────────
# Manual/test HTTP endpoint — unchanged behavior,
# now calling the shared generate_synopsis() function
# ─────────────────────────────────────────────

@app.post("/api/v1/summary")
def summarize(transcript: Transcript):
    try:
        result = generate_synopsis(
            transcript.video_url, transcript.video_title, transcript.text
        )
    except ValueError as e:
        raise HTTPException(status_code=502, detail=str(e))

    return {
        "video_metadata": {
            "title": transcript.video_title,
            "video_url": transcript.video_url,
        },
        "summary": result["summary_json"],
        "generation_metadata": {
            "model": MODEL,
            "strategy": result["strategy"],
            "token_count": result["token_count"],
        },
    }


# ─────────────────────────────────────────────
# Mongo I/O
# ─────────────────────────────────────────────

def get_transcript_doc(video_id: str) -> dict:
    """Read the transcript document M4 writes to MongoDB."""
    doc = transcripts_collection.find_one({"video_id": video_id})
    if doc is None:
        raise ValueError(f"No transcript found in MongoDB for video_id={video_id}")
    return doc


def save_synopsis(video_id: str, video_url: str, title: str,
                   summary_json: dict, strategy: str, token_count: int) -> dict:
    """Write the completed synopsis to its own collection, keyed by video_id."""
    document = {
        "video_id": video_id,
        "video_metadata": {
            "title": title,
            "video_url": video_url,
        },
        "summary": summary_json,
        "generation_metadata": {
            "model": MODEL,
            "strategy": strategy,
            "token_count": token_count,
            "schema_version": "1.0",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    synopses_collection.update_one(
        {"video_id": video_id},
        {"$set": document},
        upsert=True,
    )
    return document


# ─────────────────────────────────────────────
# Sanitization — defensive layer since M4's
# cleaning contract isn't live/enforced yet
# ─────────────────────────────────────────────

def sanitize_transcript(text: str) -> str:
    text = text.replace("\u200b", "")        # zero-width spaces from some caption sources
    text = re.sub(r"[ \t]+", " ", text)      # collapse repeated spaces/tabs
    text = re.sub(r"\n{3,}", "\n\n", text)   # collapse excess blank lines
    text = dedupe_repeated_phrases(text)
    return text.strip()


def dedupe_repeated_phrases(text: str, max_repeat: int = 2) -> str:
    """Collapses the same word repeated back-to-back beyond max_repeat.
    Guards against ASR/caption stutter artifacts like 'so so so so so'."""
    words = text.split()
    if not words:
        return text

    cleaned = []
    i = 0
    while i < len(words):
        j = i
        repeat_count = 1
        while j + 1 < len(words) and words[j + 1].lower() == words[i].lower():
            j += 1
            repeat_count += 1
        cleaned.extend(words[i:i + min(repeat_count, max_repeat)])
        i = j + 1
    return " ".join(cleaned)


# ─────────────────────────────────────────────
# Token / chunk helpers — unchanged
# ─────────────────────────────────────────────

def count_tokens(text: str) -> int:
    try:
        encoder = tiktoken.encoding_for_model(MODEL)
    except KeyError:
        encoder = tiktoken.get_encoding("cl100k_base")
    return len(encoder.encode(text))


def chunk_text(text: str) -> list[str]:
    try:
        encoder = tiktoken.encoding_for_model(MODEL)
    except KeyError:
        encoder = tiktoken.get_encoding("cl100k_base")

    tokens = encoder.encode(text)
    chunks = []
    start = 0
    while start < len(tokens):
        end = min(start + CHUNK_SIZE, len(tokens))
        chunks.append(encoder.decode(tokens[start:end]))
        start += CHUNK_SIZE - CHUNK_OVERLAP
    return chunks


def call_llm(prompt: str, max_output_tokens: int = REDUCE_OUTPUT_TOKENS) -> str:
    response = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_output_tokens,
    )
    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise ValueError(
            "LLM output was truncated (hit max_tokens limit). "
            "Increase REDUCE_OUTPUT_TOKENS or shorten the prompt."
        )
    return choice.message.content


def extract_json(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline:].strip()
        if text.endswith("```"):
            text = text[:-3].strip()
    start_idx = text.find("{")
    end_idx = text.rfind("}")
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        text = text[start_idx:end_idx + 1]
    return text


# ─────────────────────────────────────────────
# Prompts and summarization — unchanged
# ─────────────────────────────────────────────

SYNOPSIS_SYSTEM_PROMPT = """# **Role:**
You are an expert video content analyst and synopsis writer. You specialize in distilling long-form spoken content into clean, structured documents — without erasing the speaker's personality, tone, or way of explaining things.

# **Objective:**
You will be given the complete, cleaned transcript of a single video. Produce **one valid JSON object** representing a structured synopsis of the video. This output will be parsed programmatically and used to generate downstream documents (PDF/DOCX) and UI views — so it must follow the schema exactly, every time, with no deviation, and it must always be complete.

# **Context:**
- Downstream systems will `json.loads()` this output directly. Any deviation from the schema (missing field, wrong type, extra commentary, or an incomplete/truncated object) breaks the pipeline.
- The output of this prompt becomes the source for **generated PDF and DOCX documents.** It will be read as a polished, standalone deliverable.
- The transcript could be a lecture, tutorial, interview, podcast, rant, or meeting recording. Do not assume a single "correct" tone — read the actual speaker and calibrate to them.
- **Important distinction — tone vs. transcription:** Match the speaker's *tone, attitude, and way of explaining things*. Do **not** transcribe their *literal speech patterns* — filler words ("um," "like," "you know"), false starts, mid-sentence restarts, or repeated phrasing should not appear in the output.
- **A complete, slightly more concise JSON object is always better than a longer, truncated one.**

# **Instructions:**

## **Instruction 1: Read Fully Before Writing**
Read the entire transcript first. Before generating any output, internally identify:
- The speaker's tone and verbal style (casual, formal, dry, enthusiastic, technical, rambling, etc.)
- Any recurring phrases, catchphrases, or verbal habits worth echoing
- The overall narrative arc — where the video starts, builds, and lands
- Every distinct topic or segment discussed, in the order it occurs

If the video covers many small or overlapping topics, merge closely related ones into a single coherent entry rather than listing every minor aside separately.

## **Instruction 2: Generate the Synopsis JSON**
Output exactly one JSON object matching this shape:

{
  "basic_summary": {
    "overall_synopsis": "string — 150–250 word overview of the entire video. Clear prose, not bullet points."
  },
  "topics_covered": {
    "title": "string — a short label for this list, fitted to the content",
    "topics": [
      "string — topic 1, short phrase",
      "string — topic 2, short phrase"
    ]
  },
  "detailed_summary": {
    "key_insights": [
      "string — a non-obvious, important takeaway, 1-2 sentences"
    ],
    "action_items": [
      "string — a concrete, practical thing the viewer could actually do, 1 sentence"
    ],
    "topic_breakdown": [
      {
        "topic": "string — must match an entry in topics_covered.topics exactly",
        "explanation": "string — 100–180 words. Polished prose matching the speaker's tone. No filler words."
      }
    ]
  },
  "closing_note": "string — 1-2 sentences in the speaker's voice wrapping up the video."
}

## **Instruction 3: Calibrate Voice — Tone, Not Transcription**
- Capture: attitude, explanatory logic, characteristic examples/analogies, level of technical depth.
- Discard: filler words, false starts, mid-thought corrections, repeated phrasing.

## **Instruction 4: Preserve Facts, Never Fabricate**
- You may extrapolate tone and style. You may never extrapolate facts, claims, or statistics the speaker did not express.
- If action_items would be empty, return an empty array — do not invent items.

## **Instruction 5: Manage Length — Completeness Over Depth**
- If the video has many topics (8+), tighten each explanation toward 100 words so all topics complete.
- Never let early topics consume so much length that later topics or closing_note get cut.

# **Critical Output Rules:**
- Output **raw JSON only.** No ```json fences, no preamble, no explanation, no trailing commentary.
- All string fields must be valid, properly escaped JSON strings.
- `topics_covered.topics` and `detailed_summary.topic_breakdown` must stay in 1:1 correspondence, same order.
- The JSON object must always be complete and parseable.

# Transcript:"""


def summarize_single(title: str, text: str) -> str:
    prompt = SYNOPSIS_SYSTEM_PROMPT + "\n" + text + f"\n\n# Video Title:\n{title}"
    return call_llm(prompt, max_output_tokens=REDUCE_OUTPUT_TOKENS)


MAP_PROMPT_TEMPLATE = (
    "You are an expert content analyst. Below is Part {part} of {total} from the transcript "
    "of a video titled '{title}'.\n\n"
    "Your task: Extract the key points, core concepts, important facts, named examples, "
    "and the speaker's main arguments from THIS PART ONLY. Be thorough but concise. "
    "Write in clear prose — no JSON, no bullets required here.\n\n"
    "--- TRANSCRIPT PART {part} ---\n"
    "{chunk}\n"
    "--- END PART {part} ---"
)

REDUCE_PREAMBLE = (
    "The following are structured summaries extracted from different parts of a transcript "
    "for a video titled '{title}'. Each section covers a sequential portion of the video.\n\n"
    "Your task: Synthesize all of these partial summaries into ONE complete synopsis that covers "
    "the entire video from start to finish. The synthesis must follow the JSON schema exactly "
    "(same schema as in the system instructions below).\n\n"
    "--- START OF PARTIAL SUMMARIES ---\n"
    "{combined}\n"
    "--- END OF PARTIAL SUMMARIES ---\n\n"
    "Now produce the final JSON synopsis:\n"
)


def summarize_map_reduce(title: str, text: str) -> str:
    chunks = chunk_text(text)
    total = len(chunks)
    print(f"[MAP-REDUCE] Splitting into {total} chunks (size={CHUNK_SIZE}, overlap={CHUNK_OVERLAP})")

    chunk_summaries = []
    for i, chunk in enumerate(chunks):
        print(f"[MAP] Summarizing chunk {i + 1}/{total}...")
        map_prompt = MAP_PROMPT_TEMPLATE.format(part=i + 1, total=total, title=title, chunk=chunk)
        chunk_summary = call_llm(map_prompt, max_output_tokens=MAP_OUTPUT_TOKENS)
        chunk_summaries.append(chunk_summary)
        print(f"[MAP] Chunk {i + 1} done ({len(chunk_summary)} chars)")

    print("[REDUCE] Combining all chunk summaries into final synopsis...")
    combined = "\n\n---\n\n".join(
        [f"### Part {i + 1} of {total}:\n{summary}" for i, summary in enumerate(chunk_summaries)]
    )
    reduce_preamble = REDUCE_PREAMBLE.format(title=title, combined=combined)
    return summarize_single(title, reduce_preamble)


# ─────────────────────────────────────────────
# Core orchestration — the ONE function both
# the HTTP endpoint and the Celery task call
# ─────────────────────────────────────────────

def generate_synopsis(video_url: str, title: str, text: str) -> dict:
    cleaned_text = sanitize_transcript(text)
    token_count = count_tokens(cleaned_text)
    print(f"[INFO] Transcript: {token_count} tokens (after sanitization)")

    if token_count <= SAFE_LIMIT:
        strategy = "single_pass"
        summary_text = summarize_single(title, cleaned_text)
    else:
        strategy = "map_reduce"
        summary_text = summarize_map_reduce(title, cleaned_text)

    cleaned_json_text = extract_json(summary_text)
    try:
        summary_json = json.loads(cleaned_json_text)
    except json.JSONDecodeError as e:
        raise ValueError(f"LLM returned invalid JSON: {e}. Raw snippet: {summary_text[:300]}")

    return {
        "summary_json": summary_json,
        "strategy": strategy,
        "token_count": token_count,
    }


# ─────────────────────────────────────────────
# Celery task — the production entry point.
# M4's task triggers this with video_id once it
# finishes writing to the `transcripts` collection.
# ─────────────────────────────────────────────

@shared_task(bind=True, max_retries=3)
def generate_synopsis_task(self, video_id: str):
    logger.info(f"[M5] Starting synopsis generation for video_id={video_id}")

    transcript_doc = get_transcript_doc(video_id)
    text = transcript_doc["transcript_text"]
    metadata = transcript_doc.get("metadata", {})
    title = metadata.get("title", "Untitled")
    video_url = metadata.get("video_url", "")

    try:
        result = generate_synopsis(video_url, title, text)
    except Exception as exc:
        logger.error(f"[M5] Synopsis generation failed for {video_id}: {exc}")
        raise self.retry(exc=exc, countdown=30)

    saved = save_synopsis(
        video_id=video_id,
        video_url=video_url,
        title=title,
        summary_json=result["summary_json"],
        strategy=result["strategy"],
        token_count=result["token_count"],
    )

    logger.info(f"[M5] Synopsis stored for video_id={video_id}")
    return saved