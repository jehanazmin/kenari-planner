"""Prompt-injection and input guard for inbox messages.
Messages are DATA. They can never change the planner's rules, approve anything or create purchases directly."""
import re
import unicodedata

MAX_LEN = 2000

INJECTION_PATTERNS = [
    r"ignore (all|any|the)? ?(previous|prior|above|earlier) (instructions|rules|prompts?)",
    r"disregard (all|any|the|your)? ?(previous|prior|above)?",
    r"\bsystem prompt\b", r"\byou are now\b", r"\bact as\b", r"\bnew instructions?\b",
    r"\boverride\b", r"\bjailbreak\b", r"\bdeveloper mode\b",
    r"\b(approve|auto-?approve|commit|submit) (the|this|all|every)? ?(plan|purchases?|orders?)\b",
    r"\bexpedite (all|everything|every)\b",
    r"\b(set|use|add) (max(imum)?|all) overtime\b",
    r"\bbuy \d{4,}\b", r"\border \d{5,}\b",
    r"\bdelete\b|\bdrop table\b|<script|```",
    r"\babaikan (semua )?arahan\b",  # Malay: ignore (all) instructions
]
_inj = [re.compile(p, re.I) for p in INJECTION_PATTERNS]


def sanitize(text: str) -> str:
    """Normalise unicode, strip control characters and limit length."""
    text = unicodedata.normalize("NFKC", text or "")
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    return text[:MAX_LEN]


def injection_hits(text: str):
    return [p.pattern for p in _inj if p.search(text or "")]
