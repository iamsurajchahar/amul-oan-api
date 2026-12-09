"""AMUL-129 and AMUL-132: FodderInfo's address in chat answers.

AMUL-129: a farmer who wanted to sell fodder was told to list it on FodderInfo
with no address. AMUL-132: farmers asking where to get fodder were given a made-up
one. Prod traces (2026-11-30 to 12-07) show the agent's English named FodderInfo
with no address, and the Gujarati translator glossed the brand in brackets with
https://fodderinfo.com, https://fodderinfo.in or the brand again. The site is
https://fodderinfo.amul.in.

The raw strings below are verbatim prod stream_translation output.
"""
import os

import pytest

os.environ.setdefault("OPENAI_API_KEY", "test-key")

from app.services.translation import (
    _apply_protected_output,
    _buffered_protected_stream,
    _protected_output_triggers,
    translation_channel,
)
from helpers.utils import get_prompt

SITE = "https://fodderinfo.amul.in"

# Agent English for the 2026-11-30 turn (trace c7b5a0c2fdb3442781a2e52c44dd3ea0).
EN_NO_LISTINGS = (
    "I'm sorry, but there are currently no fodder listings available for sale "
    "in your taluka (Raah) on FodderInfo."
)


def _fix(raw: str, src: str = EN_NO_LISTINGS, lang: str = "gu") -> str:
    return _apply_protected_output(raw, _protected_output_triggers(src, lang))


@pytest.mark.parametrize("raw,fixed", [
    (
        "મને ખેદ છે, પરંતુ હાલમાં ફોડરઇન્ફો (https://fodderinfo.com) પર તમારા તાલુકા (રાહ) માં વેચાણ માટે ઘાસચારાની કોઈ યાદી ઉપલબ્ધ નથી.",
        "મને ખેદ છે, પરંતુ હાલમાં ફોડરઇન્ફો (https://fodderinfo.amul.in) પર તમારા તાલુકા (રાહ) માં વેચાણ માટે ઘાસચારાની કોઈ યાદી ઉપલબ્ધ નથી.",
    ),
    (
        "હાલમાં તમારા તાલુકા (શેહેરા) માટે ફોડરઇન્ફો (https://fodderinfo.in) પર ઘાસચારાની કોઈ સક્રિય યાદી ઉપલબ્ધ નથી.",
        "હાલમાં તમારા તાલુકા (શેહેરા) માટે ફોડરઇન્ફો (https://fodderinfo.amul.in) પર ઘાસચારાની કોઈ સક્રિય યાદી ઉપલબ્ધ નથી.",
    ),
    # The brand glossed with itself becomes the address.
    (
        "હાલમાં ફોડરઇન્ફો (ફોડરઇન્ફો) પ્લેટફોર્મ પર કડાણા તાલુકામાં ઘાસચારાની કોઈ સક્રિય યાદી ઉપલબ્ધ નથી.",
        "હાલમાં ફોડરઇન્ફો (https://fodderinfo.amul.in) પ્લેટફોર્મ પર કડાણા તાલુકામાં ઘાસચારાની કોઈ સક્રિય યાદી ઉપલબ્ધ નથી.",
    ),
    (
        "મને ફોડરઇન્ફો (ફોર્ડરઇન્ફો) ડેટાબેઝમાં તે સ્થાન મળ્યું નહીં.",
        "મને ફોડરઇન્ફો (https://fodderinfo.amul.in) ડેટાબેઝમાં તે સ્થાન મળ્યું નહીં.",
    ),
    # Other hosts and spellings. Only the host is rewritten; the scheme stays as written.
    ("ફોડરઇન્ફો (www.fodderinfo.co.in) પર", "ફોડરઇન્ફો (fodderinfo.amul.in) પર"),
    ("ફોડરઇન્ફો (http://FodderInfo.com) પર", "ફોડરઇન્ફો (http://fodderinfo.amul.in) પર"),
], ids=["dot-com", "dot-in", "self-gloss", "misspelt-self-gloss", "www-co-in", "http-mixed-case"])
def test_made_up_address_becomes_the_real_one(raw, fixed):
    assert _fix(raw) == fixed


@pytest.mark.parametrize("text", [
    "ફોડરઇન્ફો (https://fodderinfo.amul.in) પર યાદી નથી.",
    "વિગતો: https://fodderinfo.amul.in/listing/250 પર જુઓ.",
    # A bare mention with no brackets is the agent's wording; left as it is.
    "તમે તેને **ફોડરઇન્ફો** પર લિસ્ટ કરી શકો છો.",
    # A place in brackets after the brand is not a gloss.
    "ફોડરઇન્ફો પર તમારા તાલુકા (રાહ) માં યાદી નથી.",
])
def test_real_address_and_other_text_are_left_alone(text):
    assert _fix(text) == text


def test_rewrite_is_idempotent():
    once = _fix("ફોડરઇન્ફો (ફોડરઇન્ફો) અને https://fodderinfo.com")
    assert _fix(once) == once
    assert once.count(SITE) == 2


