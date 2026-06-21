from datetime import datetime
from fastapi import FastAPI, HTTPException
import json
import os

from dotenv import load_dotenv
load_dotenv()

from groq import Groq
import tiktoken

from models import Transcript

import re

from pymongo import MongoClient

from tasks import generate_pdf



app = FastAPI(title="Synopsis AI Engine", version="1.0.0")

client = Groq(
    api_key=os.environ.get("GROQ_API_KEY"),
)


mongo_client = MongoClient("mongodb://localhost:27017")

mongo_db = mongo_client["video_synopsis"]

transcripts_collection = mongo_db["transcripts"]


MODEL = "llama-3.3-70b-versatile"

SAFE_LIMIT = 4500      
CHUNK_SIZE = 4000       
CHUNK_OVERLAP = 400     
MAP_OUTPUT_TOKENS = 1000   
REDUCE_OUTPUT_TOKENS = 6000  


# Health Check

@app.get("/")
def greet():
    return {"status": "ok", "message": "Synopsis AI Engine is running"}


# Main Endpoint

@app.post("/api/v1/summary")
def summarize(transcript: Transcript):

    cleaned_text = sanitize_transcript(transcript.text)

    token_count = count_tokens(cleaned_text)

    print(f"[INFO] Transcript received: {token_count} tokens")

    if token_count <= SAFE_LIMIT:
        print("[INFO] Short transcript — single-pass summarization")
        summary_text = summarize_single(
            transcript.video_url, transcript.video_title, cleaned_text
        )
    else:
        print(f"[INFO] Long transcript ({token_count} tokens) — triggering Map-Reduce")
        summary_text = summarize_map_reduce(
            transcript.video_url, transcript.video_title, cleaned_text
        )

    # Clean and parse the LLM response into JSON
    cleaned_text = extract_json(summary_text)
    try:
        summary_json = json.loads(cleaned_text)
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=502,
            detail=f"LLM returned invalid JSON: {e}. Raw snippet: {summary_text[:300]}"
        )

    response_json = {
        "video_metadata": {
            "title": transcript.video_title,
            "video_url": transcript.video_url
        },
        "summary": summary_json,
    }
    generate_pdf.delay(response_json)
    return response_json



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
        chunk_tokens = tokens[start:end]
        chunks.append(encoder.decode(chunk_tokens))
        start += CHUNK_SIZE - CHUNK_OVERLAP   # slide forward with overlap
    return chunks



def call_llm(prompt: str, max_output_tokens: int = REDUCE_OUTPUT_TOKENS) -> str:

    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "user", "content": prompt}
        ],
        max_tokens=max_output_tokens,
    )
    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise HTTPException(
            status_code=502,
            detail="LLM output was truncated (hit max_tokens limit). Increase REDUCE_OUTPUT_TOKENS or shorten the prompt."
        )
    return choice.message.content



def extract_json(text: str) -> str:
    # Strip markdown fences and extra prose to extract only the raw JSON object.
    text = text.strip()

    # Remove markdown code fences (```json ... ``` or ``` ... ```)
    if text.startswith("```"):
        first_newline = text.find("\n")
        if first_newline != -1:
            text = text[first_newline:].strip()
        if text.endswith("```"):
            text = text[:-3].strip()

    # Extract just the JSON object (from first '{' to last '}')
    start_idx = text.find("{")
    end_idx = text.rfind("}")
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        text = text[start_idx:end_idx + 1]

    return text


def sanitize_transcript(text: str) -> str:

    # remove zero-width chars
    text = re.sub(
        r'[\u200B\u200C\u200D\uFEFF]',
        '',
        text
    )

    # normalize quotes
    text = text.replace("’", "'")
    text = text.replace(""", '"')
    text = text.replace(""", '"')

    # collapse spaces
    text = re.sub(r'\s+', ' ', text)

    # collapse repeated words
    text = re.sub(
        r'\b(\w+)\s+\1\b',
        r'\1',
        text,
        flags=re.IGNORECASE
    )
    return text.strip()


# Single-Pass Summarization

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


def summarize_single(url: str, title: str, text: str) -> str:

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


def summarize_map_reduce(url: str, title: str, text: str) -> str:

    chunks = chunk_text(text)
    total = len(chunks)
    print(f"[MAP-REDUCE] Splitting into {total} chunks (size={CHUNK_SIZE}, overlap={CHUNK_OVERLAP})")

    # ── MAP Phase ────────────────────────────────────────────────
    chunk_summaries = []
    for i, chunk in enumerate(chunks):
        print(f"[MAP] Summarizing chunk {i + 1}/{total}...")
        map_prompt = MAP_PROMPT_TEMPLATE.format(
            part=i + 1,
            total=total,
            title=title,
            chunk=chunk,
        )
        # Small output per chunk — stays well within Groq TPM limits
        chunk_summary = call_llm(map_prompt, max_output_tokens=MAP_OUTPUT_TOKENS)
        chunk_summaries.append(chunk_summary)
        print(f"[MAP] Chunk {i + 1} done ({len(chunk_summary)} chars)")

    # ── REDUCE Phase ─────────────────────────────────────────────
    print("[REDUCE] Combining all chunk summaries into final synopsis...")
    combined = "\n\n---\n\n".join(
        [f"### Part {i + 1} of {total}:\n{summary}" for i, summary in enumerate(chunk_summaries)]
    )
    reduce_preamble = REDUCE_PREAMBLE.format(title=title, combined=combined)

    # Pass the combined preamble AS the transcript text into summarize_single.
    # summarize_single will prepend the full SYNOPSIS_SYSTEM_PROMPT, guaranteeing JSON schema compliance.
    return summarize_single(url, title, reduce_preamble)





""" final endpoint for taking transcript from mongo db and summarizing it    """

@app.post("/api/v1/summary/mongo/{video_id}")
def summarize_from_mongo(video_id: str):

    doc = transcripts_collection.find_one(
        {"video_id": video_id}
    )

    if not doc:
        raise HTTPException(
            status_code=404,
            detail="Transcript not found"
        )

    transcript_text = doc["transcript_text"]

    title = doc["metadata"]["title"]

    cleaned_text = sanitize_transcript(transcript_text)

    token_count = count_tokens(cleaned_text)

    if token_count <= SAFE_LIMIT:
        summary_text = summarize_single(
            "",
            title,
            cleaned_text
        )
    else:
        summary_text = summarize_map_reduce(
            "",
            title,
            cleaned_text
        )

    cleaned_json = extract_json(summary_text)

    return json.loads(cleaned_json)