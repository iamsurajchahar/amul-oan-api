"""કથીરી (kathiri) is the farmers' word for small parasites on livestock skin,
such as mites or ticks.

Commit 02ecf22 (07-06) took kathiri out of chat's retained-placenta rule as wrong
but added no replacement. Voice's own rules (assets/voice_ambiguity_terms.json,
09-30) kept the old rule. In prod from 10-11 to 12-06, 34 farmer turns used the
word and none was read as a skin parasite: 9 voice calls were pretranslated as
"retained placenta" and given placenta advice, and chat guessed mastitis,
ketosis and other conditions.

The rule stays broad ("mites or ticks") because farmers use the word loosely.
The queries below are verbatim prod inputs.
"""
import json
import os
from pathlib import Path

os.environ.setdefault("OPENAI_API_KEY", "test-key")

import pytest

from agents.tools.terms import get_ambiguity_hints_for_query
from agents.voice.tools.terms import get_ambiguity_hints_for_query as voice_agent_hints
from app.voice import pretranslation as vp

ASSETS = Path(__file__).resolve().parents[1] / "assets"
SKIN_PARASITES = "render it as 'skin parasites (mites or ticks)'"
PLACENTA = "retained placenta (afterbirth retention)"

# The chat translator, voice's translator (voice's rules, chat's matcher), and
# voice's agent-side hints (its own matcher copy).
MATCHERS = {
    "chat": lambda q: get_ambiguity_hints_for_query(q, include_ask=False),
    "voice_pretranslation": lambda q: vp.get_ambiguity_hints_for_query(q, include_ask=False),
    "voice_agent": voice_agent_hints,
}

PROD_QUERIES = [
    "કથીરી જંગોડા જુઓો પડે છે તેના માટે શું ઉપાય",                   # voice 11-26, got placenta advice
    "મારી ગાયોને કથરીઓ ઘણી થાય છે તો એના માટેનો કોઈ ઉપાય બતાવો",      # voice 11-25, read as placenta
    "હા સર હવે અમારા ગાયોને ઝીંગોડા બહ પડી જાય છે ઝીંગોડા હલો કથરી ઝીંગોડા પડી જાય છે વધુ પડતો",  # voice 10-17
    "કથીરી ની દવા બતાવો",                                             # chat 11-22, read as mastitis
    "કથીરી નો નીકાલ",                                                 # chat 10-31, read as ketosis
    "કથિરીયોની દવા",                                                  # chat 12-04
    "કથીરીયો અને જેગોડીયો ભેસ ઉપર પડ્યો છે",                           # chat 11-09, left untranslated
    "કથરી જુ માટે શું કરવું",                                          # chat 11-18
    "gay ne kathiriyo thaya che",
    "bhens par kathri padi gai che",                                   # matches kathiri by fuzzy, not by its own trigger
]

LOOKALIKES = [
    "ગાયની તબિયત કથળી ગઈ છે",     # deteriorated: scores 75
    "કથા સાંભળવા જવું છે",          # story
    "કાથી ની દોરી થી બાંધવી",       # coir rope: scores 75
    "કથ્થઈ રંગનું છાણ આવે છે",       # brown
    "બટાકાની કાતરી ખવડાવાય?",       # chips
    "મારી ગાયને ઇતરડી થઈ છે",       # tick, its own rule
    "kathi thi maryu to sojo aavyo",  # stick: scored 91 against kathri, so kathri is not a trigger
    "kachri khavdavay",
    "kathiyawadi gay nu dudh",
]


@pytest.mark.parametrize("leg", MATCHERS)
@pytest.mark.parametrize("query", PROD_QUERIES)
def test_kathiri_is_read_as_skin_parasites(leg, query):
    hints = MATCHERS[leg](query)
    assert SKIN_PARASITES in hints, (leg, query)
    assert PLACENTA not in hints, (leg, query)


@pytest.mark.parametrize("leg", MATCHERS)
@pytest.mark.parametrize("query", LOOKALIKES)
def test_lookalike_words_do_not_trigger_the_rule(leg, query):
    assert SKIN_PARASITES not in MATCHERS[leg](query), (leg, query)


@pytest.mark.parametrize("leg", ["voice_pretranslation", "voice_agent"])
@pytest.mark.parametrize("query", ["ગાયને વિયાણ પછી મેલી પડી નથી", "ભેંસની જર પડતી નથી શું કરવું"])
def test_voice_still_reads_meli_and_jar_as_retained_placenta(leg, query):
    hints = MATCHERS[leg](query)
    assert PLACENTA in hints, (leg, query)
    assert SKIN_PARASITES not in hints, (leg, query)


@pytest.mark.parametrize("name", ["ambiguity_terms.json", "voice_ambiguity_terms.json"])
def test_no_placenta_or_prolapse_rule_names_kathiri(name):
    rules = json.loads((ASSETS / name).read_text(encoding="utf-8"))
    for entry in rules:
        text = json.dumps(entry, ensure_ascii=False).lower()
        if "placenta" in text and "skin parasites" not in text:
            assert "kathiri" not in text and "કથીરી" not in text, entry["rule"][:80]


def test_chat_and_voice_carry_the_same_kathiri_rule():
    def rule(name):
        rules = json.loads((ASSETS / name).read_text(encoding="utf-8"))
        return [e for e in rules if "kathiri" in e["gu_terms"]]

    chat, voice = rule("ambiguity_terms.json"), rule("voice_ambiguity_terms.json")
    assert len(chat) == len(voice) == 1
    assert chat == voice
