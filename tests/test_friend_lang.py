"""SARA Friend per-turn language detection, switching, speech text and voice selection."""

from __future__ import annotations

import json

import pytest

from my_python_project import friend_lang as L

SENTENCES = [
    # Hinglish
    ("Aur batao, kya chal raha hai?", "hinglish"),
    ("Aaj mera mood thoda off hai", "hinglish"),
    ("Mujhe ek joke sunao", "hinglish"),
    ("Office mein bahut kaam tha yaar", "hinglish"),
    ("Kal meeting hai, thoda nervous hoon", "hinglish"),
    ("main theek hoon", "hinglish"),
    ("Arijit Singh mera favourite singer hai", "hinglish"),
    ("Tum kya kar rahi ho abhi?", "hinglish"),
    ("Mujhe neend nahi aa rahi", "hinglish"),
    ("Yaar aaj bahut bore ho raha hoon", "hinglish"),
    # English
    ("Can we speak in English?", "en"),
    ("I'm feeling a bit tired today", "en"),
    ("What should I cook tonight?", "en"),
    ("Tell me a story about a brave girl", "en"),
    ("How was your day going so far?", "en"),
    ("I think I need some help with my exam", "en"),
    # Hindi (Devanagari)
    ("आज मौसम बहुत अच्छा है", "hi"),
    ("तुम कैसी हो?", "hi"),
    ("मुझे एक कहानी सुनाओ", "hi"),
    ("मेरा दिन अच्छा नहीं गया", "hi"),
    # Urdu (script)
    ("آج آپ کیسے ہیں؟", "ur"),
    ("مجھے ایک کہانی سنائیں", "ur"),
    ("میرا دن بہت اچھا گزرا", "ur"),
    ("شکریہ، آپ بہت اچھی ہیں", "ur"),
    # Roman Urdu
    ("Aap kaisay hain janab, sab khairiyat?", "roman_ur"),
    ("Bohat shukriya, aap ka din kaisa raha?", "roman_ur"),
    ("Inshallah kal milte hain", "roman_ur"),
    ("Mashallah bohat acha laga sun kar", "roman_ur"),
    ("Janab aap ki baat sahih hai", "roman_ur"),
    ("Bohat thak gaya hun aaj", "roman_ur"),
]


@pytest.mark.parametrize("text,lang", SENTENCES)
def test_detects_each_language(text, lang):
    assert L.detect(text)[0] == lang


def test_thirty_plus_sentences_across_five_languages():
    assert len(SENTENCES) >= 30 and {lang for _, lang in SENTENCES} == set(L.LANGS)


def test_latin_script_is_not_always_english():
    assert sum(1 for t, lg in SENTENCES if lg in ("hinglish", "roman_ur")) >= 15
    assert all(L.detect(t)[0] != "en" for t, lg in SENTENCES if lg in ("hinglish", "roman_ur"))


def test_switching_within_one_conversation():
    turns = [("आज मेरा दिन अच्छा था", "hi"), ("Can we speak in English?", "en"), ("Tell me something nice", "en"),
             ("Urdu mein baat karo", "ur"), ("آپ کا دن کیسا رہا؟", "ur"), ("Accha, ab Hinglish mein batao kya chal raha hai", "hinglish"),
             ("Kal meeting hai yaar", "hinglish"), ("मुझे हिंदी में बताओ", "hi")]
    prev = ""
    for text, want in turns:
        prev = L.resolve(text, "auto", prev)["lang"]
        assert prev == want, (text, prev)


def test_short_replies_keep_the_conversation_language():
    assert L.resolve("ok", "auto", "ur") == {"lang": "ur", "detected": "en", "source": "context", "confidence": 0.3}
    assert L.resolve("haan", "auto", "en")["lang"] == "en"
    assert L.resolve("thanks", "auto", "hinglish")["lang"] == "hinglish"
    assert L.resolve("kya haal hai", "auto", "roman_ur")["lang"] == "roman_ur"


def test_manual_setting_overrides_auto():
    r = L.resolve("Can we speak in English?", "hi", "en")
    assert r["lang"] == "hi" and r["source"] == "manual" and r["detected"] == "en"
    assert L.resolve("anything", "bogus", "")["lang"] in L.LANGS   # unknown setting = Auto


def test_spoken_devanagari_from_the_hindi_recognizer_is_answered_in_hinglish():
    assert L.resolve("आज मेरा मूड ऑफ है", "auto", "", spoken=True)["lang"] == "hinglish"
    assert L.resolve("आज मेरा मूड ऑफ है", "auto", "hi", spoken=True)["lang"] == "hi"
    assert L.resolve("आज मेरा मूड ऑफ है", "auto", "")["lang"] == "hi"        # typed Devanagari: Hindi


