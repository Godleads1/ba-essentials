"""Spot contact details in chat, so clients and staff don't take work outside B & A.

- A staff message to a client that contains a phone number, an email address (other than
  @bandaessentials.com), a WhatsApp or Telegram mention or a social-media link is held: it
  doesn't reach the client until Operations or a super admin approves it.
- A client message asking for a staff member's number or personal contact is delivered as
  usual but flagged for Operations to see.

The checks look for patterns, so they can't catch everything (a number spelt out in words,
say). They are a deterrent backed by the audit log, not a guarantee.
"""
from __future__ import annotations

import re

# Phone numbers: Nigerian mobiles (0803…, 234803…, +234 803…) and international numbers
# written with a plus sign. Spaces, dashes, dots and brackets between digits are allowed.
# Amounts (with commas), dates, CAC and TIN numbers don't match these shapes.
_SEP = r"[\s.\-()]*"
_NG_MOBILE = re.compile(r"(?<![\d+])(?:\+?234" + _SEP + r"|0)[789][01](?:" + _SEP + r"\d){8}(?!\d)")
_INTERNATIONAL = re.compile(r"(?<![\w+])\+" + _SEP + r"\d(?:" + _SEP + r"\d){7,13}(?!\d)")
_EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", re.IGNORECASE)
_OWN_DOMAINS = ("bandaessentials.com",)
_MESSAGING = re.compile(
    r"\b(?:whats\s*app|watsapp|whatsap|wa\.me|telegram|t\.me/|signal\s+app|imo\b|viber|wechat)", re.IGNORECASE)
_SOCIAL = re.compile(
    r"\b(?:instagram\.com|instagr\.am|facebook\.com|fb\.com|fb\.me|linkedin\.com|lnkd\.in|tiktok\.com|"
    r"twitter\.com|x\.com/|snapchat\.com|threads\.net)", re.IGNORECASE)
_DIRECT = re.compile(
    r"\b(?:call|text|ring|reach|contact|message|dm|chat with)\s+me\s+(?:on|at|via|directly|privately|outside)\b|"
    r"\bmy\s+(?:personal\s+)?(?:number|phone|line|mobile|cell|whats\s*app|handle|ig|insta(?:gram)?)\b|"
    r"\b(?:off|outside)\s+(?:the\s+)?(?:platform|app|site|banda)\b",
    re.IGNORECASE)

# Clients asking staff for a way to reach them directly.
_CLIENT_ASKS = re.compile(
    r"\byour\s+(?:personal\s+|direct\s+|private\s+)?(?:number|phone|line|mobile|cell|whats\s*app|email|e-mail|"
    r"contact|handle|ig|insta(?:gram)?|linkedin)\b|"
    r"\b(?:can|could|may)\s+i\s+(?:call|text|reach|contact|whatsapp|dm)\s+you\b|"
    r"\b(?:call|text|reach|contact|work with|pay)\s+you\s+(?:directly|privately|outside)\b|"
    r"\b(?:off|outside)\s+(?:the\s+)?(?:platform|app|site|banda)\b",
    re.IGNORECASE)


def _outside_emails(text: str) -> bool:
    return any(not match.group(1).lower().endswith(_OWN_DOMAINS) for match in _EMAIL.finditer(text))


def contact_details(text: str) -> list[str]:
    """What a staff message contains that could let a client reach staff directly."""
    text = text or ""
    found = []
    if _NG_MOBILE.search(text) or _INTERNATIONAL.search(text):
        found.append("a phone number")
    if _outside_emails(text):
        found.append("an email address")
    if _MESSAGING.search(text):
        found.append("a messaging app")
    if _SOCIAL.search(text):
        found.append("a social media link")
    if _DIRECT.search(text):
        found.append("an offer to talk directly")
    return found


def asks_for_contact(text: str) -> list[str]:
    """Whether a client message asks for a direct way to reach staff."""
    return ["asks for direct contact"] if _CLIENT_ASKS.search(text or "") else []


def describe(reasons: list[str]) -> str:
    if not reasons:
        return ""
    if len(reasons) == 1:
        return reasons[0]
    return ", ".join(reasons[:-1]) + " and " + reasons[-1]