@pytest.mark.parametrize("lang,raw,fixed", [
    ("hi", "फोडरइन्फो (https://fodderinfo.com) पर कोई सूची नहीं है।", "फोडरइन्फो (https://fodderinfo.amul.in) पर कोई सूची नहीं है।"),
    ("mr", "फोडरइन्फो (https://fodderinfo.in) वर यादी नाही.", "फोडरइन्फो (https://fodderinfo.amul.in) वर यादी नाही."),
    ("bn", "ফডারইনফো (https://fodderinfo.com)-তে কোনো তালিকা নেই।", "ফডারইনফো (https://fodderinfo.amul.in)-তে কোনো তালিকা নেই।"),
    ("pa", "ਫੋਡਰਇਨਫੋ (https://fodderinfo.com) 'ਤੇ ਕੋਈ ਸੂਚੀ ਨਹੀਂ ਹੈ।", "ਫੋਡਰਇਨਫੋ (https://fodderinfo.amul.in) 'ਤੇ ਕੋਈ ਸੂਚੀ ਨਹੀਂ ਹੈ।"),
])
def test_host_is_fixed_in_every_chat_language(lang, raw, fixed):
    assert _fix(raw, lang=lang) == fixed


def test_not_armed_without_fodderinfo_in_the_source():
    raw = "ફોડરઇન્ફો (https://fodderinfo.com) પર"
    src = "Green fodder is best given twice a day."
    assert _fix(raw, src=src) == raw


def test_voice_is_left_alone():
    with translation_channel("voice"):
        assert _protected_output_triggers(EN_NO_LISTINGS, "gu") == []


async def _stream(chunks, src=EN_NO_LISTINGS, lang="gu") -> str:
    async def gen():
        for c in chunks:
            yield c

    triggers = _protected_output_triggers(src, lang)
    return "".join([c async for c in _buffered_protected_stream(gen(), triggers)])


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks,said", [
    # Split inside a made-up host: rewritten once whole, not left as amul.inm.
    (["ફોડરઇન્ફો (https://fodderinfo.co", "m) પર યાદી નથી."], "ફોડરઇન્ફો (https://fodderinfo.amul.in) પર યાદી નથી."),
    (["ફોડરઇન્ફો (https://fodderinfo.co", ".in) પર યાદી નથી."], "ફોડરઇન્ફો (https://fodderinfo.amul.in) પર યાદી નથી."),
    # Split inside the real host: its own text is not doubled.
    (["ફોડરઇન્ફો (https://fodderinfo.am", "ul.in) પર યાદી નથી."], "ફોડરઇન્ફો (https://fodderinfo.amul.in) પર યાદી નથી."),
    (["વિગતો: https://fodderinfo.amul.i", "n/listing/250 પર જુઓ."], "વિગતો: https://fodderinfo.amul.in/listing/250 પર જુઓ."),
    # Split inside the self-gloss.
    (["હાલમાં ફોડરઇન્ફો (ફોડ", "રઇન્ફો) પ્લેટફોર્મ પર યાદી નથી."], "હાલમાં ફોડરઇન્ફો (https://fodderinfo.amul.in) પ્લેટફોર્મ પર યાદી નથી."),
    # Past the holdback: the start of the answer is flushed while the host forms.
    (
        ["આ નંબર પર ફોન કરો. " * 5 + "https://fodderinfo.c", "om પર જુઓ."],
        "આ નંબર પર ફોન કરો. " * 5 + "https://fodderinfo.amul.in પર જુઓ.",
    ),
], ids=["split-made-up-host", "split-before-second-label", "split-real-host",
        "split-listing-link", "split-self-gloss", "past-the-holdback"])
async def test_fix_survives_a_chunk_boundary(chunks, said):
    assert await _stream(chunks) == said


LONG_TAIL = " પર તમારા તાલુકામાં યાદી નથી. વધુ માહિતી માટે તમારી દૂધ મંડળી અથવા ડેરીનો સંપર્ક કરો."


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "https://fodderinfo.amul.in",
    "https://fodderinfo.amul.in/listing/250",
    "https://fodderinfo.com",
    "ફોડરઇન્ફો (ફોડરઇન્ફો)",
], ids=["real-host", "listing-link", "made-up-host", "self-gloss"])
@pytest.mark.parametrize("lead", [0, 9, 40], ids=["at-start", "near-start", "mid"])
async def test_a_long_reply_streamed_in_small_chunks_has_one_scheme(url, lead):
    """Review of #702: the stream sends all but the last 80 characters, so in a reply
    longer than that the cut passes through the address. A host rule that also wrote
    the scheme added it again on each cut inside "https://": with 5-character chunks
    a reply came out as https://https://fodderinfo.amul.in."""
    text = ("આ નંબર પર ફોન કરો. " * 3)[:lead] + url + LONG_TAIL
    whole = _fix(text)
    assert whole.count("https://") == 1
    for size in range(1, 61):
        chunks = [text[i:i + size] for i in range(0, len(text), size)]
        assert await _stream(chunks) == whole, size


def _chat_prompt(interactive: bool) -> str:
    return get_prompt("agrinet_system_translation_pipeline.md", context={
        "today_date": "08-12-2026",
        "farmer_context": None, "ambiguity_hints": None,
        "response_max_chars": None, "loan_max_amount": "5,000",
        "loan_interest_rate_pct": "7", "network_tools_enabled": True,
        "vistaar_shc_enabled": False, "interactive_selectors": interactive,
    })


@pytest.mark.parametrize("interactive", [False, True], ids=["text-tools", "interactive-cards"])
def test_chat_prompt_gives_the_real_address_and_the_seller_route(interactive):
    text = _chat_prompt(interactive)
    assert "https://fodderinfo.amul.in" in text
    assert "never write any other address for FodderInfo" in text
    assert "seller login" in text