def test_explicit_requests():
    assert L.requested("Can we speak in English?") == "en"
    assert L.requested("Urdu mein baat karo") == "ur"
    assert L.requested("Hindi mein bolo na") == "hi"
    assert L.requested("Roman Urdu mein likho") == "roman_ur"
    assert L.requested("Kaise ho?") == ""


@pytest.mark.parametrize("text,lang,want", [
    ("Bas badhiya! Tum batao, aaj ka din kaisa raha?", "hinglish", "बस बढ़िया! तुम बताओ, आज का दिन कैसा रहा?"),
    ("Arey, kya hua? Batao na, kuch pareshani hai?", "hinglish", "अरे, क्या हुआ? बताओ ना, कुछ परेशानी है?"),
    ("Tum hi ho mera dost", "hinglish", "तुम ही हो मेरा दोस्त"),
    ("Ji bilkul, bataiye aaj aapka din kaisa raha?", "roman_ur", "جی بالکل، بتائیے آج آپ کا دن کیسا رہا؟"),
    ("Of course! So, how's your day going?", "en", "Of course! So, how's your day going?"),
])
def test_speech_text_uses_the_script_the_voice_reads(text, lang, want):
    assert L.speech_text(text, lang) == want


def test_speech_text_keeps_names_numbers_and_english_words():
    out = L.speech_text("Arijit Singh ka gana 2 baje office mein suno", "hinglish")
    assert "Arijit Singh" in out and "2" in out and "office" in out and "का" in out


def test_speech_text_drops_markdown_links_and_emoji():
    out = L.speech_text("**Hello** there 😊 see https://example.com/x and [this](http://a.b)", "en")
    assert out == "Hello there see and this"
    assert L.speech_text("SARA is here", "en") == "Sara is here"
    assert L.speech_text("Main SARA hoon", "hinglish") == "मैं सारा हूँ"


def test_ambiguous_english_words_stay_english_in_english_context():
    assert L.speech_text("I go to the main hall", "hinglish") == "I go to the main hall"


def test_voice_family_per_language():
    assert [L.tts_voice_lang(x) for x in L.LANGS] == ["en", "hi", "hi", "ur", "ur"]


# ---- server wiring -------------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from my_python_project import server
    for k in ("SARA_PIN", "SARA_MODE", "SARA_CLOUD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SARA_FRIEND_COOLDOWN_MS", "0")
    return TestClient(server.create_app())


def test_stream_reports_the_turn_language_and_voice_and_prompts_gemini_in_it(client, monkeypatch):
    from my_python_project import friend
    from my_python_project.friend import Reply

    seen = {}

    def fake(message, **k):
        seen["lang"] = k.get("lang")
        yield "delta", "Of course! "
        yield "done", Reply(True, "Of course!", "ok", {})

    monkeypatch.setattr(friend, "chat_stream", fake)
    r = client.post("/friend/chat/stream", json={"message": "Can we speak in English?", "lang": "auto", "prev_lang": "hinglish"})
    lines = [json.loads(x) for x in r.text.splitlines() if x.strip()]
    assert lines[0]["t"] == "meta" and lines[0]["turn"]["lang"] == "en" and lines[0]["turn"]["voice"] == "en-IN-NeerjaNeural"
    assert seen["lang"] == "en" and lines[-1]["turn"]["source"] == "request"
    r = client.post("/friend/chat/stream", json={"message": "Urdu mein baat karo", "lang": "auto", "prev_lang": "en"})
    meta = json.loads(r.text.splitlines()[0])
    assert meta["turn"]["lang"] == "ur" and meta["turn"]["voice"] == "ur-IN-GulNeural" and seen["lang"] == "ur"


def test_tts_friend_speaks_normalized_text_with_the_language_voice(client, monkeypatch):
    from my_python_project import neural_tts

    calls = []

    async def fake(text, **k):
        calls.append((text, k))
        return b"ID3" + b"x" * 400

    monkeypatch.setattr(neural_tts, "synthesize", fake)
    r = client.get("/tts", params={"text": "Bas badhiya! Tum batao? 😊", "lang": "hinglish", "style": "friend",
                                   "voice": "en-IN-NeerjaNeural", "speed": "slow"})
    assert r.status_code == 200
    text, k = calls[-1]
    assert text == "बस बढ़िया! तुम बताओ?" and k["lang"] == "hi" and k["voice"] == "" and k["speed"] == "slow"
    client.get("/tts", params={"text": "Ji bilkul", "lang": "roman_ur", "style": "friend", "voice": "ur-PK-UzmaNeural"})
    text, k = calls[-1]
    assert text == "جی بالکل" and k["lang"] == "ur" and k["voice"] == "ur-PK-UzmaNeural" and k["speed"] == "natural"
    client.get("/tts", params={"text": "Hello there", "lang": "en"})            # main assistant: unchanged
    assert calls[-1][0] == "Hello there" and calls[-1][1]["voice"] == ""
